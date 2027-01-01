from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path
from typing import Any

from .storage import connect_read_only_database

_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SNAPSHOT_ID = re.compile(r"^research-[A-Za-z0-9T-]+-[a-f0-9]{8}$")
_DATABASE_NAME = "market_pressure.db"
_PLUS5_DATABASE_NAME = "strategy_plus5_cloud.db"
_MANIFEST_NAME = "snapshot_manifest.json"
_CONFIG_NAME = "frozen_config.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_snapshot(snapshot_dir: str | Path) -> dict[str, Any]:
    snapshot = Path(snapshot_dir).expanduser().resolve()
    manifest_path = snapshot / _MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    snapshot_id = str(manifest.get("snapshot_id", ""))
    if not _SNAPSHOT_ID.fullmatch(snapshot_id):
        raise ValueError("research snapshot has an invalid ID")
    if manifest.get("source") != "BingX public market data":
        raise ValueError("research snapshot source is not the expected public feed")

    database = manifest.get("database", {})
    database_path = snapshot / _DATABASE_NAME
    if database.get("file") != _DATABASE_NAME or not database_path.is_file():
        raise ValueError("research snapshot is missing market_pressure.db")
    if database_path.stat().st_size != database.get("size_bytes"):
        raise ValueError("research database size does not match its manifest")
    if _sha256(database_path) != database.get("sha256"):
        raise ValueError("research database checksum does not match its manifest")

    config_path = snapshot / _CONFIG_NAME
    if not config_path.is_file():
        raise ValueError("research snapshot is missing its frozen config")
    from .github_research_worker import load_frozen_config

    config = load_frozen_config(config_path)
    if config.get("hypothesis_freeze") != manifest.get("hypothesis_freeze"):
        raise ValueError("snapshot hypothesis freeze does not match its config")
    plus5_database = manifest.get("plus5_database")
    plus5_freeze = manifest.get("plus5_strategy_freeze")
    if plus5_database is not None or plus5_freeze is not None:
        frozen_plus5 = config["plus5_strategy_freeze"]
        expected_plus5_freeze = {
            key: frozen_plus5[key]
            for key in ("name", "config_hash", "frozen_at", "frozen_at_ms")
        }
        if plus5_freeze != expected_plus5_freeze:
            raise ValueError("snapshot Plus5 freeze does not match its config")
        plus5_path = snapshot / _PLUS5_DATABASE_NAME
        if (
            not isinstance(plus5_database, dict)
            or plus5_database.get("file") != _PLUS5_DATABASE_NAME
            or not plus5_path.is_file()
        ):
            raise ValueError("snapshot is missing strategy_plus5_cloud.db")
        if plus5_path.stat().st_size != plus5_database.get("size_bytes"):
            raise ValueError("cloud Plus5 database size does not match its manifest")
        if _sha256(plus5_path) != plus5_database.get("sha256"):
            raise ValueError("cloud Plus5 database checksum does not match its manifest")
        if plus5_database.get("config_hash") != frozen_plus5["config_hash"]:
            raise ValueError("cloud Plus5 database freeze hash does not match")
        from .github_plus5_store import verify_cloud_database

        verify_cloud_database(
            plus5_path,
            expected_config_hash=frozen_plus5["config_hash"],
            expected_parameters=frozen_plus5["parameters"],
        )

    connection = connect_read_only_database(database_path)
    try:
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise ValueError("research snapshot failed SQLite integrity check")
            freeze = connection.execute(
                "SELECT name,hypothesis,definition_json,config_hash,frozen_at,frozen_at_ms "
                "FROM research_hypothesis_freezes WHERE name=?",
                (config["hypothesis_freeze"]["name"],),
            ).fetchone()
        except sqlite3.Error as exc:
            raise ValueError("research snapshot database is unreadable") from exc
    finally:
        connection.close()
    if not freeze:
        raise ValueError("research snapshot database has no frozen hypothesis")
    stored_freeze = {
        "name": freeze[0],
        "hypothesis": freeze[1],
        "definition": json.loads(freeze[2]),
        "config_hash": freeze[3],
        "frozen_at": freeze[4],
        "frozen_at_ms": freeze[5],
    }
    if stored_freeze != manifest["hypothesis_freeze"]:
        raise ValueError("database hypothesis freeze does not match its manifest")
    return manifest


def list_imported_snapshots(cache_dir: str | Path | None = None) -> list[dict[str, Any]]:
    root = Path(
        cache_dir
        or os.getenv(
            "CRYPTO_SHORT_BOT_GITHUB_SNAPSHOT_DIR",
            Path.home() / ".crypto-short-bot" / "github-research",
        )
    ).expanduser().resolve()
    if not root.is_dir():
        return []
    snapshots = []
    for directory in root.iterdir():
        if not directory.is_dir() or directory.name.startswith("."):
            continue
        try:
            manifest = verify_snapshot(directory)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            continue
        snapshots.append(
            {
                "snapshot_id": manifest["snapshot_id"],
                "created_at": manifest["created_at"],
                "path": directory / _DATABASE_NAME,
                "plus5_path": (
                    directory / _PLUS5_DATABASE_NAME
                    if (directory / _PLUS5_DATABASE_NAME).is_file()
                    else None
                ),
                "manifest": manifest,
            }
        )
    return sorted(snapshots, key=lambda item: item["created_at"], reverse=True)


def import_latest_snapshot(
    repository: str,
    *,
    cache_dir: str | Path | None = None,
    gh_executable: str = "gh",
    require_plus5: bool = False,
) -> Path:
    repository_parts = repository.split("/")
    if (
        not _REPOSITORY.fullmatch(repository)
        or any(part in {".", ".."} for part in repository_parts)
    ):
        raise ValueError("repository must be in owner/name form")
    root = Path(
        cache_dir
        or os.getenv(
            "CRYPTO_SHORT_BOT_GITHUB_SNAPSHOT_DIR",
            Path.home() / ".crypto-short-bot" / "github-research",
        )
    ).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    staging = root / f".import-{uuid.uuid4().hex}"
    try:
        result = None
        for attempt in range(1, 4):
            if staging.exists():
                shutil.rmtree(staging)
            try:
                result = subprocess.run(
                    [
                        gh_executable,
                        "repo",
                        "clone",
                        repository,
                        str(staging),
                        "--",
                        "--branch",
                        "research-state",
                        "--depth",
                        "1",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                if attempt == 3:
                    raise RuntimeError(
                        "GitHub CLI was unavailable or the snapshot download "
                        "timed out after 3 attempts"
                    ) from exc
            else:
                if result.returncode == 0:
                    break
                detail = result.stderr.strip() or result.stdout.strip()
                if attempt == 3:
                    raise RuntimeError(
                        "Could not download private research state with GitHub CLI "
                        "after 3 attempts. "
                        + (detail or f"gh exited {result.returncode}")
                    )
        manifest = verify_snapshot(staging)
        if require_plus5 and not manifest.get("plus5_database"):
            raise ValueError(
                "the latest research-state snapshot does not contain Plus5 cloud data"
            )
        target = root / manifest["snapshot_id"]
        if target.exists():
            existing = verify_snapshot(target)
            if existing["database"]["sha256"] != manifest["database"]["sha256"]:
                raise FileExistsError(
                    "an imported snapshot with this ID already has different data"
                )
            if existing.get("plus5_database") != manifest.get("plus5_database"):
                raise FileExistsError(
                    "an imported snapshot with this ID already has different Plus5 data"
                )
            return target
        git_metadata = staging / ".git"
        if git_metadata.exists():
            shutil.rmtree(git_metadata)
        for name in (_DATABASE_NAME, _MANIFEST_NAME, _CONFIG_NAME):
            (staging / name).chmod(0o600)
        if manifest.get("plus5_database"):
            (staging / _PLUS5_DATABASE_NAME).chmod(0o600)
        os.replace(staging, target)
        return target
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import and verify the latest private GitHub research snapshot."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--cache-dir")
    args = parser.parse_args()
    imported = import_latest_snapshot(
        args.repository,
        cache_dir=args.cache_dir,
    )
    manifest = verify_snapshot(imported)
    print(
        f"Verified isolated research snapshot {manifest['snapshot_id']} at {imported}"
    )
    print("Local trading history and market_pressure.db were not modified.")


if __name__ == "__main__":
    main()
