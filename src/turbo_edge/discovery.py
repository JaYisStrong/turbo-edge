"""Gamma market discovery for 15-minute Up/Down windows.

Slug pattern for all five assets: ``{asset.lower()}-updown-15m-{t_start}``.
Token IDs are mapped by outcome name (Up/Down), never by array position.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from turbo_edge.domain import Side, Window
from turbo_edge.money import ASSETS

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
WINDOW_SECONDS = 900
PREFETCH_SECONDS = 60
MAX_BACKOFF_SECONDS = 15.0
INITIAL_BACKOFF_SECONDS = 1.0


OUTCOME_PRICES_SUM_TOLERANCE = Decimal("0.05")


class DiscoveryError(RuntimeError):
    """Gamma discovery failed for one asset/window; the asset must fail closed."""


class MalformedOutcomePrices(DiscoveryError):
    """Gamma returned corrupt/unusable outcomePrices for a resolution check."""


def align_window_start(epoch_sec: int) -> int:
    """Floor an epoch second to the aligned 15-minute boundary."""
    return int(epoch_sec) - (int(epoch_sec) % WINDOW_SECONDS)


def window_bounds(epoch_sec: int) -> tuple[int, int]:
    start = align_window_start(epoch_sec)
    return start, start + WINDOW_SECONDS


def slug_for(asset: str, t_start: int) -> str:
    return f"{asset.lower()}-updown-15m-{int(t_start)}"


def window_id_for(asset: str, t_start: int) -> str:
    """Window IDs are the Gamma slug (stable deterministic IDs)."""
    return slug_for(asset, t_start)


def desired_windows(now_sec: int) -> list[tuple[int, int]]:
    """Return (window_start, discovery_at) for current and next windows.

    The next window is prefetched from 60 seconds before rollover; callers may discover it
    earlier and the service will keep retrying 404s for future epochs.
    """
    current, _ = window_bounds(now_sec)
    return [(current, now_sec), (current + WINDOW_SECONDS, current + WINDOW_SECONDS - PREFETCH_SECONDS)]


def windows_ready_to_open(
    windows: Iterable[Window], now_ms: int, opened: set[str]
) -> list[Window]:
    """Return discovered windows that are active now and have not been opened yet."""
    return [
        window
        for window in windows
        if window.window_id not in opened
        and window.t_start * 1000 <= now_ms < window.t_end * 1000
    ]


def to_prefetch(now_sec: int) -> list[str]:
    """Asset-agnostic helper: epoch seconds scheduled for discovery (current and next)."""
    current, _ = window_bounds(now_sec)
    return [current, current + WINDOW_SECONDS]


@dataclass(slots=True)
class GammaEvent:
    slug: str
    title: str
    up_token_id: str
    down_token_id: str


def _decode_json_list(value: Any, field: str) -> list[Any]:
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        raise DiscoveryError(f"Gamma {field} is not a JSON list/string: {value!r}")
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError as exc:
        raise DiscoveryError(f"Gamma {field} is not valid JSON") from exc
    if not isinstance(decoded, list):
        raise DiscoveryError(f"Gamma {field} JSON must be a list")
    return decoded


def parse_gamma_event(event: dict[str, Any], asset: str, t_start: int) -> GammaEvent:
    """Parse markets[0] clobTokenIds/outcomes and map Up/Down by outcome name."""
    if not isinstance(event, dict):
        raise DiscoveryError("Gamma event must be a JSON object")
    markets = event.get("markets")
    if not isinstance(markets, list) or not markets:
        raise DiscoveryError(f"Gamma event for {asset} has no markets")
    market = markets[0]
    if not isinstance(market, dict):
        raise DiscoveryError(f"Gamma market for {asset} is malformed")
    try:
        token_ids = _decode_json_list(market.get("clobTokenIds"), "clobTokenIds")
        outcomes = _decode_json_list(market.get("outcomes"), "outcomes")
    except DiscoveryError:
        raise
    if len(token_ids) != len(outcomes):
        raise DiscoveryError(f"Gamma token/outcome length mismatch for {asset}")
    by_outcome: dict[str, str] = {}
    for outcome, token_id in zip(outcomes, token_ids, strict=True):
        if not isinstance(outcome, str) or not isinstance(token_id, (str, int)):
            raise DiscoveryError(f"Gamma token/outcome entry malformed for {asset}")
        name = outcome.strip().lower()
        if name in {"up", "down"}:
            if name in by_outcome:
                raise DiscoveryError(f"duplicate {outcome!r} outcome for {asset}")
            by_outcome[name] = str(token_id)
    if "up" not in by_outcome or "down" not in by_outcome:
        raise DiscoveryError(f"Gamma event for {asset} lacks Up/Down outcomes")

    slug = slug_for(asset, t_start)
    raw_slug = event.get("slug")
    if isinstance(raw_slug, str) and raw_slug != slug:
        raise DiscoveryError(f"Gamma slug mismatch: expected {slug}, got {raw_slug}")
    title = str(event.get("title") or slug)
    return GammaEvent(
        slug=slug,
        title=title,
        up_token_id=by_outcome["up"],
        down_token_id=by_outcome["down"],
    )


def window_from_gamma(event: dict[str, Any], asset: str, t_start: int, now_ms: int) -> Window:
    parsed = parse_gamma_event(event, asset, t_start)
    return Window(
        window_id=parsed.slug,
        asset=asset,
        t_start=int(t_start),
        t_end=int(t_start) + WINDOW_SECONDS,
        slug=parsed.slug,
        up_token_id=parsed.up_token_id,
        down_token_id=parsed.down_token_id,
        created_ts=now_ms,
        updated_ts=now_ms,
    )


def outcome_prices_to_side(prices: Any) -> Side | None:
    """Map Gamma outcomePrices JSON/list to Side; only unambiguous [1,0]/[0,1] resolve."""
    values = _decode_json_list(prices, "outcomePrices") if not isinstance(prices, list) else prices
    if len(values) != 2:
        return None
    normalized = [str(value).strip() for value in values]
    if normalized == ["1", "0"]:
        return Side.UP
    if normalized == ["0", "1"]:
        return Side.DOWN
    return None


def parse_outcome_prices(prices: Any) -> Side | None:
    """Validate Gamma outcomePrices and map a resolved market to Side.

    Raises ``MalformedOutcomePrices`` for missing/corrupt JSON, wrong length, non-numeric
    or out-of-range prices, or probabilities whose sum is far from 1. Returns ``None``
    when the prices are valid but the market is not resolved yet (e.g. ``["0.5","0.5"]``).
    """
    if prices is None:
        raise MalformedOutcomePrices("Gamma outcomePrices is missing")
    try:
        values = prices if isinstance(prices, list) else _decode_json_list(prices, "outcomePrices")
    except DiscoveryError as exc:
        raise MalformedOutcomePrices(str(exc)) from exc
    if len(values) != 2:
        raise MalformedOutcomePrices(f"Gamma outcomePrices must have 2 values: {values!r}")
    parsed: list[Decimal] = []
    for raw in values:
        if isinstance(raw, bool):
            raise MalformedOutcomePrices(f"Gamma outcomePrices value is not numeric: {raw!r}")
        try:
            value = Decimal(str(raw).strip())
        except (InvalidOperation, ValueError) as exc:
            raise MalformedOutcomePrices(
                f"Gamma outcomePrices value is not numeric: {raw!r}"
            ) from exc
        if not value.is_finite() or value < 0 or value > 1:
            raise MalformedOutcomePrices(
                f"Gamma outcomePrices value out of range: {raw!r}"
            )
        parsed.append(value)
    total = parsed[0] + parsed[1]
    if abs(total - Decimal("1")) > OUTCOME_PRICES_SUM_TOLERANCE:
        raise MalformedOutcomePrices(
            f"Gamma outcomePrices sum far from 1: {total}"
        )
    near_zero = Decimal("0.01")
    near_one = Decimal("0.99")
    if parsed[0] >= near_one and parsed[1] <= near_zero:
        return Side.UP
    if parsed[0] <= near_zero and parsed[1] >= near_one:
        return Side.DOWN
    return None


class GammaClient:
    """HTTP client wrapper with bounded exponential backoff on 404 and transient errors."""

    def __init__(
        self,
        http: Any,
        *,
        base_url: str = GAMMA_BASE_URL,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 5,
    ) -> None:
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.sleep = sleep
        self.max_attempts = max(1, int(max_attempts))

    def fetch_event(self, asset: str, t_start: int) -> dict[str, Any]:
        slug = slug_for(asset, t_start)
        url = f"{self.base_url}/events/slug/{slug}"
        delay = INITIAL_BACKOFF_SECONDS
        last_error = "unknown discovery failure"
        for attempt in range(self.max_attempts):
            try:
                response = self.http.get(url)
            except Exception as exc:  # noqa: BLE001 - transient transport error, retried then failed closed
                last_error = f"transport error: {exc}"
            else:
                status = int(getattr(response, "status_code", 0))
                if status == 200:
                    try:
                        payload = response.json()
                    except Exception as exc:  # noqa: BLE001 - malformed payload fails closed
                        raise DiscoveryError(f"Gamma invalid JSON for {slug}: {exc}") from exc
                    if not isinstance(payload, dict):
                        raise DiscoveryError(f"Gamma event payload for {slug} is not an object")
                    return payload
                if status == 404:
                    last_error = f"Gamma 404 for {slug}"
                elif status >= 500 or status == 429:
                    last_error = f"Gamma transient HTTP {status} for {slug}"
                else:
                    raise DiscoveryError(f"Gamma HTTP {status} for {slug}")
            if attempt + 1 < self.max_attempts:
                self.sleep(delay)
                delay = min(MAX_BACKOFF_SECONDS, delay * 2.0)
        raise DiscoveryError(last_error)

    def discover(self, asset: str, t_start: int, now_ms: int) -> Window:
        if asset not in ASSETS:
            raise DiscoveryError(f"unsupported asset: {asset}")
        payload = self.fetch_event(asset, t_start)
        return window_from_gamma(payload, asset, t_start, now_ms)

    def fetch_outcome(self, asset: str, t_start: int) -> Side | None:
        """Fetch and validate Gamma outcomePrices for an already-discovered window."""
        payload = self.fetch_event(asset, t_start)
        markets = payload.get("markets")
        if not isinstance(markets, list) or not markets:
            raise MalformedOutcomePrices(f"Gamma event for {asset} has no markets")
        market = markets[0]
        if not isinstance(market, dict):
            raise MalformedOutcomePrices(f"Gamma market for {asset} is malformed")
        return parse_outcome_prices(market.get("outcomePrices"))
