import argparse
import atexit
import os
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Callable

from .config import load_config
from .engine_process import claim_engine_slot, release_engine_lock
from .exchange import ExchangeClient
from .history import TradeHistory
from .live_broker import LiveBroker
from .paper_broker import PaperBroker
from .paper_monitor import PaperPositionMonitor
from .risk import RiskManager
from .runtime_state import RuntimeState
from .scanner import score_candidate
from .bearish_continuation import (
    btc_bearish_hourly_context,
    btc_bearish_context,
    rsi_in_range,
    score_bearish_continuation,
)
from .controlled_live_test import ControlledLiveTest
from .strategy_forward import (
    AggressiveForwardPaper,
    HighFrequencyPaperExperiment,
    PLUS5_FORWARD_DATABASE,
    ShadowForwardPaper,
    STRATEGY_D,
    StrategyForwardPaper,
    plus5_forward_config,
)
from .research_strategy_engine import ResearchStrategySuite
from .strategy_comparison import BingXHistoryStore
from .strategy_selection import selected_variant
from .credentials import redact_sensitive_text
from .funding_reconciliation import reconcile_pending_funding
from .storage import data_path


def scan_once(
    config: dict,
    exchange: ExchangeClient,
    should_abort: Callable[[], bool] | None = None,
) -> list:
    markets = exchange.load_markets()
    tickers = exchange.fetch_tickers()
    eligible = []
    for symbol, ticker in tickers.items():
        market = markets.get(symbol)
        if not market or not market.get("swap") or not market.get("active"):
            continue
        change = ticker.get("percentage")
        if change is not None and change < 0:
            eligible.append((symbol, float(change)))

    eligible.sort(key=lambda item: item[1])
    candidates = []
    for symbol, change in eligible[:10]:
        if should_abort and should_abort():
            break
        try:
            candles = exchange.fetch_ohlcv(symbol, "15m", 100)
        except Exception as exc:
            candidates.append(score_candidate(symbol, change, [], config["weights"]))
            candidates[-1].rejection_reasons = (
                f"market data unavailable: {redact_sensitive_text(exc)}",
            )
            continue
        candidates.append(score_candidate(symbol, change, candles, config["weights"]))
    return candidates


def scan_strategies_once(
    config: dict,
    exchange: ExchangeClient,
    should_abort: Callable[[], bool] | None = None,
) -> tuple[list, list]:
    candidates, forward_candidates, _, _ = scan_strategies_and_experiment_once(
        config,
        exchange,
        should_abort,
    )
    return candidates, forward_candidates


def scan_strategies_and_experiment_once(
    config: dict,
    exchange: ExchangeClient,
    should_abort: Callable[[], bool] | None = None,
    *,
    high_frequency_universe_size: int = 0,
) -> tuple[list, list, list, list]:
    """Score both paper strategies from one completed-candle market snapshot."""
    markets = exchange.load_markets()
    tickers = exchange.fetch_tickers()
    losers = []
    liquid = []
    for symbol, ticker in tickers.items():
        market = markets.get(symbol)
        if not market or not market.get("swap") or not market.get("active"):
            continue
        change = ticker.get("percentage")
        if change is not None and float(change) < 0:
            losers.append((symbol, float(change)))
        if not (
            market.get("linear")
            and market.get("quote") == "USDT"
            and market.get("base")
        ):
            continue
        spot_market = markets.get(f"{market['base']}/USDT")
        if not spot_market or not spot_market.get("spot"):
            continue
        quote_volume = ticker.get("quoteVolume")
        bid, ask = ticker.get("bid"), ticker.get("ask")
        if quote_volume is None or float(quote_volume) <= 0 or not bid or not ask:
            continue
        mid = (float(bid) + float(ask)) / 2.0
        spread_bps = (
            (float(ask) - float(bid)) / mid * 10_000.0
            if mid > 0 else float("inf")
        )
        if spread_bps <= 20.0:
            liquid.append((float(quote_volume), symbol, spread_bps))

    losers.sort(key=lambda item: item[1])
    liquid.sort(reverse=True)
    top_losers_enabled = bool(config.get("top_losers_enabled", True))
    a_symbols = (
        [symbol for symbol, _ in losers[:10]]
        if top_losers_enabled
        else []
    )
    high_frequency_symbols = [
        symbol
        for symbol, _ in losers[:max(0, int(high_frequency_universe_size))]
    ]
    b_symbols = [symbol for _, symbol, _ in liquid[:20]]
    spreads = {symbol: spread for _, symbol, spread in liquid[:20]}
    requested = list(dict.fromkeys(
        a_symbols
        + high_frequency_symbols
        + b_symbols
        + ["BTC/USDT:USDT"]
    ))
    now_ms = int(time.time() * 1000)
    candles_by_symbol = {}
    for symbol in requested:
        if should_abort and should_abort():
            break
        try:
            candles = exchange.fetch_ohlcv(symbol, "15m", 100)
            candles = [
                row for row in candles
                if int(row[0]) + 15 * 60 * 1000 <= now_ms
            ]
            candles_by_symbol[symbol] = candles
        except Exception as exc:
            candles_by_symbol[symbol] = []
            print(
                f"MARKET DATA ERROR {symbol}: {type(exc).__name__}",
                flush=True,
            )

    scored_candidates = {}

    def candidate_for(symbol: str, change: float, strategy_b: bool):
        key = (symbol, strategy_b)
        if key in scored_candidates:
            return scored_candidates[key]
        candles = candles_by_symbol.get(symbol, [])
        stale_candle = bool(
            candles
            and now_ms - (
                int(candles[-1][0]) + 15 * 60 * 1000
            ) > int(config.get("paper_max_candle_age_seconds", 1800)) * 1000
        )
        if strategy_b:
            candidate = score_bearish_continuation(
                symbol,
                change,
                candles,
                config["weights"],
                bitcoin_bearish=btc_bearish_context(
                    candles_by_symbol.get("BTC/USDT:USDT", [])
                ),
                spread_bps=spreads.get(symbol),
            )
        else:
            candidate = score_candidate(
                symbol,
                change,
                candles,
                config["weights"],
            )
        if not candles:
            candidate.rejection_reasons = ("market data unavailable",)
        elif stale_candle:
            candidate.rejection_reasons = (
                "latest completed candle is stale; entry blocked",
            )
        closes = [
            (int(row[0]), float(row[4]))
            for row in candles[-65:]
            if len(row) >= 5 and float(row[4]) > 0
        ]
        candidate.market_returns = tuple(
            (current[0], current[1] / previous[1] - 1.0)
            for previous, current in zip(closes, closes[1:])
        )
        scored_candidates[key] = candidate
        return candidate

    candidates_a = (
        [
            candidate_for(symbol, change, False)
            for symbol, change in losers[:10]
        ]
        if top_losers_enabled
        else []
    )
    candidates_b = [
        candidate_for(symbol, float(tickers[symbol].get("percentage") or 0), True)
        for _, symbol, _ in liquid[:20]
    ]
    high_frequency_candidates = [
        candidate_for(symbol, change, False)
        for symbol, change in losers[:max(0, int(high_frequency_universe_size))]
    ]
    plus5_candidates = []
    plus5_config = config.get("plus5_net_roi_forward", {})
    if plus5_config.get("enabled", False):
        minimum_rsi = float(plus5_config["minimum_15m_rsi"])
        maximum_rsi = float(plus5_config["maximum_15m_rsi"])
        require_btc_1h_bearish = bool(
            plus5_config.get("require_btc_1h_bearish", True)
        )
        btc_1h_bearish = (
            btc_bearish_hourly_context(
                candles_by_symbol.get("BTC/USDT:USDT", [])
            )
            if require_btc_1h_bearish
            else True
        )
        for _, symbol, _ in liquid[:20]:
            candidate = candidate_for(
                symbol,
                float(tickers[symbol].get("percentage") or 0),
                True,
            )
            reasons = list(candidate.rejection_reasons)
            if not rsi_in_range(
                candles_by_symbol.get(symbol, []),
                minimum_rsi,
                maximum_rsi,
            ):
                reasons.append(
                    f"15-minute RSI is outside the {minimum_rsi:g}-"
                    f"{maximum_rsi:g} strategy band"
                )
            if require_btc_1h_bearish and not btc_1h_bearish:
                reasons.append("Bitcoin 1-hour trend is not bearish")
            plus5_candidates.append(
                replace(
                    candidate,
                    rejection_reasons=tuple(dict.fromkeys(reasons)),
                )
            )
    return candidates_a, candidates_b, high_frequency_candidates, plus5_candidates


def wait_for_next_scan(runtime: RuntimeState, scan_started_clock: float, interval: int) -> None:
    deadline = scan_started_clock + interval
    while True:
        if runtime.get_status() in {"paused", "stopped"}:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


def _paper_reconciliation_paths() -> list:
    return [
        data_path(name)
        for name in (
            "crypto_short_bot.db",
            "strategy_a_forward.db",
            "strategy_b_fixed_forward.db",
            "strategy_b_forward.db",
            "strategy_d_forward.db",
            "strategy_plus5_forward.db",
            "high_frequency_paper.db",
        )
    ]


def run(
    paper: bool = True,
    testnet: bool = False,
    controlled_live_test: bool = False,
) -> None:
    if paper or controlled_live_test:
        if not claim_engine_slot():
            raise RuntimeError("Another trading engine instance is already running")
        atexit.register(release_engine_lock)
    config = load_config()
    config["paper_trading"] = paper
    if paper:
        config["live_trading_enabled"] = False
    history = TradeHistory()
    risk = RiskManager(config)
    broker = PaperBroker()
    runtime = RuntimeState()
    if controlled_live_test:
        runtime.set_mode("controlled_live_test")
    elif paper:
        runtime.set_mode("paper")
    else:
        runtime.set_mode("automatic_live")
    runtime.set_status("running")
    try:
        exchange = ExchangeClient(
            config["exchange"],
            testnet=testnet,
            on_connectivity=runtime.set_market_state,
            timeout_ms=int(config.get("exchange_request_timeout_ms", 6000)),
            max_retries=int(config.get("exchange_max_retries", 3)),
            retry_base_seconds=float(config.get("exchange_retry_base_seconds", 0.5)),
            retry_max_seconds=float(config.get("exchange_retry_max_seconds", 3.0)),
        )
    except Exception as exc:
        safe_error = redact_sensitive_text(exc)
        runtime.log_execution_error(f"Exchange startup failed: {safe_error}")
        runtime.update_status(
            "error",
            "paper" if paper else "live",
            "Exchange startup failed",
            safe_error,
        )
        runtime.set_status("error")
        raise

    if paper:
        try:
            reconcile_pending_funding(
                _paper_reconciliation_paths(),
                exchange,
                config=config,
            )
        except Exception as exc:
            runtime.log_execution_error(
                f"Funding reconciliation startup failed: "
                f"{type(exc).__name__}: {redact_sensitive_text(exc)}"
            )

    selected_live_variant = None
    if controlled_live_test:
        report_store = BingXHistoryStore()
        try:
            selected_live_variant = selected_variant(report_store.latest_report())
        finally:
            report_store.connection.close()

    live_broker = None
    controlled = None
    controlled_verification = {}
    if not paper and not controlled_live_test:
        activated = os.getenv("LIVE_TRADING_ACTIVATED", "").strip().lower() in {"1", "true", "yes"}
        if not activated or not config.get("live_trading_enabled", False):
            runtime.set_status("error")
            runtime.update_status(
                "error",
                "unknown",
                "LIVE TRADING BLOCKED",
                "Set live_trading_enabled=true and LIVE_TRADING_ACTIVATED=true",
            )
            raise RuntimeError(
                "Live trading is blocked. Explicit activation is required."
            )
    if not paper:
        try:
            if controlled_live_test:
                controlled = ControlledLiveTest()
                state = controlled.get_state()
                if not state or state.disabled:
                    raise RuntimeError("Controlled live test authorization is disabled")
                authorization_token = os.getenv(
                    "CONTROLLED_LIVE_AUTH_TOKEN", ""
                ).strip()
                authorized, authorization_error = controlled.validate_authorization(
                    authorization_token
                )
                if not authorized:
                    raise RuntimeError(authorization_error)
                controlled_verification = exchange.read_only_verification()
            else:
                exchange.authenticate()
            if not exchange.perpetuals_supported():
                raise RuntimeError("Exchange does not support active perpetual futures")
            live_broker = LiveBroker(exchange)
            live_broker.synchronize()
        except Exception as exc:
            safe_error = redact_sensitive_text(exc)
            runtime.log_execution_error(safe_error)
            runtime.update_status(
                "error",
                "controlled_live_test" if controlled_live_test else "live",
                "Live startup blocked",
                safe_error,
            )
            runtime.set_status("error")
            raise RuntimeError(f"Live startup blocked: {safe_error}") from None

    operation_lock = threading.RLock()
    monitor_thread = None
    paper_monitor = None
    forward_paper = None
    high_frequency_paper = None
    shadow_paper = None
    aggressive_paper = None
    plus5_forward_paper = None
    research_suite = None
    if paper:
        monitor_exchange = exchange
        plus5_config = config.get("plus5_net_roi_forward", {})
        if plus5_config.get("enabled", False):
            plus5_portfolio_config = plus5_forward_config(config)
            plus5_forward_paper = StrategyForwardPaper(
                plus5_portfolio_config,
                monitor_exchange,
                operation_lock=operation_lock,
                strategies=(STRATEGY_D,),
                database_paths={
                    STRATEGY_D: PLUS5_FORWARD_DATABASE
                },
            )
        paper_monitor = PaperPositionMonitor(
            config,
            monitor_exchange,
            broker,
            history,
            risk,
            runtime,
            operation_lock=operation_lock,
        )
        monitor_thread = threading.Thread(
            target=paper_monitor.run,
            name="paper-position-monitor",
            daemon=False,
        )
        monitor_thread.start()
        if config.get("forward_paper_enabled", True):
            forward_paper = StrategyForwardPaper(
                config,
                monitor_exchange,
                operation_lock=operation_lock,
            )
            forward_paper.start()
        if plus5_forward_paper is not None:
            plus5_forward_paper.start()
        if config.get("shadow_paper_enabled", False):
            shadow_paper = ShadowForwardPaper(
                config,
                monitor_exchange,
                operation_lock=operation_lock,
            )
            shadow_paper.start()
        if config.get("aggressive_paper_enabled", True):
            aggressive_paper = AggressiveForwardPaper(
                config,
                monitor_exchange,
                operation_lock=operation_lock,
            )
            aggressive_paper.start()
        if config.get("high_frequency_paper_enabled", False):
            high_frequency_paper = HighFrequencyPaperExperiment(
                config,
                monitor_exchange,
                original_risk=risk,
                original_broker=broker,
                operation_lock=operation_lock,
            )
            high_frequency_paper.start()
        if config.get("research_strategies_enabled", False):
            try:
                research_suite = ResearchStrategySuite(
                    config,
                    monitor_exchange,
                    runtime=runtime,
                )
                research_suite.start()
            except Exception as exc:
                safe_error = redact_sensitive_text(exc)
                runtime.log_execution_error(
                    f"Research strategy engine startup failed: {safe_error}"
                )
                print(
                    "RESEARCH E/F/G STARTUP BLOCKED "
                    f"{type(exc).__name__}: {safe_error}",
                    flush=True,
                )
                research_suite = None

    try:
        while True:
            requested_status = runtime.get_status()
            if requested_status == "paused":
                runtime.update_status(
                    "paused",
                    "paper" if paper else "live",
                    "Paused; protective position monitoring remains active"
                    if paper
                    else "Paused",
                )
                time.sleep(1)
                continue
            if requested_status == "stopped":
                forward_positions_active = bool(
                    forward_paper and forward_paper.has_open_positions()
                )
                plus5_positions_active = bool(
                    plus5_forward_paper
                    and plus5_forward_paper.has_open_positions()
                )
                research_positions_active = bool(
                    research_suite and research_suite.has_open_positions()
                )
                high_frequency_positions_active = bool(
                    high_frequency_paper
                    and high_frequency_paper.has_open_positions()
                )
                shadow_positions_active = bool(
                    shadow_paper and shadow_paper.has_open_positions()
                )
                aggressive_positions_active = bool(
                    aggressive_paper and aggressive_paper.has_open_positions()
                )
                if research_suite:
                    research_suite.request_shutdown_when_flat()
                if plus5_forward_paper:
                    plus5_forward_paper.request_shutdown_when_flat()
                if high_frequency_paper:
                    high_frequency_paper.request_shutdown_when_flat()
                if shadow_paper:
                    shadow_paper.request_shutdown_when_flat()
                if aggressive_paper:
                    aggressive_paper.request_shutdown_when_flat()
                if paper and (
                    broker.get_position()
                    or forward_positions_active
                    or plus5_positions_active
                    or research_positions_active
                    or high_frequency_positions_active
                    or shadow_positions_active
                    or aggressive_positions_active
                ):
                    runtime.update_status(
                        "running",
                        "paper",
                        "Scanning stopped; protective paper monitors remain active",
                    )
                    time.sleep(0.5)
                    continue
                runtime.update_status(
                    "stopped",
                    "paper" if paper else "live",
                    "Stopped; open paper state preserved",
                )
                return

            scan_started = datetime.now(timezone.utc)
            scan_started_clock = time.monotonic()
            try:
                (
                    candidates,
                    forward_candidates,
                    high_frequency_candidates,
                    plus5_candidates,
                ) = (
                    scan_strategies_and_experiment_once(
                        config,
                        exchange,
                        should_abort=lambda: runtime.get_status()
                        in {"paused", "stopped"},
                        high_frequency_universe_size=(
                            int(config.get("high_frequency_universe_size", 50))
                            if high_frequency_paper
                            else 0
                        ),
                    )
                )
            except Exception as exc:
                next_scan = (
                    datetime.now(timezone.utc)
                    + timedelta(seconds=int(config["scan_interval_seconds"]))
                ).isoformat(timespec="seconds")
                safe_error = redact_sensitive_text(exc)
                runtime.log_execution_error(f"Market scan failed: {safe_error}")
                runtime.update_scan(
                    [],
                    no_trade_reason=f"Market scan failed: {type(exc).__name__}",
                    scanner_status="error",
                    next_scan=next_scan,
                )
                runtime.update_status(
                    "error",
                    "paper" if paper else "live",
                    "Market scan failed; retry scheduled",
                    safe_error,
                )
                print(
                    f"{scan_started.isoformat(timespec='seconds')} SCAN ERROR "
                    f"{type(exc).__name__}: {redact_sensitive_text(exc)}",
                    flush=True,
                )
                wait_for_next_scan(
                    runtime,
                    scan_started_clock,
                    int(config["scan_interval_seconds"]),
                )
                if runtime.get_status() not in {"paused", "stopped"}:
                    runtime.set_status("running")
                continue

            if runtime.get_status() in {"paused", "stopped"}:
                continue

            if paper:
                try:
                    reconcile_pending_funding(
                        _paper_reconciliation_paths(),
                        exchange,
                        config=config,
                        minimum_retry_seconds=float(
                            config.get("funding_reconcile_retry_seconds", 300.0)
                        ),
                    )
                except Exception as exc:
                    runtime.log_execution_error(
                        f"Funding reconciliation failed: "
                        f"{type(exc).__name__}: {redact_sensitive_text(exc)}"
                    )

            if forward_paper is not None:
                try:
                    forward_paper.process_signals(
                        {
                            "TOP LOSERS": candidates,
                            "BEARISH CONTINUATION": forward_candidates,
                        }
                    )
                except Exception as exc:
                    safe_error = redact_sensitive_text(exc)
                    runtime.log_execution_error(
                        f"Forward research signal recording failed: {safe_error}"
                    )
                    print(
                        "FORWARD RESEARCH RECORDING ERROR "
                        f"{type(exc).__name__}: {safe_error}",
                        flush=True,
                    )
            if plus5_forward_paper is not None:
                try:
                    plus5_forward_paper.process_signals(
                        {"BEARISH CONTINUATION": plus5_candidates}
                    )
                except Exception as exc:
                    safe_error = redact_sensitive_text(exc)
                    runtime.log_execution_error(
                        f"+5% net ROI paper processing failed: {safe_error}"
                    )
                    print(
                        "+5% NET ROI PAPER PROCESSING ERROR "
                        f"{type(exc).__name__}: {safe_error}",
                        flush=True,
                    )
            if high_frequency_paper is not None:
                try:
                    high_frequency_paper.process_signals(
                        {"TOP LOSERS": high_frequency_candidates}
                    )
                except Exception as exc:
                    safe_error = redact_sensitive_text(exc)
                    runtime.log_execution_error(
                        f"High-frequency paper signal processing failed: {safe_error}"
                    )
                    print(
                        "HIGH-FREQUENCY PAPER PROCESSING ERROR "
                        f"{type(exc).__name__}: {safe_error}",
                        flush=True,
                    )
            if shadow_paper is not None:
                try:
                    shadow_paper.process_signals(
                        {"TOP LOSERS": candidates}
                    )
                except Exception as exc:
                    safe_error = redact_sensitive_text(exc)
                    runtime.log_execution_error(
                        f"A/B shadow paper processing failed: {safe_error}"
                    )
                    print(
                        "A/B SHADOW PAPER PROCESSING ERROR "
                        f"{type(exc).__name__}: {safe_error}",
                        flush=True,
                    )
            if aggressive_paper is not None:
                try:
                    aggressive_paper.process_signals(
                        {"TOP LOSERS": candidates}
                    )
                except Exception as exc:
                    safe_error = redact_sensitive_text(exc)
                    runtime.log_execution_error(
                        f"Aggressive paper processing failed: {safe_error}"
                    )
                    print(
                        "AGGRESSIVE PAPER PROCESSING ERROR "
                        f"{type(exc).__name__}: {safe_error}",
                        flush=True,
                    )

            can_enter, reason = risk.can_enter()
            entry_candidates = candidates
            strategy_selection_error = ""
            if controlled_live_test:
                if selected_live_variant is None:
                    entry_candidates = []
                    strategy_selection_error = (
                        "No manually selected strategy has passed four-variant "
                        "out-of-sample validation"
                    )
                elif selected_live_variant.startswith(("B:", "D:")):
                    entry_candidates = []
                    strategy_selection_error = (
                        "Fixed TP/SL native live protection is not implemented; "
                        "only validated trailing variants may be considered"
                    )
                elif selected_live_variant.startswith("C:"):
                    entry_candidates = forward_candidates
            qualified = [
                candidate for candidate in entry_candidates
                if candidate.score >= config["minimum_entry_score"]
                and not candidate.rejection_reasons
            ]
            qualified.sort(key=lambda candidate: candidate.score, reverse=True)
            position = (
                broker.get_position()
                if paper
                else (
                    live_broker.synchronize()
                    if controlled_live_test
                    else live_broker.get_position()
                )
            )
            top10 = [
                {
                    "symbol": candidate.symbol,
                    "change_24h_pct": candidate.change_24h_pct,
                    "score": candidate.score,
                    "reasons": list(candidate.rejection_reasons),
                }
                for candidate in candidates[:10]
            ]
            next_scan = (
                datetime.now(timezone.utc)
                + timedelta(seconds=int(config["scan_interval_seconds"]))
            ).isoformat(timespec="seconds")
            best = qualified[0] if qualified else (
                max(entry_candidates, key=lambda candidate: candidate.score)
                if entry_candidates else None
            )
            no_trade_reason = ""
            if position:
                no_trade_reason = (
                    f"Already managing {position['symbol']}; maximum one open position"
                )
            elif not can_enter:
                no_trade_reason = reason
            elif strategy_selection_error:
                no_trade_reason = strategy_selection_error
            elif not qualified:
                reasons = [
                    reason_text
                    for candidate in sorted(
                        entry_candidates,
                        key=lambda item: item.score,
                        reverse=True,
                    )[:3]
                    for reason_text in candidate.rejection_reasons
                ]
                no_trade_reason = (
                    f"No candidate met score threshold {config['minimum_entry_score']}"
                )
                if reasons:
                    no_trade_reason += ": " + "; ".join(dict.fromkeys(reasons))
            runtime.update_scan(
                top10,
                best_candidate=best.symbol if best else "",
                best_score=best.score if best else 0,
                no_trade_reason=no_trade_reason,
                scanner_status="ok",
                next_scan=next_scan,
            )
            print(
                f"{scan_started.isoformat(timespec='seconds')} SCAN COMPLETE "
                f"losers={len(top10)} "
                f"plus5_signals={len(plus5_candidates)} "
                f"best={best.symbol if best else 'none'} "
                f"score={best.score if best else 0:.1f} "
                f"qualified={len(qualified)}",
                flush=True,
            )
            if position and paper:
                runtime.update_status(
                    "running",
                    "paper",
                    f"Protective monitor active for {position['symbol']}",
                    "",
                )
            elif position:
                try:
                    prior_live_position = live_broker.get_position()
                    position = live_broker.synchronize()
                    if not position:
                        if prior_live_position:
                            ticker = exchange.exchange.fetch_ticker(
                                prior_live_position["symbol"]
                            )
                            exit_price = float(ticker["last"])
                            cost_data = exchange.fetch_recent_fees_and_funding(
                                prior_live_position["symbol"]
                            )
                            funding_known = cost_data.get("funding") is not None
                            entry_price = float(prior_live_position["entry_price"])
                            gross_pnl = (
                                float(prior_live_position["margin"])
                                * 5.0
                                * ((entry_price - exit_price) / entry_price)
                            )
                            known_trading_pnl = gross_pnl - float(cost_data["fees"])
                            pnl = (
                                known_trading_pnl - float(cost_data["funding"])
                                if funding_known
                                else None
                            )
                            history_rowid = history.record(
                                prior_live_position["symbol"],
                                pnl,
                                entry_price,
                                exit_price,
                                fees=float(cost_data["fees"]),
                                funding=cost_data.get("funding"),
                                gross_pnl=gross_pnl,
                                estimated_funding=cost_data.get("funding"),
                                known_trading_pnl=known_trading_pnl,
                                funding_adjustment=cost_data.get("funding"),
                                funding_status=cost_data.get(
                                    "funding_status", "UNAVAILABLE"
                                ),
                                funding_source=cost_data.get("funding_source"),
                                accounting_status=(
                                    "FINAL_NET"
                                    if pnl is not None
                                    else "PROVISIONAL_FUNDING_UNKNOWN"
                                ),
                            )
                            if pnl is not None:
                                risk.record_closed_trade(
                                    pnl,
                                    history_rowid=history_rowid,
                                )
                            else:
                                risk.record_provisional_closed_trade(
                                    known_trading_pnl,
                                    event_id=f"history:{history_rowid}",
                                    history_rowid=history_rowid,
                                )
                            if controlled_live_test and controlled is not None:
                                controlled.mark_finished()
                        runtime.update_status("running", "live", "position closed", "")
                        continue
                    if not live_broker.verify_emergency_stop(position["symbol"]):
                        runtime.update_status(
                            "error",
                            "live",
                            position["symbol"],
                            "Missing verified emergency stop; new entries blocked",
                        )
                        runtime.set_status("paused")
                        continue
                    live_broker.activate_trailing(
                        float(config["trailing_activation_gross_roi_pct"]),
                        float(config["trailing_distance_pct"]),
                    )
                    ticker = exchange.exchange.fetch_ticker(position["symbol"])
                    current = float(ticker["last"])
                    entry = float(position["entry_price"])
                    roi = ((entry - current) / entry) * 5.0 * 100.0
                    runtime.update_status(
                        "running",
                        "live",
                        f"{position['symbol']} ROI {roi:.2f}%",
                        "",
                    )
                except Exception as exc:
                    safe_error = redact_sensitive_text(exc)
                    runtime.log_execution_error(safe_error)
                    runtime.update_status("error", "unknown", "none", safe_error)
            elif not can_enter:
                if paper:
                    print(f"ENTRY BLOCKED: {reason}", flush=True)
                    runtime.update_status("running", "paper", reason, reason)
                else:
                    print(f"LIVE ENTRY BLOCKED: {reason}", flush=True)
                    runtime.update_status("paused", "unknown", "none", reason)
            elif qualified:
                winner = qualified[0]
                margin = min(
                    risk.active_capital,
                    float(config["maximum_active_capital"]),
                )
                if paper:
                    with operation_lock:
                        can_enter_now, entry_block_reason = risk.can_enter()
                        existing_position = broker.get_position()
                        if not can_enter_now:
                            runtime.update_status(
                                "running",
                                "paper",
                                entry_block_reason,
                                entry_block_reason,
                            )
                        elif existing_position:
                            runtime.update_status(
                                "running",
                                "paper",
                                f"Already managing {existing_position['symbol']}",
                                "",
                            )
                        else:
                            market = exchange.exchange.market(winner.symbol)
                            fee_rate = market.get("taker") if market else None
                            fee_rate = (
                                float(fee_rate)
                                if fee_rate is not None and float(fee_rate) >= 0
                                else float(config.get("paper_taker_fee_rate", 0.0005))
                            )
                            expense_source = (
                                "public exchange market taker-rate estimate"
                                if market and market.get("taker") is not None
                                else "configured taker-fee assumption"
                            )
                            entry_signals = {
                                "change_24h_pct": winner.change_24h_pct,
                                "trend_score": winner.trend_score,
                                "pullback_score": winner.pullback_score,
                                "price_action_score": winner.price_action_score,
                                "macd_score": winner.macd_score,
                                "rsi_score": winner.rsi_score,
                                "volume_score": winner.volume_score,
                                "rejection_reasons": list(winner.rejection_reasons),
                            }
                            position = broker.open_short(
                                winner.symbol,
                                winner.close,
                                margin,
                                int(config["leverage"]),
                                float(config["emergency_stop_gross_roi_pct"]),
                                entry_score=winner.score,
                                entry_signals=entry_signals,
                                entry_fee_rate=fee_rate,
                                entry_slippage_bps=float(
                                    config.get("paper_slippage_bps", 5.0)
                                ),
                                expense_source=expense_source,
                            )
                            print(
                                f"PAPER ENTRY: {winner.symbol} score={winner.score:.1f}",
                                flush=True,
                            )
                else:
                    print(f"LIVE ENTRY: {winner.symbol} score={winner.score:.1f}")
                    try:
                        actual_balance = exchange.usdt_free_balance()
                    except Exception as exc:
                        runtime.update_status(
                            "error",
                            "live",
                            "entry blocked",
                            f"Balance verification failed: {redact_sensitive_text(exc)}",
                        )
                        runtime.set_status("paused")
                        continue
                    if controlled_live_test:
                        if controlled is None:
                            runtime.set_status("paused")
                            continue
                        authorization_token = os.getenv(
                            "CONTROLLED_LIVE_AUTH_TOKEN",
                            "",
                        ).strip()
                        try:
                            fee_info = exchange.exchange.fetch_trading_fee(
                                winner.symbol
                            )
                            account_fee = fee_info.get("taker")
                        except Exception:
                            account_fee = None
                        controlled_sizing_options = {
                            "safety_reserve": float(
                                config.get(
                                    "controlled_live_safety_reserve_usdt",
                                    0.10,
                                )
                            ),
                            "slippage_bps": float(
                                config.get(
                                    "controlled_live_slippage_bps",
                                    config.get("paper_slippage_bps", 5.0),
                                )
                            ),
                            "max_margin": float(
                                config.get(
                                    "controlled_live_max_margin_usdt",
                                    2.0,
                                )
                            ),
                        }
                        if account_fee is not None:
                            controlled_sizing_options["taker_fee"] = float(account_fee)
                        try:
                            controlled_estimate = exchange.estimate_short_size(
                                winner.symbol,
                                actual_balance,
                                5,
                                **controlled_sizing_options,
                            )
                            position_mode_result = (
                                exchange.exchange.fetch_position_mode(winner.symbol)
                            )
                            position_mode_verified = (
                                isinstance(position_mode_result, dict)
                                and position_mode_result.get("hedged") is False
                            )
                            margin_result = exchange.exchange.fetch_margin_mode(
                                winner.symbol
                            )
                            margin_mode_verified = str(
                                margin_result.get("marginMode") or ""
                            ).lower() in {"isolated", "isolatedmargin"}
                            leverage_result = exchange.exchange.fetch_leverage(
                                winner.symbol
                            )
                            leverage_verified = float(
                                leverage_result.get("shortLeverage") or 0
                            ) == 5.0
                        except Exception as exc:
                            runtime.update_status(
                                "paused",
                                "controlled_live_test",
                                "entry blocked",
                                f"Read-only controlled preflight failed: {type(exc).__name__}",
                            )
                            continue
                        can_open, controlled_reason = controlled.can_open(
                            authorization_token,
                            actual_balance,
                            position_sync_verified=True,
                            emergency_stop_supported=False,
                            trailing_stop_supported=False,
                            margin_mode_verified=margin_mode_verified,
                            leverage_verified=leverage_verified,
                            order_precision_verified=(
                                controlled_estimate["amount_precision"] is not None
                                and controlled_estimate["price_precision"] is not None
                            ),
                            futures_permissions_verified=(
                                controlled_verification.get("futures_permissions")
                                is True
                            ),
                            withdrawal_disabled=(
                                controlled_verification.get("withdrawal_disabled")
                                is True
                            ),
                            position_mode_verified=position_mode_verified,
                            fee_rate_verified=account_fee is not None,
                            order_affordable=(
                                account_fee is not None
                                and controlled_estimate["meets_minimums"]
                                and controlled_estimate["within_budget"]
                                and controlled_estimate["within_margin_limit"]
                            ),
                            allocated_margin=controlled_estimate["initial_margin"],
                            max_margin=float(
                                config.get(
                                    "controlled_live_max_margin_usdt",
                                    2.0,
                                )
                            ),
                        )
                        if not can_open:
                            runtime.update_status(
                                "paused",
                                "controlled_live_test",
                                "entry blocked",
                                controlled_reason,
                            )
                            continue
                        margin = float(controlled_estimate["initial_margin"])
                    margin = min(
                        margin,
                        actual_balance,
                        float(config["maximum_active_capital"]),
                    )
                    if margin < 1.0:
                        runtime.update_status(
                            "paused",
                            "live",
                            "entry blocked",
                            "Insufficient USDT balance or minimum capital",
                        )
                        continue
                    if controlled_live_test:
                        if controlled is not None:
                            controlled.mark_opening_used()
                        live_broker.open_short(
                            winner.symbol,
                            actual_balance,
                            float(config["emergency_stop_gross_roi_pct"]),
                            sizing_options=controlled_sizing_options,
                        )
                    else:
                        live_broker.open_short(
                            winner.symbol,
                            margin,
                            float(config["emergency_stop_gross_roi_pct"]),
                        )
                if not paper or position:
                    runtime.update_status(
                        "running",
                        "paper" if paper else "live",
                        f"{winner.symbol} score {winner.score:.1f}",
                        "",
                    )
            else:
                print("SCANNING FOR OPPORTUNITIES", flush=True)
                rejected = "; ".join(
                    reason_text
                    for candidate in candidates
                    for reason_text in candidate.rejection_reasons
                )
                if not qualified:
                    rejected = (rejected + "; " if rejected else "") + no_trade_reason
                runtime.update_status(
                    "running",
                    "paper" if paper else "live",
                    "SCANNING FOR OPPORTUNITIES",
                    rejected,
                )
            wait_for_next_scan(
                runtime,
                scan_started_clock,
                int(config["scan_interval_seconds"]),
            )
    except Exception as exc:
        safe_error = redact_sensitive_text(exc)
        runtime.log_execution_error(f"Paper engine failed: {safe_error}")
        runtime.set_status("error")
        runtime.update_status(
            "error",
            "paper" if paper else "live",
            "Engine stopped after an unhandled error",
            safe_error,
        )
        raise
    finally:
        if research_suite is not None:
            research_suite.close()
        if forward_paper is not None:
            forward_paper.request_shutdown_when_flat()
            forward_paper.join(timeout=5)
        if plus5_forward_paper is not None:
            plus5_forward_paper.request_shutdown_when_flat()
            plus5_forward_paper.join(timeout=5)
        if high_frequency_paper is not None:
            high_frequency_paper.request_shutdown_when_flat()
            high_frequency_paper.join(timeout=5)
        if shadow_paper is not None:
            shadow_paper.request_shutdown_when_flat()
            shadow_paper.join(timeout=5)
        if aggressive_paper is not None:
            aggressive_paper.request_shutdown_when_flat()
            aggressive_paper.join(timeout=5)
        if paper_monitor is not None:
            paper_monitor.request_shutdown_when_flat()
            if not broker.get_position():
                paper_monitor.stop_event.set()
            if monitor_thread is not None:
                monitor_thread.join(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--paper",
        action="store_true",
        default=False,
        help="run in paper-trading mode (default)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="enable live trading only after explicit environment activation",
    )
    parser.add_argument(
        "--testnet",
        action="store_true",
        help="use exchange sandbox/testnet if supported",
    )
    parser.add_argument(
        "--controlled-live-test",
        action="store_true",
        help="disable normal live trading and require one-time controlled authorization",
    )
    args = parser.parse_args()
    if args.controlled_live_test:
        run(paper=False, testnet=False, controlled_live_test=True)
    elif args.live:
        run(paper=False, testnet=args.testnet)
    else:
        run(paper=True, testnet=args.testnet)
