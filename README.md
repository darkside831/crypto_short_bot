# Crypto Perpetual Short Bot

A configurable paper-trading-first crypto perpetual short scanner. The live entry path is disabled unless `live_trading_enabled=true` is set in `config.json`.

## Start

Create and install the project environment once:

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Then double-click `start_windows.bat`. It checks for a working dashboard,
selects the project `.venv` or an installed Python 3, verifies Streamlit, and
waits for the localhost health endpoint before opening the dashboard. Startup
errors remain visible in the dashboard console. If dependencies are missing,
the launcher prints the install command. Use the dashboard **Start** button to
launch the single-instance paper engine; the dashboard and engine remain
separate processes. The launcher does not install dependencies or start an
engine directly.

```powershell
cd "C:\New folder\crypto_short_bot"
.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1
```

Set `CCXT_API_KEY` and `CCXT_API_SECRET` for BingX Mainnet account access, or
enter them in the masked dashboard form. Dashboard-entered values stay in
process memory and are not written to disk. Create the API key with read and
perpetual-futures trading permissions only; withdrawals must remain disabled.

## Safety

- Short-only positions
- Paper trading is the default
- Maximum active capital is $10
- Real trading remains limited to one simultaneous position
- 5x leverage and isolated margin
- 75-point default entry threshold
- Paper positions use a 5% gross-ROI emergency stop. Exchange-side stop
  acceptance and reduce-only behavior have not been verified with live orders.
- The trailing stop activates at 5% gross ROI with a 0.6% underlying-price distance
- Trailing and protective exits are not moved upward

## Dashboard controls

- **Start**: launches the single-instance paper engine, or resumes scanning
  when its live process is paused or protecting open paper positions.
- **Pause**: stops scanning and new entries.
- **Stop**: stops scanning and new entries. The process remains alive to
  monitor open main-account and experimental paper positions until they are
  flat; Start resumes scanning without creating a duplicate process.

Controls are stored in SQLite. The engine and Streamlit dashboard can be started separately and communicate through `crypto_short_bot.db`.
The dashboard checks the operating-system process against the persisted engine
heartbeat. If no process exists and the heartbeat is stale, it marks the engine
stopped without changing risk state, trade history, or positions. Risk lockouts
block executable entries but do not prevent successful market scans or
research-only signal recording.

Operational SQLite connections use WAL mode, a 30-second busy timeout, and
thread-safe access for shared paper-broker state. If a symbol is confirmed
missing from a freshly fetched BingX market list, its paper position is moved
to an audit record with the last saved mark; it is not counted as a completed
trade and no P&L or costs are invented. This releases the paper position
without changing balance or risk history. Cached market metadata alone is not
accepted as confirmation that a symbol is unavailable.

Paper position stops are checked by a dedicated monitor thread at the configured
`position_monitor_interval_seconds`, independently of the market scan interval.
The stop trigger is persisted before simulated execution. A configurable
`paper_execution_delay_seconds` is followed by a fresh observed market price;
the trade is recorded at that observed price, not the stop trigger price.

Paper fees, slippage, and funding are estimates, not guaranteed fills or exact
exchange charges. Fee rates use public market metadata when available and
otherwise use `paper_taker_fee_rate`. `paper_slippage_bps` is applied per side.
Funding uses available public funding-rate history; when it cannot be estimated,
the dashboard marks total expenses as incomplete and shows its source. Legacy
trades remain intact, and missing historical expense or entry data is left
unknown rather than fabricated.
The main account's Profit Factor is calculated from recorded net trade P&L;
`gross_profit_factor` remains available separately for gross-result analysis.

Daily realized P/L, the loss streak, and the 30-minute three-loss pause are
reconstructed from completed trade history and persisted risk events. If the
history cannot be safely reconciled, new entries fail closed while existing
paper positions continue to be monitored. Risk lockouts block entries without
stopping paper scanning; the three-loss cooldown expires automatically.

## Strategy research and forward paper test

The dashboard's **Run BingX Historical Comparison** action downloads completed
15-minute BingX swap candles and public funding-rate history. It compares four
variants on the same candles and assumptions:

- A: Top Losers with the +5% gross-ROI trailing activation, 0.6% price trail,
  and emergency stop.
- B: Top Losers with configurable fixed +10% gross-ROI take profit and -5%
  gross-ROI stop.
- C: Bearish Continuation with the trailing exit.
- D: Bearish Continuation with the fixed TP/SL exit.

The report uses a chronological 70/30 training/out-of-sample split and
higher-fee/worse-slippage sensitivity. All variants share the same simulated
5x leverage, fees, funding, slippage, daily loss limit, loss pause, up-to-10
position cap, 8%-per-position margin cap, 80%-portfolio margin cap, and
40%-correlated-cluster margin cap. The fixed-exit defaults are comparison
baselines, not optimized or recommended trading settings. No variant is
automatically selected or activated.

If BingX public endpoints are unavailable, **Run cached BingX backtest** uses
only previously saved exchange candles. The cache has no funding-rate history,
so funding is marked unknown, displayed P/L excludes that unavailable cost,
and cached-only results cannot pass the strategy-selection gate.

Market history is cached in `crypto_short_bot.db`; comparison summaries are
also persisted there. The universe is selected from currently listed,
liquid USDT perpetuals that have matching spot markets. BingX does not provide
a complete historical listing snapshot through this workflow, so delisted
markets are omitted and survivorship bias remains. Historical OHLCV does not
include bid/ask spread; the report explicitly discloses this limitation.

When the paper engine runs, all four variants generate signals from the same
completed-candle market scan. Each has independent virtual capital, persisted
risk state, trade history, portfolio, fee/funding/slippage accounting, and
protective exits. They can hold up to 10 symbols each, subject to position,
portfolio, and correlated-exposure caps. Exit monitoring runs independently
from scanner cycles and stores exit triggers before delayed execution at a
freshly observed price. These paper accounts never submit exchange orders and
do not alter the real bot's one-position limit or any exchange position.

A variant can be manually designated as a future controlled-live candidate
only after each variant has at least 30 out-of-sample trades and one variant
shows positive net P/L with statistically supported outperformance against
all others. That designation does not change live parameters or authorize an
order. A separate one-time authorization, account readiness, exchange-accepted
protective stops, and explicit controlled-live launch are still required.

### High-frequency paper experiment

The paper engine also runs a separate **High-Frequency Paper Experiment** by
default. It reuses the primary Top Losers entry filters and trailing/emergency
exits, but evaluates up to the 50 largest 24-hour perpetual losers per scan
instead of only the original top 10. Entry thresholds, leverage, fees, funding
handling, slippage, and loss protections are not relaxed.

The experiment starts with its own $8 virtual capital, allows at most 50
positions, limits aggregate margin to 80% of its active capital, and divides
the available 80% portfolio margin across the eligible qualified slots. Its positions,
risk state, and trades are stored separately in `high_frequency_paper.db`;
existing account balances and histories are not copied or pooled. Optional
local `config.json` settings are `high_frequency_paper_enabled`,
`high_frequency_starting_capital`, `high_frequency_max_positions`, and
`high_frequency_universe_size` (defaults: enabled, $8, 50, and 50).

The Strategies page reports signals, positions, costs, and outcomes, then
compares the original paper account and experiment only from the experiment's
start time. It also reports overlapping trade intervals and observed
high-correlation open-position snapshots; these are not independent evidence.
Exposure-adjusted P&L is descriptive (net realized P&L divided by average
deployed margin), not a standard risk-adjusted return. Unresolved funding and
incomplete costs are labeled separately. The experiment is paper-only and
never submits exchange orders; more trades do not imply better profitability.

### Optional experimental portfolios

The core paper engine starts A-D forward portfolios and the original paper
account only. High-frequency, A/B shadow, and E/F/G research portfolios remain
available but are disabled by default in `config.json`. Enable them explicitly
only when those independent observations are needed. The Market Research page
also keeps its live collector off until the user enables it.

### +5% net-ROI forward portfolio

The paper engine can run an isolated `+5% NET ROI` portfolio using the
backtest-selected 2x Bearish Continuation variant. It requires a bearish BTC
1-hour close below EMA-21 and a 15-minute RSI in the 38–65 band, then uses
fixed +6%/-6% gross-ROI exits with no trailing stop. Its positions, risk state,
and trade history are stored separately in `strategy_plus5_forward.db`;
`plus5_net_roi_forward` in `config.json` controls the experiment. Historical
funding rates are not present in the cached candle data, so backtest net
returns exclude funding.

### Aggressive paper experiment

An optional `AGGRESSIVE PAPER: TOP LOSERS + TRAILING` portfolio is available
with its own `8 USDT` starting capital and `aggressive_paper.db` history.
It uses the exact existing Top Losers trailing strategy and protections, but
starts at a frozen training-selected 65-point entry threshold instead of the
original 75-point threshold. The cached 70/30 training-window comparison found
that this threshold matched baseline acceptance in that short window; it did
not establish an edge or prove that forward trade frequency will increase.
The experiment does not relax liquidity, stale-candle, stop, margin, loss,
funding, or accounting safeguards. It is disabled or enabled only through
`aggressive_paper_enabled` and is not used to validate or promote the original
strategy.

### Independent A/B shadow paper portfolios

The forward paper engine also runs `A-SHADOW` and `B-SHADOW`, independent $8
paper portfolios that reuse the exact Strategy A and B entry and exit
implementations. They use separate databases, capital, positions, trades,
risk events, and saved-profit accounting. They do not copy original A/B
results or use them to escape unresolved-funding restrictions. Enable or
disable only the local paper experiment with `shadow_paper_enabled`; live
trading remains disabled.

### Independent paper research strategies E, F, and G

The paper engine also runs three independent $8-starting-capital portfolios
(using `starting_active_capital` from `config.json`). They persist to
`strategy_e_forward.db`, `strategy_f_forward.db`, and
`strategy_g_forward.db`; their balances, positions, loss limits, and trade
histories are not pooled with each other or the original account. The dedicated
research worker reads public BingX market data only and has no order-submission
path. It only opens new simulated positions while the main engine is running in
paper mode with a fresh heartbeat. Mainnet remains disabled.

- **E — volatility-adjusted trend:** BTC and ETH; completed 4h/6h EMA 20/50
  alignment and three-bar momentum; ATR-14 protective stop at 2 ATR; 0.5%
  account risk and 25% maximum notional; maximum 10 bps spread and $5 million
  24h quote volume. The primary exit is trend reversal or the stop; a 2-ATR
  trailing exit is reported as a comparison only.
- **F — BTC/ETH pairs:** synchronized completed 15m candles; 240-bar hedge
  window; entry/exit/stop z-scores of 2.0/0.5/3.5; hedge-ratio stability and an
  approximate residual ADF screen must pass. Both simulated legs have separate
  fees, spread, slippage, and funding accounting. A 25 bps-per-leg partial
  execution stress estimate is retained; the ADF statistic is a screening
  diagnostic, not proof of cointegration.
- **G — short-term mean reversion:** BTC, ETH, SOL, XRP, and SUI; genuine
  completed 5m candles plus completed 15m context; a three-bar move z-score of
  2.5–4.0, relative volume of 1.2–3.0, and a 1.5-ATR protective stop. The
  backtest does not synthesize 5m history from 15m candles; absent genuine
  5m coverage is reported as insufficient data.

The parameter definitions are frozen and each portfolio stores its
configuration hash. To rerun the chronological training/validation/untouched
test evaluation over cached genuine candles, run:

```powershell
python -m crypto_short_bot.research_backtest
```

The report is saved separately into each new portfolio database and shown on
the Strategies page beside actual forward-paper results. Historical costs
include configured fees, slippage, and a stated spread sensitivity; historical
funding is unavailable in the cached OHLCV and is explicitly marked unknown.
Insufficient samples, negative results, and missing data are not interpreted as
a profitable edge, and no research strategy is promoted automatically.

The dashboard's **Run cached SHORT cost/filter research** action separately
analyzes per-trade fees, slippage, funding availability, score, holding time,
excursions, and exit reason. It tests three standalone research filters against
the original Top Losers + trailing SHORT: score at least 10 points above the
configured minimum, a within-symbol training-period 25th-percentile OHLCV
volume screen, and estimated round-trip fees/slippage no greater than 25% of
trailing three-hour realized volatility. The 70/30 chronological split and
training-derived liquidity threshold are reused for the unseen period; higher
fee/slippage sensitivity is also shown. None of these filters changes live or
forward-paper entry behavior. Stored OHLCV contains no historical bid/ask or
order-book depth, so historical spread filtering cannot be tested. OHLCV volume
is treated only as a relative proxy, not verified quote turnover. Any apparent
out-of-sample improvement is exploratory, especially when funding is
unavailable, and is not proof of a profitable edge.

The **Fetch BingX history and evaluate frozen signals** action measures the
existing Top Losers and Bearish Continuation entries from the next candle open
over 15-minute, 30-minute, 1-hour, and 4-hour horizons. It downloads public
OHLCV for the previously reported market universe, preserves missing periods
as gaps, and saves each signal's forward return and favorable/adverse move.
Results include overlapping descriptive counts but use at most one signal per
market per four-hour window for the primary metrics, with a passive
four-hour market baseline grouped by BTC's prior 24-hour regime and a 50%/zero
no-skill reference. Paired intervals are signal-minus-baseline underlying
returns, so negative values favor SHORTs; these exploratory intervals are not
proof of a durable edge. The prior test-period boundaries and frozen parameters
are recorded in the report. An older, previously uncached archive is labeled
separately from the strictly later forward holdout; a short forward window is
reported as insufficient rather than treated as proof of skill. Historical
universe coverage, delisted-market omissions, and insufficient independent
time blocks remain explicit limitations. This research does not change
strategy settings, stop-losses, paper state, or live execution.

## Linux 24/7 paper research deployment

The Linux systemd worker and daily SQLite backup units, SSH snapshot sync, and
OCI setup/operations guide are in [deploy/linux/README.md](deploy/linux/README.md).
The worker is independent of Streamlit, uses public BingX data, persists all
seven paper portfolios and research databases on local durable storage, and
forces paper mode with live credentials removed. The dashboard can read
verified SSH-downloaded snapshots without starting another local collector or
paper engine. No cloud resources have been provisioned by this project.

## GitHub Actions scheduled research

An optional private-repository workflow collects public BingX market-pressure
research every 30 minutes and persists its dedicated SQLite database on a
separate `research-state` branch. It does not run the paper engine or submit
orders. Review the [GitHub Actions setup and allowance guide](deploy/github/README.md)
before publishing; this workspace has not been connected to a GitHub repository
or verified with a scheduled Actions run.

## Market pressure research — forward-only and read-only

Opening the dashboard starts a separate public-data collector. It samples up to
five current Top Losers markets plus BTC every five minutes and refreshes their
prices once per minute. It does not depend on paper-entry authorization, alter
paper portfolios, or submit orders. Observations and outcomes are persisted in
`market_pressure.db`; missing or stale required data prevents a pressure
assessment from becoming a research signal.

The collector uses BingX swap trades (`fetch_trades`), completed 5m/15m/1h/4h
OHLCV candles, current order-book depth, current open interest, and the current
funding rate. BingX's recent-trades response includes `isBuyerMaker`; seller
aggressor volume is counted when the buyer was maker, and buyer aggressor
volume when the buyer was taker. Volume imbalance is computed only if the
1000-trade response covers the complete prior five-minute interval. Otherwise
buying/selling pressure is explicitly `UNKNOWN`; candle volume is never used
as a substitute. Historical order books and a dependable historical
aggressor-flow series are not available in this collector.

RVOL is the latest completed candle's volume divided by the mean of the prior
20 completed candles of the same symbol and timeframe. Structure uses
completed candles only: adjacent five-candle swing windows, prior-20-candle
support/resistance, and a 50-candle moving-average direction check. The
unvalidated bearish research label requires bearish 1h and 4h direction,
15m/1h structure confirmation, high-RVOL falling 5m price, complete
seller-aggressor imbalance of at least 10%, acceptable spread/depth, and no
flagged reversal condition. These fixed rules are descriptive research
hypotheses, not trade recommendations or probabilities.

Forward outcomes use the first fresh ticker observation at or after 5m, 15m,
30m, 1h, and 4h, within a three-minute measurement delay; missed horizons are
excluded rather than filled with stale prices. Favorable/adverse excursions
combine observed price samples with fully completed 5m candle highs/lows.
Primary counts greedily exclude overlapping observations for each symbol.

Once a ticker measurement window is missed, the collector records the observed
sample-coverage cause and attempts recovery from genuine BingX 1m OHLCV. Recovery
uses the first completed candle close from the original target through its
existing three-minute tolerance; it preserves the original signal timestamp
and records the measurement source, candle-coverage quality, and recovery
result. Missing candles remain missing. The dashboard reports completeness by
horizon, original miss causes, and unresolved recovery causes. Historical
request-level errors were not retained: a no-sample window proves a sampling
gap but not its cause, and windows with other-symbol samples cannot distinguish
scanner rotation from a symbol-specific fetch failure. During forward
collection, symbols with outcomes due within two minutes are sampled alongside
the current scanner set, without polling every symbol whose outcome is hours
away.

The same stored observations also record a comparable **TOP LOSERS** signal
only when the existing scanner score meets its configured minimum, has no
existing rejection reasons, and has a valid observed price. Qualifying scanner
candidates are prioritized for research collection, but thresholds and
trading behavior are unchanged. Top Losers and pressure outcomes can therefore
be compared on common observations; counts are reported separately from
trading signals and simulated or live trades.

Displayed short-cost estimates include two taker fees, one observed spread, and
configured slippage on both sides; they exclude unknown future funding and
market impact beyond displayed depth. Historical pressure/backtest claims are
not possible from these forward-only trade and order-book observations.
All displayed assessments are explicitly **UNVALIDATED RESEARCH SIGNALS** and
do not change live or paper trading rules.

## Controlled live BingX mode — blocked until verified

Mainnet account verification uses `CCXT_API_KEY` and `CCXT_API_SECRET`; demo
credentials are not required. The dashboard makes read-only requests for futures
balance, positions, position mode, margin mode, leverage, trading fees, market
precision, and API-key permissions when BingX exposes those checks. Unknown
permission responses remain unverified.

Controlled live sizing is capped at $2 margin and includes configured fee,
slippage, and safety-reserve estimates. A one-time authorization is required.
Entry remains blocked until position synchronization, trading permissions,
withdrawal-disabled status, one-way mode, isolated margin, 5x leverage, order
minimums, affordability, emergency-stop acceptance, and native trailing-stop
acceptance are all verified. This project has not submitted a Mainnet order;
API method availability is not proof that BingX accepts protective orders.
Automatic live trading remains disabled.

The optional sandbox verifier is separate from Mainnet account verification and
is not required to use the dashboard or authenticate a Mainnet read-only check.

## Testing

```powershell
python -m pytest -q
```

The complete suite covers paper lifecycle and recovery, persistent risk lockouts,
delayed observed-price exits, expense estimates, mocked BingX order outcomes,
network timeout recovery, reconciliation, zero balance, and controlled-live authorization.

No live orders are submitted by this application. The CLI only runs paper mode by default, and `live_trading_enabled` remains disabled.

## Test classification

- **Simulated lifecycle tests:** Paper 5x positions, trailing movement, emergency stops, profit/loss, capital, pause, restart, and duplicate protection.
- **Mocked exchange tests:** Mock BingX acceptance, rejection, partial-fill, and reduce-only BUY close responses.
- **Public-market verification:** Real public BingX ticker, precision, minimum amount, minimum cost, and maker/taker fee data. This does not verify trading authentication or order execution.
- **Real exchange verification:** Read-only account fields are reported only after
  authenticated Mainnet responses. Protective-order execution remains unverified
  until BingX returns and the application reconciles accepted exchange orders.

## BingX entry-protection limitation

BingX/CCXT exposes attached `stopLoss` protection on swap market orders through the
`stopLoss.triggerPrice`, `triggerPriceType`, `type`, and `quantity` parameters. This can
be submitted in the same protected-entry request, but a live exchange response is still
required to prove that the stop was accepted and reduce-only.

Because the final fill price is only known after execution, an attached stop must initially
use a market-derived estimate. The bot must then synchronize the real position and open
orders, verify the attached stop, and replace or close if the exchange result cannot be
confirmed.

No post-fill-only entry is considered safe. If attached stop support is rejected or
unverified, the bot closes the SHORT immediately and disables further entry attempts.
#   c r y p t o - s h o r t - b o t  
 #   c r y p t o _ s h o r t _ b o t  
 