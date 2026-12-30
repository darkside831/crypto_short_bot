import hashlib
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_short_bot import github_actions_budget
from crypto_short_bot.github_research_store import (
    import_latest_snapshot,
    verify_snapshot,
)
from crypto_short_bot.github_research_worker import (
    load_frozen_config,
    run_once,
)
from crypto_short_bot.market_pressure import MarketPressureStore


PROJECT = Path(__file__).resolve().parents[1]
FROZEN_CONFIG = PROJECT / "deploy" / "github" / "frozen_config.json"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_snapshot(tmp_path, monkeypatch):
    config = load_frozen_config(FROZEN_CONFIG)
    fake_exchange = SimpleNamespace(
        exchange=SimpleNamespace(has={}, markets={})
    )

    def collect(self):
        self.store.update_worker_state(
            state="CONNECTED",
            symbols_observed=2,
            observation_count=2,
            full_snapshot=True,
            full_state="CONNECTED",
            endpoint_status={},
        )
        return {"state": "CONNECTED", "observations": 2, "errors": []}

    monkeypatch.setattr(
        "crypto_short_bot.github_research_worker.MarketPressureResearch.collect_full_snapshot",
        collect,
    )
    result = run_once(
        data_dir=tmp_path,
        frozen_config_path=FROZEN_CONFIG,
        exchange=fake_exchange,
    )
    assert result["state"] == "CONNECTED"
    shutil.copyfile(FROZEN_CONFIG, tmp_path / "frozen_config.json")
    return tmp_path


def test_frozen_config_matches_original_research_hash():
    config = load_frozen_config(FROZEN_CONFIG)

    assert config["exchange"] == "bingx"
    assert (
        config["hypothesis_freeze"]["config_hash"]
        == "040d3fe29ecc5c047f8c74582dce7cd97402d79e25a13a06ea51ea513ef41d7d"
    )
    assert config["hypothesis_freeze"]["frozen_at_ms"] == 1798185158930


def test_worker_preserves_frozen_timestamp_and_writes_verifiable_snapshot(
    tmp_path,
    monkeypatch,
):
    def collect(self):
        self.store.update_worker_state(
            state="CONNECTED",
            full_snapshot=True,
            full_state="CONNECTED",
            endpoint_status={},
        )
        return {"state": "CONNECTED", "observations": 1, "errors": []}

    monkeypatch.setattr(
        "crypto_short_bot.github_research_worker.MarketPressureResearch.collect_full_snapshot",
        collect,
    )
    result = run_once(
        data_dir=tmp_path,
        frozen_config_path=FROZEN_CONFIG,
        exchange=SimpleNamespace(exchange=SimpleNamespace(has={}, markets={})),
    )
    shutil.copyfile(FROZEN_CONFIG, tmp_path / "frozen_config.json")

    manifest = verify_snapshot(tmp_path)
    assert result["state"] == "CONNECTED"
    assert manifest["hypothesis_freeze"]["frozen_at_ms"] == 1798185158930


def test_imported_snapshot_is_read_only_and_has_an_independent_copy(
    tmp_path,
    monkeypatch,
):
    snapshot = tmp_path / "snapshot-source"
    snapshot.mkdir()
    _make_snapshot(snapshot, monkeypatch)
    source_db = snapshot / "market_pressure.db"
    original_hash = _sha256(source_db)
    manifest = verify_snapshot(snapshot)

    read_only = MarketPressureStore(source_db, readonly=True)
    assert read_only.hypothesis_freeze()["config_hash"] == (
        manifest["hypothesis_freeze"]["config_hash"]
    )
    with pytest.raises(sqlite3.OperationalError):
        read_only.connection.execute(
            "UPDATE pressure_worker_state SET state='CHANGED' WHERE id=1"
        )
    read_only.connection.close()
    assert _sha256(source_db) == original_hash


def test_github_import_checks_repository_and_does_not_replace_local_data(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "source-snapshot"
    source.mkdir()
    _make_snapshot(source, monkeypatch)
    local_history = tmp_path / "local-history.db"
    local_history.write_bytes(b"untouched local history")
    cache = tmp_path / "cache"

    def fake_clone(arguments, **_kwargs):
        shutil.copytree(source, Path(arguments[4]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        "crypto_short_bot.github_research_store.subprocess.run",
        fake_clone,
    )
    imported = import_latest_snapshot(
        "owner/private-research",
        cache_dir=cache,
    )

    assert verify_snapshot(imported)["source"] == "BingX public market data"
    assert local_history.read_bytes() == b"untouched local history"
    assert not (imported / ".git").exists()
    with pytest.raises(ValueError, match="owner/name"):
        import_latest_snapshot("../private-research", cache_dir=cache)


def test_corrupt_snapshot_is_rejected_without_using_its_database(tmp_path, monkeypatch):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    _make_snapshot(snapshot, monkeypatch)
    database = snapshot / "market_pressure.db"
    database.write_bytes(database.read_bytes() + b"corruption")

    with pytest.raises(ValueError, match="size does not match"):
        verify_snapshot(snapshot)


def test_actions_budget_guard_disables_before_reserve_is_spent():
    now = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
    runs = [
        {
            "id": 10,
            "status": "completed",
            "run_started_at": "2026-12-25T10:00:00Z",
            "updated_at": "2026-12-25T10:03:00Z",
        },
        {
            "id": 11,
            "status": "in_progress",
            "run_started_at": "2026-12-25T11:59:30Z",
            "updated_at": "2026-12-25T11:59:45Z",
        },
        {
            "id": 12,
            "status": "in_progress",
            "run_started_at": "2026-12-25T11:59:00Z",
            "updated_at": "2026-12-25T11:59:00Z",
        },
    ]
    disabled_calls = []
    result = github_actions_budget.check_budget(
        repository="owner/private-research",
        token="test-token",
        api_url="https://api.github.test",
        budget_usd=0.02,
        now=now,
        current_run_id="12",
        list_runs=lambda **_kwargs: runs,
        find_workflow_id=lambda **_kwargs: "42",
        request_json=lambda url, token, method: (
            disabled_calls.append((url, method)) or ({}, 204)
        ),
    )

    assert result["spent_minutes"] == 4
    assert result["disabled"] is True
    assert result["continue"] is False
    assert disabled_calls == [
        (
            "https://api.github.test/repos/owner/private-research/actions/"
            "workflows/42/disable",
            "PUT",
        )
    ]


def test_budget_guard_continues_below_budget_and_ignores_current_run():
    result = github_actions_budget.check_budget(
        repository="owner/private-research",
        token="test-token",
        api_url="https://api.github.test",
        budget_usd=0.10,
        now=datetime(2026, 12, 25, 12, tzinfo=timezone.utc),
        current_run_id="current",
        list_runs=lambda **_kwargs: [
            {
                "id": "previous",
                "status": "completed",
                "run_started_at": "2026-12-25T10:00:00Z",
                "updated_at": "2026-12-25T10:02:00Z",
            },
            {
                "id": "current",
                "status": "in_progress",
                "run_started_at": "2026-12-25T11:59:00Z",
                "updated_at": "2026-12-25T12:00:00Z",
            },
        ],
    )

    assert result["spent_minutes"] == 2
    assert result["continue"] is True
    assert result["disabled"] is False


def test_workflow_is_scheduled_and_does_not_configure_exchange_secrets():
    workflow = (
        PROJECT / ".github" / "workflows" / "research-collection.yml"
    ).read_text(encoding="utf-8")
    gitignore = (PROJECT / ".gitignore").read_text(encoding="utf-8")

    assert 'cron: "7,37 * * * *"' in workflow
    assert "cancel-in-progress: false" in workflow
    assert "research-state" in workflow
    assert "GITHUB_TOKEN: ${{ github.token }}" in workflow
    assert "CCXT_API_KEY" not in workflow
    assert "BINGX_DEMO_API_SECRET" not in workflow
    assert "contents: write" in workflow
    assert "actions: write" in workflow
    assert "*.db" in gitignore
    assert "config.json" in gitignore
