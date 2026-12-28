"""Live-paper orchestration: single-instance lock, discovery, feeds, tick loop.

Network loops are marked ``pragma: no cover`` because the test suite is offline and
deterministic; pure parsers/helpers are unit-tested separately.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import subprocess
import time
from pathlib import Path

from turbo_edge.config import PROJECT_ROOT, Settings
from turbo_edge.db import init_db
from turbo_edge.discovery import (
    GammaClient,
    MalformedOutcomePrices,
    align_window_start,
    window_bounds,
    windows_ready_to_open,
)
from turbo_edge.domain import Window
from turbo_edge.engine import Engine
from turbo_edge.feeds_binance import BinanceFeed
from turbo_edge.feeds_polymarket import PolymarketFeed, TokenRegistry
from turbo_edge.money import ASSETS

DRIFT_WARN_MS = 500.0


class BotLock:
    """Exclusive non-blocking fcntl lock preventing a second bot instance."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(f"{time.time()}\n")
        handle.flush()
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            self._handle.close()
            self._handle = None

    def __enter__(self) -> BotLock:
        if not self.acquire():
            raise RuntimeError(f"another turbo-edge bot instance holds {self.path}")  # pragma: no cover
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def parse_sntp_offset_ms(output: str) -> float | None:
    """Parse macOS ``sntp`` output like ``+0.012345 +/- 0.004321 ...`` into milliseconds."""
    for token in output.split():
        if token.startswith(("+", "-")) or token[:1].isdigit():
            try:
                return float(token) * 1000.0
            except ValueError:
                continue
    return None


def check_clock_drift(database: object | None = None, now_ms: int | None = None) -> float | None:  # pragma: no cover
    """Best-effort macOS sntp drift check; logs a warning event above 500ms, never blocks."""
    try:
        completed = subprocess.run(
            ["sntp", "-t", "2", "time.apple.com"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    offset_ms = parse_sntp_offset_ms(completed.stdout + " " + completed.stderr)
    if offset_ms is not None and abs(offset_ms) > DRIFT_WARN_MS and database is not None:
        try:
            database.add_event(  # type: ignore[attr-defined]
                "clock_drift_warning",
                {"offset_ms": offset_ms, "threshold_ms": DRIFT_WARN_MS},
                int(time.time() * 1000) if now_ms is None else now_ms,
            )
        except Exception:
            pass
    return offset_ms


def _configure_logging(log_dir: Path) -> None:  # pragma: no cover
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.FileHandler(log_dir / "bot.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


async def _live_loop(engine: Engine, registry: TokenRegistry, gamma: GammaClient, settings: Settings) -> None:  # pragma: no cover
    _ = settings
    known: dict[str, Window] = {}
    opened: set[str] = set()
    discovered_errors: set[tuple[str, int]] = set()
    subscribed: set[str] = set()
    pm_task: asyncio.Task[None] | None = None

    async def discover_once() -> None:
        now_sec = int(time.time())
        now_ms = now_sec * 1000
        for asset in ASSETS:
            current, _ = window_bounds(now_sec)
            starts = [current, current + 900]
            for start in starts:
                if start != current and now_sec < start - 60:
                    continue
                key = f"{asset}:{start}"
                if key in known:
                    continue
                try:
                    window = await asyncio.to_thread(gamma.discover, asset, start, now_ms)
                except Exception as exc:  # noqa: BLE001 - fail closed for affected asset/window only
                    err_key = (asset, start)
                    if err_key not in discovered_errors:
                        discovered_errors.add(err_key)
                        engine.db.add_event(
                            "discovery_error",
                            {"asset": asset, "t_start": start, "error": str(exc)},
                            now_ms,
                        )
                    continue
                known[key] = window
                registry.register(window)
                engine.db.add_event(
                    "window_discovered",
                    {"asset": asset, "window_id": window.window_id, "t_start": start},
                    now_ms,
                )

        activation_ms = int(time.time() * 1000)
        for window in windows_ready_to_open(known.values(), activation_ms, opened):
            engine.open_window(window, activation_ms)
            opened.add(window.window_id)

    binance = BinanceFeed(
        on_spot=engine.on_spot,
        on_kline=lambda asset, ts, open_time, open_price, close_price: engine.on_kline(
            asset, ts, open_time, open_price, close_price
        ),
        on_connect=lambda ts: engine.db.add_event("binance_connected", {}, ts),
    )
    await binance.seed(engine, int(time.time() * 1000))

    pm = PolymarketFeed(
        token_provider=registry.tokens,
        on_book=engine.on_book,
        on_price_change=engine.on_price_change,
        on_trade=engine.on_trade,
        on_connect=lambda ts: engine.db.add_event("polymarket_connected", {"tokens": len(registry)}, ts),
        on_disconnect=lambda ts: engine.handle_pm_disconnect(ts),
        on_tick_size_change=engine.on_tick_size_change,
        on_invalid_book=engine.handle_invalid_pm_book,
    )

    async def discovery_loop() -> None:
        nonlocal pm_task
        while True:
            await discover_once()
            now_sec = int(time.time())
            now_ms = now_sec * 1000
            current, _ = window_bounds(now_sec)
            keep_window_ids = {
                f"{asset.lower()}-updown-15m-{start}"
                for asset in ASSETS
                for start in (current, current + 900)
            }
            registry.prune(keep_window_ids)
            tokens = set(registry.tokens())
            if tokens and pm_task is None:
                pm_task = asyncio.create_task(pm.run(registry))
                subscribed.update(tokens)
            elif tokens:
                subscribed.update(tokens)

            for window in engine.db.list_windows(limit=100):
                if window.t_end_ms > now_ms:
                    continue
                if window.resolution_status in {"mismatch", "reconciled", "verified"}:
                    continue
                try:
                    outcome = await asyncio.to_thread(
                        gamma.fetch_outcome,
                        window.asset,
                        window.t_start,
                    )
                except MalformedOutcomePrices as exc:
                    engine.db.add_event(
                        "gamma_resolution_error",
                        {
                            "asset": window.asset,
                            "window_id": window.window_id,
                            "error": str(exc),
                            "malformed": True,
                        },
                        now_ms,
                    )
                    engine.verify_gamma(window.asset, window.window_id, None, now_ms)
                    continue
                except Exception as exc:  # noqa: BLE001 - verification remains incomplete and retried
                    engine.db.add_event(
                        "gamma_resolution_error",
                        {"asset": window.asset, "window_id": window.window_id, "error": str(exc)},
                        now_ms,
                    )
                    continue
                if outcome is not None:
                    engine.verify_gamma(window.asset, window.window_id, outcome, now_ms)
            await asyncio.sleep(5.0)

    async def tick_loop() -> None:
        while True:
            now_ms = int(time.time() * 1000)
            status = engine.tick(now_ms)
            if int(time.time()) % 30 == 0:
                engine.db.add_event("heartbeat", {"status": status}, now_ms)
            await asyncio.sleep(0.1)

    tasks = [
        asyncio.create_task(binance.run(), name="binance-feed"),
        asyncio.create_task(discovery_loop(), name="discovery"),
        asyncio.create_task(tick_loop(), name="tick"),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        if pm_task is not None:
            pm_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*tasks, return_exceptions=True)


def run_live(settings: Settings) -> None:  # pragma: no cover - live network orchestration
    """Blocking live-paper entrypoint with single-instance lock and startup recovery."""
    import httpx

    _configure_logging(settings.log_dir)
    lock_path = PROJECT_ROOT / "data" / "locks" / "bot.lock"
    with BotLock(lock_path) as lock:
        _ = lock
        db = init_db(settings.db_path)
        try:
            engine = Engine(db, seed=settings.seed)
            check_clock_drift(db)
            errors = engine.recover(int(time.time() * 1000))
            if errors:
                logging.getLogger("turbo_edge").error("ledger integrity failure: %s", errors)
                raise SystemExit(3)
            registry = TokenRegistry()
            http = httpx.Client(timeout=10.0)
            try:
                gamma = GammaClient(http)
                asyncio.run(_live_loop(engine, registry, gamma, settings))
            finally:
                http.close()
        finally:
            db.close()


def discover_window_once(gamma: GammaClient, asset: str, epoch_sec: int, now_ms: int):  # pragma: no cover
    start = align_window_start(epoch_sec)
    return gamma.discover(asset, start, now_ms)
