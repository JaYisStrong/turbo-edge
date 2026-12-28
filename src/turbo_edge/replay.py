"""Deterministic synthetic replay driver.

The 24h fixture is compact JSONL: one line per asset/window scenario. The runner expands
each line into realistic 1m open/close klines, timestamped spot, book, signal and fill
events, drives the same Engine used live, and returns summary metrics.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from turbo_edge.db import Database, init_db
from turbo_edge.discovery import WINDOW_SECONDS, slug_for
from turbo_edge.domain import Side, Strategy, Window
from turbo_edge.engine import Engine
from turbo_edge.money import ASSETS, format_usdc

STRATEGY_SCENARIOS: dict[str, tuple[Strategy, Side, bool]] = {}
for _strategy in (
    Strategy.STREAK_FADE,
    Strategy.FAIR_VALUE_MAKER,
    Strategy.WINDOW_LOCK,
):
    for _side in (Side.UP, Side.DOWN):
        side_token = _side.value.lower()
        STRATEGY_SCENARIOS[f"{_strategy.value}_{side_token}_win"] = (
            _strategy,
            _side,
            True,
        )
        STRATEGY_SCENARIOS[f"{_strategy.value}_{side_token}_loss"] = (
            _strategy,
            _side,
            False,
        )

SCENARIOS = frozenset({*STRATEGY_SCENARIOS, "no_signal"})

BASE_PRICES: dict[str, Decimal] = {
    "BTC": Decimal("90000"),
    "ETH": Decimal("3000"),
    "SOL": Decimal("150"),
    "XRP": Decimal("2.2"),
    "DOGE": Decimal("0.2"),
}
ASSET_INDEX: dict[str, int] = {asset: index for index, asset in enumerate(ASSETS)}
SEED_KLINES = 120
SEED_DRIFT = Decimal("0.00008")
SEED_WIGGLE = Decimal("0.0008")
KLINE_WIGGLE = Decimal("0.0008")
CLOSE_MOVE = Decimal("0.0025")
NO_SIGNAL_MOVE = Decimal("0.0002")

PRIORITY_CLOSE = 0
PRIORITY_OPEN = 1
PRIORITY_KLINE = 2
PRIORITY_SPOT = 3
PRIORITY_BOOK_UP = 4
PRIORITY_BOOK_DOWN = 5


class ReplayError(RuntimeError):
    """Invalid fixture or non-fresh replay database."""


@dataclass(frozen=True, slots=True)
class FixtureLine:
    asset: str
    t_start: int
    scenario: str


@dataclass(frozen=True, slots=True)
class ReplayEvent:
    ts_ms: int
    priority: int
    asset_index: int
    order: int
    kind: str
    asset: str
    payload: Any


def load_fixture(path: str | Path) -> list[FixtureLine]:
    lines: list[FixtureLine] = []
    seen: set[tuple[str, int]] = set()
    with Path(path).open(encoding="utf-8") as handle:
        for lineno, raw in enumerate(handle, start=1):
            text = raw.strip()
            if not text or text.startswith("#"):
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ReplayError(f"invalid JSON on fixture line {lineno}") from exc
            asset = item.get("asset")
            scenario = item.get("scenario")
            try:
                t_start = int(item["t_start"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ReplayError(f"invalid t_start on fixture line {lineno}") from exc
            if asset not in ASSETS:
                raise ReplayError(f"unknown asset {asset!r} on fixture line {lineno}")
            if t_start % WINDOW_SECONDS != 0:
                raise ReplayError(f"unaligned t_start {t_start} on fixture line {lineno}")
            if scenario not in SCENARIOS:
                raise ReplayError(f"unknown scenario {scenario!r} on fixture line {lineno}")
            key = (asset, t_start)
            if key in seen:
                raise ReplayError(f"duplicate window {asset}/{t_start} on fixture line {lineno}")
            seen.add(key)
            lines.append(FixtureLine(asset=asset, t_start=t_start, scenario=scenario))
    if not lines:
        raise ReplayError("fixture has no windows")
    return lines


def write_fixture(path: str | Path, lines: Iterable[FixtureLine]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for line in sorted(lines, key=lambda item: (item.t_start, ASSET_INDEX[item.asset])):
            handle.write(
                json.dumps(
                    {"asset": line.asset, "t_start": line.t_start, "scenario": line.scenario},
                    sort_keys=True,
                )
                + "\n"
            )


def _seed_history(
    asset: str, first_start: int
) -> list[tuple[int, Decimal, Decimal]]:
    """120 completed 1m opens/closes with positive sigma and steady prior uptrend.

    The path is scaled so the last seeded close equals the asset base price, keeping
    the handoff into the first fixture window continuous and sigma stable.
    """
    base = BASE_PRICES[asset]
    price = Decimal(1)
    raw: list[tuple[int, Decimal, Decimal]] = []
    for index in range(SEED_KLINES):
        open_time = first_start - 60 * (SEED_KLINES - index)
        open_price = price
        ret = SEED_DRIFT + (SEED_WIGGLE if index % 2 == 0 else -SEED_WIGGLE)
        close_price = open_price * (Decimal(1) + ret)
        raw.append((open_time, open_price, close_price))
        price = close_price
    scale = base / price
    return [
        (open_time, open_price * scale, close_price * scale)
        for open_time, open_price, close_price in raw
    ]


def _seed_engine(engine: Engine, first_start: int) -> None:
    for asset in ASSETS:
        engine.seed_klines(asset, _seed_history(asset, first_start))


def _minute_path(
    s0: Decimal, close_price: Decimal, t_start: int
) -> list[tuple[int, Decimal, Decimal]]:
    """15 one-minute opens/closes ending at ``close_price`` on the final minute."""
    ratio = float(close_price / s0)
    path: list[tuple[int, Decimal, Decimal]] = []
    previous = s0
    for minute in range(15):
        open_time = t_start + 60 * minute
        if minute == 14:
            minute_close = close_price
        else:
            progress = (minute + 1) / 15.0
            trend = s0 * Decimal(str(ratio**progress))
            wiggle = Decimal(1) + (KLINE_WIGGLE if minute % 2 == 0 else -KLINE_WIGGLE)
            minute_close = trend * wiggle
        path.append((open_time, previous, minute_close))
        previous = minute_close
    return path


def _spot_payload(target: Decimal) -> tuple[Decimal, Decimal]:
    return target * Decimal("0.999999"), target * Decimal("1.000001")


def _book_levels(
    ask: Decimal, bid: Decimal
) -> tuple[dict[Decimal, int], dict[Decimal, int]]:
    return {bid: 100}, {ask: 100}


def _add(
    events: list[ReplayEvent],
    ts_ms: int,
    priority: int,
    asset: str,
    kind: str,
    payload: Any,
) -> None:
    events.append(
        ReplayEvent(
            ts_ms,
            priority,
            ASSET_INDEX[asset],
            len(events),
            kind,
            asset,
            payload,
        )
    )


def _emit_books(
    events: list[ReplayEvent],
    line: FixtureLine,
    ts_ms: int,
    up_bid: Decimal,
    up_ask: Decimal,
    down_bid: Decimal,
    down_ask: Decimal,
) -> None:
    up_bids, up_asks = _book_levels(up_ask, up_bid)
    _add(
        events,
        ts_ms,
        PRIORITY_BOOK_UP,
        line.asset,
        "book",
        (Side.UP, up_bids, up_asks),
    )
    down_bids, down_asks = _book_levels(down_ask, down_bid)
    _add(
        events,
        ts_ms,
        PRIORITY_BOOK_DOWN,
        line.asset,
        "book",
        (Side.DOWN, down_bids, down_asks),
    )


def _close_price_for(line: FixtureLine, s0: Decimal) -> tuple[Decimal, Side]:
    if line.scenario == "no_signal":
        return s0 * (Decimal(1) + NO_SIGNAL_MOVE), Side.UP
    strategy, side, win = STRATEGY_SCENARIOS[line.scenario]
    _ = strategy
    outcome = side if win else side.opposite
    factor = Decimal(1) + CLOSE_MOVE if outcome is Side.UP else Decimal(1) - CLOSE_MOVE
    return s0 * factor, outcome


def _side_books(
    side: Side,
    side_bid: Decimal,
    side_ask: Decimal,
    other_bid: Decimal,
    other_ask: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    if side is Side.UP:
        return side_bid, side_ask, other_bid, other_ask
    return other_bid, other_ask, side_bid, side_ask


def build_events(lines: list[FixtureLine]) -> list[ReplayEvent]:
    events: list[ReplayEvent] = []
    for line in lines:
        asset = line.asset
        t_start = line.t_start
        t_end = t_start + WINDOW_SECONDS
        s0 = BASE_PRICES[asset]
        slug = slug_for(asset, t_start)
        window = Window(
            window_id=slug,
            asset=asset,
            t_start=t_start,
            t_end=t_end,
            slug=slug,
            up_token_id=f"replay-up-{asset}-{t_start}",
            down_token_id=f"replay-down-{asset}-{t_start}",
        )
        _add(events, t_start * 1000, PRIORITY_OPEN, asset, "open", window)
        close_price, _ = _close_price_for(line, s0)
        for minute_index, (open_time, open_price, minute_close) in enumerate(
            _minute_path(s0, close_price, t_start)
        ):
            priority = (
                PRIORITY_CLOSE if minute_index == 14 else PRIORITY_KLINE
            )
            ts_ms = (open_time + 60) * 1000
            _add(
                events,
                ts_ms,
                priority,
                asset,
                "kline",
                (open_time, open_price, minute_close),
            )

        if line.scenario == "no_signal":
            signal_ts = (t_start + 200) * 1000
            bid, ask = _spot_payload(s0)
            _add(events, signal_ts, PRIORITY_SPOT, asset, "spot", (bid, ask))
            _emit_books(
                events,
                line,
                signal_ts,
                Decimal("0.49"),
                Decimal("0.50"),
                Decimal("0.49"),
                Decimal("0.50"),
            )
            continue

        strategy, side, win = STRATEGY_SCENARIOS[line.scenario]
        _ = win
        if strategy is Strategy.WINDOW_LOCK:
            signal_elapsed = 600
        else:
            signal_elapsed = 200
        signal_ts = (t_start + signal_elapsed) * 1000

        if strategy is Strategy.STREAK_FADE:
            spot_target = s0
            side_bid, side_ask = Decimal("0.39"), Decimal("0.41")
            other_bid, other_ask = Decimal("0.60"), Decimal("0.61")
        elif strategy is Strategy.FAIR_VALUE_MAKER:
            spot_target = (
                s0 * Decimal("1.006") if side is Side.UP else s0 * Decimal("0.994")
            )
            side_bid, side_ask = Decimal("0.60"), Decimal("0.62")
            # Lower side engineered so the streak-fade fallback cannot fire at .48.
            other_bid, other_ask = Decimal("0.47"), Decimal("0.49")
        elif strategy is Strategy.WINDOW_LOCK:
            spot_target = (
                s0 * Decimal("1.008") if side is Side.UP else s0 * Decimal("0.992")
            )
            side_bid, side_ask = Decimal("0.78"), Decimal("0.79")
            other_bid, other_ask = Decimal("0.19"), Decimal("0.21")
        else:  # pragma: no cover - guarded by SCENARIOS
            raise ReplayError(f"unsupported strategy: {strategy}")

        bid, ask = _spot_payload(spot_target)
        _add(events, signal_ts, PRIORITY_SPOT, asset, "spot", (bid, ask))
        up_bid, up_ask, down_bid, down_ask = _side_books(
            side, side_bid, side_ask, other_bid, other_ask
        )
        _emit_books(events, line, signal_ts, up_bid, up_ask, down_bid, down_ask)

        if strategy in {Strategy.STREAK_FADE, Strategy.FAIR_VALUE_MAKER}:
            fill_ts = signal_ts + 1000
            if strategy is Strategy.STREAK_FADE:
                fill_bid, fill_ask = Decimal("0.39"), Decimal("0.40")
            else:
                fill_bid, fill_ask = Decimal("0.60"), Decimal("0.61")
            fill_bids, fill_asks = _book_levels(fill_ask, fill_bid)
            priority = (
                PRIORITY_BOOK_UP if side is Side.UP else PRIORITY_BOOK_DOWN
            )
            _add(
                events,
                fill_ts,
                priority,
                asset,
                "book",
                (side, fill_bids, fill_asks),
            )

    events.sort(
        key=lambda event: (
            event.ts_ms,
            event.priority,
            event.asset_index,
            event.order,
        )
    )
    return events


def _dispatch_event(engine: Engine, event: ReplayEvent) -> None:
    asset = event.asset
    ts_ms = event.ts_ms
    if event.kind == "open":
        engine.open_window(event.payload, ts_ms)
    elif event.kind == "kline":
        open_time, open_price, close_price = event.payload
        engine.on_kline(
            asset,
            ts_ms,
            int(open_time),
            open_price,
            close_price,
            closed=True,
        )
    elif event.kind == "spot":
        bid, ask = event.payload
        engine.on_spot(asset, ts_ms, bid, ask)
    elif event.kind == "book":
        side, bids, asks = event.payload
        engine.on_book(asset, side, ts_ms, bids, asks)
    else:  # pragma: no cover - programming error guard
        raise ReplayError(f"unknown replay event kind: {event.kind}")


def _fresh_db(db_path: Path) -> None:
    if db_path.exists() and db_path.stat().st_size > 0:
        raise ReplayError(
            f"replay requires a fresh database path; {db_path} already exists and is non-empty"
        )


def run_replay_lines(
    db_path: str | Path,
    lines: list[FixtureLine],
    *,
    seed: int = 42,
    starting_equity_usdc: int = 40_000_000,
) -> dict[str, Any]:
    if not lines:
        raise ReplayError("replay requires at least one fixture line")
    path = Path(db_path).expanduser()
    _fresh_db(path)
    first_start = min(line.t_start for line in lines)
    events = build_events(lines)
    db = init_db(path, starting_equity_usdc=starting_equity_usdc, now_ms=first_start * 1000)
    try:
        engine = Engine(db, seed=seed)
        _seed_engine(engine, first_start)
        for event in events:
            engine.advance_before(event.ts_ms)
            _dispatch_event(engine, event)
            engine.advance_to(event.ts_ms)
        end_ts = max(event.ts_ms for event in events) + 300_000
        engine.tick(end_ts, force_heartbeat=True)
        return _summarize(db, lines, seed=seed, end_ts=end_ts)
    finally:
        db.close()


def _summarize(
    db: Database, lines: list[FixtureLine], *, seed: int, end_ts: int
) -> dict[str, Any]:
    since = end_ts - 86_400_000
    all_settlements = db.list_settlements(limit=1_000_000)
    settlements = [s for s in all_settlements if s.closed_ts >= since]
    orders = db.list_orders(limit=1_000_000)
    balance = db.get_balance()
    errors = db.reconcile()
    wins = sum(1 for s in settlements if s.won)
    losses = sum(1 for s in settlements if not s.won)
    distinct_windows = len({(s.window_id, s.asset) for s in settlements})
    window_count = len(lines)
    by_strategy: dict[str, dict[str, int | float]] = {}
    for strategy in Strategy:
        rows = [s for s in settlements if s.strategy is strategy]
        strategy_wins = sum(1 for s in rows if s.won)
        by_strategy[strategy.value] = {
            "trades": len(rows),
            "wins": strategy_wins,
            "losses": len(rows) - strategy_wins,
            "pnl_net_usdc": sum(s.pnl_net_usdc for s in rows),
            "fees_usdc": sum(s.fee_usdc for s in rows),
        }
    return {
        "seed": seed,
        "windows": window_count,
        "orders": len(orders),
        "settled_24h": len(settlements),
        "wins": wins,
        "losses": losses,
        "distinct_settled_windows": distinct_windows,
        "conversion_24h": (distinct_windows / window_count) if window_count else 0.0,
        "pnl_net_usdc": sum(s.pnl_net_usdc for s in settlements),
        "fees_usdc": sum(s.fee_usdc for s in settlements),
        "by_strategy": by_strategy,
        "equity_usdc": format_usdc(balance.total_equity_usdc),
        "balance": balance.as_dict(),
        "reconcile_errors": errors,
        "end_ts": end_ts,
    }


def run_replay(
    db_path: str | Path,
    fixture_path: str | Path,
    *,
    seed: int = 42,
    starting_equity_usdc: int = 40_000_000,
) -> dict[str, Any]:
    return run_replay_lines(
        db_path,
        load_fixture(fixture_path),
        seed=seed,
        starting_equity_usdc=starting_equity_usdc,
    )
