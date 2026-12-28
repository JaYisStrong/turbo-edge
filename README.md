# turbo-edge

Paper-only aggressive V2 15-minute crypto Up/Down trading bot for the five Polymarket
markets (`BTC`, `ETH`, `SOL`, `XRP`, `DOGE`), built on Python 3.12, SQLite (WAL),
public Binance/Gamma/Polymarket feeds, and a read-only Streamlit dashboard on port
`8502`.

## Safety & isolation

- **Strictly paper-only:** `TURBO_EDGE_PAPER_MODE=true` is enforced at startup. There
  is no live flag, no wallet/signing/private-key code, and no authenticated order API.
- **Isolated project:** owns its own directory, `.venv`, database (`data/turbo_edge.db`),
  logs (`logs/`), and port `8502` only. It never touches other project ports.
- **Single writer / single instance:** the bot process is the only DB writer and holds
  an exclusive non-blocking `fcntl` lock at `data/locks/bot.lock`. The dashboard opens
  SQLite read-only (`mode=ro`) and exposes no mutation controls.
- **Risk controls:** daily drawdown kill-switch latches at `total_equity <= anchor - $10`
  (`<= $30.00` from a `$40.00` start) and never auto-clears at UTC rollover; only
  `reset-killswitch` clears it and re-anchors at current equity while preserving active
  cooldowns. Four consecutive net-losing settlements trigger a 900s global cooldown, and
  a losing `streak_fade` settlement adds a 45-minute per-asset `streak_fade` cooldown.
- **Exposure limits:** max `8` concurrent positions globally, max `2` per asset (one
  `stage_early` + one `stage_lock`), fixed `5` shares per order; admission counts filled
  positions plus working/in-flight orders.
- **Schema V2:** `schema_meta.schema_version = "2"` with stage/strategy columns and
  deterministic IDs. V1 databases are rejected; cut over to a fresh DB.

## Setup

```bash
cd ~/projects/turbo-edge
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
cp .env.example .env  # optional local reference; values are read from the environment
```

Requires Python 3.12. Dependencies: `httpx`, `websockets`, `streamlit`, `plotly`;
dev: `pytest`, `pytest-cov`, `ruff`.

## Commands

```bash
# Initialize the V2 DB schema (idempotent; reads TURBO_EDGE_STARTING_EQUITY_USDC)
.venv/bin/python -m turbo_edge init-db --db data/turbo_edge.db

# Deterministic offline 24h replay (never touches the network; uses a simulation DB)
.venv/bin/python -m turbo_edge run --db data/sim.db --replay tests/fixtures/day_24h.jsonl --seed 42

# Live-paper bot (real clock, public feeds only)
.venv/bin/python -m turbo_edge run --db data/turbo_edge.db --seed 42

# Read-only dashboard (binds localhost:8502 only)
.venv/bin/python -m turbo_edge dashboard --db data/turbo_edge.db --port 8502

# Audited manual kill-switch reset (re-anchors to current equity, preserves cooldowns)
.venv/bin/python -m turbo_edge reset-killswitch --db data/turbo_edge.db --reason "reviewed drawdown"

# Read-only report (same core metrics as dashboard, including strategy and pace breakdown)
.venv/bin/python -m turbo_edge report --db data/turbo_edge.db --since-hours 24 --json
```

The `turbo-edge` console script is equivalent to `python -m turbo_edge`. Unknown
flags fail rather than degrade. `run --replay` requires `--db` (or `TURBO_EDGE_DB_PATH`)
and refuses the production `data/turbo_edge.db` path.

## Architecture

```
src/turbo_edge/
  config.py, clock.py, money.py, domain.py      # settings, paper guard, fixed-point math, enums
  db.py, ledger.py, risk.py                     # SQLite WAL repo, micro-USDC buckets, risk rules
  orderbook.py, latency.py, volatility.py       # pure book/queue math, seeded latency, sigma
  strategy.py                                   # V2 two-stage gates, priority, pace config
  discovery.py, feeds_binance.py, feeds_polymarket.py  # pure parsers + async feed clients
  engine.py                                     # event-driven execution/settlement/recovery
  replay.py                                     # compact 480-line fixture -> timestamped events
  analytics.py, dashboard.py                    # read-only metrics SQL + Streamlit UI
  live.py, cli.py                               # live-paper orchestration and CLI
```

Trading logic is pure and deterministic given market events, a seed, and SQLite. The
engine drives timers (`order_arrival`, `timeout`, `cancel_arrival`, `strike_fallback`,
`hard_cutoff`, `close_fallback`, `redeem`) through a heap; caller-applied market events
win same-timestamp ties over cancel arrivals.

### V2 strategy summary

Five assets × 96 aligned 15-minute windows/day × 2 independent stages = 960 playable
slots/day, targeting `>= 300` settled paper bets/24h (`13.5/hr`).

- **Stage 1 `stage_early` (elapsed 30–390s), priority 1 `streak_fade`:** last two
  completed 15m closes in the same direction, all three prior directed z values finite,
  `|z_3w| <= 3.2`, and no active per-asset `streak_fade` loss cooldown. Trades the
  reversion side with a 5-share GTC maker bid at
  `min(best_ask - tick, best_bid + tick)` within `[$0.35, $0.45]`, timeout `60s`.
- **Stage 1 `stage_early` (elapsed 30–390s), priority 2 `fair_value_maker`:** favored ask
  in `[$0.52, $0.75]`, spread `>= $0.02`, and
  `Decimal(str(p_model)) - (best_bid + tick) >= 0.035`. 5-share GTC maker bid at
  `best_bid + tick`, timeout `45s`. If `streak_fade` cancels/rejects unfilled,
  `fair_value_maker` may still attempt while no early fill exists.
- **Stage 2 `stage_lock` (elapsed 420–855s), independent `window_lock`:** favored side
  must match spot direction (`d * ln(mid / S0) > 0`), `z >= 1.10`, favored ask in
  `[$0.78, $0.95]`; 5-share FAK taker at `min(best_ask + tick, $0.95)`.
- **Adaptive pace controller:** active on a fresh DB while first 60 minutes or fewer than
  14 settlements, otherwise when trailing 3-hour settled pace is below `13.5/hr`. Boost
  relaxes fair-value edge `0.035 -> 0.020`, streak max bid `$0.45 -> $0.47`, lock `z
  1.10 -> 0.90`, and lock min ask `$0.78 -> $0.76`.

Fees: maker `0`; taker `shares * fee_rate * p * (1-p)` with BTC `5%` and others `1%`,
rounded half-up to 5 decimal USD. Fees are expensed at fill. Winning payouts wait a
`60–150s` redemption lag and pending redemption is never spendable.

The default 24h fixture (`tests/fixtures/day_24h.jsonl`) is a realistic mixed-outcome
V2 scenario set (480 windows, 398 fills/settlements, wins and losses in every strategy).

## Testing & quality

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest --cov=turbo_edge --cov-report=term-missing --cov-fail-under=85
.venv/bin/ruff check src tests
plutil -lint ops/launchd/com.jay.turbo-edge.bot.plist ops/launchd/com.jay.turbo-edge.ui.plist
```

All tests are offline and deterministic: no live sockets/HTTP, no wall-clock sleeps.

## launchd operations

Validate and install the two agents (`com.jay.turbo-edge.bot`, `com.jay.turbo-edge.ui`;
both `RunAtLoad=true`, `KeepAlive=true`):

```bash
plutil -lint ops/launchd/com.jay.turbo-edge.bot.plist ops/launchd/com.jay.turbo-edge.ui.plist
./ops/install_launchd.sh
launchctl print "gui/$(id -u)/com.jay.turbo-edge.bot"
open http://127.0.0.1:8502
```

`ops/install_launchd.sh` is the only script that writes to `~/Library/LaunchAgents`
(the explicit documented external write). `ops/uninstall_launchd.sh` removes only the
two turbo-edge agents.
