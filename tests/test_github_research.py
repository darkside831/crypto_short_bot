import hashlib
from io import BytesIO
import json
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_short_bot import github_actions_budget
from crypto_short_bot.github_research_store import (
    _download_snapshot_from_https,
    import_latest_snapshot,
    verify_snapshot,
)
from crypto_short_bot.github_plus5_config import (
    validate_plus5_strategy_freeze,
)
from crypto_short_bot.github_plus5_store import (
    PLUS5_DATABASE_NAME,
    evaluate_completed_candle_exit,
    initialize_cloud_database,
    open_cloud_plus5_position,
    process_completed_position_candles,
    read_cloud_plus5_metrics,
)
from crypto_short_bot.dashboard_data import cloud_plus5_dashboard_data
from crypto_short_bot.github_research_worker import (
    load_frozen_config,
    run_once,
)
from crypto_short_bot.sync_cloud_data import sync_github_plus5_snapshot
from crypto_short_bot.market_pressure import MarketPressureStore
from crypto_short_bot.models import Candidate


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


def _add_plus5_database(snapshot):
    config = load_frozen_config(FROZEN_CONFIG)
    freeze = config["plus5_strategy_freeze"]
    database_path = snapshot / PLUS5_DATABASE_NAME
    connection = initialize_cloud_database(
        database_path,
        config_hash=freeze["config_hash"],
        parameters=freeze["parameters"],
    )
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    manifest_path = snapshot / "snapshot_manifest.json"
    manifest = json.loads(
        manifest_path.read_text(encoding="utf-8")
    )
    manifest["plus5_strategy_freeze"] = {
        key: freeze[key]
        for key in ("name", "config_hash", "frozen_at", "frozen_at_ms")
    }
    manifest["plus5_database"] = {
        "file": PLUS5_DATABASE_NAME,
        "size_bytes": database_path.stat().st_size,
        "sha256": _sha256(database_path),
        "config_hash": freeze["config_hash"],
    }
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return database_path


def test_frozen_config_matches_original_research_hash():
    config = load_frozen_config(FROZEN_CONFIG)

    assert config["exchange"] == "bingx"
    assert (
        config["hypothesis_freeze"]["config_hash"]
        == "040d3fe29ecc5c047f8c74582dce7cd97402d79e25a13a06ea51ea513ef41d7d"
    )
    assert config["hypothesis_freeze"]["frozen_at_ms"] == 1798185158930
    assert validate_plus5_strategy_freeze(config)["parameters"]["leverage"] == 2


def test_plus5_frozen_parameters_are_independently_validated(tmp_path):
    config = json.loads(FROZEN_CONFIG.read_text(encoding="utf-8"))
    config["plus5_strategy_freeze"]["parameters"]["minimum_entry_score"] = 79
    path = tmp_path / "modified-frozen-config.json"
    path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(ValueError, match="parameters do not match"):
        load_frozen_config(path)


def test_plus5_freeze_hash_is_checked_separately(tmp_path):
    config = json.loads(FROZEN_CONFIG.read_text(encoding="utf-8"))
    config["plus5_strategy_freeze"]["config_hash"] = "0" * 64
    path = tmp_path / "wrong-plus5-hash.json"
    path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(ValueError, match="configuration hash"):
        load_frozen_config(path)


def test_plus5_bar_exit_uses_high_low_and_stop_first_on_ambiguous_candle():
    ambiguous = evaluate_completed_candle_exit(
        entry_price=100.0,
        leverage=2.0,
        take_profit_roi_pct=6.0,
        stop_loss_roi_pct=6.0,
        candle=[900_000, 100.0, 104.0, 96.0, 100.0, 1.0],
    )
    take_profit = evaluate_completed_candle_exit(
        entry_price=100.0,
        leverage=2.0,
        take_profit_roi_pct=6.0,
        stop_loss_roi_pct=6.0,
        candle=[1_800_000, 98.0, 99.0, 96.0, 97.0, 1.0],
    )

    assert ambiguous == {
        "exit_reason": "fixed_stop_loss",
        "exit_price": 103.0,
        "exit_candle_ms": 900_000,
    }
    assert take_profit == {
        "exit_reason": "fixed_take_profit",
        "exit_price": 97.0,
        "exit_candle_ms": 1_800_000,
    }


def test_completed_candle_exit_closes_cloud_position_and_accounts_costs(tmp_path):
    config = load_frozen_config(FROZEN_CONFIG)
    parameters = config["plus5_strategy_freeze"]["parameters"]
    connection = initialize_cloud_database(
        tmp_path / PLUS5_DATABASE_NAME,
        config_hash=config["plus5_strategy_freeze"]["config_hash"],
        parameters=parameters,
    )
    candidate = Candidate(
        "TEST/USDT:USDT",
        -4.0,
        100.0,
        trend_score=25,
        pullback_score=20,
        price_action_score=20,
        macd_score=15,
        rsi_score=10,
        volume_score=10,
    )
    position_id = open_cloud_plus5_position(
        connection,
        candidate=candidate,
        source_candle_ms=900_000,
        observed_at="2026-12-31T18:00:00+00:00",
        leverage=2,
        take_profit_roi_pct=6,
        stop_loss_roi_pct=6,
        fee_rate=0.0005,
        slippage_bps=5,
        max_positions=10,
        max_position_margin_pct=8,
        max_portfolio_margin_pct=80,
        daily_loss_limit_pct=10,
    )
    connection.commit()

    closed = process_completed_position_candles(
        connection,
        symbol=candidate.symbol,
        candles=[[1_800_000, 100, 104, 96, 100, 1000]],
        now_ms=2_700_000,
    )
    trade = connection.execute(
        "SELECT exit_reason,exit_price,fees,slippage,funding,net_pnl "
        "FROM cloud_plus5_trades WHERE position_id=?",
        (position_id,),
    ).fetchone()
    open_count = connection.execute(
        "SELECT COUNT(*) FROM cloud_plus5_positions"
    ).fetchone()[0]
    connection.close()

    assert closed == 1
    assert trade[0:2] == ("fixed_stop_loss", 103.0)
    assert trade[2] > 0
    assert trade[3] > 0
    assert trade[4] is None
    assert trade[5] < 0
    assert open_count == 0


def test_cloud_plus5_database_and_manifest_are_verified(
    tmp_path,
    monkeypatch,
):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    _make_snapshot(snapshot, monkeypatch)
    _add_plus5_database(snapshot)

    manifest = verify_snapshot(snapshot)
    assert manifest["plus5_database"]["file"] == PLUS5_DATABASE_NAME

    database = snapshot / PLUS5_DATABASE_NAME
    database.write_bytes(b"not a valid SQLite database")
    manifest = json.loads(
        (snapshot / "snapshot_manifest.json").read_text(encoding="utf-8")
    )
    manifest["plus5_database"]["size_bytes"] = database.stat().st_size
    manifest["plus5_database"]["sha256"] = _sha256(database)
    (snapshot / "snapshot_manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unreadable|integrity check"):
        verify_snapshot(snapshot)


def test_github_plus5_import_stays_separate_from_local_portfolio(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "source-snapshot"
    source.mkdir()
    _make_snapshot(source, monkeypatch)
    _add_plus5_database(source)
    local_portfolio = tmp_path / "strategy_plus5_forward.db"
    local_portfolio.write_bytes(b"local portfolio is untouched")
    cache = tmp_path / "github-cache"

    monkeypatch.setattr(
        "crypto_short_bot.github_research_store._fetch_snapshot_from_git",
        lambda staging, **_kwargs: shutil.copytree(
            source, staging, dirs_exist_ok=True
        ),
    )
    imported_database = sync_github_plus5_snapshot(
        repository="owner/private-research",
        cache_dir=cache,
    )

    assert imported_database.is_file()
    assert imported_database.name == PLUS5_DATABASE_NAME
    assert local_portfolio.read_bytes() == b"local portfolio is untouched"
    dashboard_data = cloud_plus5_dashboard_data(cache)
    assert dashboard_data["metrics"]["total_equity"] == 8.0
    assert dashboard_data["snapshot_at_utc"].endswith("UTC")
    assert dashboard_data["snapshot_at_ist"].endswith("IST")
    assert dashboard_data["synced_at_utc"].endswith("UTC")


def test_cloud_plus5_metrics_summarize_recent_candidate_rejections(tmp_path):
    database_path = tmp_path / PLUS5_DATABASE_NAME
    config = load_frozen_config(FROZEN_CONFIG)["plus5_strategy_freeze"]
    connection = initialize_cloud_database(
        database_path,
        config_hash=config["config_hash"],
        parameters=config["parameters"],
    )
    connection.executemany(
        "INSERT INTO cloud_plus5_signals "
        "(symbol,source_candle_ms,observed_at,score,eligible,decision,position_id) "
        "VALUES(?,?,?, ?,0,?,NULL)",
        [
            (
                "BTC/USDT:USDT",
                1,
                "2027-01-01T00:00:00+00:00",
                70,
                "Bitcoin 1-hour trend is not bearish; score below minimum 80",
            ),
            (
                "ETH/USDT:USDT",
                2,
                "2027-01-01T00:15:00+00:00",
                65,
                "15-minute RSI is outside the 38-65 strategy band; "
                "score below minimum 80",
            ),
            (
                "SOL/USDT:USDT",
                3,
                "2027-01-01T00:30:00+00:00",
                75,
                "score below minimum 80",
            ),
            (
                "XRP/USDT:USDT",
                4,
                "2027-01-01T00:45:00+00:00",
                70,
                "Bitcoin market context is not bearish",
            ),
        ],
    )
    connection.commit()
    connection.close()

    metrics = read_cloud_plus5_metrics(database_path)

    assert metrics["signals_observed"] == 4
    assert metrics["recent_rejections_sampled"] == 4
    assert metrics["recent_rejection_reasons"] == [
        {"reason": "BTC 1H bearish trend filter", "count": 1},
        {"reason": "BTC bearish market-context filter", "count": 1},
        {"reason": "15m RSI outside 38-65", "count": 1},
        {"reason": "Score below 80", "count": 3},
    ]


def test_bounded_plus5_worker_opens_only_qualified_bearish_candidate(
    tmp_path,
    monkeypatch,
):
    data_dir = tmp_path / "worker"
    data_dir.mkdir()
    _make_snapshot(data_dir, monkeypatch)
    signal_candle_ms = 1_800_000
    candidate = Candidate(
        "TEST/USDT:USDT",
        -4.0,
        100.0,
        trend_score=25,
        pullback_score=20,
        price_action_score=20,
        macd_score=15,
        rsi_score=10,
        volume_score=10,
        market_returns=((signal_candle_ms, -0.01),),
    )
    monkeypatch.setattr(
        "crypto_short_bot.github_plus5_worker.scan_strategies_and_experiment_once",
        lambda *_args, **_kwargs: ([], [], [], [candidate]),
    )
    monkeypatch.setenv("CCXT_API_KEY", "must-be-removed")
    monkeypatch.setenv("LIVE_TRADING_ACTIVATED", "1")

    from crypto_short_bot.github_plus5_worker import run_once as run_plus5_once

    result = run_plus5_once(
        data_dir=data_dir,
        frozen_config_path=FROZEN_CONFIG,
        exchange=SimpleNamespace(fetch_ohlcv=lambda *_args, **_kwargs: []),
        now_ms=signal_candle_ms + 15 * 60 * 1000,
    )

    assert result["state"] == "CONNECTED"
    assert result["entries_approved"] == 1
    assert result["live_trading_activated"] is False
    assert "CCXT_API_KEY" not in os.environ
    assert os.environ["LIVE_TRADING_ACTIVATED"] == "0"
    assert result["portfolio"]["position_count"] == 1
    manifest = json.loads(
        (data_dir / "snapshot_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["plus5_strategy_freeze"]["name"] == (
        "PLUS5_BEARISH_CONTINUATION_2X"
    )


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

    monkeypatch.setattr(
        "crypto_short_bot.github_research_store._fetch_snapshot_from_git",
        lambda staging, **_kwargs: shutil.copytree(
            source, staging, dirs_exist_ok=True
        ),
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


def test_github_import_falls_back_to_https_without_gh(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "source-snapshot"
    source.mkdir()
    _make_snapshot(source, monkeypatch)
    cache = tmp_path / "cache"

    def fail_git(*_args, **_kwargs):
        raise RuntimeError("git credentials unavailable")

    def fake_https(staging, _repository):
        shutil.copytree(source, staging, dirs_exist_ok=True)

    monkeypatch.setattr(
        "crypto_short_bot.github_research_store._fetch_snapshot_from_git",
        fail_git,
    )
    monkeypatch.setattr(
        "crypto_short_bot.github_research_store._download_snapshot_from_https",
        fake_https,
    )

    imported = import_latest_snapshot(
        "owner/private-research",
        cache_dir=cache,
    )

    assert verify_snapshot(imported)["source"] == "BingX public market data"


def test_github_https_fallback_uses_bounded_timeout(tmp_path, monkeypatch):
    calls = []

    def fake_urlopen(request, *, timeout):
        calls.append((request.full_url, timeout))
        return BytesIO(b"snapshot file")

    monkeypatch.setattr(
        "crypto_short_bot.github_research_store.urllib.request.urlopen",
        fake_urlopen,
    )
    _download_snapshot_from_https(tmp_path, "owner/repository")

    assert len(calls) == 4
    assert all(timeout == 15 for _url, timeout in calls)
    assert {Path(url).name for url, _timeout in calls} == {
        "strategy_plus5_cloud.db",
        "market_pressure.db",
        "snapshot_manifest.json",
        "frozen_config.json",
    }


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

    assert 'cron: "7,22,37,52 * * * *"' in workflow
    assert "cancel-in-progress: false" in workflow
    assert "research-state" in workflow
    assert "GITHUB_TOKEN: ${{ github.token }}" in workflow
    assert "CCXT_API_KEY" not in workflow
    assert "BINGX_DEMO_API_SECRET" not in workflow
    assert "contents: write" in workflow
    assert "actions: write" in workflow
    assert "github_plus5_worker" in workflow
    assert "strategy_plus5_cloud.db" in workflow
    assert "git cat-file -e FETCH_HEAD:market_pressure.db" in workflow
    assert "git cat-file -e FETCH_HEAD:snapshot_manifest.json" in workflow
    assert "git cat-file -e FETCH_HEAD:frozen_config.json" in workflow
    assert "starting a separate research database" in workflow
    assert "*.db" in gitignore
    assert "config.json" in gitignore
