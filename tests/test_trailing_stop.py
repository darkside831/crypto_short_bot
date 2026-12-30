from crypto_short_bot.trailing_stop import (
    TrailingStopState,
    calculate_realized_net_pnl,
)


def make_state():
    return TrailingStopState.from_entry(
        entry_price=100.0,
        leverage=5,
        trailing_activation_gross_roi_pct=5,
        trailing_distance_pct=0.6,
        emergency_stop_gross_roi_pct=5,
    )


def test_activation_and_lower_stop_movement():
    state = make_state()
    fired, stop = state.update(99.0, 5, 5, 0.6)
    assert state.trailing_active
    assert stop == 99.594
    assert not fired

    fired, stop = state.update(98.0, 5, 5, 0.6)
    assert stop == 98.588
    assert state.lowest_price == 98.0
    assert not fired

    fired, stop = state.update(98.3, 5, 5, 0.6)
    assert stop == 98.588
    assert not fired

    fired, stop = state.update(98.588, 5, 5, 0.6)
    assert fired


def test_stop_never_moves_up():
    state = make_state()
    state.update(99.0, 5, 5, 0.6)
    state.update(98.0, 5, 5, 0.6)
    old_stop = state.trailing_stop_price
    state.update(99.2, 5, 5, 0.6)
    assert state.trailing_stop_price == old_stop


def test_emergency_stop_and_restart_restore():
    state = make_state()
    assert not state.should_emergency_close(100.9)
    assert state.should_emergency_close(101.0)
    restored = TrailingStopState.restore(
        entry_price=100,
        lowest_price=98,
        trailing_active=True,
        trailing_stop_price=98.588,
        emergency_stop_price=101,
    )
    assert restored.lowest_price == 98
    assert restored.trailing_active
    assert restored.trailing_stop_price == 98.588


def test_realized_pnl_includes_costs():
    pnl = calculate_realized_net_pnl(
        margin=8,
        entry_price=100,
        exit_price=98,
        leverage=5,
        entry_fee=0.02,
        exit_fee=0.02,
        funding_paid=0.01,
        slippage=0.01,
    )
    assert round(pnl, 4) == 0.74
