# turbo-edge

Paper-only aggressive 15-minute crypto Up/Down trading bot for the five Polymarket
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
  `reset-killswitch` clears it and re-anchors at current equity. Four consecutive
  net-losing settlements trigger a 900s cooldown.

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
# Initialize the DB schema (idempotent; reads TURBO_EDGE_STARTING_EQUITY_USDC)
.venv/bin/python -m turbo_edge init-db --db data/turbo_edge.db

# Deterministic offline 24h replay (never touches the network; uses a simulation DB)
.venv/bin/python -m turbo_edge run --db data/sim.db --replay tests/fixtures/day_24h.jsonl --seed 42

# Live-paper bot (real clock, public feeds only)
.venv/bin/python -m turbo_edge run --db data/turbo_edge.db --seed 42

# Read-only dashboard (binds localhost:8502 only)
.venv/bin/python -m turbo_edge dashboard --db data/turbo_edge.db --port 8502

# Audited manual kill-switch reset (re-anchors to current equity, preserves cooldown)
.venv/bin/python -m turbo_edge reset-killswitch --db data/turbo_edge.db --reason "reviewed drawdown"

# Read-only report (same core metrics as dashboard)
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
  strategy.py                                   # Phase A/B/C signal gates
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

### Strategy summary

- **Phase A (`early_impulse`, 60–270s):** `|r_spot| >= 0.10%` (BTC) / `0.14%` (others),
  spot direction matches favored side, favored ask in `[0.53, 0.64]`; maker limit
  `ask - 0.01`, 6 shares, 40s timeout, 45% retrace cancel.
- **Phase B (`mid_momentum`, 300–570s):** signed displacement `>= 0.18%` + aligned 60s
  micro-trend, favored ask in `[0.65, 0.79]`; spread `>= 0.02` rests maker at
  `bid + 0.01` (5 shares, 45s timeout); spread `0.01` taker only for non-BTC when
  `p_model - ask - fee_per_share > 0.025`.
- **Phase C (`window_lock_agg`, 600–825s):** favored ask in `[0.80, 0.93]`,
  `|ln(mid/S0)| > 1.25 * sigma_rem`; all-or-nothing taker limit `min(ask + 0.01, 0.93)`,
  5 shares.

Fees: maker `0`; taker `shares * fee_rate * p * (1-p)` with BTC `5%` and others `1%`,
rounded half-up to 5 decimal USD. Fees are expensed at fill.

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
