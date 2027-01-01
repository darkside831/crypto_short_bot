import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from crypto_short_bot import backup_databases, cloud_worker, restore_databases
from crypto_short_bot.storage import (
    DATABASE_NAMES,
    OPTIONAL_DATABASE_NAMES,
    REQUIRED_DATABASE_NAMES,
    _latest_snapshot,
)
from crypto_short_bot.sync_cloud_data import (
    _ssh_environment,
    _validate_remote_path,
    _validate_target,
)


def _create_database_set(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in DATABASE_NAMES:
        connection = sqlite3.connect(folder / name)
        connection.execute("CREATE TABLE sample(value TEXT)")
        connection.execute("INSERT INTO sample VALUES (?)", (name,))
        connection.commit()
        connection.close()


def test_online_backup_and_restore_preserve_all_database_history(tmp_path, monkeypatch):
    source_dir = tmp_path / "source"
    _create_database_set(source_dir)
    monkeypatch.setattr(backup_databases, "DATA_DIR", source_dir)

    snapshot = backup_databases.create_snapshot(tmp_path / "backups")
    target_dir = tmp_path / "cloud-data"
    target_dir.mkdir()
    restore_databases.restore_snapshot(snapshot, target_dir)

    assert set(path.name for path in target_dir.glob("*.db")) == set(DATABASE_NAMES)
    for name in DATABASE_NAMES:
        connection = sqlite3.connect(target_dir / name)
        assert connection.execute("SELECT value FROM sample").fetchone()[0] == name
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        connection.close()

    with pytest.raises(FileExistsError, match="already contains database history"):
        restore_databases.restore_snapshot(snapshot, target_dir)


def test_snapshot_selector_uses_newest_complete_manifest(tmp_path):
    older = tmp_path / "older"
    newer = tmp_path / "newer"
    for folder in (older, newer):
        folder.mkdir()
        for name in DATABASE_NAMES:
            (folder / name).touch()
    (older / "snapshot_manifest.json").write_text(
        json.dumps(
            {
                "created_at": "2026-01-01T00:00:00+00:00",
                "databases": {name: {} for name in DATABASE_NAMES},
            }
        ),
        encoding="utf-8",
    )
    (newer / "snapshot_manifest.json").write_text(
        json.dumps(
            {
                "created_at": "2026-01-02T00:00:00+00:00",
                "databases": {name: {} for name in DATABASE_NAMES},
            }
        ),
        encoding="utf-8",
    )

    assert _latest_snapshot(tmp_path) == newer.resolve()


def test_legacy_snapshot_without_optional_portfolio_remains_usable(tmp_path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for name in REQUIRED_DATABASE_NAMES:
        (legacy / name).touch()
    (legacy / "snapshot_manifest.json").write_text(
        json.dumps(
            {
                "created_at": "2026-01-01T00:00:00+00:00",
                "databases": {name: {} for name in REQUIRED_DATABASE_NAMES},
            }
        ),
        encoding="utf-8",
    )

    assert OPTIONAL_DATABASE_NAMES
    assert _latest_snapshot(tmp_path) == legacy.resolve()


def test_snapshot_backup_and_restore_allow_missing_optional_portfolio(
    tmp_path,
    monkeypatch,
):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    for name in REQUIRED_DATABASE_NAMES:
        connection = sqlite3.connect(source_dir / name)
        connection.execute("CREATE TABLE sample(value TEXT)")
        connection.execute("INSERT INTO sample VALUES (?)", (name,))
        connection.commit()
        connection.close()
    monkeypatch.setattr(backup_databases, "DATA_DIR", source_dir)

    snapshot = backup_databases.create_snapshot(tmp_path / "backups")
    target_dir = tmp_path / "cloud-data"
    target_dir.mkdir()
    restore_databases.restore_snapshot(snapshot, target_dir)

    assert {
        path.name for path in target_dir.glob("*.db")
    } == set(REQUIRED_DATABASE_NAMES)


def test_all_runtime_databases_follow_configured_local_data_directory(tmp_path):
    project = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["CRYPTO_SHORT_BOT_DATA_DIR"] = str(tmp_path / "durable-data")
    code = (
        "import json; "
        "from crypto_short_bot.engine_process import LOCK_PATH; "
        "from crypto_short_bot.research_portfolio import RESEARCH_DATABASES; "
        "from crypto_short_bot.research_strategy_engine import _DATA_PATH; "
        "from crypto_short_bot.strategy_forward import "
        "PLUS5_FORWARD_DATABASE, STRATEGY_DATABASES; "
        "from crypto_short_bot.storage import DATA_DIR; "
        "print(json.dumps({'root': str(DATA_DIR), "
        "'engine_lock': str(LOCK_PATH), "
        "'main_data': str(_DATA_PATH), "
        "'forward': [str(path) for path in STRATEGY_DATABASES.values()], "
        "'plus5': str(PLUS5_FORWARD_DATABASE), "
        "'research': [str(path) for path in RESEARCH_DATABASES.values()]}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    paths = json.loads(result.stdout)
    root = str((tmp_path / "durable-data").resolve())

    assert paths["root"] == root
    assert paths["engine_lock"].startswith(root)
    assert paths["main_data"].startswith(root)
    assert all(path.startswith(root) for path in paths["forward"])
    assert paths["plus5"].startswith(root)
    assert all(path.startswith(root) for path in paths["research"])


def test_ssh_arguments_are_restricted_to_explicit_hosts_and_absolute_paths():
    assert _validate_target("cryptobot@203.0.113.10") == "cryptobot@203.0.113.10"
    assert _validate_remote_path("/var/lib/crypto-short-bot/data") == (
        "/var/lib/crypto-short-bot/data"
    )
    with pytest.raises(ValueError):
        _validate_target("-oProxyCommand=unsafe")
    with pytest.raises(ValueError):
        _validate_remote_path("/var/lib/../etc")


def test_ssh_sync_never_forwards_mainnet_or_live_credentials(monkeypatch):
    monkeypatch.setenv("CCXT_API_KEY", "local-key")
    monkeypatch.setenv("CCXT_API_SECRET", "local-secret")
    monkeypatch.setenv("LIVE_TRADING_ACTIVATED", "1")

    environment = _ssh_environment()

    assert "CCXT_API_KEY" not in environment
    assert "CCXT_API_SECRET" not in environment
    assert "LIVE_TRADING_ACTIVATED" not in environment


def test_cloud_worker_removes_all_exchange_and_live_activation_secrets(monkeypatch):
    for name in cloud_worker._LIVE_SECRET_NAMES:
        monkeypatch.setenv(name, "must-not-be-forwarded")

    environment = cloud_worker._public_environment()

    assert environment["LIVE_TRADING_ACTIVATED"] == "0"
    assert environment["CRYPTO_SHORT_BOT_DATA_DIR"]
    assert "CCXT_API_KEY" not in environment
    assert "CCXT_API_SECRET" not in environment
    assert "CCXT_API_PASSPHRASE" not in environment
    assert "BINGX_DEMO_API_KEY" not in environment
    assert "BINGX_DEMO_API_SECRET" not in environment
    assert "CONTROLLED_LIVE_AUTH_TOKEN" not in environment
    assert "CCXT_API_KEY" not in os.environ
    assert "CCXT_API_SECRET" not in os.environ


def test_remote_dashboard_gates_local_engine_controls():
    project = Path(__file__).resolve().parents[1]
    home = (project / "app_pages" / "home.py").read_text(encoding="utf-8")
    research = (project / "app_pages" / "research.py").read_text(encoding="utf-8")

    assert 'disabled=REMOTE_DASHBOARD' in home
    assert 'disabled=REMOTE_DASHBOARD' in research
    assert 'enable_live_research' in research


def test_systemd_service_is_restartable_and_paper_only():
    project = Path(__file__).resolve().parents[1]
    service = (
        project / "deploy" / "linux" / "crypto-short-bot.service"
    ).read_text(encoding="utf-8")

    assert "Restart=on-failure" in service
    assert "Environment=LIVE_TRADING_ACTIVATED=0" in service
    assert "crypto_short_bot.cloud_worker" in service
    assert "CCXT_API_KEY" not in service
