from datetime import datetime, timedelta, timezone

from crypto_short_bot.history import TradeHistory
from crypto_short_bot.risk import RiskManager


CONFIG = {
    "starting_active_capital": 8.0,
    "maximum_active_capital": 10.0,
    "saved_profits": 0.0,
    "daily_loss_limit_pct": 10.0,
    "losing_streak_pause_seconds": 1800,
}


def test_profit_split_and_cap(tmp_path):
    risk = RiskManager(CONFIG, tmp_path / "risk.db")
    risk.record_closed_trade(0.80)
    assert risk.active_capital == 8.40
    assert risk.saved_profits == 0.40


def test_three_losses_trigger_pause(tmp_path):
    config = {**CONFIG, "daily_loss_limit_pct": 100.0}
    risk = RiskManager(config, tmp_path / "risk.db")
    for _ in range(3):
        risk.record_closed_trade(-0.25)
    can_enter, reason = risk.can_enter()
    assert not can_enter
    assert "pause" in reason


def test_loss_does_not_reinvest_saved_profit(tmp_path):
    config = {
        "starting_active_capital": 8.0,
        "maximum_active_capital": 10.0,
        "saved_profits": 1.25,
        "daily_loss_limit_pct": 10.0,
        "losing_streak_pause_seconds": 1800,
    }
    risk = RiskManager(config, tmp_path / "loss.db")
    initial_saved = risk.saved_profits
    risk.record_closed_trade(-0.50)
    assert risk.saved_profits == initial_saved
    assert risk.active_capital == 7.50


def test_daily_loss_and_loss_streak_survive_restart(tmp_path):
    database = tmp_path / "persistent-risk.db"
    first = RiskManager(CONFIG, database)
    first.record_closed_trade(-0.46)
    first.record_closed_trade(-0.46)
    assert first.daily_loss_limit_reached
    assert first.consecutive_losses == 2

    restored = RiskManager(CONFIG, database)
    assert restored.daily_loss_limit_reached
    assert restored.daily_realized_pnl == -0.92
    assert restored.consecutive_losses == 2
    allowed, reason = restored.can_enter()
    assert not allowed
    assert reason == "DAILY LOSS LIMIT REACHED"


def test_three_loss_pause_survives_restart(tmp_path):
    config = {**CONFIG, "daily_loss_limit_pct": 100.0}
    database = tmp_path / "persistent-pause.db"
    first = RiskManager(config, database)
    for _ in range(3):
        first.record_closed_trade(-0.25)
    assert first.paused_until is not None

    restored = RiskManager(config, database)
    allowed, reason = restored.can_enter()
    assert not allowed
    assert reason == "three-loss pause active"


def test_three_loss_pause_expires_without_a_manual_reset(tmp_path):
    config = {**CONFIG, "daily_loss_limit_pct": 100.0}
    database = tmp_path / "expired-pause.db"
    history = TradeHistory(database)
    closed_at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    for symbol in ("BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"):
        history.record(symbol, -0.25, 100, 101, closed_at=closed_at)

    risk = RiskManager(config, database)
    assert not risk.status()["pause_active"]
    allowed, reason = risk.can_enter()
    assert allowed
    assert not reason


def test_legacy_history_reconstructs_daily_risk_without_double_debit(tmp_path):
    database = tmp_path / "legacy-risk.db"
    history = TradeHistory(database)
    now = datetime.now(timezone.utc).isoformat()
    history.record("BTC/USDT:USDT", -0.3, 100, 101, closed_at=now)
    history.record("ETH/USDT:USDT", -0.2, 100, 101, closed_at=now)

    risk = RiskManager(CONFIG, database)
    assert risk.reconciled
    assert risk.daily_realized_pnl == -0.5
    assert risk.consecutive_losses == 2
    assert risk.active_capital == 8.0
    assert history.statistics()["total_trades"] == 2


def test_malformed_trade_history_fails_closed(tmp_path):
    database = tmp_path / "malformed-history.db"
    history = TradeHistory(database)
    history.record("BTC/USDT:USDT", -0.3, 100, 101, closed_at="not-a-timestamp")

    risk = RiskManager(CONFIG, database)
    allowed, reason = risk.can_enter()
    assert not allowed
    assert "reconciliation" in reason
    assert not risk.status()["reconciled"]


def test_missing_persisted_risk_events_fail_closed(tmp_path):
    database = tmp_path / "missing-risk-events.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    rowid = history.record(
        "BTC/USDT:USDT",
        -0.3,
        100,
        101,
        closed_at=datetime.now(timezone.utc).isoformat(),
    )
    risk.record_closed_trade(-0.3, history_rowid=rowid)
    risk.connection.execute("DELETE FROM risk_events")
    risk.connection.commit()

    allowed, reason = risk.can_enter()
    assert not allowed
    assert "reconciliation" in reason
    assert not risk.status()["reconciled"]


def test_duplicate_provisional_settlement_does_not_apply_loss_twice(tmp_path):
    database = tmp_path / "duplicate-provisional.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    rowid = history.record(
        "BTC/USDT:USDT",
        None,
        100,
        101,
        known_trading_pnl=-0.6,
        closed_at=datetime.now(timezone.utc).isoformat(),
    )

    for _ in range(2):
        risk.record_provisional_closed_trade(
            -0.6,
            event_id="same-provisional-trade",
            history_rowid=rowid,
        )

    assert risk.active_capital == 7.4
    assert risk.daily_realized_pnl == -0.6
    assert risk.consecutive_losses == 1
    assert risk.connection.execute(
        "SELECT COUNT(*) FROM risk_events WHERE history_rowid=?",
        (rowid,),
    ).fetchone()[0] == 1


def test_known_provisional_loss_counts_toward_loss_limit(tmp_path):
    config = {**CONFIG, "daily_loss_limit_pct": 5.0}
    database = tmp_path / "provisional-loss-limit.db"
    history = TradeHistory(database)
    risk = RiskManager(config, database)
    rowid = history.record(
        "BTC/USDT:USDT",
        None,
        100,
        102,
        known_trading_pnl=-0.5,
        closed_at=datetime.now(timezone.utc).isoformat(),
    )
    risk.record_provisional_closed_trade(
        -0.5,
        event_id="provisional-loss-limit",
        history_rowid=rowid,
    )

    assert risk.daily_loss_limit_reached
    assert risk.daily_realized_pnl == -0.5
    assert not risk.can_enter()[0]


def test_consecutive_unknown_funding_losses_still_trigger_streak_pause(tmp_path):
    database = tmp_path / "provisional-loss-streak.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)

    for index in range(3):
        closed_at = datetime.now(timezone.utc).isoformat()
        rowid = history.record(
            "BTC/USDT:USDT",
            None,
            100,
            101,
            known_trading_pnl=-0.1,
            trade_id=f"unresolved-loss-{index}",
            closed_at=closed_at,
        )
        risk.record_provisional_closed_trade(
            -0.1,
            event_id=f"unresolved-loss-{index}",
            history_rowid=rowid,
            closed_at=closed_at,
        )

    assert risk.paused_until is not None
    assert risk.paused_until > datetime.now(timezone.utc)
    assert risk.consecutive_losses == 0
