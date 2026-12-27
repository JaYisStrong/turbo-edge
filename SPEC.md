# SPEC.md — turbo-edge (Aggressive 15-Minute Crypto Paper Bot)

- **Status:** V1 implementation blueprint — ready for owner approval
- **Workspace:** `/Users/johnpaulculala/projects/turbo-edge`
- **Runtime target:** macOS (Apple Silicon / MacBook Air M5), Python 3.12
- **Mode:** Strictly paper. No wallet signing, private keys, or authenticated order endpoints.
- **Isolation:** Separate directory, `.venv`, database, logs, ports, and launchd labels from `fifteen-edge`.

> **How to read this spec:** Sections 1–4 are the product and domain contract. Sections 5–12 are the implementation, verification, and boundary contract an agent needs to scaffold and test the system without relying on `fifteen-edge`.

---

## 1. Objective & Capital Constraints

- **Target Volume:** 300+ settled paper trades per 24 hours across 5 assets (`BTC`, `ETH`, `SOL`, `XRP`, `DOGE`) on 15-minute Polymarket Up/Down markets (480 total daily windows; requires ~63% window conversion, i.e. `300 / 480 = 62.5%`).
- **Starting Capital:** `$40.00` simulated USDC (`available_usdc = 40.00`, `locked_open_usdc = 0.00`, `pending_redemption_usdc = 0.00`).
- **Concurrency Cap:** Max `1` active position per coin (`5` simultaneous open positions max across the universe).
- **Risk Guardrails:**
  - **Daily Drawdown Kill-Switch:** Halt new entries if `total_equity <= $30.00` (`-$10.00` max daily loss) until manual reset.
  - **Consecutive Loss Cooldown:** Pause entries for `1` full 15-minute window (`900s`) after `4` consecutive settled losses.
  - **Cash Reserve Check:** Never submit an order if `order_cost > available_usdc` (strictly excluding `pending_redemption_usdc`).

### 1.1 Units & Representation

| Concept | Representation |
|---|---|
| Money balances (`*_usdc`) | Integer micro-USDC in SQLite (`1 USDC = 1,000,000`). `$40.00 = 40_000_000`. |
| Prices (`limit_price`, `fill_price`) | Integer `1e-4 USD` ticks (`$0.5300 = 5300`). Tick size `$0.01 = 100`; `$0.001 = 10`. |
| Shares | Integer. Minimum order size is `5` shares. |
| Event timestamps (`*_ts`) | UTC epoch milliseconds (`INTEGER`). |
| Window bounds (`t_start`, `t_end`) | UTC epoch seconds, aligned to 900-second boundaries. |
| `settlement_lag_sec` | Whole seconds. |
| Computations | `Decimal` for prices/fees; `int` for balances and shares. Floats only for statistical signals (returns, volatility, z-score). Never use floats for ledger money. |

### 1.2 Window Definitions

- `t_start = floor(epoch_seconds / 900) * 900`; `t_end = t_start + 900`.
- `window_id = slug = "{asset_lower}-updown-15m-{t_start}"`, e.g. `btc-updown-15m-1767225600`.
- `elapsed = now - t_start` in seconds, `0 <= elapsed < 900`.
- One 15-minute window per asset per `t_start`. Five assets produce `5 × 96 = 480` windows per 24 hours.
- **Favored side:** the outcome (`Up` or `Down`) with the higher live Polymarket `best_ask`. Ties or a one-sided/missing book mean "no favored side / no signal".
- **Direction alignment:** every entry requires the favored side to match the spot direction (Up for positive momentum, Down for negative momentum). A conflicting favored side is never traded.

### 1.3 Account Buckets & Equity

The account has four buckets:

| Bucket | Meaning |
|---|---|
| `available_usdc` | Spendable settled cash. |
| `reserved_usdc` | Cash reserved for working orders (`IN_FLIGHT`, `OPEN`, `CANCEL_PENDING`). Not spendable. |
| `locked_open_usdc` | Cost basis (principal only) of filled, unsettled positions. Not spendable. |
| `pending_redemption_usdc` | Winning payouts awaiting redemption maturity. Not spendable until moved to available. |

```
total_equity = available_usdc + reserved_usdc + locked_open_usdc + pending_redemption_usdc
```

`total_equity` starts at `$40.00`. `reserved_usdc` is the only addition to the three balances named in the source blueprint; it is required so concurrent signals across five assets cannot overspend the same cash. The three named balances keep their exact stated meaning. Open positions are carried at cost basis (not marked to market), so `total_equity` is realized-balance equity before settlement.

**Ledger transition rules (all in one SQLite transaction, each appending an `account_ledger` snapshot):**

1. **Init:** `available = 40_000_000`, others `0`.
2. **Reserve on submit:** `available -= order_cost`; `reserved += order_cost`. Only performed after all risk gates and `order_cost <= available_usdc` pass.
3. **Release on reject/cancel:** `reserved -= order_cost`; `available += order_cost`.
4. **Fill:** `principal = shares × fill_price` and `fee = actual taker fee (0 for maker)`. Then `reserved -= order_cost`; `locked_open += principal`; `available += (order_cost - principal - fee)`. The unspent reserve difference returns to available.
5. **Settlement — win:** `locked_open -= principal`; `pending_redemption += shares × $1.00`. The `$1.00` payout is booked at window close; it is not spendable yet.
6. **Settlement — loss:** `locked_open -= principal`; no payout.
7. **Redemption:** `pending_redemption -= payout`; `available += payout` once `now >= unlock_at`.
8. **Net PnL of a settled trade:** `pnl_net = payout - principal - fee`. The fee is expensed at fill; it is not deducted a second time at settlement.

**`order_cost` definition:** `shares × limit_price + taker_fee(shares, limit_price, asset)`. Even maker-intent orders reserve the taker-fee maximum because an order can cross the spread on arrival. `available_usdc` must never go negative.

### 1.4 Fee Model & Rounding

The Nov 20, 2026 schedule is adopted from the shared research baseline:

```
taker_fee_usdc = round_half_up_5dp(shares × fee_rate[asset] × p × (1 - p))
maker_fee_usdc = 0
fee_rate = {BTC: 0.05, ETH: 0.01, SOL: 0.01, XRP: 0.01, DOGE: 0.01}
```

- `round_half_up_5dp` rounds to 5 decimal USDC, i.e. multiples of `10` micro-USDC.
- Taker fee is computed per executed price level and summed; `p` is the execution price.
- At `p = 0.80` on BTC, per-share fee is `$0.008` (0.80% of the $1/share payout); at `p = 0.93` it is `$0.003255` (0.3255%, i.e. the stated ~0.32%–0.80% band). On 1% tiers the equivalent is lower (`0.16%` down to `0.065%`). This is the fee relief Phase C refers to.
- The per-share fee used in the Phase B edge test is `fee_rate[asset] × ask × (1 - ask)` before order-level rounding.

### 1.5 Risk Engine

All gates are evaluated in this order before a signal can create an order:

1. Bot is not in `RESOLUTION_MISMATCH` / ledger-integrity failure.
2. Feeds fresh (Binance spot and Polymarket book for the asset).
3. Daily kill-switch is not latched.
4. Consecutive-loss cooldown has expired (`now >= cooldown_until`).
5. Asset has no working order and no filled position in this window; no filled entry already exists in this window.
6. The phase has not already used its one submission attempt for this asset/window.
7. Entry signal criteria for the phase hold.
8. `order_cost <= available_usdc`.

Steps 1–6 are gating/risk conditions and are not counted as cash-lag rejections. A candidate that reaches step 8 and fails is written as a `REJECTED` order with reason `insufficient_settled_cash` and is visible on the dashboard. Once a candidate reaches step 8 (pass or cash-reject), that phase's attempt is consumed.

#### Daily Drawdown Kill-Switch

- `daily_loss_limit = $10.00`.
- Maintain `day_anchor_equity` and `equity_floor = day_anchor_equity - $10.00`.
- On a fresh database the anchor is `$40.00`, so the initial floor is exactly `$30.00`.
- At `00:00 UTC`, if the kill-switch is not latched, re-anchor to the latest `total_equity` snapshot before rollover.
- **Trip condition:** `total_equity <= equity_floor` is checked after every ledger mutation and on every engine tick. On trip: latch `killswitch_halted = 1`, cancel all working orders, and block all new entries.
- The latch **never auto-clears** at UTC rollover. Only `turbo-edge reset-killswitch` clears it.
- **Manual reset semantics:** in one transaction, set `day_anchor_equity = current total_equity`, clear `killswitch_halted`, and reset `loss_streak = 0`. Reset does **not** erase an active cooldown; the cooldown expires on its own. Log the reason in `system_events`, deduplicate the CLI action by a reset ID, and append an `account_ledger` snapshot with reason `killswitch_reset`. Re-baselining prevents an immediate re-trip at the old floor.

#### Consecutive-Loss Cooldown

- A settled trade is a loss when `pnl_net < 0` (fees included). Any non-loss settlement resets `loss_streak` to `0`.
- Settlements sharing a `closed_ts` are processed in universe order `BTC, ETH, SOL, XRP, DOGE`, then `window_id`.
- On each loss, increment `loss_streak`. When it reaches `4`:
  - Set `cooldown_until = closed_ts + 900_000 ms`.
  - Reset `loss_streak = 0` for the next cycle.
  - Cancel all working entry orders.
  - Block all new entries while `now < cooldown_until`; entries are allowed again at `now >= cooldown_until`.
- Cooldown is global across all five assets. Filled positions remain open and settle normally during the cooldown. Losses from those settlements count toward the next streak.

---

## 2. Real-Money Latency & Account Lag Model

### 2.1 Network Profile (`PH_FIBER_TO_AMS`)

Latency is sampled independently per submit/cancel event using a **shifted log-normal** distribution so the minimum and both quantiles are exact:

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
- Replay runs use seeded RNG streams; real runs use an OS-random seed recorded in the run metadata.
- Use independent derived streams for submit latency, cancel latency, and settlement lag (`blake2b(seed, purpose, order_id)`), so adding a cancel does not perturb submit latencies.

### 2.2 Order State Machine

```
CREATED -> IN_FLIGHT -> OPEN (resting maker order)
                    \-> FILLED (crossed spread at arrival)
                    \-> REJECTED (settled cash / below 5-share min / insufficient depth)

OPEN -> CANCEL_PENDING -> CANCELED (no fill before cancel arrival)
                       \-> FILLED (traded through prior to cancel arrival)

CREATED -> REJECTED (pre-submit gate: insufficient settled cash, below 5-share min)
```

| State | Meaning |
|---|---|
| `CREATED` | Order row exists; risk gates passed (or the order is a pre-submit cash rejection). A valid order atomically reserves `order_cost` here. |
| `IN_FLIGHT` | `signal_ts` recorded; `arrival_ts = signal_ts + submit_latency_ms`. No book interaction yet. |
| `OPEN` | Arrived without crossing; resting as a maker order at `limit_price`. Only maker-intent orders can rest. |
| `CANCEL_PENDING` | A cancel trigger fired; `cancel_signal_ts` recorded and `cancel_arrival_ts = cancel_signal_ts + cancel_latency_ms`. Order remains fillable until arrival. |
| `FILLED` | Terminal. `fill_ts`, `fill_price` (VWAP), `role` (actual liquidity role), `fee_usdc`, `principal_usdc` recorded. |
| `CANCELED` | Terminal. No fill. Reserved cash is released. |
| `REJECTED` | Terminal. No fill. Reserved cash (if any) is released. `reject_reason` recorded. |

**Rules:**

- Only a `FILLED` order creates a position or can settle. A canceled or rejected order never settles.
- At most one `FILLED` order per `(window_id, asset)` and at most one filled/working order per asset at a time.
- A maker-intent order that arrives with `best_ask <= limit_price` crosses the spread and fills immediately as **taker** (`role = taker`, taker fee applies). An order that rests and later fills is **maker** (fee `0`), including when `best_ask` trades down through its limit.
- `signal_ts` = time the signal snapshot was captured. `arrival_ts = signal_ts + submit_latency_ms`.
- `timeout_ts = arrival_ts + timeout_ms` for resting orders (A: `40_000 ms`, B: `45_000 ms`). Timeout is measured from arrival, not signal.
- When a cancel trigger fires at `t_trigger`, status becomes `CANCEL_PENDING` and `cancel_arrival_ts = t_trigger + cancel_latency_ms`. If a fill condition and cancel arrival share a timestamp, **fill wins** (conservative, avoids optimistic cancellation).
- Taker orders (Phase B taker path, Phase C) are all-or-nothing FAK orders evaluated once at `arrival_ts`: if cumulative ask depth within the limit is at least the requested shares, fill all shares and `CANCELED` does not apply; otherwise transition directly to `REJECTED` with `insufficient_depth`. Unfilled remainders never rest.
- Working orders are canceled (`cancel_reason`) on: timeout, Phase A 45% retrace, window hard cutoff, kill-switch trip, cooldown trigger, feed reset, and restart reconciliation.

**Terminal states:** `FILLED`, `CANCELED`, `REJECTED`.

### 2.3 Fill Realism

#### Taker Fill (at arrival)

Walk recorded ask levels in ascending price order while `price <= limit_price` until `shares` is accumulated. If cumulative depth is insufficient, reject the whole order (`insufficient_depth`). Otherwise:

- `fill_price` = volume-weighted average of the walked levels, quantized to `1e-4 USD`.
- `principal = Σ(level_price × level_shares)`.
- `fee = Σ taker_fee(level_shares, level_price, asset)`.
- No fill may use liquidity that was not visible at or before `arrival_ts`.

#### Maker Fill (while `OPEN` or `CANCEL_PENDING`)

A resting maker bid at price `P` fills only when either condition is true on live Polymarket CLOB data:

1. **Ask-through:** `best_ask <= P` → fill all shares at `P` as maker (`fee = 0`). This is evaluated on every book update.
2. **Trade-print queue clearance:** cumulative `last_trade_price` volume at prices `<= P` since arrival is **strictly greater than** `queue_ahead` → fill all shares at `P` as maker (`fee = 0`).

`queue_ahead` is snapshotted at arrival as the sum of resting bid size at all prices `>= P` (existing size at `P` plus all better bids that have priority). If `P` is above the current best bid, `queue_ahead = 0`.

Additional rules:

- Once a cancel trigger has fired, the order remains fillable until `cancel_arrival_ts`; if no fill occurred by then, it becomes `CANCELED`.
- At `t_close`, any order not already `FILLED` is marked `CANCELED` (`window_close`); no fills are accepted at or after `t_close`.
- A hard cutoff at `elapsed = 870` (`t_close - 30s`) triggers cancellation of every working order.
- Disconnect/reconnect of the Polymarket feed triggers cancellation of working maker orders (`feed_reset`) to avoid modeling missed prints optimistically. New signals resume only when feeds are fresh.

### 2.4 Post-Window Settlement & Redemption Lag

- At window close (`t_close`), resolve the outcome from Binance window close vs. open strike and cross-check against the Polymarket/Gamma resolution.
- **Strike and close definitions:**
  - `open_strike S_0` = `open` of the Binance 1m kline whose `open_time = t_start` (closed and available at `t_start + 60s`).
  - `close_price S_end` = `close` of the Binance 1m kline whose `open_time = t_end - 60s` (closed at `t_end`).
  - Grace period: wait up to `2s` past the relevant availability time (`t_start + 60s` for `S_0`; `t_end` for `S_end`) for the kline. If still missing, fall back to the earliest valid Binance `bookTicker` mid at/after `t_start` for `S_0`, or the latest valid mid at/before `t_end` for `S_end`; record `resolution_source` / `strike_source`.
  - `outcome = Up` if `S_end >= S_0`, else `Down`.
- Settlement is processed as soon as the close kline arrives (or at the `t_end + 2s` fallback); payout lag is always measured from `t_close = t_end`, not from message arrival.
- At `t_close`, for every filled position in that window:
  - Create exactly one `settlements` row with `closed_ts = t_close * 1000`.
  - If won: `payout = shares × $1.00`; `unlock_at = t_close_ms + lag_sec × 1000`; `settlement_lag_sec = lag_sec`.
  - If lost: `payout = 0`; `unlock_at = NULL`; `redeemed_ts = closed_ts`; `settlement_lag_sec = NULL`.
  - `lag_sec` is drawn uniformly as an integer from `60..150` inclusive.
  - Winning payout moves from `locked_open_usdc` to `pending_redemption_usdc`. It does **not** enter available cash.
- A background ledger tick at least once per second:
  - Finds settlements with `payout_usdc > 0 AND redeemed_ts IS NULL AND unlock_at <= now`.
  - Moves `pending_redemption_usdc -> available_usdc`, sets `redeemed_ts = now`, and appends a ledger snapshot.
  - Is idempotent: each settlement is redeemed exactly once.
- `pending_redemption_usdc` is never included in the cash-reserve check. A signal with `order_cost > available_usdc` is rejected even when `pending_redemption_usdc` is large.
- **Gamma verification:** local Binance settlement is provisional-booked for timing. When Gamma reports `outcomePrices`, map `["1","0"] -> Up` and `["0","1"] -> Down`. If it contradicts the local outcome, set `resolution_status = 'mismatch'`, latch a `resolution_mismatch` halt, and do not alter ledger rows automatically; manual review is required. Retry Gamma resolution lookup with backoff, leaving `gamma_verified = 0` until available.

---

## 3. Three-Phase Aggressive Entry Strategy

Each 15-minute window (`00:00` to `15:00`) allows at most **1 filled entry per coin**, evaluated sequentially across three time phases. At most one submission attempt is allowed per phase per coin/window. A canceled order does not count as the filled entry, so a later phase may still enter; a filled order ends all attempts for that coin/window.

| Phase | Window elapsed | Ask band (favored side) | Execution | Size | Cancel/unfilled rule |
|---|---|---|---|---|---|
| `early_impulse` (A) | `01:00–04:30` (`60–270s`) | `$0.53–$0.64` | Maker `GTC`, limit = `best_ask - $0.01` | 6 shares | Cancel if unfilled 40s after arrival, or spot retraces >45% of impulse |
| `mid_momentum` (B) | `05:00–09:30` (`300–570s`) | `$0.65–$0.79` | Maker `GTC` at `best_bid + $0.01`; limited taker alternative | 5 shares | Cancel unfilled maker after 45s; taker is immediate FAK |
| `window_lock_agg` (C) | `10:00–13:45` (`600–825s`) | `$0.80–$0.93` | Taker FAK / marketable limit, limit = `min(best_ask + $0.01, $0.93)` | 5 shares | Immediate fill or reject; never rests |

### 3.1 Shared Signal Calculations

- `mid` = Binance spot midpoint `(best_bid + best_ask) / 2` from `bookTicker`.
- `r_spot = (mid - S_0) / S_0` (simple return from window open strike).
- Signed log distance: `x = ln(mid / S_0)`; Up direction `d = +1`, Down direction `d = -1`.
- `tau_sec = t_end - now_sec` (remaining seconds, clamped at `>= 0`).
- **Volatility (`sigma_1m`):** sample standard deviation (`ddof=1`) of the last 30 completed Binance 1-minute log returns `ln(C_i / C_{i-1})`. Seed the history at startup with Binance REST `/api/v3/klines` (1m, `limit=33`; discard the still-open candle) so at least 31 completed closes (30 returns) exist. Until 30 returns exist or if `sigma_1m <= 0`, Phases B taker and C are disabled; Phase A remains eligible.
- `sigma_rem = sigma_1m × sqrt(tau_sec / 60)`.
- `z = d × x / sigma_rem` (requires `sigma_rem > 0`; for a direction aligned with the sign of `x`, `z > 0`).
- `p_model = Φ(z)` using the standard normal CDF.
- **60-second micro-trend:** compare `mid_t` with the most recent Binance mid whose exchange timestamp is `<= t - 60s` and no older than 70s. Aligned means `d × (mid_t - mid_ref_60) > 0` (strict). If no reference exists, Phase B is skipped.
- All ask/bid bands are inclusive. Price comparisons use `Decimal`/integer ticks, not binary floats.

### 3.2 Phase A — `early_impulse` (`elapsed 60..270s`)

**Signal (all must hold):**

1. `|r_spot| >= 0.14%` (`>= 0.0010` for `BTC`; `>= 0.0014` for all others).
2. Let `d = +1` if `r_spot > 0`, `-1` if `r_spot < 0`; the favored Polymarket side must equal `d` (`Up` for `+1`, `Down` for `-1`).
3. Favored side `best_ask` is within `[$0.53, $0.64]` inclusive.
4. Polymarket book is two-sided and fresh; Binance spot is fresh; `S_0` is known; no working order or fill exists for this asset in this window.

**Execution:**

- `limit_price = best_ask - $0.01` (one tick inside the spread), quantized to the active tick size.
- GTC maker-intent order for **6 shares**.
- Nominal ask-band value is `6 × $0.53..$0.64 = $3.18..$3.84`; actual locked principal at fill is `6 × fill_price` (limit range `$0.52..$0.63`, i.e. `$3.12..$3.78` principal before any fee). Maker fee is zero.
- Timeout: if still unfilled at `arrival_ts + 40s`, send cancel.
- Retrace cancel: while the order is `OPEN`, track the post-signal extreme `E` in the trade direction (`E = max(mid)` for Up; `E = min(mid)` for Down, including the signal mid).
  - Up: `retrace = (E - mid) / (E - S_0)`.
  - Down: `retrace = (mid - E) / (S_0 - E)`.
  - If `retrace > 0.45` (strictly more than 45%), send cancel. The order remains fillable until cancel arrival.

### 3.3 Phase B — `mid_momentum` (`elapsed 300..570s`)

**Signal (all must hold):**

1. Favored side `best_ask` is within `[$0.65, $0.79]` inclusive and is aligned with spot direction.
2. Signed spot displacement from open is at least `0.18%`: `d × r_spot >= 0.0018`, where `d` is the favored side direction.
3. 60-second micro-trend aligns with `d` and is strictly positive in that direction.
4. No working order or fill exists for this asset in this window.

**Execution path 1 — Maker (all assets):**

- Applicable only when `spread = best_ask - best_bid >= $0.02`; with a one-cent spread, `best_bid + $0.01` equals `best_ask` and would be a taker order, not a maker order.
- `limit_price = best_bid + $0.01`, which must be `< best_ask`; GTC maker-intent order for **5 shares**.
- Nominal ask-band value is `5 × $0.65..$0.79 = $3.25..$3.95`; actual locked principal is `5 × fill_price`.
- Cancel if still unfilled at `arrival_ts + 45s`.

**Execution path 2 — Taker alternative (limited):**

- Allowed only when **all** of these hold:
  - Asset is `ETH`, `SOL`, `XRP`, or `DOGE` (`fee_rate = 0.01`). `BTC` is excluded because of its `0.05` fee tier.
  - `spread == $0.01`.
  - Volatility inputs are valid (`sigma_1m > 0`, `tau_sec > 0`).
  - `edge = p_model - best_ask - fee_rate × best_ask × (1 - best_ask) > 0.025` (strictly greater than 2.5%).
- If the spread is one cent, asset is BTC, or edge is not greater than 2.5%, no taker order is submitted; re-evaluate on later ticks while still inside Phase B (no attempt consumed).
- Submit an all-or-nothing FAK taker order for **5 shares** with `limit_price = best_ask`. It fills at arrival against ask depth at prices `<= limit_price`; otherwise `REJECTED` with `insufficient_depth`.
- A maker-intent Phase B order that crosses on arrival is filled as actual taker and pays taker fee; the restriction above governs only orders submitted through the taker path.

### 3.4 Phase C — `window_lock_agg` (`elapsed 600..825s`)

**Signal (all must hold):**

1. Favored side `best_ask` is within `[$0.80, $0.93]` inclusive and is aligned with the sign of `x = ln(mid / S_0)`.
2. Volatility is ready (`sigma_1m > 0`, `tau_sec > 0`).
3. Spot distance from open strike exceeds `1.25×` remaining-time realized volatility: `|x| > 1.25 × sigma_rem` (strictly greater). Equivalently `z > 1.25`.
4. No working order or fill exists for this asset in this window.

**Execution:**

- FAK / marketable limit taker order for **5 shares**, all assets including BTC.
- `limit_price = min(best_ask + $0.01, $0.93)`.
- Walk recorded ask levels at or below `limit_price`; fill all 5 shares at VWAP if depth is sufficient, otherwise `REJECTED` (`insufficient_depth`). The order never rests and has no timeout.
- Nominal ask-band principal is `5 × $0.80..$0.93 = $4.00..$4.65`; actual locked principal is `5 × fill_price` plus the taker fee charged at fill.
- Taker fee at these prices is reduced by the `p(1-p)` fee curve; e.g. BTC per-share fee falls from `$0.0080` at `$0.80` to `$0.003255` at `$0.93`.

### 3.5 Phase Sequencing & Edge Cases

- Phase boundaries are inclusive on both ends: A `[60, 270]`, B `[300, 570]`, C `[600, 825]` seconds elapsed. The gaps `(270, 300)` and `(570, 600)` accept no new signals.
- If a phase's order is still working when the next phase starts, the next phase cannot submit until that order reaches a terminal state. If it becomes `CANCELED` while the next phase is still active, that phase may use its attempt.
- One attempt per phase is enforced by `UNIQUE(window_id, phase)` on `orders`, including pre-submit cash rejections.
- A phase attempt is consumed only when an order row is created (filled/rejected/canceled) — not when a tentative path is skipped (e.g. Phase B one-cent spread without edge, or missing data).
- At most one filled entry per `(window_id, asset)`; after a fill, no further submissions for that asset/window.
- No early exits or sells exist in V1; every filled position is held to window settlement.

---

## 4. Architecture & MacBook Air M5 Deployment

### 4.1 Runtime, Isolation & Guardrails

- **Stack:** Python 3.12 `.venv`, macOS Apple Silicon. SQLite in WAL mode (`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`). `httpx`, `websockets`, `numpy`, `scipy` (normal CDF), `streamlit`, `plotly`; dev: `pytest`, `pytest-cov`, `ruff`.
- **Single writer:** only the bot process writes `data/turbo_edge.db`. The dashboard opens the DB read-only via SQLite URI `file:...?mode=ro`. Dashboard never mutates state or risk controls.
- **Single bot instance:** acquire an exclusive non-blocking `fcntl` lock on `data/locks/bot.lock`. If held, exit non-zero without touching the DB.
- **Strict paper guard:** `TURBO_EDGE_PAPER_MODE=true` is required (default `true`). Any other value or any live-trading flag causes startup failure. No wallet/signing libraries; no authenticated `POST /order` calls.
- **Clock:** real-clock runs check macOS `sntp` offset on startup and log a warning if drift exceeds 500 ms; drift alone does not block paper trading. Replay runs use a virtual clock.
- **Heartbeat:** bot writes `bot_heartbeat` at least once per second. Dashboard shows `OFFLINE` if stale `> 10s`.
- **Recommended env vars:**
  - `TURBO_EDGE_DB_PATH` (default `<repo>/data/turbo_edge.db`)
  - `TURBO_EDGE_LOG_DIR` (default `<repo>/logs`)
  - `TURBO_EDGE_DASHBOARD_PORT` (default `8502`)
  - `TURBO_EDGE_STARTING_EQUITY_USDC` (default `40.00`; read only by `init-db`)
  - `TURBO_EDGE_SEED` (optional live/replay RNG seed; replay defaults to `42`)
  - `TURBO_EDGE_PAPER_MODE=true`

### 4.2 Data Feeds

#### Gamma API — Market Discovery

- Query `GET https://gamma-api.polymarket.com/events/slug/{slug}` for each asset's current window and the next window.
- Parse `markets[0]["clobTokenIds"]` and `markets[0]["outcomes"]` with `json.loads()`. Map each token ID to `Up`/`Down` by outcome name, never by array position alone.
- Handle `404` for future epochs with bounded exponential backoff (`1s, 2s, 4s, ...`, capped at `15s`).
- Pre-fetch and pre-subscribe all `10` next-window tokens (5 assets × 2 outcomes) at least `60s` before epoch rollover; keep current and next window books in the same feed client. Promote next→current at `t_start`; drop expired tokens.
- If discovery fails for an asset/window, that asset does not trade that window; never synthesize or guess token IDs.

#### Binance Spot WebSocket

- Connect to `wss://stream.binance.com:9443/stream`; subscribe to `@bookTicker` and `@kline_1m` for `btcusdt`, `ethusdt`, `solusdt`, `xrpusdt`, `dogeusdt` (10 streams).
- Maintain latest best bid/ask/mid per asset, a 120-second mid ring buffer (supports the `t - 60s` reference with up to 70s tolerance) for micro-trend, completed 1m klines for `S_0`, `S_end`, and `sigma_1m`, plus freshness timestamps.
- Seed 33 recent 1m klines per asset from Binance REST `/api/v3/klines?symbol={SYMBOL}&interval=1m&limit=33` at startup, discard the still-open candle, and keep at least 31 completed closes so volatility is available immediately.
- Reconnect with bounded exponential backoff. A spot feed with no valid update for `> 5s` is stale and blocks new entries for that asset.

#### Polymarket CLOB WebSocket

- Connect to `wss://ws-subscriptions-clob.polymarket.com/ws/market`; subscribe in one socket with `{"assets_ids": [...current + next token IDs...], "type": "market"}`.
- Send literal text `"PING"` every `10s`; intercept non-JSON `"PONG"` text frames before calling `json.loads()`.
- Handle message types:
  - `book`: replace local book snapshot (bids/asks aggregated by price).
  - `price_change`: iterate `price_changes[]`; `size` is the new aggregate resting size at `price`; `"0"` removes the level.
  - `last_trade_price`: update trade-print tape (`price`, `side`, `size`) used for maker queue clearance.
  - `tick_size_change`: update active tick size (`0.01` ↔ `0.001`); re-quantize any new limit prices.
- **Silence watchdog:** force reconnect if zero data frames arrive across subscribed tokens for `> 15s`; on reconnect seed books via `GET https://clob.polymarket.com/book?token_id=<id>`.
- A Polymarket book with no valid update for `> 5s` is stale and blocks new entries. Feed reset/reconnect cancels working maker orders (`feed_reset`) and releases their reserves.
- **Subscriptions are public/read-only.** No API credentials are used.

### 4.3 SQLite Schema (`data/turbo_edge.db`)

All monetary columns (including `pnl_net` and `total_equity`) are integer micro-USDC; all `*_ts` event timestamps are UTC epoch ms. Money columns shown with the names required by the blueprint. Schema version is stored in `schema_meta`.

| Table | Required columns and purpose |
|---|---|
| `account_ledger` | `seq INTEGER PRIMARY KEY AUTOINCREMENT`, `ts`, `available_usdc`, `reserved_usdc`, `locked_open_usdc`, `pending_redemption_usdc`, `total_equity`, `reason`, `ref_id`. Append-only snapshot on every ledger mutation; never updated/deleted. |
| `orders` | `order_id TEXT PRIMARY KEY`, `window_id`, `asset`, `phase`, `side` (`Up`/`Down`), `intent_role`, `role` (`maker`/`taker`, actual at fill), `limit_price`, `fill_price NULL`, `requested_shares`, `shares` (filled qty; 0 until filled), `principal_usdc`, `fee_usdc`, `order_cost_usdc`, `signal_ts`, `arrival_ts NULL`, `fill_ts NULL`, `timeout_ts NULL`, `cancel_signal_ts NULL`, `cancel_arrival_ts NULL`, `terminal_ts NULL`, `status`, `reject_reason NULL`, `cancel_reason NULL`, `queue_ahead NULL`, `signal_snapshot_json`, `created_ts`, `updated_ts`. `UNIQUE(window_id, phase)`; unique partial indexes enforce at most one non-terminal order per asset and at most one `FILLED` order per `(window_id, asset)`. |
| `settlements` | `order_id TEXT PRIMARY KEY REFERENCES orders`, `window_id`, `asset`, `phase`, `side`, `shares`, `cost_basis_usdc`, `fee_usdc`, `payout_usdc`, `pnl_net`, `won`, `closed_ts`, `unlock_at NULL`, `redeemed_ts NULL`, `settlement_lag_sec NULL`, `open_strike`, `close_price`, `resolution_source`, `gamma_outcome NULL`, `gamma_verified INTEGER DEFAULT 0`, `resolution_status` (`provisional`/`verified`/`mismatch`). `UNIQUE(window_id, asset)`, `UNIQUE(order_id)`. |
| `windows` | `window_id TEXT PRIMARY KEY`, `asset`, `t_start`, `t_end`, `slug`, `up_token_id`, `down_token_id`, `open_strike NULL`, `close_price NULL`, `outcome NULL`, `gamma_outcome NULL`, `resolution_status`, `created_ts`, `updated_ts`. `UNIQUE(asset, t_start)`. |
| `risk_state` | Singleton `id = 1`: `day_utc`, `day_anchor_equity_usdc`, `killswitch_halted`, `killswitch_reason`, `killswitch_ts`, `loss_streak`, `cooldown_until`, `last_settlement_ts`, `updated_ts`. |
| `system_events` | `id`, `ts`, `kind`, `payload_json`. Audit for kill-switch resets, feed resets, resolution mismatches, restarts, recovery actions. |
| `bot_heartbeat` | Singleton `id = 1`: `ts`, `pid`, `status`, `detail_json`. |
| `schema_meta` | `key TEXT PRIMARY KEY`, `value TEXT`. Schema version and config fingerprint. |

Required indexes: `orders(window_id, asset)`, `orders(status, timeout_ts)`, `orders(status, cancel_arrival_ts)`, `settlements(closed_ts)`, `settlements(payout_usdc, redeemed_ts, unlock_at)`, `account_ledger(ts)`.

**Deterministic IDs:** `order_id = "ord:{window_id}:{phase}"` (one attempt per phase, so this is stable and idempotent); `settlements.order_id` reuses it; window IDs are the slug; administrative reset events use a UUIDv4.

**Enums:**

- `orders.status`: `CREATED`, `IN_FLIGHT`, `OPEN`, `CANCEL_PENDING`, `FILLED`, `CANCELED`, `REJECTED`.
- `orders.phase`: `early_impulse`, `mid_momentum`, `window_lock_agg`.
- `reject_reason`: `insufficient_settled_cash`, `insufficient_settled_cash_at_arrival`, `below_min_shares`, `insufficient_depth`, `stale_data`, `window_closed`, `ledger_integrity`.
- `cancel_reason`: `timeout`, `retrace_45pct`, `window_close`, `risk_killswitch`, `risk_cooldown`, `feed_reset`, `restart_reconcile`.
- `asset` universe, in ordering priority: `BTC`, `ETH`, `SOL`, `XRP`, `DOGE`.

### 4.4 Startup Recovery

On `run` startup, inside the bot lock:

1. Ensure schema exists and run migrations; verify the latest ledger snapshot reconciles with:
   - sum of unsettled filled-position principals,
   - open working-order reserves,
   - unredeemed winning payouts,
   - and `total_equity`. Fail closed (no trading, `ledger_integrity` event) on mismatch.
2. Cancel any non-terminal orders left by a prior process: status `CANCELED`, reason `restart_reconcile`, release their reserves, append a ledger snapshot. A crash cannot leave phantom `IN_FLIGHT` orders.
3. Settle any filled positions whose window has already closed and lacks a settlement row (recover close price from DB or Binance REST kline; never drop the position).
4. Redeem any matured winning payouts (`unlock_at <= now`).
5. Discover current/next windows and start feeds. Entries remain blocked until required feeds are fresh.

### 4.5 Read-Only Dashboard & Daemons

- **Dashboard:** Read-only Streamlit on `localhost:8502`, separate process and separate launchd agent. Do not bind `8501` or `8504`; do not read `fifteen-edge` files or its database. (Observed: the existing `fifteen-edge` plist launches on port `8504`; turbo-edge is `8502`-only.)
- **Auto-refresh:** 5-second refresh; empty-DB states must render without errors.
- **Views/metrics:**
  - Header/status: `SCANNING`, `WORKING`, `OPEN`, `COOLDOWN`, `KILL_SWITCH`, `FEED_DEGRADED`, or `OFFLINE`; paper mode badge; heartbeat age; kill-switch state and cooldown countdown.
  - Balances and equity: available, reserved, locked open, pending redemption, total equity; equity curve; feed freshness.
  - **24h trade pace:** `settled_24h = COUNT(settlements WHERE closed_ts > now - 24h)`; `trades/hr = settled_24h / 24.0`; target `12.5/hr` and `300/24h`; progress; window conversion = distinct settled `(window_id, asset)` in trailing 24h ÷ 480 (target `>= 300/480 = 62.5%`). Optionally show trailing 60-minute count alongside.
  - **Cash-lag bottleneck rejections:** trailing-24h count and blocked notional for orders with `status = REJECTED` and `reject_reason IN ('insufficient_settled_cash', 'insufficient_settled_cash_at_arrival')`, broken down by phase/asset, shown alongside `pending_redemption_usdc` and `available_usdc`.
  - **Net PnL by phase:** for `early_impulse`, `mid_momentum`, `window_lock_agg`: trade count, win rate, fees, gross payout, and `SUM(pnl_net)` (trailing 24h and all-time). Use Plotly bar/table.
  - Recent orders, working orders, open positions, settlements, and system events.
- **No mutation controls in the UI.** Kill-switch reset is CLI-only.
- **Status precedence for `bot_heartbeat.status`:** `KILL_SWITCH` → `COOLDOWN` → `FEED_DEGRADED` → `OPEN` (any filled unsettled position) → `WORKING` (any non-terminal order) → `SCANNING`. Dashboard reports `OFFLINE` when heartbeat is older than 10s.

**launchd agents (macOS):**

| Label | Purpose | Key plist settings |
|---|---|---|
| `com.jay.turbo-edge.bot` | `python -m turbo_edge run` | `RunAtLoad = true`, `KeepAlive = true`, `ThrottleInterval = 10`, `WorkingDirectory = /Users/johnpaulculala/projects/turbo-edge` |
| `com.jay.turbo-edge.ui` | `python -m turbo_edge dashboard --port 8502` | `RunAtLoad = true`, `KeepAlive = true`, `ThrottleInterval = 10`, `WorkingDirectory = /Users/johnpaulculala/projects/turbo-edge` |

- Plists live in `ops/launchd/` and are validated with `plutil -lint` before install. `ProgramArguments` use the absolute interpreter `/Users/johnpaulculala/projects/turbo-edge/.venv/bin/python` followed by `-m turbo_edge ...`.
- Both set `TURBO_EDGE_PAPER_MODE=true`, `TURBO_EDGE_DB_PATH=/Users/johnpaulculala/projects/turbo-edge/data/turbo_edge.db`, `TURBO_EDGE_LOG_DIR=/Users/johnpaulculala/projects/turbo-edge/logs`, `PYTHONUNBUFFERED=1`; stdout/stderr go to `logs/*.launchd.out.log` and `logs/*.launchd.err.log`.
- Install by copying/symlinking plists to `~/Library/LaunchAgents/` and bootstrapping them. Never reuse or modify `com.fifteen-edge.*` labels.
- If launchd restarts the bot, the single-instance lock and startup recovery rules apply.

### 4.6 Logging

- Structured JSON logs (one object per line) to `logs/bot.log` (rotating) and stderr; UI logs to `logs/ui.log`.
- Every order transition logs `order_id`, `status`, `ts`, `asset`, `phase`, `side`, `limit_price`, and reason. Never log secrets (none are required).

---

## 5. Capability Map, Build Order & Project Structure

| Module id | Responsibility | Depends on |
|---|---|---|
| `core` | Config, clock, SQLite schema/migrations, money types, pure fee math, ledger, risk state, lockfile | — |
| `market-data` | Gamma discovery, Binance WS/REST, Polymarket WS/book, volatility & signal snapshots | `core` |
| `execution` | Latency sampler, order FSM, maker/taker fill simulation, cancel races, order persistence | `core`, `market-data` |
| `strategy` | Phase A/B/C signal evaluation, phase sequencing, per-coin gating, sizing/limits | `core`, `market-data`, `execution` |
| `settlement` | Window close resolution, Gamma verification, payouts, redemption tick, recovery | `core`, `market-data`, `execution` |
| `simulation` | Virtual clock, seeded replay runner, fixture loader, reporting | `core` through `settlement` |
| `dashboard` | Read-only analytics queries and Streamlit UI | `core` (read-only DB) |
| `ops` | CLI, real-time engine loop, heartbeat, launchd plists/scripts | all modules above |

**Build order:** `core` → `market-data` → `execution` → `strategy` → `settlement` → `simulation` → `dashboard` → `ops`.

```
~/projects/turbo-edge/
├── SPEC.md
├── README.md
├── pyproject.toml
├── .env.example
├── .gitignore                      # .venv/, data/*.db*, logs/, __pycache__/, .pytest_cache/
├── src/
│   └── turbo_edge/
│       ├── __init__.py
│       ├── __main__.py             # python -m turbo_edge
│       ├── cli.py                  # init-db, run, dashboard, reset-killswitch, report
│       ├── config.py               # env/paths/constants, paper-mode guard
│       ├── clock.py                # real vs virtual clock, NTP drift check
│       ├── money.py                # micro-USDC, price ticks, fee math, rounding
│       ├── domain.py               # enums, dataclasses, signal/order/settlement records
│       ├── db.py                   # WAL connection, migrations, schema, read-only helper
│       ├── ledger.py               # reserve/release/fill/settle/redeem transitions, snapshots
│       ├── risk.py                 # kill-switch, anchor, cooldown, entry gate order
│       ├── latency.py              # shifted log-normal sampler + seeded streams
│       ├── discovery.py            # Gamma slug lookup, token mapping, rollover prefetch
│       ├── feeds_binance.py        # spot WS, REST kline seed, freshness
│       ├── feeds_polymarket.py     # CLOB WS, book/tape state, PING/PONG, watchdog
│       ├── volatility.py           # sigma_1m, sigma_rem, z, p_model, micro-trend
│       ├── strategy.py             # pure phase signal evaluators + limits
│       ├── orderbook.py            # local book, queue_ahead, ask-depth walk, trade tape
│       ├── execution.py            # order FSM, fill/cancel rules, persistence
│       ├── settlement.py           # close resolution, Gamma check, redemption tick
│       ├── engine.py               # event loop wiring feeds -> strategy -> execution -> ledger
│       ├── replay.py               # fixture-driven deterministic virtual-clock run
│       ├── analytics.py            # dashboard metric queries (read-only)
│       └── dashboard.py            # Streamlit app
├── tests/
│   ├── conftest.py
│   ├── fixtures/                   # recorded WS frames, Gamma JSON, 24h synthetic replay
│   ├── test_money.py
│   ├── test_latency.py
│   ├── test_ledger_risk.py
│   ├── test_strategy.py
│   ├── test_orderbook_execution.py
│   ├── test_discovery_feeds.py
│   ├── test_settlement.py
│   ├── test_replay_24h.py
│   ├── test_dashboard.py
│   └── test_ops.py
├── ops/
│   ├── launchd/
│   │   ├── com.jay.turbo-edge.bot.plist
│   │   └── com.jay.turbo-edge.ui.plist
│   └── install_launchd.sh
├── data/                           # created by init-db; *.db gitignored; locks/ gitignored
└── logs/                           # runtime logs; gitignored
```

Keep pure logic (fee math, signals, latency, fill/cancel rules, risk transitions) free of network and Streamlit imports so it is unit-testable. Network clients translate wire messages into domain events; the engine owns orchestration.

---

## 6. Commands

All commands are run from `~/projects/turbo-edge` after editable install.

```bash
# Setup
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Database
python -m turbo_edge init-db --db data/turbo_edge.db

# Live-feed paper run (real clock; never live-money)
python -m turbo_edge run --db data/turbo_edge.db --seed 42

# Deterministic offline replay / simulation (virtual clock, fast)
python -m turbo_edge run --db data/sim.db --replay tests/fixtures/day_24h.jsonl --seed 42

# Read-only dashboard
python -m turbo_edge dashboard --db data/turbo_edge.db --port 8502

# Manual kill-switch reset (audited)
python -m turbo_edge reset-killswitch --db data/turbo_edge.db --reason "reviewed drawdown"

# Reporting
python -m turbo_edge report --db data/turbo_edge.db --since-hours 24 --json

# Tests / quality
python -m pytest -q
python -m pytest --cov=turbo_edge --cov-report=term-missing --cov-fail-under=85
ruff check src tests

# launchd validation and lifecycle (after plists are installed)
plutil -lint ops/launchd/com.jay.turbo-edge.bot.plist ops/launchd/com.jay.turbo-edge.ui.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.jay.turbo-edge.bot.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.jay.turbo-edge.ui.plist
launchctl kickstart -k "gui/$(id -u)/com.jay.turbo-edge.bot"
launchctl print "gui/$(id -u)/com.jay.turbo-edge.bot"
```

- `turbo-edge` and `python -m turbo_edge` are equivalent console entry points.
- `run` always runs in paper mode. There is no `--live` flag. Unknown flags must fail, not silently degrade.
- `run --replay PATH` never touches the network; it requires `--db` (or env) pointing to a non-production simulation DB and defaults `--seed 42`.
- `report` is read-only and prints the same core metrics as the dashboard.
- `reset-killswitch` is the only supported way to clear a latched kill-switch; it is audited and additive.

---

## 7. Code Style

- Python 3.12, PEP 8, 4-space indentation, max line length 100, full type hints on public functions, `from __future__ import annotations`, dataclasses (`slots=True`) and `Enum`/`StrEnum` for domain values.
- Pure functions for fees, latency sampling, signals, queue math, fill checks, and risk decisions. No hidden global mutable state; inject clock, RNG, and repositories.
- All DB mutations run inside explicit transactions; append ledger snapshots via one helper so invariants cannot be bypassed.
- Compute money with `Decimal` and integer micro-USDC only; do not mix floats and money.
- Canonical example:

```python
from decimal import Decimal, ROUND_HALF_UP

MICRO_PER_USD = 1_000_000
FEE_QUANTUM_USD = Decimal("0.00001")
ONE = Decimal("1")
FEE_RATE = {
    "BTC": Decimal("0.05"),
    "ETH": Decimal("0.01"),
    "SOL": Decimal("0.01"),
    "XRP": Decimal("0.01"),
    "DOGE": Decimal("0.01"),
}


def taker_fee_usdc(shares: int, price: Decimal, asset: str) -> int:
    """Fee in micro-USDC, rounded half-up to 5 decimal USDC."""
    raw_usd = Decimal(shares) * FEE_RATE[asset] * price * (ONE - price)
    rounded_usd = raw_usd.quantize(FEE_QUANTUM_USD, rounding=ROUND_HALF_UP)
    return int(rounded_usd * MICRO_PER_USD)


def maker_fee_usdc(shares: int, price: Decimal, asset: str) -> int:
    return 0
```

- Naming: modules/functions `snake_case`; classes `PascalCase`; constants `UPPER_SNAKE`; DB columns as specified. Phase names are exactly `early_impulse`, `mid_momentum`, `window_lock_agg`.
- Error handling: validate at boundaries; fail closed on feed/config/ledger-integrity errors; log structured context; never swallow exceptions in order/ledger transitions.

---

## 8. Testing Strategy

**Framework:** `pytest`, with `pytest-cov`. All tests run offline and deterministically: no live WebSocket/HTTP, no wall-clock sleeps. Use seeded RNGs, a virtual clock, injected feed/book snapshots, and recorded fixtures. Coverage target: overall `>= 85%`, with branch-level coverage of `money`, `ledger`, `risk`, `latency`, `strategy`, `orderbook`, `execution`, and `settlement`.

### 8.1 Unit Tests (required cases)

**Money, fees, ledger, risk**

- Fee formula: maker fee always 0; BTC 5% tier and 1% tiers; 5-decimal half-up rounding; multi-level taker fee; Phase C examples (`5 BTC @ .80 -> fee 0.04000`; `5 BTC @ .93 -> fee 0.01628`).
- Ledger transitions: initial funding; reserve; release; fill (maker and taker, price improvement, fee reserve refund); win settlement; loss settlement; redemption only at/after `unlock_at`; invariance of `total_equity` across reserve/release, and correct equity changes on fills, settlements, redemptions.
- Cash never goes negative; `order_cost > available_usdc` rejects even if `pending_redemption_usdc` is large; a reserved order cannot be double-spent by a concurrent signal; pending cash is never spendable early.
- Kill-switch: trips at `total_equity <= floor` (exactly `$30.00` on day 1), not at one micro-USDC above; cancels working orders; blocks entries; stays latched across UTC rollover; manual reset re-anchors to current equity, clears latch, logs event; reset does not erase an active cooldown.
- Cooldown: 3 losses do not trigger; 4th loss sets `cooldown_until = closed_ts + 900s`, resets streak, cancels working orders; blocked for `now < cooldown_until`, allowed at equality; any non-loss resets streak; deterministic ordering for simultaneous settlements; persists across restart.
- Per-coin rules: no second working order; no second fill in a window; blocked next phase while prior order works; allowed after cancel if still in next phase; one phase attempt only.

**Latency & order execution**

- Shifted log-normal sampler: samples are always `>= min`; large-sample median and p95 within tolerance of `260/440 ms` (submit) and `220/380 ms` (cancel); seeded determinism; independent streams.
- Submit latency: status is `IN_FLIGHT` before `arrival_ts`; book movements during flight affect arrival decision; crossed-at-arrival fills as taker with taker fee.
- Maker resting: ask-through fills full size at limit as maker; trade print at `<= P` with cumulative volume `<= queue_ahead` does not fill; strictly greater clears and fills; prints above `P` or volume before arrival do not count; queue snapshot sums all bids at `>= P`; order resting above best bid has `queue_ahead = 0`.
- Taker walk: multi-level VWAP, limit cap, strict limit eligibility, insufficient depth rejects entire order; no resting remainder; exact fee per level.
- Cancel race: timeout fires from arrival; cancel latency delays terminal `CANCELED`; fill before cancel arrival yields `FILLED`; cancel arrival before a later fill yields `CANCELED`; fill wins timestamp ties; Phase A retrace formula and `> 45%` boundary; hard cutoff at `elapsed = 870`; no fill at/after close.
- Rejections: below 5 shares; insufficient cash at submit writes `REJECTED` + `insufficient_settled_cash` with no reservation; arrival cash/depth rejection; no ledger drift.

**Strategy & market data**

- Phase boundaries: inclusive starts/ends A `[60,270]`, B `[300,570]`, C `[600,825]`; no signals in gaps; half-open tests around each boundary.
- Phase A: BTC `0.10%` vs others `0.14%` threshold; inclusive ask band `.53/.64`; ask out-of-band rejected; direction/favored-side mismatch rejected; side selection `Up`/`Down`; limit `ask - .01`; 6 shares; retrace Up and Down formulas.
- Phase B: signed displacement `>= .18%`; inclusive ask band `.65/.79`; 60s micro-trend strict sign and stale-reference skip; spread `.02+` maker at `bid + .01`; spread `.01` maker impossible; taker only ETH/SOL/XRP/DOGE when `edge > .025` (exact boundary rejected); BTC never takes in Phase B; 5 shares; 45s timeout.
- Phase C: inclusive ask band `.80/.93`; `|x| > 1.25 × sigma_rem` strict boundary; vol not ready → skip; limit `min(ask + .01, .93)`; 5 shares; FAK all-or-nothing; BTC allowed with 5% fee.
- Volatility: 30 completed 1m returns, sample stdev (`ddof=1`), 60-second alignment, `sigma_rem` scaling, zero-variance handling, fallback source handling.
- Gamma discovery: token/outcome mapping (Up/Down not positional assumptions), 404 backoff, pre-subscribe next 10 tokens 60s ahead, rollover promotion, failure blocks only affected asset; Binance/Polymarket parsers handle `book`, `price_change` aggregate sizes/zero removal, `last_trade_price`, `tick_size_change`, `PONG`, and silence watchdog.
- Fixture feed replay: deterministic event ordering; same fixture + seed → identical order/settlement rows.

### 8.2 Integration & System Tests

1. **24-hour synthetic replay acceptance:** fixture contains 5 assets × 96 aligned windows with enough qualifying signals to produce `>= 300` filled-and-settled trades (conversion `>= 62.5%`). Run with virtual clock and seed. Assert:
   - `settled_count_24h >= 300` and conversion `>= 300/480`;
   - no invariant breach: `available >= 0`, never spend pending/reserved, one fill/coin/window, `<= 5` open, `<= 1` per coin;
   - every win has `settlement_lag_sec` in `60..150`; redemption occurs only at/after `unlock_at`; payout counted once;
   - kill-switch and cooldown fire at exact configured thresholds when fixture includes loss runs;
   - deterministic repeated run yields identical orders/settlements (ignoring DB file metadata).
2. **Latency/queue integration:** scripted book and print sequences with submit/cancel latencies replay the expected state transitions and timestamps.
3. **Crash/restart recovery:** start `run` mid-day, terminate, restart; working orders canceled with `restart_reconcile`, reserves released, unresolved expired positions settled once, no duplicate settlements/redemptions, open positions preserved.
4. **DB concurrency:** while bot writes continuously, dashboard read-only queries succeed under WAL; UI cannot write; `PRAGMA journal_mode` returns `wal`.
5. **Dashboard smoke:** empty DB and seeded DB render HTTP 200; verify metric SQL for pace, cash-lag rejections, and per-phase PnL matches `report --json`; launch only on an ephemeral test port.
6. **Ops/launchd:** plists pass `plutil -lint`; labels exactly `com.jay.turbo-edge.bot` and `com.jay.turbo-edge.ui`; paths and env point only inside `~/projects/turbo-edge`; bot lock prevents a second instance.
7. **Isolation guard test:** grep/import checks confirm no `fifteen_edge` imports, no `fifteen-edge` paths/DB, no port `8501` or `8504` bindings, and no wallet/signing libraries in dependencies or source.

### 8.3 Manual Live-Paper Smoke (not CI)

Run for at least 15 minutes against real public feeds with a fresh DB: confirm discovery of current/next windows, both feeds updating, heartbeat, at least one rendered dashboard refresh, no exceptions, and clean shutdown. Do not count this as a strategy acceptance test.

---

## 9. Success Criteria

A V1 scaffold is accepted when all of the following are demonstrably true:

1. `SPEC.md` is implemented by a Python 3.12 package under `src/turbo_edge/` with the CLI commands in §6; `python -m pytest -q` passes offline and coverage is `>= 85%` (core modules branch-covered).
2. All §1–§3 numerical rules and boundaries have explicit tests: 300+ trades/24h synthetic replay, `~63%` conversion, `$40.00` start, 5 assets, 1 per coin/5 open, `$30.00` floor, 900s cooldown after 4 losses, strict cash-reserve exclusion of pending redemption, fee model, latency quantiles, 40s/45s timeouts, 60–150s lag.
3. Deterministic replay of the 24h acceptance fixture yields identical results for the same seed and reports the required metrics via both `report --json` and the dashboard.
4. The bot is strict paper mode and contains no wallet/signing/private-key/authenticated-order code or dependencies. Project code, data, logs, and test artifacts stay under `~/projects/turbo-edge`; the only external write is the explicit launchd plist install into `~/Library/LaunchAgents/`. `fifteen-edge` is untouched.
5. Dashboard is read-only, serves on `localhost:8502`, survives an empty DB, and correctly shows pace vs. `12.5/hr`, cash-lag bottleneck rejections, and net PnL for all three phases.
6. SQLite runs in WAL mode with a single bot writer, read-only UI connection, restart recovery, and no duplicate settlement/redemption.
7. `plutil -lint` passes for the two plists, labels are exactly `com.jay.turbo-edge.bot` and `com.jay.turbo-edge.ui`, and both have `KeepAlive = true`.
8. A short live-paper smoke run confirms both public feeds connect, heartbeat updates, and no unhandled exceptions occur. (Strategy performance in live paper is measured afterward, not a scaffold gate.)

---

## 10. Boundaries

- **Always:**
  - Keep the system strictly paper-only; enforce the paper-mode guard at startup.
  - Keep `turbo-edge` fully isolated: own directory, venv, DB, logs, port `8502`, and `com.jay.turbo-edge.*` labels.
  - Run tests before commits and keep ledger snapshots append-only.
  - Enforce every risk gate and invariant centrally; fail closed on stale feeds, corrupt ledgers, or resolution mismatches.
  - Record every order transition and settlement; use UTC.
- **Ask first:**
  - Adding dependencies or changing the fee/volatility/latency model.
  - Changing risk thresholds, starting capital, asset universe, concurrency, phase bands, sizes, or timeouts.
  - Schema changes/migrations after `init-db` has been used on non-simulation data.
  - Changing ports, launchd labels, or anything that could touch `fifteen-edge`.
  - Any work toward real-money execution or live order endpoints (outside V1).
- **Never:**
  - Import wallet/signing libraries, handle private keys/seed phrases, or call authenticated order endpoints.
  - Read, write, migrate, or drop `fifteen-edge` files/databases; bind `8501` or `8504`; reuse `com.fifteen-edge.*` labels.
  - Submit an order when `order_cost > available_usdc`; count `pending_redemption_usdc` as spendable; let `available_usdc` go negative.
  - Allow more than one filled entry per coin/window, more than one working order per coin, or more than five open positions.
  - Delete or rewrite historical ledger rows, settlements, or audit events to hide losses.
  - Silently bypass kill-switch, cooldown, phase gating, or tests to make a run "green."

---

## 11. Out of Scope (Deferred — V2 Backlog)

- **Real-money trading / live promotion:** wallet integration, signing, authenticated CLOB orders, on-chain redemption, and live capital. Deferred until paper evidence justifies a separate live spec.
- **Early exits / selling before settlement:** V1 holds every filled position to settlement; no stop-loss sells or bid-exit logic.
- **Portfolio-level hedging/correlation controls:** beyond one position per coin and five total, no cross-asset netting or correlation model.
- **ML or alternative probability models:** V1 uses the specified normal-CDF model only for Phase B taker edge; no learned models or order-flow features.
- **Prior-window streak backfill:** not required by the three-phase strategy; startup only recovers open trades, settlements, and current/next markets.
- **Historical backtesting UI / parameter optimizer:** replay fixtures are for deterministic verification; no research workbench.
- **Dashboard controls:** no reset/trading buttons; CLI-only administration.
- **Mobile app / notifications / cloud hosting:** local MacBook Air M5 deployment only.
- **Multi-account or multi-venue trading:** Binance and Polymarket public data only; no other exchanges/venues.

---

## 12. Open Questions & Binding Defaults

These are non-blocking because the defaults below are part of this V1 blueprint. The owner should confirm or override them before scaffolding; if not overridden, the defaults are binding.

1. **Fee schedule:** Confirm the Nov 20, 2026 formula `shares × fee_rate × p × (1 - p)` with BTC `0.05` and ETH/SOL/XRP/DOGE `0.01`, rounded half-up to 5 decimal USDC. The Phase C wording (0.32%–0.80% of the $1 payout) matches the BTC 5% tier under this formula.
2. **Kill-switch reset:** Confirm that `reset-killswitch` re-baselines `day_anchor_equity` to current `total_equity` (chosen) rather than restoring `$40.00` or using a permanently fixed `$30.00` floor.
3. **UTC rollover anchor:** Confirm daily re-anchoring to equity at `00:00 UTC` (chosen) rather than keeping the initial `$40.00` anchor forever.
4. **Tie handling:** `S_end == S_0` resolves `Up` locally (chosen; Gamma verification catches any mismatch). Confirm if Polymarket's rule differs.
5. **Market slug pattern:** Confirm Gamma exposes all five 15-minute markets as `btc-updown-15m-{t_start}`, `eth-updown-15m-{t_start}`, `sol-updown-15m-{t_start}`, `xrp-updown-15m-{t_start}`, and `doge-updown-15m-{t_start}` (chosen, matching the shared discovery pattern). If BTC uses a different slug, discovery must fail closed for BTC until updated.
6. **`fifteen-edge` port note:** The task brief refers to `fifteen-edge` on `8501`, while its checked-in plist currently launches on `8504`. `turbo-edge` uses only `8502` and avoids all three ports; no action is proposed for `fifteen-edge`.
