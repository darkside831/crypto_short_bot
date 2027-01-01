from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .storage import DATABASE_NAMES, DATA_DIR, OPTIONAL_DATABASE_NAMES


_SNAPSHOT_ID = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_GENERATED_SNAPSHOT = re.compile(
    r"^snapshot-\d{8}T\d{6}Z-[a-f0-9]{8}$"
)


def _prune_generated_snapshots(parent: Path, retain: int) -> None:
    if retain < 1:
        raise ValueError("at least one generated snapshot must be retained")
    snapshots = []
    for candidate in parent.iterdir():
        if not candidate.is_dir() or not _GENERATED_SNAPSHOT.fullmatch(candidate.name):
            continue
        manifest_path = candidate / "snapshot_manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if manifest.get("snapshot_id") == candidate.name:
            snapshots.append((str(manifest.get("created_at") or ""), candidate))
    snapshots.sort(reverse=True)
    for _, old_snapshot in snapshots[retain:]:
        shutil.rmtree(old_snapshot)


def create_snapshot(
    output_dir: str | Path,
    *,
    snapshot_id: str | None = None,
    retain: int = 14,
) -> Path:
    if retain < 1:
        raise ValueError("at least one generated snapshot must be retained")
    snapshot_id = snapshot_id or (
        "snapshot-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-" + uuid.uuid4().hex[:8]
    )
    if not _SNAPSHOT_ID.fullmatch(snapshot_id):
        raise ValueError("snapshot ID contains unsupported characters")

    parent = Path(output_dir).expanduser().resolve()
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / snapshot_id
    staging = parent / f".{snapshot_id}.partial"
    if target.exists() or staging.exists():
        raise FileExistsError("snapshot target already exists")
    staging.mkdir(mode=0o700)
    manifest = {
        "snapshot_id": snapshot_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "databases": {},
    }
    try:
        for name in DATABASE_NAMES:
            source_path = DATA_DIR / name
            if not source_path.is_file():
                if name in OPTIONAL_DATABASE_NAMES:
                    continue
                raise FileNotFoundError(f"required database is missing: {name}")
            destination_path = staging / name
            source = sqlite3.connect(
                f"{source_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=60,
            )
            destination = sqlite3.connect(str(destination_path), timeout=60)
            try:
                source.backup(destination, pages=512, sleep=0.1)
                check = destination.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise sqlite3.DatabaseError(
                        f"SQLite integrity check failed for {name}"
                    )
            finally:
                destination.close()
                source.close()
            os.chmod(destination_path, 0o600)
            digest = hashlib.sha256()
            with destination_path.open("rb") as database_file:
                for block in iter(lambda: database_file.read(1024 * 1024), b""):
                    digest.update(block)
            manifest["databases"][name] = {
                "size_bytes": destination_path.stat().st_size,
                "sha256": digest.hexdigest(),
            }

        manifest_path = staging / "snapshot_manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        os.chmod(manifest_path, 0o600)
        os.replace(staging, target)
        if _GENERATED_SNAPSHOT.fullmatch(snapshot_id):
            _prune_generated_snapshots(parent, retain)
        return target
    except Exception:
        if staging.exists():
            for path in staging.iterdir():
                path.unlink()
            staging.rmdir()
        raise


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create a consistent SQLite online-backup snapshot."
    )
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--snapshot-id")
    parser.add_argument("--retain", type=int, default=14)
    args = parser.parse_args()
    snapshot = create_snapshot(
        args.output_dir,
        snapshot_id=args.snapshot_id,
        retain=args.retain,
    )
    print(snapshot)


if __name__ == "__main__":
    main()
