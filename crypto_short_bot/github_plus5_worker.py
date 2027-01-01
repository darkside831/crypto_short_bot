from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .exchange import ExchangeClient
from .github_plus5_config import (
    PLUS5_STRATEGY_NAME,
    validate_plus5_strategy_freeze,
)
from .github_plus5_store import (
    PLUS5_DATABASE_NAME,
    initialize_cloud_database,
    open_cloud_plus5_position,
    process_completed_position_candles,
    read_cloud_plus5_metrics,
    record_scan,
    verify_cloud_database,
    reconcile_cloud_plus5_capital,
)
from .github_research_worker import load_frozen_config
from .main import scan_strategies_and_experiment_once


_CREDENTIAL_ENV_NAMES = (
    "CCXT_API_KEY",
    "CCXT_API_SECRET",
    "CCXT_API_PASSPHRASE",
    "BINGX_DEMO_API_KEY",
    "BINGX_DEMO_API_SECRET",
    "CONTROLLED_LIVE_AUTH_TOKEN",
)
_LIVE_ACTIVATION_ENV = "LIVE_TRADING_ACTIVATED"
_BAR_MILLISECONDS = 15 * 60 * 1000


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _public_only_environment() -> None:
    for name in _CREDENTIAL_ENV_NAMES:
        os.environ.pop(name, None)
    os.environ[_LIVE_ACTIVATION_ENV] = "0"
    if os.environ[_LIVE_ACTIVATION_ENV] != "0":
        raise RuntimeError("LIVE_TRADING_ACTIVATED must remain disabled")


def _runtime_config(parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "exchange": "bingx",
        "top_losers_enabled": parameters["top_losers_enabled"],
        "weights": parameters["weights"],
        "minimum_entry_score": parameters["minimum_entry_score"],
        "paper_taker_fee_rate": parameters["paper_taker_fee_rate"],
        "paper_slippage_bps": parameters["paper_slippage_bps"],
        "paper_max_candle_age_seconds": 2700,
        "plus5_net_roi_forward": {
            "enabled": True,
            "require_btc_1h_bearish": parameters[
                "require_btc_1h_close_below_ema21"
            ],
            "minimum_15m_rsi": parameters["minimum_15m_rsi"],
            "maximum_15m_rsi": parameters["maximum_15m_rsi"],
        },
    }


def _completed_candles(candles: list[list], now_ms: int) -> list[list]:
    return [
        candle
        for candle in candles
        if len(candle) >= 5
        and int(candle[0]) + _BAR_MILLISECONDS <= now_ms
    ]


def _record_rejected_signal(
    connection: sqlite3.Connection,
    *,
    symbol: str,
    source_candle_ms: int,
    observed_at: str,
    score: float,
    decision: str,
) -> None:
    connection.execute(
        "INSERT OR IGNORE INTO cloud_plus5_signals "
        "(symbol,source_candle_ms,observed_at,score,eligible,decision,position_id) "
        "VALUES(?,?,?,?,0,?,NULL)",
        (
            symbol,
            int(source_candle_ms),
            observed_at,
            float(score),
            decision,
        ),
    )


def _write_manifest(
    data_dir: Path,
    *,
    config: dict[str, Any],
    summary: dict[str, Any],
) -> None:
    manifest_path = data_dir / "snapshot_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(
            "research snapshot manifest is missing; run the market-pressure collector first"
        )
    database_path = data_dir / PLUS5_DATABASE_NAME
    if not database_path.is_file():
        raise FileNotFoundError("cloud Plus5 database was not created")
    freeze = validate_plus5_strategy_freeze(config)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["plus5_strategy_freeze"] = {
        "name": freeze["name"],
        "config_hash": freeze["config_hash"],
        "frozen_at": freeze["frozen_at"],
        "frozen_at_ms": freeze["frozen_at_ms"],
    }
    manifest["plus5_database"] = {
        "file": database_path.name,
        "size_bytes": database_path.stat().st_size,
        "sha256": _sha256(database_path),
        "config_hash": freeze["config_hash"],
    }
    manifest["plus5_simulation"] = summary
    temporary = manifest_path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(manifest, sort_keys=True, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, manifest_path)


def run_once(
    *,
    data_dir: str | Path,
    frozen_config_path: str | Path,
    exchange: Any | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    _public_only_environment()
    destination = Path(data_dir).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    config = load_frozen_config(frozen_config_path)
    freeze = validate_plus5_strategy_freeze(config)
    parameters = freeze["parameters"]
    database_path = destination / PLUS5_DATABASE_NAME
    connection: sqlite3.Connection | None = None
    own_exchange = exchange is None
    summary: dict[str, Any] = {
        "strategy": PLUS5_STRATEGY_NAME,
        "state": "ERROR",
        "observations": 0,
        "entries_approved": 0,
        "entries_rejected": 0,
        "positions_exited": 0,
        "errors": [],
        "live_trading_activated": False,
        "funding_accounting": "unavailable; excluded from reported net P&L",
        "capital_reconciliation": None,
    }
    run_recorded = False
    try:
        connection = initialize_cloud_database(
            database_path,
            config_hash=freeze["config_hash"],
            parameters=parameters,
        )
        if exchange is None:
            exchange = ExchangeClient(
                "bingx",
                market_cache_path=destination / "market-cache.db",
                timeout_ms=5000,
                max_retries=2,
                retry_base_seconds=0.25,
                retry_max_seconds=1.0,
            )

        current_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        open_positions = connection.execute(
            "SELECT symbol FROM cloud_plus5_positions ORDER BY entry_at"
        ).fetchall()
        for (symbol,) in open_positions:
            try:
                candles = _completed_candles(
                    exchange.fetch_ohlcv(symbol, "15m", 100),
                    current_ms,
                )
                summary["positions_exited"] += process_completed_position_candles(
                    connection,
                    symbol=symbol,
                    candles=candles,
                    now_ms=current_ms,
                    take_profit_roi_pct=parameters[
                        "gross_take_profit_roi_pct"
                    ],
                    stop_loss_roi_pct=parameters["gross_stop_loss_roi_pct"],
                    maximum_capital=parameters["maximum_capital"],
                )
            except Exception as exc:
                summary["errors"].append(
                    f"Exit candles {symbol}: {type(exc).__name__}: {exc}"
                )

        _, _, _, candidates = scan_strategies_and_experiment_once(
            _runtime_config(parameters),
            exchange,
        )
        observed_at = datetime.now(timezone.utc).isoformat()
        summary["observations"] = len(candidates)
        for candidate in sorted(
            candidates,
            key=lambda item: float(item.score),
            reverse=True,
        ):
            if not candidate.market_returns:
                summary["entries_rejected"] += 1
                continue
            source_candle_ms = int(candidate.market_returns[-1][0])
            if connection.execute(
                "SELECT 1 FROM cloud_plus5_signals "
                "WHERE symbol=? AND source_candle_ms=?",
                (candidate.symbol, source_candle_ms),
            ).fetchone():
                continue
            reasons = list(candidate.rejection_reasons)
            if float(candidate.score) < float(parameters["minimum_entry_score"]):
                reasons.append(
                    f"score below minimum {parameters['minimum_entry_score']:g}"
                )
            if reasons:
                _record_rejected_signal(
                    connection,
                    symbol=candidate.symbol,
                    source_candle_ms=source_candle_ms,
                    observed_at=observed_at,
                    score=float(candidate.score),
                    decision="; ".join(dict.fromkeys(reasons)),
                )
                summary["entries_rejected"] += 1
                continue

            position_id = open_cloud_plus5_position(
                connection,
                candidate=candidate,
                source_candle_ms=source_candle_ms,
                observed_at=observed_at,
                leverage=parameters["leverage"],
                take_profit_roi_pct=parameters[
                    "gross_take_profit_roi_pct"
                ],
                stop_loss_roi_pct=parameters["gross_stop_loss_roi_pct"],
                fee_rate=parameters["paper_taker_fee_rate"],
                slippage_bps=parameters["paper_slippage_bps"],
                max_positions=parameters["max_positions"],
                max_position_margin_pct=parameters[
                    "max_position_margin_pct"
                ],
                max_portfolio_margin_pct=parameters[
                    "max_portfolio_margin_pct"
                ],
                daily_loss_limit_pct=parameters["daily_loss_limit_pct"],
            )
            if position_id:
                summary["entries_approved"] += 1
            else:
                _record_rejected_signal(
                    connection,
                    symbol=candidate.symbol,
                    source_candle_ms=source_candle_ms,
                    observed_at=observed_at,
                    score=float(candidate.score),
                    decision="entry blocked by portfolio or daily risk limit",
                )
                summary["entries_rejected"] += 1

        if os.environ.get(_LIVE_ACTIVATION_ENV) != "0":
            raise RuntimeError("live-trading guard was changed during the run")
        reconciliation = reconcile_cloud_plus5_capital(
            connection,
            initial_capital=parameters["starting_active_capital"],
            maximum_capital=parameters["maximum_capital"],
        )
        summary["capital_reconciliation"] = reconciliation
        summary["state"] = (
            "CONNECTED" if not summary["errors"] else "PARTIAL"
        )
        record_scan(
            connection,
            status=summary["state"],
            observations=summary["observations"],
            entries_approved=summary["entries_approved"],
            entries_rejected=summary["entries_rejected"],
            error="; ".join(summary["errors"]),
        )
        run_recorded = True
    except Exception as exc:
        summary["errors"].append(f"{type(exc).__name__}: {exc}")
        if connection is not None and not run_recorded:
            try:
                record_scan(
                    connection,
                    status="ERROR",
                    observations=summary["observations"],
                    entries_approved=summary["entries_approved"],
                    entries_rejected=summary["entries_rejected"],
                    error="; ".join(summary["errors"]),
                )
                run_recorded = True
            except sqlite3.Error as db_exc:
                summary["errors"].append(
                    f"Could not record scan status: {type(db_exc).__name__}"
                )
    finally:
        if connection is not None:
            try:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                connection.close()
        if own_exchange and exchange is not None:
            close = getattr(getattr(exchange, "exchange", None), "close", None)
            if callable(close):
                close()
        if database_path.is_file():
            try:
                verify_cloud_database(
                    database_path,
                    expected_config_hash=freeze["config_hash"],
                )
                _write_manifest(destination, config=config, summary=summary)
            except (OSError, ValueError, sqlite3.Error) as exc:
                summary["errors"].append(
                    f"Snapshot manifest: {type(exc).__name__}: {exc}"
                )
                if summary["state"] == "CONNECTED":
                    summary["state"] = "PARTIAL"
    try:
        summary["portfolio"] = read_cloud_plus5_metrics(database_path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        summary["errors"].append(
            f"Portfolio metrics: {type(exc).__name__}: {exc}"
        )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run one bounded, paper-only Plus5 BingX scan."
    )
    parser.add_argument("--data-dir", required=True)
    parser.add_argument(
        "--frozen-config",
        default=str(
            Path(__file__).resolve().parents[1]
            / "deploy"
            / "github"
            / "frozen_config.json"
        ),
    )
    args = parser.parse_args()
    summary = run_once(
        data_dir=args.data_dir,
        frozen_config_path=args.frozen_config,
    )
    print(json.dumps(summary, sort_keys=True))
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as file:
            file.write(
                "## Plus5 cloud paper simulation\n\n"
                f"- State: **{summary['state']}**\n"
                f"- Observations: {summary['observations']}\n"
                f"- Entries accepted/rejected: "
                f"{summary['entries_approved']}/{summary['entries_rejected']}\n"
                f"- Positions exited: {summary['positions_exited']}\n"
                f"- Live trading: **disabled**\n"
                f"- Funding: {summary['funding_accounting']}\n"
            )
            if summary["errors"]:
                file.write("\nRun errors:\n")
                file.write("\n".join(f"- {error}" for error in summary["errors"]))
                file.write("\n")
    if summary["state"] != "CONNECTED":
        sys.exit(1)


if __name__ == "__main__":
    main()
