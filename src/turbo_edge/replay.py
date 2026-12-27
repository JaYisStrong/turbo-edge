"""Deterministic synthetic replay driver.

The 24h fixture is compact JSONL: one line per asset/window scenario. The runner expands
each line into timestamped spot, book, kline, open, and close events, drives the same
Engine used live, and returns summary metrics.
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
from turbo_edge.domain import Side, Window
from turbo_edge.engine import Engine
from turbo_edge.money import ASSETS, format_usdc

SCENARIOS = frozenset(
    {
        "phase_a_up",
        "phase_a_down",
        "phase_a_loss_up",
        "phase_a_loss_down",
        "phase_b_maker_up",
        "phase_b_taker_up",
        "phase_c_up",
        "no_signal",
    }
)
BASE_PRICES: dict[str, Decimal] = {
    "BTC": Decimal("90000"),
    "ETH": Decimal("3000"),
    "SOL": Decimal("150"),
    "XRP": Decimal("2.2"),
    "DOGE": Decimal("0.2"),
}
ASSET_INDEX: dict[str, int] = {asset: index for index, asset in enumerate(ASSETS)}
SEED_KLINES = 31
SIGMA_WIGGLE = Decimal("0.0004")

PRIORITY_CLOSE = 0
PRIORITY_OPEN = 1
PRIORITY_OPEN_KLINE = 2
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


def _seed_history(first_start: int) -> list[tuple[int, Decimal]]:
    """Alternating +-4bp closes produce a strictly positive sigma_1m after 31 closes."""
    return [
        (
            first_start - 60 * (SEED_KLINES - index),
            Decimal(1) + (SIGMA_WIGGLE if index % 2 == 0 else -SIGMA_WIGGLE),
        )
        for index in range(SEED_KLINES)
    ]


def _seed_engine(engine: Engine, first_start: int) -> None:
    for asset in ASSETS:
        base = BASE_PRICES[asset]
        engine.seed_closes(asset, [(t, base * factor) for t, factor in _seed_history(first_start)])


def _spot_payload(target: Decimal) -> tuple[Decimal, Decimal]:
    return target * Decimal("0.999999"), target * Decimal("1.000001")


def _book_levels(ask: Decimal, bid: Decimal) -> tuple[dict[Decimal, int], dict[Decimal, int]]:
    return {bid: 100}, {ask: 100}


def _emit_signal_books(
    events: list[ReplayEvent],
    line: FixtureLine,
    ts_ms: int,
    favored: Side,
    favored_ask: Decimal,
    favored_bid: Decimal,
    other_ask: Decimal,
    other_bid: Decimal,
) -> None:
    up = (favored_ask, favored_bid) if favored is Side.UP else (other_ask, other_bid)
    down = (other_ask, other_bid) if favored is Side.UP else (favored_ask, favored_bid)
    bids, asks = _book_levels(*up)
    _add(events, ts_ms, PRIORITY_BOOK_UP, line.asset, "book", (Side.UP, bids, asks))
    bids, asks = _book_levels(*down)
    _add(events, ts_ms, PRIORITY_BOOK_DOWN, line.asset, "book", (Side.DOWN, bids, asks))


def _add(
    events: list[ReplayEvent],
    ts_ms: int,
    priority: int,
    asset: str,
    kind: str,
    payload: Any,
) -> None:
    events.append(
        ReplayEvent(ts_ms, priority, ASSET_INDEX[asset], len(events), kind, asset, payload)
    )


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
        _add(events, (t_start + 60) * 1000, PRIORITY_OPEN_KLINE, asset, "kline_open", s0)

        scenario = line.scenario
        if scenario == "no_signal":
            bid, ask = _spot_payload(s0)
            _add(events, (t_start + 61) * 1000, PRIORITY_SPOT, asset, "spot", (bid, ask))
            _add(
                events,
                (t_start + 61) * 1000,
                PRIORITY_BOOK_UP,
                asset,
                "book",
                (Side.UP, {Decimal("0.49"): 100}, {Decimal("0.50"): 100}),
            )
            _add(
                events,
                (t_start + 61) * 1000,
                PRIORITY_BOOK_DOWN,
                asset,
                "book",
                (Side.DOWN, {Decimal("0.49"): 100}, {Decimal("0.50"): 100}),
            )
            _add(events, t_end * 1000, PRIORITY_CLOSE, asset, "kline_close", s0)
            continue

        if scenario in {"phase_a_up", "phase_a_loss_up"}:
            favored, move = Side.UP, Decimal("0.002")
            close_price = s0 * (Decimal("0.999") if scenario == "phase_a_loss_up" else Decimal("1.004"))
        elif scenario in {"phase_a_down", "phase_a_loss_down"}:
            favored, move = Side.DOWN, Decimal("-0.002")
            close_price = s0 * (Decimal("1.001") if scenario == "phase_a_loss_down" else Decimal("0.996"))
        elif scenario in {"phase_b_maker_up", "phase_b_taker_up"}:
            favored, move = Side.UP, Decimal("0.0025")
            close_price = s0 * Decimal("1.004")
        elif scenario == "phase_c_up":
            favored, move = Side.UP, Decimal("0.004")
            close_price = s0 * Decimal("1.006")
        else:  # pragma: no cover - guarded by load_fixture/SCENARIOS
            raise ReplayError(f"unsupported scenario: {scenario}")

        if scenario.startswith("phase_b") or scenario == "phase_c_up":
            ref_bid, ref_ask = _spot_payload(s0 * Decimal("0.999"))
            _add(events, (t_start + 241) * 1000, PRIORITY_SPOT, asset, "spot", (ref_bid, ref_ask))

        signal_elapsed = 61
        if scenario.startswith("phase_b"):
            signal_elapsed = 301
        elif scenario == "phase_c_up":
            signal_elapsed = 601
        signal_ts = (t_start + signal_elapsed) * 1000
        target = s0 * (Decimal(1) + move)
        bid, ask = _spot_payload(target)
        _add(events, signal_ts, PRIORITY_SPOT, asset, "spot", (bid, ask))

        if scenario == "phase_b_maker_up":
            favored_ask, favored_bid, other_ask, other_bid = (
                Decimal("0.70"), Decimal("0.68"), Decimal("0.30"), Decimal("0.28")
            )
        elif scenario == "phase_b_taker_up":
            favored_ask, favored_bid, other_ask, other_bid = (
                Decimal("0.70"), Decimal("0.69"), Decimal("0.30"), Decimal("0.29")
            )
        elif scenario == "phase_c_up":
            favored_ask, favored_bid, other_ask, other_bid = (
                Decimal("0.84"), Decimal("0.83"), Decimal("0.16"), Decimal("0.15")
            )
        else:
            favored_ask, favored_bid, other_ask, other_bid = (
                Decimal("0.60"), Decimal("0.58"), Decimal("0.40"), Decimal("0.38")
            )
        _emit_signal_books(
            events,
            line,
            signal_ts,
            favored,
            favored_ask,
            favored_bid,
            other_ask,
            other_bid,
        )

        if scenario.startswith("phase_a") or scenario == "phase_b_maker_up":
            if scenario.startswith("phase_a"):
                new_bid = Decimal("0.57") if favored is Side.UP else Decimal("0.57")
                new_ask = Decimal("0.59")
            else:
                new_bid, new_ask = Decimal("0.67"), Decimal("0.69")
            _add(
                events,
                signal_ts + 1000,
                PRIORITY_BOOK_UP,
                asset,
                "book",
                (favored, {new_bid: 100}, {new_ask: 100}),
            )
        _add(events, t_end * 1000, PRIORITY_CLOSE, asset, "kline_close", close_price)

    events.sort(key=lambda event: (event.ts_ms, event.priority, event.asset_index, event.order))
    return events


def _dispatch_event(engine: Engine, event: ReplayEvent) -> None:
    asset = event.asset
    ts_ms = event.ts_ms
    if event.kind == "open":
        engine.open_window(event.payload, ts_ms)
    elif event.kind == "kline_open":
        window = engine.db.get_current_windows(asset, ts_ms)
        if window is not None:
            engine.on_kline(asset, ts_ms, window.t_start, event.payload, event.payload)
    elif event.kind == "spot":
        bid, ask = event.payload
        engine.on_spot(asset, ts_ms, bid, ask)
    elif event.kind == "book":
        side, bids, asks = event.payload
        engine.on_book(asset, side, ts_ms, bids, asks)
    elif event.kind == "kline_close":
        window = engine.db.get_current_windows(asset, ts_ms - 1)
        if window is not None:
            engine.on_kline(asset, ts_ms, window.t_end - 60, event.payload, event.payload)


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


def _summarize(db: Database, lines: list[FixtureLine], *, seed: int, end_ts: int) -> dict[str, Any]:
    since = end_ts - 86_400_000
    settlements = [s for s in db.list_settlements(limit=1_000_000) if s.closed_ts >= since]
    orders = db.list_orders(limit=1_000_000)
    balance = db.get_balance()
    errors = db.reconcile()
    wins = sum(1 for s in settlements if s.won)
    losses = sum(1 for s in settlements if not s.won)
    distinct_windows = len({(s.window_id, s.asset) for s in settlements})
    window_count = len(lines)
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
