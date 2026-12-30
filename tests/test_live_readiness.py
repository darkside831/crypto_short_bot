from crypto_short_bot.live_readiness import live_readiness
from crypto_short_bot.controlled_live_test import ControlledLiveTest


def test_zero_balance_is_blocked():
    checks = live_readiness(authenticated=True, balance=0)
    assert checks["Account Balance"].status == "RED"
    assert checks["Account Balance"].detail == "INSUFFICIENT TRADING CAPITAL"
    assert checks["Available Trading Capital"].status == "RED"


def test_missing_permissions_are_blocked():
    checks = live_readiness(authenticated=True, balance=8, futures_permissions=False)
    assert checks["Futures Trading Permissions"].status == "RED"


def test_wrong_margin_mode_is_blocked():
    checks = live_readiness(margin_supported=False)
    assert checks["Margin Configuration"].status == "RED"


def test_missing_emergency_stop_is_blocked():
    checks = live_readiness(emergency_support=False)
    assert checks["Emergency Stop Support"].status == "RED"


def test_withdrawal_access_and_hedge_mode_are_blocked():
    checks = live_readiness(
        withdrawal_disabled=False,
        position_mode_verified=False,
    )
    assert checks["Withdrawal Permission"].status == "RED"
    assert checks["Position Mode"].status == "RED"


def test_all_markings_remain_unverified_when_not_confirmed():
    checks = live_readiness()
    assert checks["Position Synchronization"].status == "YELLOW"
    assert checks["Trailing Stop Support"].status == "YELLOW"
    assert checks["Order Recovery"].status == "YELLOW"


def test_controlled_test_one_opening_only(tmp_path):
    controlled = ControlledLiveTest(tmp_path / "controlled.db")
    state = controlled.authorize("test-token")
    assert state.disabled is False

    allowed, reason = controlled.can_open(
        "test-token",
        8.0,
        position_sync_verified=True,
        emergency_stop_supported=True,
        trailing_stop_supported=True,
        margin_mode_verified=True,
        leverage_verified=True,
        order_precision_verified=True,
        futures_permissions_verified=True,
        withdrawal_disabled=True,
        position_mode_verified=True,
        fee_rate_verified=True,
        order_affordable=True,
        order_recovery_verified=True,
        allocated_margin=2.0,
        max_margin=2.0,
    )
    assert allowed
    assert reason == ""

    controlled.mark_opening_used()
    allowed, reason = controlled.can_open("test-token", 8.0)
    assert not allowed
    assert "already used" in reason


def test_controlled_test_requires_authorization(tmp_path):
    controlled = ControlledLiveTest(tmp_path / "controlled.db")
    allowed, reason = controlled.can_open("wrong-token", 8.0)
    assert not allowed
    assert "disabled" in reason


def test_controlled_test_zero_balance(tmp_path):
    controlled = ControlledLiveTest(tmp_path / "controlled.db")
    controlled.authorize("test-token")
    allowed, reason = controlled.can_open("test-token", 0.0)
    assert not allowed
    assert reason == "INSUFFICIENT TRADING CAPITAL"


def test_controlled_test_finishes_disabled(tmp_path):
    controlled = ControlledLiveTest(tmp_path / "controlled.db")
    controlled.authorize("test-token")
    controlled.mark_opening_used()
    controlled.mark_finished()
    state = controlled.get_state()
    assert state.disabled
    assert state.opening_used
    assert state.position_closed


def test_controlled_test_requires_exchange_verified_protection(tmp_path):
    controlled = ControlledLiveTest(tmp_path / "controlled.db")
    controlled.authorize("test-token")
    allowed, reason = controlled.can_open(
        "test-token",
        8.0,
        position_sync_verified=True,
        emergency_stop_supported=False,
        margin_mode_verified=True,
        leverage_verified=True,
        order_precision_verified=True,
    )
    assert not allowed
    assert "Protective stop" in reason


def test_controlled_test_requires_disabled_withdrawals_and_budget(tmp_path):
    controlled = ControlledLiveTest(tmp_path / "controlled.db")
    controlled.authorize("test-token")
    prerequisites = {
        "position_sync_verified": True,
        "emergency_stop_supported": True,
        "trailing_stop_supported": True,
        "margin_mode_verified": True,
        "leverage_verified": True,
        "order_precision_verified": True,
        "futures_permissions_verified": True,
        "position_mode_verified": True,
        "fee_rate_verified": True,
        "order_affordable": True,
        "order_recovery_verified": True,
        "allocated_margin": 2.0,
        "max_margin": 2.0,
    }

    allowed, reason = controlled.can_open(
        "test-token",
        2.0,
        withdrawal_disabled=False,
        **prerequisites,
    )
    assert not allowed
    assert "withdrawals" in reason

    allowed, reason = controlled.can_open(
        "test-token",
        2.0,
        withdrawal_disabled=True,
        **{**prerequisites, "allocated_margin": 2.01},
    )
    assert not allowed
    assert "$2.00" in reason
