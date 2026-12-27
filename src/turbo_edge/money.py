"""Fixed-point money, price tick, and fee arithmetic.

Cash balances are integer micro-USDC (1 USDC = 1_000_000 micro).
Prices are Decimal with at most 4 decimal places, stored as integer ticks (1e-4 USD).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

MICRO = 1_000_000
PRICE_SCALE = 10_000
TICK = Decimal("0.0001")
CENT = Decimal("0.01")
ONE = Decimal("1")
FEE_QUANT = Decimal("0.00001")
SHARE_QUANT = Decimal("0.000001")

ASSETS: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "DOGE")
FEE_RATES: dict[str, Decimal] = {
    "BTC": Decimal("0.05"),
    "ETH": Decimal("0.01"),
    "SOL": Decimal("0.01"),
    "XRP": Decimal("0.01"),
    "DOGE": Decimal("0.01"),
}
MAKER_FEE_RATE = Decimal("0")


class MoneyError(ValueError):
    """Invalid monetary value."""


def usd_to_micro(value: Decimal | str | int) -> int:
    """Convert a USD amount to integer micro-USDC, rounding half-up at 1e-6."""
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise MoneyError(f"invalid USD value: {value!r}") from exc
    if not dec.is_finite():
        raise MoneyError(f"non-finite USD value: {value!r}")
    return int((dec * MICRO).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def micro_to_decimal(micro: int) -> Decimal:
    return Decimal(micro) / MICRO


def format_usdc(micro: int) -> str:
    """Format integer micro-USDC as a signed fixed 2-decimal USD string."""
    sign = "-" if micro < 0 else ""
    absolute = abs(micro)
    dollars, cents = divmod(absolute, MICRO)
    cents_str = f"{cents // 10_000:02d}"
    return f"{sign}${dollars:,}.{cents_str}"


def price_to_ticks(price: Decimal) -> int:
    """Convert a USD price into integer 1e-4 ticks (half-up)."""
    if not price.is_finite() or price < 0:
        raise MoneyError(f"invalid price: {price!r}")
    return int((price * PRICE_SCALE).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def ticks_to_price(ticks: int) -> Decimal:
    return (Decimal(int(ticks)) / PRICE_SCALE).quantize(TICK)


def quantize_cent(price: Decimal) -> Decimal:
    return price.quantize(CENT, rounding=ROUND_HALF_UP)


def principal_usdc(shares: int, price: Decimal) -> int:
    """Integer micro-USDC notional for shares at a 4dp price (exact)."""
    if shares < 0:
        raise MoneyError("shares must be non-negative")
    value = Decimal(shares) * price * MICRO
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def asset_fee_rate(asset: str) -> Decimal:
    try:
        return FEE_RATES[asset]
    except KeyError as exc:
        raise MoneyError(f"unknown asset: {asset!r}") from exc


def taker_fee_usdc(shares: int, price: Decimal, asset: str) -> int:
    """Fee formula: shares * fee_rate * p * (1-p), half-up rounded to 5dp USD."""
    if shares < 0:
        raise MoneyError("shares must be non-negative")
    if price < 0 or price > ONE:
        raise MoneyError(f"price out of range: {price!r}")
    raw = Decimal(shares) * asset_fee_rate(asset) * price * (ONE - price)
    rounded = raw.quantize(FEE_QUANT, rounding=ROUND_HALF_UP)
    return int((rounded * MICRO).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def maker_fee_usdc(shares: int, price: Decimal, asset: str) -> int:  # noqa: ARG001
    """Maker fee is zero for every supported asset."""
    if shares < 0:
        raise MoneyError("shares must be non-negative")
    return 0


def fee_rate_float(asset: str) -> float:
    return float(asset_fee_rate(asset))


def order_cost_usdc(shares: int, limit_price: Decimal, asset: str) -> int:
    """Worst-case cash reserved for a buy: principal at limit plus taker-fee reserve."""
    return principal_usdc(shares, limit_price) + taker_fee_usdc(shares, limit_price, asset)


def level_principal_usdc(shares: int, price: Decimal) -> int:
    return principal_usdc(shares, price)


def vwap(levels: list[tuple[Decimal, int]]) -> Decimal:
    shares = sum(size for _, size in levels)
    if shares <= 0:
        raise MoneyError("cannot compute VWAP of empty fill")
    notional = sum((price * size for price, size in levels), Decimal(0))
    return (notional / Decimal(shares)).quantize(TICK, rounding=ROUND_HALF_UP)


def ticks_to_decimal(value: str | int | float | Decimal) -> Decimal:
    """Parse a DB price column defensively."""
    return Decimal(str(value))
