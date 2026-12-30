from types import SimpleNamespace

from crypto_short_bot.market_pressure import (
    TIMEFRAMES,
    MarketPressureResearch,
    MarketPressureStore,
    analyze_order_book,
    analyze_timeframe,
    assess_market,
    _chronological_holdout,
    calculate_taker_pressure,
    completed_candles,
    summarize_outcomes,
)


def make_candles(count=60):
    rows = []
    timestamp = 1_800_000_000_000
    for index in range(count):
        close = 200.0 - index
        rows.append(
            [
                timestamp + index * TIMEFRAMES["5m"],
                close + 0.5,
                close + 1.0,
                close - 1.0,
                close,
                300.0 if index == count - 1 else 100.0,
            ]
        )
    return rows


class FakeHistoricalExchange:
    def __init__(self, candles, symbol="TEST/USDT:USDT"):
        self.candles = candles
        self.markets = {symbol: {"active": True}}
        self.exchange = SimpleNamespace(
            has={"fetchOHLCV": True},
            markets=self.markets,
            fetch_ohlcv=self.fetch_ohlcv,
        )

    def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None):
        assert symbol in self.markets
        assert timeframe == "1m"
        return [
            row
            for row in self.candles
            if since is None or row[0] >= since
        ][:limit]

    def _request(self, method, *args, **kwargs):
        return method(*args, **kwargs)

    def load_markets(self):
        return self.markets


def test_completed_candles_exclude_unfinished_interval():
    candles = make_candles(4)
    now_ms = candles[-1][0] + TIMEFRAMES["5m"] - 1

    completed = completed_candles(candles, "5m", now_ms)

    assert len(completed) == 3


def test_completed_candles_reject_duplicates_and_incoherent_ohlcv():
    candles = make_candles(4)
    duplicate = candles[1].copy()
    invalid_ohlc = candles[2].copy()
    invalid_ohlc[2] = invalid_ohlc[1] - 1
    negative_volume = candles[3].copy()
    negative_volume[5] = -1

    completed = completed_candles(
        [candles[0], candles[1], duplicate, invalid_ohlc, negative_volume],
        "5m",
        candles[-1][0] + TIMEFRAMES["5m"],
    )

    assert [row[0] for row in completed] == [candles[0][0]]


def test_relative_volume_and_structure_use_completed_candles():
    data = analyze_timeframe(make_candles(), "5m")

    assert data["available"]
    assert data["rvol"] == 3.0
    assert data["volume_behavior"] == "HIGH VOLUME + FALLING PRICE"
    assert data["lower_highs"]
    assert data["lower_lows"]
    assert data["direction"] == "BEARISH"


def test_timeframe_analysis_is_unavailable_when_recent_candles_have_a_gap():
    candles = make_candles()
    del candles[-8]

    data = analyze_timeframe(candles, "5m")

    assert not data["available"]
    assert "non-contiguous" in data["reason"]


def test_taker_imbalance_uses_bingx_buyer_maker_aggressor_field():
    trades = [
        {
            "timestamp": 1_000,
            "price": 10,
            "amount": 10,
            "cost": 100,
            "info": {"isBuyerMaker": False},
        },
        {
            "timestamp": 150_000,
            "price": 10,
            "amount": 5,
            "cost": 50,
            "info": {"isBuyerMaker": True},
        },
        {
            "timestamp": 300_000,
            "price": 10,
            "amount": 1,
            "cost": 10,
            "info": {"isBuyerMaker": False},
        },
    ]

    result = calculate_taker_pressure(
        trades,
        window_start_ms=0,
        window_end_ms=300_000,
    )

    assert result["status"] == "KNOWN"
    assert result["buying_quote_volume"] == 100
    assert result["selling_quote_volume"] == 50
    assert result["imbalance"] == -1 / 3


def test_taker_imbalance_is_unknown_if_sample_does_not_cover_window_or_side():
    incomplete = calculate_taker_pressure(
        [
            {
                "timestamp": 150_000,
                "price": 10,
                "amount": 1,
                "cost": 10,
                "info": {"isBuyerMaker": True},
            }
        ],
        window_start_ms=0,
        window_end_ms=300_000,
    )
    no_aggressor = calculate_taker_pressure(
        [
            {
                "timestamp": 1_000,
                "price": 10,
                "amount": 1,
                "cost": 10,
                "info": {},
            },
            {
                "timestamp": 300_000,
                "price": 10,
                "amount": 1,
                "cost": 10,
                "info": {},
            },
        ],
        window_start_ms=0,
        window_end_ms=300_000,
    )

    assert incomplete["status"] == "UNKNOWN"
    assert incomplete["imbalance"] is None
    assert no_aggressor["status"] == "UNKNOWN"
    assert no_aggressor["selling_quote_volume"] is None


def test_order_book_reports_spread_depth_and_imbalance():
    result = analyze_order_book(
        {
            "timestamp": 100_000,
            "bids": [[99.9, 10], [99.0, 100]],
            "asks": [[100.1, 5], [101.0, 100]],
        },
        now_ms=110_000,
        reference_price=100.0,
    )

    assert result["available"]
    assert round(result["spread_bps"], 4) == 20.0
    assert result["bid_depth_quote_0_5pct"] == 999.0
    assert result["ask_depth_quote_0_5pct"] == 500.5
    assert result["book_imbalance"] > 0


def test_assessment_requires_full_taker_pressure_for_bearish_label():
    bearish = {
        "available": True,
        "direction": "BEARISH",
        "volume_behavior": "HIGH VOLUME + FALLING PRICE",
        "lower_highs": True,
        "lower_lows": True,
        "support_breakdown": False,
        "failed_support_recovery": False,
        "potential_bullish_reversal": False,
    }
    timeframe_data = {
        "5m": bearish,
        "15m": bearish,
        "1h": bearish,
        "4h": bearish,
    }
    order_book = {
        "available": True,
        "spread_bps": 5.0,
        "bid_depth_quote_0_5pct": 1000.0,
        "ask_depth_quote_0_5pct": 900.0,
    }
    known_pressure = {"status": "KNOWN", "imbalance": 0.2}
    unknown_pressure = {"status": "UNKNOWN", "imbalance": None}

    confirmed = assess_market(
        ticker={"last": 100},
        ticker_timestamp_ms=100,
        timeframe_data=timeframe_data,
        order_book=order_book,
        pressure=known_pressure,
        btc_direction="BEARISH",
    )
    unknown = assess_market(
        ticker={"last": 100},
        ticker_timestamp_ms=100,
        timeframe_data=timeframe_data,
        order_book=order_book,
        pressure=unknown_pressure,
        btc_direction="BEARISH",
    )

    assert confirmed["assessment"] == "BEARISH PRESSURE OBSERVED"
    assert unknown["assessment"] == "MIXED CONDITIONS"


def test_high_rvol_hypothesis_freeze_is_append_only(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    config = {"exchange": "bingx", "paper_taker_fee_rate": 0.0005,
              "paper_slippage_bps": 5.0, "minimum_entry_score": 75}

    first = store.freeze_research_hypothesis(config)
    second = store.freeze_research_hypothesis(
        {**config, "paper_slippage_bps": 1.0}
    )

    assert first["frozen_at_ms"] == second["frozen_at_ms"]
    assert first["config_hash"] == second["config_hash"]
    assert first["definition"]["required_label"] == "HIGH VOLUME + FALLING PRICE"
    assert len(first["config_hash"]) == 64
    store.connection.close()


def test_qualifying_signal_is_only_recorded_after_freeze(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    freeze = store.freeze_research_hypothesis({})
    payload = {
        "timeframes": {
            "5m": {"rvol": 2.0, "volume_behavior": "HIGH VOLUME + FALLING PRICE"}
        }
    }

    pre_id = store.record_observation(
        cycle_at_ms=freeze["frozen_at_ms"] - 300_000,
        observed_at_ms=freeze["frozen_at_ms"] - 300_000,
        symbol="PRE/USDT:USDT",
        price=100,
        assessment="MIXED CONDITIONS",
        research_eligible=True,
        btc_regime="MIXED",
        top_loser_score=None,
        estimated_cost_bps=20,
        payload=payload,
        top_loser_signal=False,
    )
    post_id = store.record_observation(
        cycle_at_ms=freeze["frozen_at_ms"] + 300_000,
        observed_at_ms=freeze["frozen_at_ms"] + 300_000,
        symbol="POST/USDT:USDT",
        price=100,
        assessment="MIXED CONDITIONS",
        research_eligible=True,
        btc_regime="MIXED",
        top_loser_score=None,
        estimated_cost_bps=20,
        payload=payload,
        top_loser_signal=False,
    )

    assert store.connection.execute(
        "SELECT COUNT(*) FROM pressure_signals "
        "WHERE source='HIGH_RVOL_FALLING_5M'"
    ).fetchone()[0] == 1
    assert store.connection.execute(
        "SELECT COUNT(*) FROM pressure_signals "
        "WHERE observation_id=? AND source='HIGH_RVOL_FALLING_5M'",
        (pre_id,),
    ).fetchone()[0] == 0
    assert store.connection.execute(
        "SELECT COUNT(*) FROM pressure_signals "
        "WHERE observation_id=? AND source='HIGH_RVOL_FALLING_5M'",
        (post_id,),
    ).fetchone()[0] == 1
    store.connection.close()


def test_store_persists_observations_signals_and_forward_outcomes(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    observation_id = store.record_observation(
        cycle_at_ms=300_000,
        observed_at_ms=300_000,
        symbol="TEST/USDT:USDT",
        price=100.0,
        assessment="BEARISH PRESSURE OBSERVED",
        research_eligible=True,
        btc_regime="BEARISH",
        top_loser_score=80.0,
        estimated_cost_bps=20.0,
        payload={"market_direction": "BEARISH"},
        top_loser_signal=True,
    )
    store.record_price_sample("TEST/USDT:USDT", 600_000, 99.0, 98.9, 99.1)
    store.complete_outcome(
        observation_id=observation_id,
        horizon_minutes=5,
        measured_at_ms=600_000,
        measured_price=99.0,
        asset_return=-0.01,
        max_favorable_pct=1.1,
        max_adverse_pct=0.2,
    )

    report = store.outcome_report()

    assert report["observations"] == 1
    assert {row["source"] for row in report["signal_counts"]} == {
        "PRESSURE",
        "TOP LOSERS",
    }
    assert store.first_price_after("TEST/USDT:USDT", 600_000)["price"] == 99.0
    store.connection.close()


def test_existing_top_losers_candidates_are_prioritized_without_looser_thresholds(
    tmp_path,
):
    store = MarketPressureStore(tmp_path / "pressure.db")
    research = MarketPressureResearch(
        {"minimum_entry_score": 75},
        FakeHistoricalExchange([]),
        store=store,
    )
    research._read_recent_top_losers = lambda: [
        {"symbol": "LOW/USDT:USDT", "score": 74, "reasons": []},
        {"symbol": "QUALIFIED/USDT:USDT", "score": 75, "reasons": []},
        {
            "symbol": "REJECTED/USDT:USDT",
            "score": 90,
            "reasons": ["existing scanner rejection"],
        },
    ]
    markets = {
        symbol: {
            "active": True,
            "swap": True,
            "linear": True,
            "quote": "USDT",
        }
        for symbol in (
            "LOW/USDT:USDT",
            "QUALIFIED/USDT:USDT",
            "REJECTED/USDT:USDT",
            "BTC/USDT:USDT",
        )
    }

    selected, _ = research._select_symbols(markets)

    assert selected[0]["symbol"] == "QUALIFIED/USDT:USDT"
    assert [item["symbol"] for item in selected[:3]] == [
        "QUALIFIED/USDT:USDT",
        "LOW/USDT:USDT",
        "REJECTED/USDT:USDT",
    ]
    store.connection.close()


def test_collector_records_top_loser_only_at_existing_score_and_rejection_rules(
    tmp_path,
):
    store = MarketPressureStore(tmp_path / "pressure.db")
    exchange = FakeHistoricalExchange([], symbol="QUALIFIED/USDT:USDT")
    exchange.exchange.markets.update(
        {
            symbol: {"active": True, "taker": 0.0005}
            for symbol in (
                "LOW/USDT:USDT",
                "REJECTED/USDT:USDT",
            )
        }
    )
    research = MarketPressureResearch(
        {"minimum_entry_score": 75},
        exchange,
        store=store,
    )
    observed_at_ms = 1_800_000_000_000
    research._fetch_ticker = lambda _: (
        {
            "timestamp": observed_at_ms,
            "last": 100,
            "bid": 99.9,
            "ask": 100.1,
            "percentage": -2,
        },
        None,
    )
    research._fetch_candles = lambda *_: (
        [],
        {"available": False, "direction": "UNKNOWN", "reason": "fixture"},
        "fixture market data unavailable",
    )
    research._fetch_public_endpoint = lambda method, *_args, **_kwargs: (
        ([], None) if method == "fetch_trades" else ({}, None)
    )

    for symbol, score, reasons in (
        ("QUALIFIED/USDT:USDT", 75, []),
        ("LOW/USDT:USDT", 74, []),
        ("REJECTED/USDT:USDT", 100, ["existing scanner rejection"]),
    ):
        research._collect_market(
            {"symbol": symbol, "score": score, "reasons": reasons},
            now_ms=observed_at_ms,
            cycle_at_ms=observed_at_ms,
            btc_direction="UNKNOWN",
        )

    recorded = store.connection.execute(
        "SELECT m.symbol,s.source FROM pressure_signals s "
        "JOIN market_observations m ON m.id=s.observation_id "
        "WHERE s.source='TOP LOSERS' ORDER BY m.symbol"
    ).fetchall()
    assert recorded == [("QUALIFIED/USDT:USDT", "TOP LOSERS")]
    store.connection.close()


def test_pending_outcome_symbols_remain_sampled_after_scanner_rotation(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    store.record_observation(
        cycle_at_ms=300_000,
        observed_at_ms=300_000,
        symbol="ROTATED/USDT:USDT",
        price=100,
        assessment="MIXED CONDITIONS",
        research_eligible=True,
        btc_regime="MIXED",
        top_loser_score=50,
        estimated_cost_bps=20,
        payload={},
        top_loser_signal=False,
    )

    assert store.pending_outcome_symbols(360_000) == []
    assert store.pending_outcome_symbols(480_000) == ["ROTATED/USDT:USDT"]
    assert store.pending_outcome_symbols(300_000 + 240 * 60_000 + 180_001) == []
    store.connection.close()


def test_future_horizons_remain_pending_until_their_evaluation_time(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    observation_ms = 1_800_000_000_000
    observation_id = store.record_observation(
        cycle_at_ms=observation_ms,
        observed_at_ms=observation_ms,
        symbol="TEST/USDT:USDT",
        price=100,
        assessment="MIXED CONDITIONS",
        research_eligible=True,
        btc_regime="MIXED",
        top_loser_score=80,
        estimated_cost_bps=20,
        payload={"top_loser_signal": True},
        top_loser_signal=True,
    )

    pending = store.pending_outcomes(observation_ms + 5 * 60_000)

    assert [row["horizon_minutes"] for row in pending] == [5]
    for horizon in (15, 30, 60, 240):
        status = store.connection.execute(
            "SELECT status FROM market_outcomes "
            "WHERE observation_id=? AND horizon_minutes=?",
            (observation_id, horizon),
        ).fetchone()[0]
        assert status == "PENDING"
    store.connection.close()


def test_price_sampling_continues_for_due_symbols_without_scan_symbols(
    tmp_path, monkeypatch
):
    store = MarketPressureStore(tmp_path / "pressure.db")
    symbol = "ROTATED/USDT:USDT"
    observation_id = store.record_observation(
        cycle_at_ms=0,
        observed_at_ms=0,
        symbol=symbol,
        price=100,
        assessment="MIXED CONDITIONS",
        research_eligible=True,
        btc_regime="MIXED",
        top_loser_score=50,
        estimated_cost_bps=20,
        payload={},
        top_loser_signal=False,
    )
    research = MarketPressureResearch(
        {},
        FakeHistoricalExchange([]),
        store=store,
    )
    research._fetch_ticker = lambda _: (
        {"timestamp": 300_000, "last": 99, "bid": 98.9, "ask": 99.1},
        None,
    )
    research._process_due_outcomes = lambda _: None
    monkeypatch.setattr("crypto_short_bot.market_pressure.time.time", lambda: 300)

    result = research.collect_price_samples()

    assert result["price_samples"] == 1
    assert store.first_price_after(symbol, 300_000)["price"] == 99
    assert store.pending_outcomes(300_000)[0]["observation_id"] == observation_id
    store.connection.close()


def test_missed_outcome_recovers_from_real_minute_candle_and_keeps_signal_time(
    tmp_path,
):
    store = MarketPressureStore(tmp_path / "pressure.db")
    symbol = "TEST/USDT:USDT"
    signal_ms = 1_800_000_000_000 // 60_000 * 60_000
    observation_id = store.record_observation(
        cycle_at_ms=signal_ms,
        observed_at_ms=signal_ms,
        symbol=symbol,
        price=100,
        assessment="MIXED CONDITIONS",
        research_eligible=True,
        btc_regime="MIXED",
        top_loser_score=50,
        estimated_cost_bps=20,
        payload={},
        top_loser_signal=False,
    )
    store.mark_outcome_missed(observation_id, 5)
    minute_candles = [
        [
            signal_ms + index * 60_000,
            100 - index,
            102 - index,
            99 - index,
            100 - index,
            10,
        ]
        for index in range(8)
    ]
    research = MarketPressureResearch(
        {},
        FakeHistoricalExchange(minute_candles),
        store=store,
    )

    result = research.recover_missed_outcomes(signal_ms + 10 * 60_000)

    row = store.connection.execute(
        "SELECT status,measured_at_ms,measured_price,asset_return,"
        "max_favorable_pct,max_adverse_pct,measurement_source,outcome_quality,"
        "miss_cause,recovered_at FROM market_outcomes "
        "WHERE observation_id=? AND horizon_minutes=5",
        (observation_id,),
    ).fetchone()
    observation_time = store.connection.execute(
        "SELECT observed_at_ms FROM market_observations WHERE id=?",
        (observation_id,),
    ).fetchone()[0]

    assert result == {"attempted": 1, "recovered": 1, "failed": 0, "remaining": 0}
    assert observation_time == signal_ms
    assert row[0] == "COMPLETE"
    assert row[1] == signal_ms + 5 * 60_000
    assert row[2] == 96
    assert abs(row[3] + 0.04) < 1e-12
    assert row[4] == 5
    assert row[5] == 2
    assert row[6] == "BingX 1m OHLCV close"
    assert row[7] == "COMPLETE 1M OHLCV COVERAGE"
    assert row[8] == "COLLECTOR INTERRUPTION"
    assert row[9]
    store.connection.close()


def test_historical_recovery_paginates_partial_candle_pages(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    signal_ms = 1_800_000_000_000 // 60_000 * 60_000
    candles = [
        [
            signal_ms + index * 60_000,
            100,
            101,
            99,
            100,
            10,
        ]
        for index in range(1_200)
    ]
    research = MarketPressureResearch(
        {},
        FakeHistoricalExchange(candles),
        store=store,
    )

    rows, error, invalid_timestamps = research._fetch_historical_1m_candles(
        "TEST/USDT:USDT",
        signal_ms,
        signal_ms + 1_199 * 60_000,
        signal_ms + 1_200 * 60_000,
    )

    assert error is None
    assert invalid_timestamps is False
    assert len(rows) == 1_200
    assert rows[-1][0] == signal_ms + 1_199 * 60_000
    store.connection.close()


def test_unavailable_horizon_candle_is_classified_not_fabricated(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    signal_ms = 1_800_000_000_000 // 60_000 * 60_000
    observation_id = store.record_observation(
        cycle_at_ms=signal_ms,
        observed_at_ms=signal_ms,
        symbol="TEST/USDT:USDT",
        price=100,
        assessment="MIXED CONDITIONS",
        research_eligible=True,
        btc_regime="MIXED",
        top_loser_score=50,
        estimated_cost_bps=20,
        payload={},
        top_loser_signal=False,
    )
    store.mark_outcome_missed(observation_id, 5)
    research = MarketPressureResearch(
        {},
        FakeHistoricalExchange([]),
        store=store,
    )

    result = research.recover_missed_outcomes(signal_ms + 10 * 60_000)
    row = store.connection.execute(
        "SELECT status,measured_price,miss_cause,recovery_cause,recovery_error "
        "FROM market_outcomes WHERE observation_id=? AND horizon_minutes=5",
        (observation_id,),
    ).fetchone()

    assert result == {"attempted": 1, "recovered": 0, "failed": 1, "remaining": 1}
    assert row[0] == "MISSED"
    assert row[1] is None
    assert row[2] == "COLLECTOR INTERRUPTION"
    assert row[3] == "MISSING CANDLE"
    assert "No completed BingX 1m candle close" in row[4]
    store.connection.close()


def test_price_refresh_does_not_hide_partial_full_snapshot_errors(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    store.update_worker_state(
        state="STALE DATA",
        error="TEST/USDT:USDT 15m candles: OperationFailed",
        full_snapshot=True,
        full_state="STALE DATA",
        full_error="TEST/USDT:USDT 15m candles: OperationFailed",
        price_refresh=True,
    )
    store.update_worker_state(state="CONNECTED", price_refresh=True)

    research = MarketPressureResearch(
        {},
        SimpleNamespace(exchange=SimpleNamespace(has={})),
        store=store,
    )
    research._thread = SimpleNamespace(is_alive=lambda: True)
    status = research.status()

    assert status["state"] == "STALE DATA"
    assert status["last_full_state"] == "STALE DATA"
    assert "15m candles" in status["last_full_error"]
    store.connection.close()


def test_worker_status_marks_old_price_refresh_stale(tmp_path):
    store = MarketPressureStore(tmp_path / "pressure.db")
    store.update_worker_state(
        state="CONNECTED",
        full_snapshot=True,
        full_state="CONNECTED",
        full_error="",
        price_refresh=True,
    )
    store.connection.execute(
        "UPDATE pressure_worker_state SET last_price_refresh="
        "datetime('now','-5 minutes')"
    )
    store.connection.commit()

    research = MarketPressureResearch(
        {},
        SimpleNamespace(exchange=SimpleNamespace(has={})),
        store=store,
    )
    research._thread = SimpleNamespace(is_alive=lambda: True)

    assert research.status()["state"] == "STALE DATA"
    store.connection.close()


def test_overlapping_outcomes_are_excluded_from_primary_count():
    rows = [
        {
            "symbol": "TEST/USDT:USDT",
            "observed_at_ms": 0,
            "status": "COMPLETE",
            "asset_return": -0.01,
            "max_favorable_pct": 1.0,
            "max_adverse_pct": 0.5,
            "estimated_cost_bps": 20,
        },
        {
            "symbol": "TEST/USDT:USDT",
            "observed_at_ms": 60_000,
            "status": "COMPLETE",
            "asset_return": 0.01,
            "max_favorable_pct": 0.5,
            "max_adverse_pct": 1.0,
            "estimated_cost_bps": 20,
        },
    ]

    result = summarize_outcomes(rows, horizon_minutes=5)

    assert result["count"] == 2
    assert result["non_overlapping_count"] == 1


def test_chronological_holdout_uses_later_non_overlapping_observations():
    rows = [
        {
            "symbol": "TEST/USDT:USDT",
            "observed_at_ms": index * 300_000,
            "status": "COMPLETE",
            "asset_return": -0.001 if index % 2 else 0.001,
            "max_favorable_pct": 0.1,
            "max_adverse_pct": 0.1,
            "estimated_cost_bps": 20,
        }
        for index in range(10)
    ]

    result = _chronological_holdout(rows, horizon_minutes=5)

    assert result["cutoff_at_ms"] == 7 * 300_000
    assert result["training"]["count"] == 7
    assert result["holdout_non_overlapping_count"] == 3
    assert result["holdout"]["count"] == 3
