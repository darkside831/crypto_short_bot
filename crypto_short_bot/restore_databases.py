from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import uuid
from pathlib import Path

from .storage import DATABASE_NAMES, DATA_DIR, OPTIONAL_DATABASE_NAMES


_SNAPSHOT_ID = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as database_file:
        for block in iter(lambda: database_file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def restore_snapshot(snapshot_dir: str | Path, target_dir: str | Path = DATA_DIR) -> None:
    snapshot = Path(snapshot_dir).expanduser().resolve()
    target = Path(target_dir).expanduser().resolve()
    manifest_path = snapshot / "snapshot_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    snapshot_id = str(manifest.get("snapshot_id") or "")
    if not _SNAPSHOT_ID.fullmatch(snapshot_id):
        raise ValueError("snapshot manifest has an invalid ID")

    database_records = manifest.get("databases", {})
    for name in DATABASE_NAMES:
        record = database_records.get(name)
        source_path = snapshot / name
        if not record:
            if name in OPTIONAL_DATABASE_NAMES:
                continue
            raise ValueError(f"snapshot is missing required database {name}")
        if not source_path.is_file():
            raise ValueError(f"snapshot is missing database file {name}")
        if _sha256(source_path) != record.get("sha256"):
            raise ValueError(f"snapshot checksum mismatch for {name}")
        source = sqlite3.connect(
            f"{source_path.as_uri()}?mode=ro", uri=True, timeout=60
        )
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise sqlite3.DatabaseError(
                    f"SQLite integrity check failed for {name}"
                )
        finally:
            source.close()

    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any((target / name).exists() for name in DATABASE_NAMES):
        raise FileExistsError(
            "target already contains database history; refusing to overwrite it"
        )
    if any(target.iterdir()):
        raise FileExistsError(
            "target data directory is not empty; refusing to replace its contents"
        )

    staging = target.parent / f".{target.name}.seed-{uuid.uuid4().hex}"
    empty_target = target.parent / f".{target.name}.empty-{uuid.uuid4().hex}"
    staging.mkdir(mode=0o700)
    try:
        for name in DATABASE_NAMES:
            if name not in database_records:
                continue
            shutil.copyfile(snapshot / name, staging / name)
            os.chmod(staging / name, 0o600)
        shutil.copyfile(manifest_path, staging / "snapshot_manifest.json")
        os.chmod(staging / "snapshot_manifest.json", 0o600)

        os.replace(target, empty_target)
        try:
            os.replace(staging, target)
        except Exception:
            os.replace(empty_target, target)
            raise
        empty_target.rmdir()
    except Exception:
        if staging.exists():
            shutil.rmtree(staging)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Seed an empty cloud data directory from a verified SQLite snapshot."
    )
    parser.add_argument("--snapshot-dir", required=True)
    parser.add_argument("--target-dir", default=str(DATA_DIR))
    args = parser.parse_args()
    restore_snapshot(args.snapshot_dir, args.target_dir)
    print("All databases in the verified snapshot were restored safely.")


if __name__ == "__main__":
    main()
