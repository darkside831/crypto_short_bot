from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
REMOTE_DASHBOARD = os.getenv("CRYPTO_SHORT_BOT_REMOTE_DASHBOARD", "").lower() in {
    "1",
    "true",
    "yes",
}
DATABASE_NAMES = (
    "crypto_short_bot.db",
    "market_pressure.db",
    "strategy_a_forward.db",
    "strategy_b_fixed_forward.db",
    "strategy_b_forward.db",
    "strategy_d_forward.db",
    "strategy_e_forward.db",
    "strategy_f_forward.db",
    "strategy_g_forward.db",
    "strategy_plus5_forward.db",
    "high_frequency_paper.db",
    "strategy_a_shadow.db",
    "strategy_b_shadow.db",
    "aggressive_paper.db",
)
OPTIONAL_DATABASE_NAMES = ("strategy_plus5_forward.db",)
REQUIRED_DATABASE_NAMES = tuple(
    name for name in DATABASE_NAMES if name not in OPTIONAL_DATABASE_NAMES
)


def _remote_cache_dir() -> Path:
    configured = os.getenv("CRYPTO_SHORT_BOT_REMOTE_CACHE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.home() / ".crypto-short-bot" / "cloud-cache").resolve()


def _latest_snapshot(cache_dir: Path) -> Path | None:
    if not cache_dir.is_dir():
        return None
    complete = []
    for candidate in cache_dir.iterdir():
        manifest_path = candidate / "snapshot_manifest.json"
        if not candidate.is_dir() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            names = set(manifest.get("databases", {}))
            required_databases_exist = all(
                name in names and (candidate / name).is_file()
                for name in REQUIRED_DATABASE_NAMES
            )
            optional_databases_are_complete = all(
                (candidate / name).is_file()
                for name in OPTIONAL_DATABASE_NAMES
                if name in names
            )
            if required_databases_exist and optional_databases_are_complete:
                complete.append(
                    (str(manifest.get("created_at") or ""), candidate.resolve())
                )
        except (OSError, ValueError, TypeError):
            continue
    return max(complete, default=(None, None), key=lambda row: row[0])[1]


def _resolve_data_dir() -> Path:
    configured = os.getenv("CRYPTO_SHORT_BOT_DATA_DIR")
    if configured:
        result = Path(configured).expanduser().resolve()
    elif REMOTE_DASHBOARD:
        result = _latest_snapshot(_remote_cache_dir())
        if result is None:
            result = _remote_cache_dir() / "_not_synced"
    else:
        result = PROJECT_ROOT
    result.mkdir(parents=True, exist_ok=True)
    return result


DATA_DIR = _resolve_data_dir()


def data_path(name: str) -> Path:
    if Path(name).name != name or name in {".", ".."}:
        raise ValueError("database name must be a simple filename")
    return DATA_DIR / name


def connect_database(
    path: str | Path,
    *,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    connection = sqlite3.connect(
        str(path),
        check_same_thread=check_same_thread,
        timeout=30.0,
    )
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        if str(path) != ":memory:":
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()
            if not mode or str(mode[0]).lower() != "wal":
                raise sqlite3.DatabaseError("could not enable SQLite WAL mode")
            connection.execute("PRAGMA synchronous=NORMAL")
        return connection
    except Exception:
        connection.close()
        raise


def connect_read_only_database(
    path: str | Path,
    *,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    resolved = Path(path).resolve()
    connection = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro",
        uri=True,
        check_same_thread=check_same_thread,
        timeout=30.0,
    )
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA query_only=ON")
        return connection
    except Exception:
        connection.close()
        raise


def remote_snapshot_manifest() -> dict | None:
    if not REMOTE_DASHBOARD:
        return None
    manifest_path = DATA_DIR / "snapshot_manifest.json"
    if not manifest_path.is_file():
        return None
    return json.loads(manifest_path.read_text(encoding="utf-8"))
