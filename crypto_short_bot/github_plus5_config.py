from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any


PLUS5_STRATEGY_NAME = "PLUS5_BEARISH_CONTINUATION_2X"
PLUS5_STRATEGY_PARAMETERS = {
    "strategy": "BEARISH_CONTINUATION",
    "top_losers_enabled": False,
    "require_btc_1h_close_below_ema21": True,
    "rsi_timeframe": "15m",
    "minimum_15m_rsi": 38.0,
    "maximum_15m_rsi": 65.0,
    "leverage": 2,
    "exit_mode": "fixed",
    "gross_take_profit_roi_pct": 6.0,
    "gross_stop_loss_roi_pct": 6.0,
    "trailing_stop_enabled": False,
    "minimum_entry_score": 80.0,
    "starting_active_capital": 8.0,
    "maximum_capital": 10.0,
    "max_positions": 10,
    "max_position_margin_pct": 8.0,
    "max_portfolio_margin_pct": 80.0,
    "daily_loss_limit_pct": 10.0,
    "paper_taker_fee_rate": 0.0005,
    "paper_slippage_bps": 5.0,
    "weights": {
        "trend": 25,
        "pullback": 20,
        "price_action": 20,
        "macd": 15,
        "rsi": 10,
        "volume": 10,
    },
    "scan_universe_size": 20,
    "scan_interval_minutes": 15,
}


def plus5_freeze_hash(exchange: str, parameters: dict[str, Any]) -> str:
    payload = {"exchange": exchange, "parameters": parameters}
    canonical = json.dumps(payload, sort_keys=True, allow_nan=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def validate_plus5_strategy_freeze(
    config: dict[str, Any],
) -> dict[str, Any]:
    freeze = config.get("plus5_strategy_freeze")
    if not isinstance(freeze, dict):
        raise ValueError("frozen config is missing plus5_strategy_freeze")
    if set(freeze) != {
        "name",
        "parameters",
        "config_hash",
        "frozen_at",
        "frozen_at_ms",
    }:
        raise ValueError("Plus5 strategy freeze contains unsupported fields")
    if freeze.get("name") != PLUS5_STRATEGY_NAME:
        raise ValueError("Plus5 strategy freeze name does not match")
    if freeze.get("parameters") != PLUS5_STRATEGY_PARAMETERS:
        raise ValueError("Plus5 strategy parameters do not match the frozen variant")
    if freeze.get("config_hash") != plus5_freeze_hash(
        str(config.get("exchange", "")),
        freeze["parameters"],
    ):
        raise ValueError("Plus5 strategy configuration hash does not match")
    frozen_at = freeze.get("frozen_at")
    frozen_at_ms = freeze.get("frozen_at_ms")
    if (
        not isinstance(frozen_at, str)
        or not frozen_at
        or not isinstance(frozen_at_ms, int)
        or isinstance(frozen_at_ms, bool)
    ):
        raise ValueError("Plus5 strategy freeze timestamp is invalid")
    try:
        parsed_timestamp = datetime.fromisoformat(frozen_at)
    except ValueError as exc:
        raise ValueError("Plus5 strategy freeze timestamp is invalid") from exc
    if (
        parsed_timestamp.tzinfo is None
        or int(parsed_timestamp.timestamp() * 1000) != frozen_at_ms
    ):
        raise ValueError("Plus5 strategy freeze timestamp is inconsistent")
    return freeze
