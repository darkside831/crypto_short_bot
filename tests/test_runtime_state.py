from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest

from crypto_short_bot.runtime_state import RuntimeState
from crypto_short_bot.runtime_state import market_scan_status


def test_runtime_controls(tmp_path):
    runtime = RuntimeState(tmp_path / "runtime.db")
    runtime.set_status("running")
    assert runtime.get_status() == "running"
    runtime.set_status("paused")
    assert runtime.get_status() == "paused"
    runtime.update_status("paused", "neutral", "none", "pause test")
    status = runtime.dashboard_status()
    assert status["bot_status"] == "paused"
    assert status["market_status"] == "neutral"


def test_execution_error_logging_never_raises_when_database_is_locked(tmp_path):
    import sqlite3

    database = tmp_path / "locked-runtime.db"
    runtime = RuntimeState(database)
    locker = sqlite3.connect(database)
    locker.execute("BEGIN IMMEDIATE")
    try:
        runtime.log_execution_error("locked database sample")
        runtime.set_status("running")
        runtime.update_status("running", "paper", "locked sample")
        runtime.set_market_state("CONNECTED")
        runtime.update_scan([])
    finally:
        locker.rollback()
        locker.close()
        runtime.connection.close()


def test_recent_execution_errors_are_bounded(tmp_path):
    runtime = RuntimeState(tmp_path / "runtime-errors.db")
    for index in range(25):
        runtime.log_execution_error(f"mock error {index}")
    errors = runtime.recent_execution_errors()
    assert len(errors) == 20
    assert "mock error 24" in errors[0]


def test_runtime_state_serializes_concurrent_thread_writes(tmp_path):
    runtime = RuntimeState(tmp_path / "concurrent-runtime.db")

    def update(worker_id):
        for index in range(40):
            runtime.update_status("running", "paper", f"{worker_id}:{index}")
            runtime.update_scan(
                [
                    {
                        "symbol": "BTC/USDT:USDT",
                        "change_24h_pct": -1,
                        "score": worker_id + index,
                    }
                ]
            )
            runtime.set_market_state("CONNECTED")

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(update, range(8)))

    assert runtime.dashboard_status()["bot_status"] == "running"
    assert runtime.scan_snapshot()["top_losers"][0]["symbol"] == "BTC/USDT:USDT"
    assert runtime.market_connectivity()["state"] == "CONNECTED"


def test_scan_snapshot_persists_market_observations(tmp_path):
    runtime = RuntimeState(tmp_path / "scan.db")
    runtime.update_scan(
        [
            {
                "symbol": "BTC/USDT:USDT",
                "change_24h_pct": -4.2,
                "score": 71.5,
                "reasons": ["score below entry threshold"],
            }
        ],
        best_candidate="BTC/USDT:USDT",
        best_score=71.5,
        no_trade_reason="No candidate qualified",
        next_scan="2026-01-01T00:01:00+00:00",
    )

    snapshot = runtime.scan_snapshot()
    assert snapshot["top_losers"][0]["symbol"] == "BTC/USDT:USDT"
    assert snapshot["best_candidate"] == "BTC/USDT:USDT"
    assert snapshot["best_score"] == 71.5
    assert snapshot["no_trade_reason"] == "No candidate qualified"
    assert snapshot["next_scan"] == "2026-01-01T00:01:00+00:00"
    assert snapshot["last_scan"].endswith("Z")
def test_market_scan_health_rejects_stale_success_and_reports_fresh_errors():
    now = datetime.now(timezone.utc)

    assert market_scan_status(
        {
            "last_scan": (now - timedelta(seconds=30)).isoformat(),
            "scanner_status": "ok",
        },
        60,
        now,
    ) == "CONNECTED"
    assert market_scan_status(
        {
            "last_scan": (now - timedelta(minutes=5)).isoformat(),
            "scanner_status": "ok",
        },
        60,
        now,
    ) == "STALE DATA"
    assert market_scan_status(
        {
            "last_scan": now.isoformat(),
            "scanner_status": "error",
        },
        60,
        now,
    ) == "OFFLINE"


def test_stale_running_heartbeat_is_reconciled_without_touching_scan_history(
    tmp_path,
):
    runtime = RuntimeState(tmp_path / "stale-runtime.db")
    runtime.set_status("running")
    runtime.update_status("running", "paper", "SCANNING")
    runtime.update_scan(
        [{"symbol": "BTC/USDT:USDT", "change_24h_pct": -1, "score": 80}]
    )
    runtime.connection.execute(
        "UPDATE runtime_status SET updated_at=? WHERE id=1",
        ("2026-01-01 00:00:00",),
    )
    runtime.connection.commit()
    now = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)

    result = runtime.reconcile_stale_engine(
        process_running=False,
        stale_after_seconds=180,
        now=now,
    )

    assert result is not None
    assert result["age_seconds"] == pytest.approx(3600)
    assert runtime.get_status() == "stopped"
    assert runtime.dashboard_status()["bot_status"] == "stopped"
    assert "Trading state and positions were preserved" in result["message"]
    assert runtime.scan_snapshot()["top_losers"][0]["symbol"] == "BTC/USDT:USDT"


def test_fresh_heartbeat_is_not_reconciled_without_an_engine_process(tmp_path):
    runtime = RuntimeState(tmp_path / "fresh-runtime.db")
    runtime.set_status("running")
    runtime.update_status("running", "paper", "SCANNING")

    result = runtime.reconcile_stale_engine(
        process_running=False,
        stale_after_seconds=180,
    )

    assert result is None
    assert runtime.get_status() == "running"
