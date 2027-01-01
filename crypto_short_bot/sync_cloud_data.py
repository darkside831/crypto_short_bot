from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path

from .storage import DATABASE_NAMES, OPTIONAL_DATABASE_NAMES


_TARGET = re.compile(r"^[A-Za-z0-9._@:-]{1,255}$")
_REMOTE_PATH = re.compile(r"^/[A-Za-z0-9_./-]+$")
_LOCAL_SECRET_NAMES = (
    "CCXT_API_KEY",
    "CCXT_API_SECRET",
    "CCXT_API_PASSPHRASE",
    "BINGX_DEMO_API_KEY",
    "BINGX_DEMO_API_SECRET",
    "LIVE_TRADING_ACTIVATED",
    "CONTROLLED_LIVE_AUTH_TOKEN",
)
DEFAULT_GITHUB_REPOSITORY = "darkside831/crypto_short_bot"


def _ssh_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for name in _LOCAL_SECRET_NAMES:
        environment.pop(name, None)
    return environment


def _validate_target(value: str) -> str:
    if not _TARGET.fullmatch(value) or value.startswith("-"):
        raise ValueError("SSH target must be an alias or user@host")
    return value


def _validate_remote_path(value: str) -> str:
    if not _REMOTE_PATH.fullmatch(value):
        raise ValueError("remote paths must be absolute and contain safe characters")
    if any(part == ".." for part in value.split("/")):
        raise ValueError("remote paths may not contain parent traversal")
    return value.rstrip("/") or "/"


def _verify_snapshot(snapshot: Path, expected_id: str) -> None:
    manifest_path = snapshot / "snapshot_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("snapshot_id") != expected_id:
        raise ValueError("downloaded snapshot ID does not match request")
    database_records = manifest.get("databases", {})
    for name in DATABASE_NAMES:
        record = database_records.get(name)
        path = snapshot / name
        if not record:
            if name in OPTIONAL_DATABASE_NAMES:
                continue
            raise ValueError(f"snapshot is missing required database {name}")
        if not path.is_file():
            raise ValueError(f"snapshot is missing database file {name}")
        digest = hashlib.sha256()
        with path.open("rb") as database_file:
            for block in iter(lambda: database_file.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != record.get("sha256"):
            raise ValueError(f"snapshot checksum mismatch for {name}")


def sync_cloud_snapshot(
    *,
    target: str,
    cache_dir: str | Path,
    project_dir: str,
    remote_python: str,
    remote_data_dir: str,
    remote_export_dir: str,
    identity_file: str | Path | None = None,
) -> Path:
    target = _validate_target(target)
    project_dir = _validate_remote_path(project_dir)
    remote_python = _validate_remote_path(remote_python)
    remote_data_dir = _validate_remote_path(remote_data_dir)
    remote_export_dir = _validate_remote_path(remote_export_dir)
    ssh = shutil.which("ssh")
    scp = shutil.which("scp")
    if not ssh or not scp:
        raise RuntimeError(
            "OpenSSH client tools (ssh and scp) are required on this computer"
        )

    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    snapshot_id = uuid.uuid4().hex
    remote_snapshot = f"{remote_export_dir}/{snapshot_id}"
    remote_command = " && ".join(
        (
            f"cd {shlex.quote(project_dir)}",
            (
                f"CRYPTO_SHORT_BOT_DATA_DIR={shlex.quote(remote_data_dir)} "
                f"{shlex.quote(remote_python)} -m "
                "crypto_short_bot.backup_databases "
                f"--output-dir {shlex.quote(remote_export_dir)} "
                f"--snapshot-id {shlex.quote(snapshot_id)}"
            ),
        )
    )
    common_args = ["-o", "BatchMode=yes"]
    environment = _ssh_environment()
    if identity_file:
        key = Path(identity_file).expanduser().resolve()
        if not key.is_file():
            raise FileNotFoundError("SSH identity file was not found")
        common_args.extend(["-i", str(key)])

    result = subprocess.run(
        [ssh, *common_args, target, remote_command],
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
        env=environment,
    )
    if result.returncode:
        raise RuntimeError(
            "remote SQLite snapshot failed: "
            + (result.stderr.strip() or f"ssh exited {result.returncode}")
        )

    staging_parent = cache / f".{snapshot_id}.partial"
    final_path = cache / snapshot_id
    if final_path.exists():
        raise FileExistsError("local snapshot destination already exists")
    staging_parent.mkdir(mode=0o700)
    try:
        result = subprocess.run(
            [
                scp,
                *common_args,
                "-r",
                f"{target}:{remote_snapshot}",
                str(staging_parent),
            ],
            capture_output=True,
            text=True,
            timeout=1200,
            check=False,
            env=environment,
        )
        if result.returncode:
            raise RuntimeError(
                "cloud snapshot download failed: "
                + (result.stderr.strip() or f"scp exited {result.returncode}")
            )
        downloaded = staging_parent / snapshot_id
        _verify_snapshot(downloaded, snapshot_id)
        os.replace(downloaded, final_path)
    finally:
        if staging_parent.exists():
            shutil.rmtree(staging_parent)
    try:
        cleanup = subprocess.run(
            [
                ssh,
                *common_args,
                target,
                f"rm -r -- {shlex.quote(remote_snapshot)}",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired):
        warnings.warn(
            "Verified local snapshot is ready, but the temporary cloud export "
            "could not be removed.",
            RuntimeWarning,
            stacklevel=2,
        )
    else:
        if cleanup.returncode:
            warnings.warn(
                "Verified local snapshot is ready, but the temporary cloud "
                "export could not be removed.",
                RuntimeWarning,
                stacklevel=2,
            )
    return final_path


def sync_github_plus5_snapshot(
    *,
    repository: str,
    cache_dir: str | Path | None = None,
    project_dir: str | Path | None = None,
) -> Path:
    from .github_research_store import import_latest_snapshot, verify_snapshot

    imported = import_latest_snapshot(
        repository,
        cache_dir=cache_dir,
        require_plus5=True,
        project_dir=project_dir,
    )
    manifest = verify_snapshot(imported)
    database_path = imported / "strategy_plus5_cloud.db"
    if manifest.get("plus5_database", {}).get("file") != database_path.name:
        raise ValueError("verified snapshot does not identify the Plus5 database")
    cache_root = database_path.parent.parent
    sync_marker = cache_root / "latest_cloud_plus5_sync.json"
    temporary_marker = sync_marker.with_suffix(".json.tmp")
    temporary_marker.write_text(
        json.dumps(
            {
                "snapshot_id": manifest["snapshot_id"],
                "synced_at": datetime.now(timezone.utc).isoformat(),
                "repository": repository,
            },
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    temporary_marker.chmod(0o600)
    os.replace(temporary_marker, sync_marker)
    return database_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pull a read-only SSH snapshot or an isolated GitHub Plus5 snapshot."
    )
    parser.add_argument("--target", help="SSH alias or user@host")
    parser.add_argument(
        "--from-github",
        action="store_true",
        help="import strategy_plus5_cloud.db from the private research-state branch",
    )
    parser.add_argument(
        "--repository",
        help="GitHub repository in OWNER/REPOSITORY form (required with --from-github)",
    )
    parser.add_argument(
        "--cache-dir",
        help="destination cache; defaults to a source-specific private cache",
    )
    parser.add_argument("--project-dir", default="/opt/crypto-short-bot")
    parser.add_argument(
        "--remote-python",
        default="/opt/crypto-short-bot/.venv/bin/python",
    )
    parser.add_argument("--remote-data-dir", default="/var/lib/crypto-short-bot/data")
    parser.add_argument(
        "--remote-export-dir",
        default="/var/lib/crypto-short-bot/exports/dashboard",
    )
    parser.add_argument("--identity-file")
    args = parser.parse_args()
    if args.from_github:
        if not args.repository:
            parser.error("--repository OWNER/REPOSITORY is required with --from-github")
        cache_dir = args.cache_dir or str(
            Path.home() / ".crypto-short-bot" / "github-research"
        )
        database_path = sync_github_plus5_snapshot(
            repository=args.repository,
            cache_dir=cache_dir,
        )
        print(f"Verified isolated GitHub Plus5 paper database: {database_path}")
        print(
            "The file is stored in the GitHub snapshot cache; local trading "
            "databases and portfolios were not modified."
        )
        return
    if not args.target:
        parser.error("--target is required unless --from-github is selected")
    snapshot = sync_cloud_snapshot(
        target=args.target,
        cache_dir=(
            args.cache_dir
            or str(Path.home() / ".crypto-short-bot" / "cloud-cache")
        ),
        project_dir=args.project_dir,
        remote_python=args.remote_python,
        remote_data_dir=args.remote_data_dir,
        remote_export_dir=args.remote_export_dir,
        identity_file=args.identity_file,
    )
    print(f"Verified cloud snapshot: {snapshot}")
    print(
        "Start the dashboard in remote read-only mode with "
        "CRYPTO_SHORT_BOT_REMOTE_DASHBOARD=1 and "
        f"CRYPTO_SHORT_BOT_REMOTE_CACHE_DIR={snapshot.parent}"
    )


if __name__ == "__main__":
    main()
