# SPEC.md — turbo-edge (Aggressive V2 15-Minute Crypto Paper Bot)

- **Status:** V2 implementation specification — two-stage window-slot engine
- **Workspace:** `/Users/johnpaulculala/projects/turbo-edge`
- **Runtime target:** macOS (Apple Silicon / MacBook Air M5), Python 3.12
- **Mode:** Strictly paper. No wallet signing, private keys, or authenticated order endpoints.
- **Isolation:** Own directory, `.venv`, SQLite database (`data/turbo_edge.db`), logs, port `8502`, and `com.jay.turbo-edge.*` launchd labels. Never import, read, modify, or bind anything owned by a sibling project.

> **How to read this spec:** Sections 1–4 are the product and domain contract. Sections 5–12 are the implementation, verification, and boundary contract.

---

## 1. Objective & Capital Constraints

- **Target Volume:** `>= 300` settled paper trades per 24 hours across 5 assets (`BTC`, `ETH`, `SOL`, `XRP`, `DOGE`) on 15-minute Polymarket Up/Down markets.
- **Window Universe:** 5 assets × 96 aligned 15-minute windows/day = `480` windows/day. Two independent playable stages per window (`stage_early`, `stage_lock`) = `960` playable slots/day.
- **Starting Capital:** `$40.00` simulated USDC (`available_usdc = 40.00`, others `0.00`).
- **Concurrency & Sizing:**
  - Maximum `8` concurrent positions **globally**.
  - Maximum `2` per asset (at most one filled position per stage — one `stage_early` and one `stage_lock` — and at most one working order per `(asset, stage)`).
  - Admission counts **filled unsettled positions plus working/in-flight orders** against both the global `8` cap and the per-asset `2` cap.
  - Fixed size: **5 shares per order**.
- **Risk Guardrails:**
  - **Daily Drawdown Kill-Switch:** Halt new entries if `total_equity <= day_anchor_equity - $10.00` (initially `<= $30.00`); latches until manual reset.
  - **Global Consecutive-Loss Cooldown:** Pause entries for `900s` after `4` consecutive net-losing settlements.
  - **Per-Asset `streak_fade` Loss Cooldown:** A losing `streak_fade` settlement blocks `streak_fade` on that asset for `45 minutes` (`2_700_000 ms`) from window close; other strategies and assets are unaffected.
  - **Cash Reserve Check:** Never submit an order if `order_cost > available_usdc` (strictly excluding `pending_redemption_usdc`).

### 1.1 Units & Representation

| Concept | Representation |
|---|---|
| Money balances (`*_usdc`) | Integer micro-USDC in SQLite (`1 USDC = 1,000,000`). `$40.00 = 40_000_000`. |
| Prices (`limit_price`, `fill_price`) | Integer `1e-4 USD` ticks (`$0.5300 = 5300`). Default tick `$0.01 = 100`; dynamic tick `$0.001 = 10`. |
| Shares | Integer. Minimum order size is `5` shares; V2 always orders exactly `5`. |
| Event timestamps (`*_ts`) | UTC epoch milliseconds (`INTEGER`). |
| Window bounds (`t_start`, `t_end`) | UTC epoch seconds, aligned to 900-second boundaries. |
| `settlement_lag_sec` | Whole seconds. |
| Computations | `Decimal` for prices/fees/limit comparisons; `int` for balances and shares. Floats only for statistical signals (returns, volatility, z-scores, model probability). Never use floats for ledger money. |

### 1.2 Window Definitions

- `t_start = floor(epoch_seconds / 900) * 900`; `t_end = t_start + 900`.
- `window_id = slug = "{asset_lower}-updown-15m-{t_start}"`, e.g. `btc-updown-15m-1767225600`.
- `elapsed = now - t_start` in seconds, `0 <= elapsed < 900`.
- One 15-minute window per asset per `t_start`. Five assets produce `5 × 96 = 480` windows per 24 hours.
- **Favored side:** the outcome (`Up` or `Down`) with the higher live Polymarket `best_ask`. Ties or a one-sided/missing book mean "no favored side / no signal". `fair_value_maker` and `window_lock` use the favored side; `window_lock` additionally requires the favored side to match the sign of `x = ln(mid / S_0)`. `streak_fade` trades the reversion side opposite the prior streak and does not use the favored side.
- **Completed 15-minute candle outcome:** `Up` if its close `>=` its open, otherwise `Down`.

### 1.3 Account Buckets & Equity

| Bucket | Meaning |
|---|---|
| `available_usdc` | Spendable settled cash. |
| `reserved_usdc` | Cash reserved for working orders (`IN_FLIGHT`, `OPEN`, `CANCEL_PENDING`; also `CREATED` transiently before `IN_FLIGHT`). Not spendable. |
| `locked_open_usdc` | Cost basis (principal only) of filled, unsettled positions. Not spendable. |
| `pending_redemption_usdc` | Winning payouts awaiting redemption maturity. Not spendable until moved to available. |

```
total_equity = available_usdc + reserved_usdc + locked_open_usdc + pending_redemption_usdc
```

`total_equity` starts at `$40.00`. Open positions are carried at cost basis (not marked to market), so `total_equity` is realized-balance equity before settlement.

**Ledger transition rules (each mutation appends an `account_ledger` snapshot, normally in one SQLite transaction):**

1. **Init:** `available = 40_000_000`, others `0`.
2. **Reserve on submit:** `available -= order_cost`; `reserved += order_cost`. Only after risk/cash gates pass.
3. **Release on reject/cancel:** `reserved -= order_cost`; `available += order_cost`.
4. **Fill:** `principal = shares × fill_price`; `fee = actual taker fee per executed level` (0 for maker). Then `reserved -= order_cost`; `locked_open += principal`; `available += (order_cost - principal - fee)`. Unspent reserve returns to available.
5. **Settlement — win:** `locked_open -= principal`; `pending_redemption += shares × $1.00`. Payout is booked at window close and is not spendable yet.
6. **Settlement — loss:** `locked_open -= principal`; no payout.
7. **Redemption:** once `now >= unlock_at`, `pending_redemption -= payout`; `available += payout`.
8. **Net PnL:** `pnl_net = payout - principal - fee`. Fees are expensed at fill and never deducted again at settlement.

**`order_cost` definition:** `shares × limit_price + taker_fee(shares, limit_price, asset)`. Every order reserves the taker-fee maximum at its limit because an order may cross on arrival; `available_usdc` must never go negative.

### 1.4 Fee Model & Rounding

```
taker_fee_usdc = round_half_up_5dp(shares × fee_rate[asset] × p × (1 - p))
maker_fee_usdc = 0
fee_rate = {BTC: 0.05, ETH: 0.01, SOL: 0.01, XRP: 0.01, DOGE: 0.01}
```

- `round_half_up_5dp` rounds to 5 decimal USDC (multiples of `10` micro-USDC).
- Taker fee is computed per executed price level and summed; `p` is the execution price.
- Maker fills are always fee `0`.
- Reference examples: 5 BTC at `$0.80` → `0.04000 USDC` fee; 5 BTC at `$0.93` → `0.01628 USDC` fee.

### 1.5 Risk Engine & Admission Gates

Before a strategy order can be written, all gates are evaluated in this order:

1. Engine ledger integrity is OK and the bot is not in resolution-mismatch / ledger-failure halt.
2. An active window exists for the asset, `open_strike` is known, and `now < window.t_end_ms`; `elapsed` falls inside an active stage.
3. No working order exists for the same `(asset, stage)`.
4. No filled order exists for the same `(window_id, asset, stage)` (in memory or DB).
5. Active exposure count `< 8` globally and `< 2` for the asset, counting all filled unsettled positions plus all working/in-flight orders.
6. Binance spot and both Polymarket sides (`Up`, `Down`) are fresh for the asset.
7. Risk state is refreshed; neither the kill-switch nor global cooldown blocks entries. At `arrival_ts`, risk/cash/feed/window checks are re-evaluated before any fill.
8. Strategy gates for the active stage hold (including `streak_fade`'s per-asset cooldown and the adaptive pace config). Strategies are probed in priority order.
9. `order_cost <= available_usdc`. A candidate that passes signal gates and fails this check is written as a `REJECTED` order with `reject_reason = insufficient_settled_cash` and consumes that strategy's deterministic order ID.

#### Daily Drawdown Kill-Switch

- `daily_loss_limit = $10.00`; `equity_floor = day_anchor_equity - $10.00`.
- Fresh database anchor is `$40.00`, so initial floor is exactly `$30.00`.
- At `00:00 UTC`, if the kill-switch is not latched, re-anchor to the latest `total_equity` snapshot.
- **Trip condition:** `total_equity <= equity_floor` after every ledger mutation and engine tick. On trip: latch `killswitch_halted = 1`, record reason `daily_drawdown`, cancel all working orders, block new entries.
- The latch **never auto-clears** at UTC rollover. Only `turbo-edge reset-killswitch --reason ...` clears it.
- **Manual reset semantics:** in one transaction, set `day_anchor_equity = current total_equity`, clear the latch and `killswitch_reason`/`killswitch_ts`, and reset global `loss_streak = 0`. Reset does **not** erase an active global cooldown or per-asset `streak_fade` cooldown entries. Log `killswitch_reset` with reason and append a `killswitch_reset` ledger snapshot. Re-baselining prevents immediate re-trip at the old floor.
- A Gamma resolution mismatch sets `killswitch_halted = 1` with reason `resolution_mismatch` without editing ledger rows; manual review/reset is required.

#### Consecutive-Loss Cooldown (Global)

- A settlement is a loss when `pnl_net < 0` (fees included). Any non-loss settlement resets `loss_streak` to `0`.
- Simultaneous windows are settled deterministically by `(close_ts, asset_universe_priority, window_id)`; within a window, positions are processed by `(fill_ts, order_id)`.
- On each loss increment `loss_streak`. When it reaches `4`:
  - Set `cooldown_until = closed_ts + 900_000 ms`.
  - Reset `loss_streak = 0` for the next cycle.
  - Cancel all working entry orders (`risk_cooldown`).
  - Block all new entries while `now < cooldown_until`; allowed again at equality.
- Cooldown is global across all five assets. Filled positions remain open and settle normally during cooldown; their settlements count toward the next streak.

#### Per-Asset `streak_fade` Loss Cooldown

- A losing settlement whose strategy is `streak_fade` sets, for that asset, `streak_cooldowns[asset] = max(existing, closed_ts + 2_700_000 ms)` (`45 minutes`).
- Persisted in `risk_state.streak_cooldowns_json` and preserved across restart, UTC rollover, and kill-switch reset.
- While `now < streak_cooldowns[asset]`, `streak_fade` is suppressed for that asset only. `fair_value_maker` and `window_lock` remain eligible, and other assets' `streak_fade` entries are unaffected.
- Winning or non-`streak_fade` settlements do not create or clear these cooldowns; they expire by time.

---

## 2. Real-Money Latency & Account Lag Model

### 2.1 Network Profile (`PH_FIBER_TO_AMS`)

Latency is sampled independently per submit/cancel event using a **shifted log-normal** distribution with exact minimum and quantiles:

```
latency_ms = min_ms + exp(mu + sigma × Z),  Z ~ N(0, 1), rounded to nearest millisecond
mu = ln(p50_ms - min_ms)
sigma = ln((p95_ms - min_ms) / (p50_ms - min_ms)) / 1.6448536269514722
```

| Event | min | p50 | p95 | `mu` | `sigma` |
|---|---:|---:|---:|---:|---:|
| `order_submit_latency_ms` | 190 ms | 260 ms | 440 ms | 4.2484952420 | 0.7739081794 |
| `order_cancel_latency_ms` | 170 ms | 220 ms | 380 ms | 3.9120230053 | 0.8724694415 |

- Cancel latency applies independently to every cancel request.
- Replay uses seeded RNG streams; live runs use an OS-random seed recorded in run metadata.
- Independent derived streams (`blake2b(seed, purpose, order_id)`) keep submit, cancel, and settlement-lag draws independent.

### 2.2 Order State Machine

```
CREATED -> IN_FLIGHT -> OPEN (resting maker order)
                    \-> FILLED (crossed spread at arrival)
                    \-> REJECTED (cash / depth / stale / window / risk)
                    \-> CANCELED

OPEN -> CANCEL_PENDING -> CANCELED (no fill before cancel arrival)
                       \-> FILLED (fill wins ties against cancel arrival)

CREATED -> REJECTED (pre-submit gate: insufficient settled cash, below 5-share min)
```

| State | Meaning |
|---|---|
| `CREATED` | Order row exists; a valid order atomically reserves `order_cost` here. |
| `IN_FLIGHT` | `signal_ts` recorded; `arrival_ts = signal_ts + submit_latency_ms`. No book interaction yet. |
| `OPEN` | Arrived without crossing; resting maker order at `limit_price`. Only maker-intent orders rest. |
| `CANCEL_PENDING` | Cancel trigger fired; `cancel_signal_ts` recorded; `cancel_arrival_ts = cancel_signal_ts + cancel_latency_ms`. Still fillable until arrival. |
| `FILLED` | Terminal. `fill_ts`, `fill_price` (VWAP), `role` (actual liquidity role), `fee_usdc`, `principal_usdc` recorded. |
| `CANCELED` | Terminal. No fill. Reserved cash released. |
| `REJECTED` | Terminal. No fill. Reserved cash (if any) released. `reject_reason` recorded. |

**Rules:**

- Only a `FILLED` order creates a position or can settle. Canceled/rejected orders never settle.
- At most one `FILLED` order per `(window_id, asset, stage)`; up to two per window/asset across early and lock stages.
- At most one working order per `(asset, stage)` via partial unique index. Up to `8` active exposures globally and `2` per asset.
- Every submitted candidate uses a deterministic ID `ord:{window_id}:{strategy_name}`. A strategy has at most one order row per window/asset (including pre-submit rejections); probing an existing ID skips that strategy.
- A maker-intent order arriving with `best_ask <= limit_price` crosses and fills immediately as **taker** (`role = taker`, taker fee applies). An order that rests and later fills is **maker** (`fee = 0`), including when `best_ask` trades through its limit.
- `arrival_ts = signal_ts + submit_latency_ms`.
- `timeout_ts = arrival_ts + strategy.timeout_ms` for resting orders: `streak_fade = 60_000 ms`, `fair_value_maker = 45_000 ms`, `window_lock = 0` (never rests). Timeout is measured from arrival, not signal.
- When a cancel trigger fires at `t_trigger`, status becomes `CANCEL_PENDING` and `cancel_arrival_ts = t_trigger + cancel_latency_ms`. If a fill condition and cancel arrival share a timestamp, **fill wins**.
- Taker orders (`window_lock`) are all-or-nothing FAK orders evaluated once at `arrival_ts`: if cumulative ask depth within the limit covers 5 shares, fill all 5 and compute VWAP/fees; otherwise `REJECTED` with `insufficient_depth`. Unfilled remainders never rest.
- Working orders are canceled (`cancel_reason`) on: `timeout`, `window_close` (hard cutoff/close), `risk_killswitch`, `risk_cooldown`, `feed_reset`, `restart_reconcile`. V2 has **no** 45% retrace cancellation.
- Terminal states: `FILLED`, `CANCELED`, `REJECTED`.

### 2.3 Fill Realism

#### Taker Fill (at arrival)

Walk recorded ask levels ascending while `price <= limit_price` until `requested_shares` is accumulated. If cumulative depth is insufficient, reject the whole order (`insufficient_depth`). Otherwise:

- `fill_price` = volume-weighted average of walked levels, quantized to `1e-4 USD`.
- `principal = Σ(level_price × level_shares)`.
- `fee = Σ taker_fee(level_shares, level_price, asset)`.
- No fill may use liquidity not visible at or before `arrival_ts`.

#### Maker Fill (while `OPEN` or `CANCEL_PENDING`)

A resting maker bid at price `P` fills only when either condition is true on live Polymarket CLOB data:

1. **Ask-through:** `best_ask <= P` → fill all shares at `P` as maker (`fee = 0`), evaluated on every book update.
2. **Trade-print queue clearance:** cumulative `last_trade_price` volume at prices `<= P` since arrival is **strictly greater than** `queue_ahead` → fill all shares at `P` as maker (`fee = 0`).

`queue_ahead` is snapshotted at arrival as the sum of resting bid size at all prices `>= P`. If `P` is above the current best bid, `queue_ahead = 0`.

Additional rules:

- Once a cancel triggers, the order remains fillable until `cancel_arrival_ts`; if no fill occurred by then it becomes `CANCELED`.
- At `t_close`, any order not `FILLED` is canceled (`window_close`); no fills are accepted at or after `t_close`.
- Hard cutoff at `elapsed = 870s` (`t_close - 30s`) cancels every working order and rejects any order arriving at/after cutoff as `window_closed`.
- Polymarket disconnect or invalid/reset book cancels working orders (`feed_reset`) so missed prints are never modeled optimistically. New signals resume only when feeds are fresh.

### 2.4 Post-Window Settlement & Redemption Lag

- At window close, resolve outcome from Binance window close vs. open strike, then cross-check Gamma.
- **Strike/close definitions:**
  - `open_strike S_0` = `open` of Binance 1m kline with `open_time = t_start` (available at `t_start + 60s`).
  - `close_price S_end` = `close` of Binance 1m kline with `open_time = t_end - 60s` (closed at `t_end`).
  - Grace period: wait up to `2s` past availability (`t_start + 60s` for `S_0`; `t_end` for `S_end`) for the kline. If missing, fallback to earliest valid Binance bookTicker mid at/after `t_start` for `S_0`, or latest valid mid at/before `t_end` for `S_end`; record `strike_source` / `resolution_source`.
  - `outcome = Up` if `S_end >= S_0`, else `Down`.
- Settlement is processed when the close kline arrives (or at `t_end + 2s` fallback); lag is measured from `t_close = t_end`, not message arrival.
- At `t_close`, for every filled position in that window (up to two stages):
  - Create exactly one `settlements` row per filled order with `closed_ts = t_close * 1000`, carrying `stage` and `strategy`.
  - If won: `payout = shares × $1.00`; `unlock_at = t_close_ms + lag_sec × 1000`; `settlement_lag_sec = lag_sec`.
  - If lost: `payout = 0`; `unlock_at = NULL`; `redeemed_ts = closed_ts`; `settlement_lag_sec = NULL`.
  - `lag_sec` is drawn uniformly from integer `60..150` inclusive.
  - Winning payout moves from `locked_open_usdc` to `pending_redemption_usdc`, not available cash.
- A ledger tick at least once per second finds `payout_usdc > 0 AND redeemed_ts IS NULL AND unlock_at <= now`, moves `pending_redemption_usdc -> available_usdc`, sets `redeemed_ts = now`, and appends a ledger snapshot. Idempotent: each winning settlement redeems once.
- Ignored for cash-reserve: `pending_redemption_usdc` is never spendable. A signal with `order_cost > available_usdc` rejects even when pending is large.
- **Gamma verification:** when Gamma reports `outcomePrices`, map `["1","0"] -> Up`, `["0","1"] -> Down`; update all settlements for the window. A contradiction sets `resolution_status = 'mismatch'` on window and all settlements, latches `resolution_mismatch` halt, and does not alter ledger rows. Matches set `gamma_verified = 1` / `resolution_status = 'verified'`. Gamma lookups retry with backoff.

---

## 3. V2 Two-Stage Entry Strategy

Each window has two independent stages. A window/asset may hold at most **one filled position per stage** (up to two fills per window/asset), subject to the global `8` and per-asset `2` exposure caps. Each strategy has one deterministic order row per window/asset; a canceled/rejected strategy row blocks that strategy ID from re-firing, while the other early strategy may still attempt if no `stage_early` fill exists.

| Stage | Strategy | Elapsed | Priority | Signal (normal; boost in §3.4) | Execution | Timeout |
|---|---|---|---|---:|---|---|---:|
| `stage_early` | `streak_fade` | `30–390s` inclusive | 1 | Last 2 completed 15m closes same direction; all 3 prior directed z finite; `|z_3w| <= 3.2`; no per-asset `streak_fade` loss cooldown. Trade opposite the streak. | Maker GTC 5 shares; limit `min(best_ask - tick, best_bid + tick)` in `[$0.35, $0.45]` on fade side | `60s` |
| `stage_early` | `fair_value_maker` | `30–390s` inclusive | 2 | Favored ask in `[$0.52, $0.75]`; spread `>= $0.02`; `sigma_1m` ready; `Decimal(str(p_model)) - (best_bid + tick) >= 0.035` | Maker GTC 5 shares at `best_bid + tick` (must be `< best_ask`) | `45s` |
| `stage_lock` | `window_lock` | `420–855s` inclusive | 1 | Favored side matches spot direction `d × ln(mid / S_0) > 0`; `z >= 1.10`; favored ask in `[$0.78, $0.95]` | Taker FAK 5 shares; limit `min(best_ask + tick, $0.95)` | none |

Stage boundaries are inclusive; gaps `(0,30)`, `(390,420)`, and `(855,900)` accept no new entries.

### 3.1 Shared Signal Calculations

- `mid` = Binance spot midpoint `(best_bid + best_ask) / 2` from `bookTicker`.
- `x = ln(mid / S_0)`; side direction `d = +1` for `Up`, `-1` for `Down`.
- `tau_sec = max(0, t_end - now_sec)`.
- **Volatility (`sigma_1m`):** sample standard deviation (`ddof=1`) of the last 30 completed Binance 1-minute log returns `ln(C_i / C_{i-1})`, requiring at least 31 completed closes. Startup seeds completed 1m klines from Binance REST `/api/v3/klines?symbol=...&interval=1m&limit=120` (discard still-open candle). If `sigma_1m` is missing or `<= 0`, volatility-dependent gates reject.
- `sigma_rem = sigma_1m × sqrt(tau_sec / 60)` (requires `tau_sec > 0` and a positive finite result).
- `z = d × x / sigma_rem`; `p_model = Φ(z)` using the standard normal CDF.
- All ask/bid/limit bands and elapsed bounds are inclusive unless a strict comparison is specified. Price comparisons use `Decimal`/integer ticks, never binary floats.
- **Prior 3-window stats (`z_3w`):** for the current window's `t_start`, inspect the three completed 15-minute candles at `t_start - 2700s`, `t_start - 1800s`, `t_start - 900s`. Each candle's open is the 1m open at its start (or prior 1m close / window strike fallback) and close is the 1m close at `start + 840s` (or stored window close / latest close in range). Each outcome is `Up` if `close >= open` else `Down`; its directed z is `outcome_direction × ln(close/open) / (sigma_1m × sqrt(15))`. `z_3w = sum(last 3 directed z)`.
- **Dynamic tick size:** active side tick defaults to `$0.01` and follows Polymarket `tick_size_change` (`$0.001` supported). New limit prices quantize down to the active tick.

### 3.2 Stage 1 — `stage_early` (`elapsed 30..390s`)

Strategies are probed in strict priority order; the first strategy producing a plan submits an order.

#### Priority 1 — `streak_fade`

**Gate (all must hold):**

1. Not blocked by per-asset `streak_fade` 45-minute loss cooldown.
2. At least three prior-window entries are available; the last two completed 15-minute outcomes are non-null and identical (`streak_side`).
3. All three prior directed z values are present and finite.
4. `abs(z_3w) <= 3.2` (inclusive).
5. Fade-side (`streak_side.opposite`) book is two-sided.
6. With `tick = active_tick[fade_side]`, `limit = min(best_ask - tick, best_bid + tick)`; require `$0.35 <= limit <= streak_max_bid` (`$0.45` normal, `$0.47` boost).

**Execution:** 5-share maker-intent GTC bid on `fade_side` at `limit`; timeout `60_000 ms` after arrival. Signal snapshot records `strategy = streak_fade`, `stage = stage_early`, prior outcomes/zs, `z_3w`, bid/ask/tick, etc.

#### Priority 2 — `fair_value_maker`

Evaluated only if `streak_fade` did not submit (no signal, or its deterministic order row already exists/canceled/rejected) and no `stage_early` working/filled order exists.

**Gate (all must hold):**

1. Favored side exists and its ask is in `[$0.52, $0.75]` inclusive.
2. Favored book best bid exists; spread `favored_ask - best_bid >= $0.02`.
3. `sigma_1m > 0`, `S_0 > 0`, `mid > 0`, and `sigma_rem > 0` for remaining `tau`.
4. `limit = best_bid + tick`; require `limit > 0` and `limit < favored_ask`.
5. `z = favored_direction × ln(mid / S_0) / sigma_rem`; `p_model = Φ(z)`; `edge = Decimal(str(p_model)) - limit`; require `edge >= fair_value_min_edge` (`0.035` normal, `0.020` boost).

**Execution:** 5-share maker-intent GTC bid on favored side at `limit`; timeout `45_000 ms` after arrival.

### 3.3 Stage 2 — `stage_lock` (`elapsed 420..855s`)

Independent of `stage_early`: it may enter even if `stage_early` already filled or had no order. Only `window_lock` runs here.

#### `window_lock`

**Gate (all must hold):**

1. Favored side exists and favored ask is within `[$0.78, $0.95]` normal, or `[$0.76, $0.95]` boost.
2. `sigma_1m > 0`, `S_0 > 0`, `mid > 0`, `x != 0`, and `sigma_rem > 0`.
3. Spot direction `side = Up if x > 0 else Down`; favored side must equal this direction.
4. `z = side_direction × x / sigma_rem >= 1.10` normal, or `>= 0.90` boost.
5. Per-asset/global exposure caps and no working/filled `stage_lock` order for this window/asset (admission gates).

**Execution:** 5-share FAK taker order on the favored side; `limit = min(favored_ask + tick, $0.95)`. All-or-nothing at `arrival_ts`; never rests; no timeout.

### 3.4 Adaptive Pace Controller

Relaxes selected gates to sustain `>= 13.5` settled trades/hour (target `>= 300` settled/24h) while preserving risk and realism rules.

- `schema_meta.initialized_ts` is written at DB creation.
- **Boost active (`pace_boost = True`) when either:**
  - `now_ms - initialized_ts < 3_600_000 ms` (first 60 minutes on a fresh DB), **or**
  - total settlements `< 14` (fresh bootstrap), **or**
  - trailing 3-hour settled rate `< 13.5/hr`, where trailing count = settlements with `now - 10_800_000 < closed_ts <= now` and rate = `count / 3.0`.
- Otherwise boost is off (`NORMAL`).

| Gate | Normal | Boost |
|---|---:|---:|
| `fair_value_maker` minimum edge | `0.035` | `0.020` |
| `streak_fade` maximum limit | `$0.45` | `$0.47` |
| `window_lock` minimum z | `1.10` | `0.90` |
| `window_lock` minimum favored ask | `$0.78` | `$0.76` |

All other gates, fee, latency, risk, cooldown, and sizing rules remain unchanged. Pace status is exposed in `report --json` and the dashboard (`boost_active`, `initialized_ts`, `trailing_3h_settled`, `trailing_trades_per_hour`, `target_trades_per_hour`, `fresh_bootstrap`).

### 3.5 Strategy Sequencing & Edge Cases

- **Stage ordering:** stages do not overlap; `stage_early` ends at `390s`, `stage_lock` starts at `420s`. A lock order does not require any early action.
- **Early fallback:** if `streak_fade` submits and is later canceled/rejected without filling while still within `stage_early`, `fair_value_maker` may attempt later (its deterministic ID does not exist yet). Once any `stage_early` order fills, no further early order can submit.
- **No duplicate attempts:** `UNIQUE`/deterministic IDs enforce at most one order row per strategy per window/asset. A canceled or rejected `streak_fade` row is not recreated; a canceled/rejected `fair_value_maker` row is not recreated; lock likewise.
- **Different strategies can fill in the same window:** because stages are independent, a window/asset may settle up to two filled positions: one `stage_early` (`streak_fade` or `fair_value_maker`) and one `stage_lock` (`window_lock`).
- **No early exits or sells:** every filled position is held to window settlement.

---

## 4. Architecture & MacBook Air M5 Deployment

### 4.1 Runtime, Isolation & Guardrails

- **Stack:** Python 3.12 `.venv`, macOS Apple Silicon. Pure Python `math`/`statistics` for volatility; `httpx`, `websockets`, `streamlit`, `plotly`; dev `pytest`, `pytest-cov`, `ruff`.
- **SQLite:** WAL mode (`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`) at `data/turbo_edge.db`.
- **Single writer:** only the bot process writes `data/turbo_edge.db`. Dashboard opens DB read-only via `mode=ro` and never mutates state or risk controls.
- **Single bot instance:** exclusive non-blocking `fcntl` lock on `data/locks/bot.lock`; if held, exit non-zero without touching DB.
- **Strict paper guard:** `TURBO_EDGE_PAPER_MODE=true` required (default `true`). Any other value or any live-trading flag causes startup failure. No wallet/signing libraries; no authenticated order calls.
- **Clock:** real-clock runs check macOS `sntp` offset at startup and log warning if drift exceeds `500 ms`; drift alone does not block paper trading. Replay uses virtual clock.
- **Heartbeat:** bot writes `bot_heartbeat` at least once per second; dashboard shows `OFFLINE` if stale `> 10s`.
- **Recommended env vars:**
  - `TURBO_EDGE_DB_PATH` (default `<repo>/data/turbo_edge.db`)
  - `TURBO_EDGE_LOG_DIR` (default `<repo>/logs`)
  - `TURBO_EDGE_DASHBOARD_PORT` (default and only allowed: `8502`)
  - `TURBO_EDGE_STARTING_EQUITY_USDC` (default `40.00`; read by `init-db`)
  - `TURBO_EDGE_SEED` (optional live/replay RNG seed; replay defaults `42`)
  - `TURBO_EDGE_PAPER_MODE=true`

### 4.2 Data Feeds

#### Gamma API — Market Discovery

- Query `GET https://gamma-api.polymarket.com/events/slug/{slug}` for each asset's current and next 15-minute window.
- Parse `markets[0]["clobTokenIds"]` and `markets[0]["outcomes"]` with `json.loads()`. Map token IDs to `Up`/`Down` by outcome name, never positional assumption.
- Handle `404`/transient errors with bounded exponential backoff (`1s, 2s, 4s, ...` capped `15s`).
- Pre-fetch and pre-subscribe all `10` next-window tokens (5 assets × 2) from `60s` before rollover; keep current and next books; promote next→current at `t_start`; drop expired tokens.
- Discovery failure for an asset/window blocks that asset/window only; never synthesize or guess token IDs.

#### Binance Spot WebSocket

- Connect `wss://stream.binance.com:9443/stream`; subscribe `@bookTicker` and `@kline_1m` for `btcusdt`, `ethusdt`, `solusdt`, `xrpusdt`, `dogeusdt` (10 streams).
- Maintain latest best bid/ask/mid per asset, 120-second mid ring buffer (supports strike/close fallback), completed 1m klines for `S_0`, `S_end`, `sigma_1m`, and prior 3-window streak stats, plus freshness timestamps.
- Seed completed 1m klines from Binance REST `/api/v3/klines?symbol={SYMBOL}&interval=1m&limit=120` at startup, discarding still-open candle, so `sigma_1m` and streak history are ready immediately.
- Reconnect with bounded exponential backoff. Spot with no valid update for `> 5s` is stale and blocks new entries for that asset.

#### Polymarket CLOB WebSocket

- Connect `wss://ws-subscriptions-clob.polymarket.com/ws/market`; subscribe one socket with `{"assets_ids": [...current + next token IDs...], "type": "market"}`.
- Send literal text `"PING"` every `10s`; intercept non-JSON `"PONG"` frames before JSON parsing.
- Handle message types:
  - `book`: replace local book snapshot (bids/asks aggregated by price).
  - `price_change`: iterate `price_changes[]`; `size` is new aggregate resting size at `price`; `"0"` removes level.
  - `last_trade_price`: update trade-print tape used for maker queue clearance.
  - `tick_size_change`: update active tick size (`0.01` ↔ `0.001`); quantize new limit prices down.
- **Silence watchdog:** reconnect if zero data frames arrive across subscribed tokens for `> 15s`; on reconnect seed books via `GET https://clob.polymarket.com/book?token_id=<id>`.
- Polymarket book with no valid update for `> 5s` is stale and blocks new entries. Feed reset/reconnect or invalid book cancels working orders (`feed_reset`) and releases reserves.
- Subscriptions are public/read-only; no API credentials.

### 4.3 SQLite Schema V2 (`data/turbo_edge.db`)

All monetary columns (including `pnl_net` and `total_equity`) are integer micro-USDC; all `*_ts` timestamps are UTC epoch ms. `schema_meta` stores `schema_version = "2"`, `mode = "paper"`, and `initialized_ts`. `init_db` rejects a DB with a different schema version (V1 cannot be migrated in place; cut over to a fresh V2 DB).

| Table | Columns and purpose |
|---|---|
| `account_ledger` | `seq INTEGER PRIMARY KEY AUTOINCREMENT`, `ts`, `available_usdc`, `reserved_usdc`, `locked_open_usdc`, `pending_redemption_usdc`, `total_equity`, `reason`, `ref_id`. Append-only snapshot on every mutation; never updated/deleted. |
| `orders` | `order_id TEXT PRIMARY KEY`, `window_id`, `asset`, `stage`, `strategy`, `side` (`Up`/`Down`), `intent_role`, `role` (`maker`/`taker`, actual at fill), `limit_price`, `fill_price NULL`, `requested_shares`, `shares` (filled qty; 0 until filled), `principal_usdc`, `fee_usdc`, `order_cost_usdc`, `signal_ts`, `arrival_ts NULL`, `fill_ts NULL`, `timeout_ts NULL`, `cancel_signal_ts NULL`, `cancel_arrival_ts NULL`, `terminal_ts NULL`, `status`, `reject_reason NULL`, `cancel_reason NULL`, `queue_ahead NULL`, `signal_snapshot_json`, `created_ts`, `updated_ts`. Partial unique indexes: `ux_orders_working_asset_stage ON orders(asset, stage) WHERE status IN ('CREATED','IN_FLIGHT','OPEN','CANCEL_PENDING')`; `ux_orders_filled_window_asset_stage ON orders(window_id, asset, stage) WHERE status = 'FILLED'`. |
| `settlements` | `order_id TEXT PRIMARY KEY` (reuses order ID), `window_id`, `asset`, `stage`, `strategy`, `side`, `shares`, `cost_basis_usdc`, `fee_usdc`, `payout_usdc`, `pnl_net`, `won`, `closed_ts`, `unlock_at NULL`, `redeemed_ts NULL`, `settlement_lag_sec NULL`, `open_strike`, `close_price`, `resolution_source`, `gamma_outcome NULL`, `gamma_verified INTEGER DEFAULT 0`, `resolution_status` (`provisional`/`verified`/`mismatch`). `UNIQUE(window_id, asset, stage)`. |
| `windows` | `window_id TEXT PRIMARY KEY`, `asset`, `t_start`, `t_end`, `slug`, `up_token_id`, `down_token_id`, `open_strike NULL`, `close_price NULL`, `outcome NULL`, `gamma_outcome NULL`, `resolution_status`, `strike_source NULL`, `created_ts`, `updated_ts`. `UNIQUE(asset, t_start)`. |
| `risk_state` | Singleton `id = 1`: `day_utc`, `day_anchor_equity_usdc`, `killswitch_halted`, `killswitch_reason`, `killswitch_ts`, `loss_streak`, `cooldown_until`, `last_settlement_ts`, `streak_cooldowns_json` (asset → until-ms map), `updated_ts`. |
| `system_events` | `id`, `ts`, `kind`, `payload_json`. Audit for kills/cooldowns/feed resets/resolution mismatches/restarts/recovery/orders/settlements. |
| `bot_heartbeat` | Singleton `id = 1`: `ts`, `pid`, `status`, `detail_json` (includes per-asset feed state, integrity, pace boost). |
| `schema_meta` | `key TEXT PRIMARY KEY`, `value TEXT`: `schema_version`, `mode`, `initialized_ts`. |

Required indexes: `orders(window_id, asset)`, `orders(status, timeout_ts)`, `orders(status, cancel_arrival_ts)`, `orders(signal_ts)`, `settlements(closed_ts)`, `settlements(payout_usdc, redeemed_ts, unlock_at)`, `account_ledger(ts)`.

**Deterministic IDs:** `order_id = "ord:{window_id}:{strategy_name}"`; `settlements.order_id` reuses it; window IDs are the slug; administrative reset events use UUIDv4.

**Enums:**

- `orders.status`: `CREATED`, `IN_FLIGHT`, `OPEN`, `CANCEL_PENDING`, `FILLED`, `CANCELED`, `REJECTED`.
- `orders.stage`: `stage_early`, `stage_lock`.
- `orders.strategy`: `streak_fade`, `fair_value_maker`, `window_lock`.
- `reject_reason`: `insufficient_settled_cash`, `insufficient_settled_cash_at_arrival`, `below_min_shares`, `insufficient_depth`, `stale_data`, `window_closed`, `ledger_integrity`; arrival-time risk blocks may record `risk_killswitch`/`risk_cooldown`.
- `cancel_reason`: `timeout`, `window_close`, `risk_killswitch`, `risk_cooldown`, `feed_reset`, `restart_reconcile`.
- `asset` universe in ordering priority: `BTC`, `ETH`, `SOL`, `XRP`, `DOGE`.

### 4.4 Startup Recovery

On `run` startup, inside bot lock:

1. Ensure schema V2 exists and version matches; reconcile latest ledger snapshot with unsettled filled principals, working-order reserves, unredeemed winning payouts, and `total_equity`. Fail closed (`ledger_integrity` event) on mismatch.
2. Cancel any non-terminal orders left by prior process: `CANCELED`, reason `restart_reconcile`, release reserves, append ledger snapshot. No phantom `IN_FLIGHT` orders survive.
3. Load every `FILLED` order lacking a settlement row, grouped by `(asset, window_id)`, and settle it once its window is closed (recover close from DB or Binance REST kline; never drop a position). Multiple stage positions in one window are all settled by the same resolution; Gamma verification updates all settlements.
4. Redeem any matured winning payouts (`unlock_at <= now`).
5. Discover current/next windows and start feeds. Entries remain blocked until required feeds are fresh. Re-opening a persisted window preserves stored strike, close, outcome, Gamma fields, and creation timestamp.

### 4.5 Read-Only Dashboard & Daemons

- **Dashboard:** read-only Streamlit on `127.0.0.1:8502`, separate process and launchd agent. Binds only `8502`; never reads or modifies sibling project files/DBs. Exposes no mutation controls; kill-switch reset is CLI-only.
- **Auto-refresh:** 5 seconds; empty-DB states render without errors.
- **Views/metrics:**
  - Header/status: `SCANNING`, `WORKING`, `OPEN`, `COOLDOWN`, `KILL_SWITCH`, `FEED_DEGRADED`, or `OFFLINE`; paper badge; heartbeat age; kill-switch state/reason/cooldown countdown; feeds fresh.
  - Balances/equity: available, reserved, locked open, pending redemption, total equity; equity curve; day anchor/floor.
  - **24h trade pace:** `settled_24h = COUNT(settlements WHERE closed_ts > now - 24h)`; `trades/hr = settled_24h / 24.0`; targets `13.5/hr` and `300/24h`; progress; window conversion = distinct settled `(window_id, asset)` in trailing 24h ÷ `480` (target `>= 62.5%`).
  - **Adaptive pace controller:** `BOOST`/`NORMAL`, trailing 3-hour settled count and rate, target `13.5/hr`, fresh-bootstrap state.
  - **Cash-lag bottleneck rejections:** trailing-window count and blocked notional for orders with `status = REJECTED` and `reject_reason IN ('insufficient_settled_cash','insufficient_settled_cash_at_arrival')`, broken down by strategy and asset, alongside pending redemption and available cash.
  - **Net PnL by strategy:** for `streak_fade`, `fair_value_maker`, `window_lock`: trades, wins, win rate, fees, gross payout, and `SUM(pnl_net)` (trailing window and all-time), plus Plotly bar chart.
  - Recent/working orders, open positions, settlements, system events; order/settlement rows carry `stage` and `strategy`.
- **Status precedence for `bot_heartbeat.status`:** `KILL_SWITCH` → `COOLDOWN` → `FEED_DEGRADED` → `OPEN` (any filled unsettled position) → `WORKING` (any non-terminal order) → `SCANNING`. Dashboard shows `OFFLINE` when heartbeat older than `10s`.

**launchd agents (macOS):**

| Label | Purpose | Key plist settings |
|---|---|---|
| `com.jay.turbo-edge.bot` | `python -m turbo_edge run` | `RunAtLoad=true`, `KeepAlive=true`, `ThrottleInterval=10`, `WorkingDirectory=/Users/johnpaulculala/projects/turbo-edge` |
| `com.jay.turbo-edge.ui` | `python -m turbo_edge dashboard --port 8502` | `RunAtLoad=true`, `KeepAlive=true`, `ThrottleInterval=10`, `WorkingDirectory=/Users/johnpaulculala/projects/turbo-edge` |

- Plists live in `ops/launchd/` and pass `plutil -lint`. `ProgramArguments` use `/Users/johnpaulculala/projects/turbo-edge/.venv/bin/python -m turbo_edge ...`.
- Both set `TURBO_EDGE_PAPER_MODE=true`, `TURBO_EDGE_DB_PATH=/Users/johnpaulculala/projects/turbo-edge/data/turbo_edge.db`, `TURBO_EDGE_LOG_DIR=/Users/johnpaulculala/projects/turbo-edge/logs`, `PYTHONUNBUFFERED=1`; stdout/stderr to `logs/*.launchd.*.log`.
- Install by copying/symlinking plists to `~/Library/LaunchAgents/` and bootstrapping only `com.jay.turbo-edge.*` labels. Never reuse another project's labels.

### 4.6 Logging

- Structured JSON logs (one object per line) to `logs/bot.log` and stderr; UI logs `logs/ui.log`.
- Every order transition logs `order_id`, `status`, `ts`, `asset`, `stage`, `strategy`, `side`, `limit_price`, and reason. Never log secrets (none required).

---

## 5. Capability Map & Project Structure

| Module | Responsibility | Depends on |
|---|---|---|
| `core` (`config`, `clock`, `money`, `domain`, `db`, `ledger`, `risk`, `latency`) | Settings/paper guard, fixed-point money, enums/dataclasses, SQLite WAL schema V2, ledger, risk/cooldowns, latency sampler | — |
| `market-data` (`discovery`, `feeds_binance`, `feeds_polymarket`, `orderbook`, `volatility`) | Gamma discovery, Binance WS/REST seed, Polymarket book/tape/tick feed, local book/queue math, sigma/z/p_model | `core` |
| `execution` (`execution`, `settlement`) | Maker/taker fill simulation, cancel races, settlement, redemption lag, Gamma verification | `core`, `market-data` |
| `strategy` (`strategy`) | Pure V2 stage/strategy gates, priority sequencing, pace config | `core`, `market-data`, `execution` |
| `engine` (`engine`) | Event loop, timers, admission gates/caps, settlement/recovery orchestration, heartbeat/status | all above |
| `simulation` (`replay`) | Deterministic virtual-clock V2 fixture expansion, summary metrics | `engine` |
| `dashboard` (`analytics`, `dashboard`) | Read-only metric SQL, strategy/pace breakdowns, Streamlit UI | `core` read-only |
| `ops` (`live`, `cli`, `ops/`) | CLI, live-paper loop, locks, launchd plists/scripts | all above |

```
~/projects/turbo-edge/
├── SPEC.md
├── README.md
├── pyproject.toml
├── .env.example
├── .gitignore
├── src/turbo_edge/
│   ├── __init__.py, __main__.py, cli.py, config.py, clock.py, money.py
│   ├── domain.py, db.py, ledger.py, risk.py, latency.py
│   ├── discovery.py, feeds_binance.py, feeds_polymarket.py, orderbook.py, volatility.py
│   ├── strategy.py, execution.py, settlement.py, engine.py, replay.py
│   ├── analytics.py, dashboard.py, live.py
├── tests/
│   ├── conftest.py, test_engine.py, test_strategy.py, test_ledger_risk.py
│   ├── test_replay.py, test_settlement.py, test_orderbook_execution.py
│   ├── test_orderbook_latency.py, test_discovery_feeds.py, test_money.py
│   ├── test_analytics_dashboard.py, test_cli_ops_isolation.py
│   ├── test_more_coverage.py, test_coverage_bump.py
│   └── fixtures/day_24h.jsonl
├── ops/
│   ├── launchd/com.jay.turbo-edge.bot.plist
│   ├── launchd/com.jay.turbo-edge.ui.plist
│   └── install_launchd.sh, uninstall_launchd.sh
├── data/   # created by init-db; *.db* and locks/ gitignored
└── logs/   # runtime logs; gitignored
```

Keep pure logic (fee math, signals, latency, fill/cancel rules, risk transitions, pace config) free of network and Streamlit imports so it is unit-testable. Network clients translate wire messages into domain events; engine owns orchestration.

---

## 6. Commands

Run from `~/projects/turbo-edge` after editable install.

```bash
# Setup
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Database (schema V2; fresh DB for cutover from V1)
python -m turbo_edge init-db --db data/turbo_edge.db

# Live-feed paper run (real clock; never live-money)
python -m turbo_edge run --db data/turbo_edge.db --seed 42

# Deterministic offline replay / simulation (virtual clock, fast)
python -m turbo_edge run --db data/sim.db --replay tests/fixtures/day_24h.jsonl --seed 42

# Read-only dashboard (port 8502 only)
python -m turbo_edge dashboard --db data/turbo_edge.db --port 8502

# Manual kill-switch reset (audited; re-anchors and preserves cooldowns)
python -m turbo_edge reset-killswitch --db data/turbo_edge.db --reason "reviewed drawdown"

# Reporting
python -m turbo_edge report --db data/turbo_edge.db --since-hours 24 --json

# Tests / quality
python -m pytest -q
python -m pytest --cov=turbo_edge --cov-report=term-missing --cov-fail-under=85
ruff check src tests

# launchd validation/lifecycle
plutil -lint ops/launchd/com.jay.turbo-edge.bot.plist ops/launchd/com.jay.turbo-edge.ui.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.jay.turbo-edge.bot.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.jay.turbo-edge.ui.plist
launchctl kickstart -k "gui/$(id -u)/com.jay.turbo-edge.bot"
launchctl print "gui/$(id -u)/com.jay.turbo-edge.bot"
```

- `turbo-edge` and `python -m turbo_edge` are equivalent.
- `run` always paper mode; no `--live` flag; unknown flags fail.
- `run --replay PATH` never touches network; requires `--db` (or env) pointing to non-production simulation DB; defaults `--seed 42`; refuses production DB path and non-empty simulation path.
- `report` is read-only and prints same core metrics as dashboard, including strategy breakdown and pace status.
- `reset-killswitch` is only way to clear a latched kill-switch; audited/additive; preserves active cooldowns and per-asset streak cooldowns.

---

## 7. Code Style

- Python 3.12, PEP 8, 4-space indentation, line length 100, full type hints on public functions, `from __future__ import annotations`, dataclasses (`slots=True`), `StrEnum` for domain values.
- Pure functions for fees, latency sampling, signals, pace config, queue math, fill checks, risk decisions. Injectable clock/repository/RNG; no hidden global mutable state.
- DB mutations inside explicit transactions; append ledger snapshots via one helper so invariants cannot be bypassed.
- Money via `Decimal` and integer micro-USDC only; never mix floats and money.
- Naming: modules/functions `snake_case`; classes `PascalCase`; constants `UPPER_SNAKE`; DB columns as specified. Stage names are exactly `stage_early`, `stage_lock`; strategy names exactly `streak_fade`, `fair_value_maker`, `window_lock`.
- Error handling: validate at boundaries; fail closed on feed/config/ledger-integrity/resolution errors; structured context logs; never swallow exceptions in order/ledger transitions.

---

## 8. Testing Strategy

**Framework:** `pytest` + `pytest-cov`. All tests run offline/deterministically: no live sockets/HTTP, no wall-clock sleeps. Seeded RNGs, virtual clock, injected book/feed snapshots, recorded/constructed fixtures. Coverage target overall `>= 85%`, branch-level coverage of `money`, `ledger`, `risk`, `latency`, `strategy`, `orderbook`, `execution`, `settlement`, and `engine`.

### 8.1 Required Unit/Integration Cases

**Money, fees, ledger, risk**

- Fee formula: maker 0; BTC 5% and 1% tiers; 5dp half-up; multi-level taker fees; examples 5 BTC @ `.80` → `.04000`, @ `.93` → `.01628`.
- Ledger transitions: genesis; reserve/release/fill (maker/taker, price improvement, fee reserve refund); win/loss settlement; redemption only at/after `unlock_at`; `total_equity` invariant across reserve/release; correct changes on fills/settlements/redemptions.
- No negative cash; `order_cost > available_usdc` rejects even with large pending redemption; reserved order cannot be double-spent; pending never spendable early.
- Kill-switch: trips at `total_equity <= floor` (exact `$30.00` day 1), not one micro-USDC above; cancels working orders; blocks entries; latched across UTC rollover; manual reset re-anchors, clears latch, logs event, preserves cooldowns/streak-cooldown map.
- Global cooldown: 3 losses do not trigger; 4th sets `cooldown_until = closed_ts + 900_000`, resets streak, cancels working orders; blocked `< cooldown_until`, allowed at equality; any non-loss resets streak; deterministic ordering for simultaneous settlements; persists across restart.
- Per-asset `streak_fade` cooldown: losing `streak_fade` sets `closed_ts + 2_700_000`; blocks only that asset's `streak_fade`, not `fair_value_maker`/`window_lock` or other assets; preserved across restart/reset; wins and non-streak losses do not set/extend it.
- Admission/caps: global 8 and per-asset 2 count filled + working/in-flight; no second working order per `(asset, stage)`; no second fill per `(window,asset,stage)`; early and lock fills may coexist; V1 phase schema rejected and fresh V2 meta written.

**Latency & order execution**

- Shifted log-normal sampler: samples `>= min`; large-sample median/p95 within tolerance of `260/440 ms` submit and `220/380 ms` cancel; seeded determinism; independent streams.
- Submit latency: `IN_FLIGHT` before `arrival_ts`; book movements during flight affect arrival; crossed-at-arrival fills as taker with taker fee; arrival cash/risk/feed/window rejections.
- Maker resting: ask-through fills full size at limit as maker; trade print `<= P` with volume `<= queue_ahead` does not fill; strictly greater clears/fills; prints above `P` or before arrival do not count; queue snapshot sums bids `>= P`; resting above best bid has `queue_ahead = 0`.
- Taker walk: multi-level VWAP, limit cap, strict limit eligibility, insufficient depth rejects whole order, no resting remainder, exact per-level fee.
- Cancel race: timeout from arrival; cancel latency delays terminal `CANCELED`; fill before cancel arrival → `FILLED`; later fill after cancel → stays `CANCELED`; fill wins timestamp tie; hard cutoff at `elapsed=870`; no fill at/after close; no retrace cancellation.
- Rejections: below 5 shares; insufficient cash at submit writes `REJECTED` + `insufficient_settled_cash` without reserve; missing reservation at arrival rejects without double release; no ledger drift.

**Strategy, pace & market data**

- Stage boundaries: `stage_early [30,390]`, `stage_lock [420,855]` inclusive; gaps produce no signals; half-open boundary tests.
- `streak_fade`: last two prior closes same direction; third may differ; all 3 directed z finite; `|z_3w| <= 3.2` boundary; prior outcomes Up/Down; fade side opposite streak; limit `min(ask-tick,bid+tick)` and `[.35, .45]` normal / `.47` boost; 5 shares; `60s` timeout; per-asset cooldown; fallback to `fair_value_maker` after cancel/reject without fill.
- `fair_value_maker`: favored ask inclusive `[.52,.75]`; spread `>= .02`; `sigma` ready; `p_model - limit` edge normal `.035` / boost `.020`; boundary inclusive; limit `bid+tick < ask`; 5 shares; `45s` timeout; Up/Down selection.
- `window_lock`: favored ask `[.78,.95]` normal / `[.76,.95]` boost; spot direction matches favored; `z >= 1.10` normal / `.90` boost; σ/tau guards; limit `min(ask+tick,.95)`; 5 shares FAK all-or-nothing; BTC included with 5% fee; same-window early+lock fills both settle.
- Adaptive pace: fresh DB boost while `<60min` or `<14` total settlements; afterward trailing 3-hour rate `<13.5/hr` (e.g. 40/3 `13.333` boost; 41/3 `13.667` normal); old settlements drop out of trailing window; status/metrics fields.
- Deterministic strategy IDs and priority: streak probe before fair; existing strategy row skipped; working/filled stage blocks; no duplicate order rows on repeated evaluations.
- Volatility: 30 completed 1m returns, sample stdev (`ddof=1`), `sigma_rem`, zero-variance handling, kline seeding/recovery.
- Gamma discovery/feeds: token/outcome mapping by name, 404 backoff, prefetch next tokens, rollover, failure only for affected asset; Binance/Polymarket parsers handle `book`, aggregate `price_change`/zero removal, `last_trade_price`, `tick_size_change`, `PONG`, invalid queues, silence watchdog; feed reset cancels working orders.
- Replay determinism: same fixture + seed → identical orders/settlements.

### 8.2 Integration & System Tests

1. **24h synthetic replay acceptance:** fixture has 5 assets × 96 aligned windows = 480 lines using V2 scenarios: `no_signal` and `<strategy>_{up|down}_{win|loss}` for `streak_fade`, `fair_value_maker`, `window_lock` (side token is the traded side; `loss` closes opposite). Replay seeds 120 continuous 1m klines per asset, expands 15 one-minute klines/window, and drives real `Engine`. Assert:
   - `settled_24h >= 300` and window conversion `>= 62.5%`;
   - mixed wins and losses for every strategy (no 100% win fixture), and all orders validly `FILLED`/settled with no reconcile errors;
   - `available >= 0`, pending/reserved never spent, `<= 8` global/`<=2` per asset, at most one fill per `(window,asset,stage)`;
   - winning lag `60..150s`; redemption at/after `unlock_at`; payout once;
   - deterministic repeated run identical; report/dashboard strategy breakdown and pace status match.
   - Current reference fixture tally: 480 windows, 398 fills/settlements (`268W / 130L`): `streak_fade` 74 (`35W/39L`), `fair_value_maker` 168 (`112W/56L`), `window_lock` 156 (`121W/35L`), `no_signal` 82; after bootstrap the report shows `NORMAL` at trailing 3-hour settled rate `16.67/h` (`boost_active=false`).
2. **Latency/queue integration:** scripted book/print sequences with seeded submit/cancel latencies replay expected FSM transitions/timestamps.
3. **Crash/restart recovery:** working orders canceled (`restart_reconcile`), reserves released, expired filled positions settled once (including two stages per window), no duplicate settlements/redemptions, open positions preserved, stored window fields preserved on reopen.
4. **DB concurrency:** dashboard read-only queries succeed under bot WAL writes; UI cannot write; `PRAGMA journal_mode` returns `wal`; V1 DB rejected by `init_db`.
5. **Dashboard smoke:** empty and seeded DBs render; metric SQL for pace, pace controller, cash-lag, per-strategy PnL matches `report --json`; ephemeral test port only.
6. **Ops/launchd:** plists pass `plutil -lint`; labels exactly `com.jay.turbo-edge.bot`/`com.jay.turbo-edge.ui`; paths/env stay inside repo; bot lock prevents second instance.
7. **Isolation guard test:** scan `src/`, `tests/`, `ops/`, `pyproject.toml` for sibling project names/paths/ports/labels and wallet/signing dependencies; must be absent.

### 8.3 Manual Live-Paper Smoke (not CI)

Run at least 15 minutes against real public feeds on a fresh DB: confirm current/next discovery, both feeds updating, heartbeat `SCANNING` with `feeds_fresh=true`, at least one dashboard refresh, no exceptions, clean shutdown. Strategy performance is measured afterward, not a scaffold gate.

---

## 9. Success Criteria

A V2 implementation is accepted when all of the following are demonstrably true:

1. `SPEC.md` is implemented by Python 3.12 package under `src/turbo_edge/` with CLI commands in §6; pytest passes offline; coverage `>= 85%` with branch coverage on core modules; `ruff check src tests` clean.
2. All §1–§3 numerical rules/boundaries have explicit tests: V2 two stages and three strategies; 5 shares; 960 slots; max 8 global/2 per asset counting filled+working; `$30.00` floor; 4-loss `900s` global cooldown; per-asset `45m` streak cooldown; strict pending-cash exclusion; fee model; latency quantiles; `60s`/`45s` timeouts; `60–150s` redemption lag; pace boost/sustain transition.
3. Deterministic 24h acceptance fixture yields `>= 300` settled, conversion `>= 62.5%`, mixed outcomes per strategy, zero reconcile errors, and identical reruns for same seed; `report --json` and dashboard expose required metrics.
4. Strict paper mode, no wallet/signing/private-key/authenticated-order code/deps; all project data/logs/artifacts stay inside repo; sibling project untouched.
5. Dashboard read-only on `127.0.0.1:8502`, survives empty DB, shows pace vs `13.5/hr`/`300/24h`, pace controller BOOST/NORMAL, cash-lag rejections by strategy/asset, and net PnL for all three strategies.
6. SQLite WAL, single bot writer, read-only UI connection, restart recovery, no duplicate settlement/redemption, fresh V2 schema cutover verified.
7. `plutil -lint` passes for both plists; labels exactly `com.jay.turbo-edge.bot` and `com.jay.turbo-edge.ui`; both `KeepAlive=true`.
8. Short live-paper smoke confirms public feeds connect, heartbeat `SCANNING`, feeds fresh, no unhandled exceptions.

---

## 10. Boundaries

- **Always:**
  - Keep system strictly paper-only; enforce paper-mode guard at startup.
  - Keep `turbo-edge` isolated: own directory/venv/DB/logs/port `8502`/`com.jay.turbo-edge.*` labels.
  - Run tests/lint before commits; keep ledger snapshots append-only.
  - Enforce every risk/realism gate centrally; fail closed on stale feeds, corrupt ledger, or resolution mismatch.
  - Record every order transition and settlement; use UTC.
- **Ask first:**
  - Adding dependencies or changing fee/volatility/latency model.
  - Changing risk thresholds, starting capital, asset universe, concurrency (`8`/`2`), size (`5`), stage boundaries, strategy gates, pace thresholds, or timeouts.
  - Schema changes/migrations after non-simulation `init-db`.
  - Changing ports/launchd labels or anything touching another project.
  - Any work toward real-money execution.
- **Never:**
  - Import wallet/signing libs, handle private keys/seed phrases, or call authenticated order endpoints.
  - Read/write/migrate/drop sibling project files/DBs; bind other project ports; reuse its launchd labels.
  - Submit an order when `order_cost > available_usdc`; count pending redemption as spendable; let available go negative.
  - Allow more than 8 active exposures globally, more than 2 per asset, more than one working order per `(asset,stage)`, or more than one filled order per `(window,asset,stage)`.
  - Delete/rewrite historical ledger rows, settlements, or audit events to hide losses.
  - Silently bypass kill-switch, cooldowns, stage/strategy gates, pace rules, or tests to make a run green.

---

## 11. Out of Scope (Deferred — V3 Backlog)

- Real-money trading / live promotion: wallet, signing, authenticated orders, on-chain redemption.
- Early exits / selling before settlement; stop-loss/bid-exit logic.
- Portfolio-level hedging/correlation controls beyond global/per-asset caps.
- Learned probability models or order-flow features beyond the specified normal-CDF model.
- Historical backtesting UI / parameter optimizer; fixture replay is deterministic verification only.
- Dashboard mutation controls; reset/trading actions stay CLI-only.
- Mobile app / notifications / cloud hosting; local MacBook Air M5 only.
- Multi-account or multi-venue trading; Binance/Gamma/Polymarket public data only.

---

## 12. Binding Defaults & Decisions

These defaults are part of the approved V2 contract; changing them requires an explicit spec update.

1. **Fee schedule:** `shares × fee_rate × p × (1-p)`, BTC `0.05`, others `0.01`, rounded half-up to 5dp USDC; maker `0`; fees expensed at fill.
2. **Kill-switch reset:** `reset-killswitch` re-baselines `day_anchor_equity` to current `total_equity`, clears latch/loss streak, logs event, preserves global cooldown and per-asset streak cooldowns.
3. **UTC rollover anchor:** if not latched, re-anchor daily at `00:00 UTC` to current total equity; latch survives.
4. **Tie handling:** `S_end == S_0` resolves `Up` locally; Gamma verification catches contradictions.
5. **Market slug pattern:** all five assets use `{asset.lower()}-updown-15m-{t_start}`.
6. **V2 strategy defaults:** two independent stages (`stage_early 30–390s`, `stage_lock 420–855s`); priority in early is `streak_fade` then `fair_value_maker`; lock is `window_lock`; fixed 5 shares; no Phase-A retrace cancellation; removed legacy momentum micro-trend and old bounds.
7. **Streak definition:** last 2 completed 15m closes same direction; last 3 directed z values finite with `|sum| <= 3.2`; fade opposite streak; per-asset 45-minute cooldown only on losing `streak_fade`.
8. **Pace controller:** boost if DB age `<60min` OR total settlements `<14` OR trailing 3h settled rate `<13.5/hr`; relax fair edge `.035→.020`, streak max `.45→.47`, lock z `1.10→.90`, lock min ask `.78→.76`.
9. **Schema V2 cutover:** fresh DB required; `schema_meta.schema_version = "2"`; `phase` columns and old uniqueness constraints replaced by stage/strategy and partial unique indexes; `initialized_ts` recorded at init; V1 DB rejected.
10. **Replay scenarios:** `<strategy>_{up|down}_{win|loss}` where side is traded side and `loss` closes opposite it, plus `no_signal`; deterministic IDs `ord:{window_id}:{strategy_name}`; fixture must produce mixed wins/losses for every strategy and `>=300` settled/24h.
11. **Isolation:** turbo-edge uses only its own directory/DB/logs/port `8502`/launchd labels; no sibling project references or shared state.
