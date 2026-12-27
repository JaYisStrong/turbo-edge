from decimal import Decimal

import pytest

from turbo_edge.domain import Side
from turbo_edge.latency import (
    LatencyModel,
    derive_seed,
    historical_summary,
    sample_latency,
    shifted_lognormal_params,
)
from turbo_edge.orderbook import OrderBook, favored_side
from turbo_edge.volatility import closes_to_sigma, compute_sigma_1m, log_returns, sigma_remaining


def test_orderbook_ops_and_vwap_walk():
    book = OrderBook()
    book.set_snapshot({Decimal("0.50"): 2, Decimal("0.49"): 3}, {Decimal("0.51"): 4, Decimal("0.52"): 1})
    assert book.best_bid() == Decimal("0.50")
    assert book.best_ask() == Decimal("0.51")
    assert book.best_bid_size() == 2
    assert book.best_ask_size() == 4
    assert book.mid() == Decimal("0.505")
    assert book.spread() == Decimal("0.01")
    assert book.is_two_sided()
    assert book.queue_ahead(Decimal("0.50")) == 2
    assert book.queue_ahead(Decimal("0.49")) == 5
    assert book.walk_asks(Decimal("0.51"), 3) == [(Decimal("0.51"), 3)]
    assert book.walk_asks(Decimal("0.52"), 5) == [(Decimal("0.51"), 4), (Decimal("0.52"), 1)]
    assert book.walk_asks(Decimal("0.51"), 5) is None
    assert book.depth_at_or_below(Decimal("0.52")) == 5
    book.set_level("ask", Decimal("0.51"), 0)
    assert book.best_ask() == Decimal("0.52")
    book.clear()
    assert not book.is_two_sided()


def test_favored_side_requires_strictly_higher_ask_and_two_sided_books():
    up, down = OrderBook(), OrderBook()
    up.set_snapshot({Decimal("0.40"): 1}, {Decimal("0.60"): 1})
    down.set_snapshot({Decimal("0.41"): 1}, {Decimal("0.59"): 1})
    assert favored_side(up, down) == (Side.UP, Decimal("0.60"))
    up.set_snapshot({Decimal("0.40"): 1}, {Decimal("0.59"): 1})
    assert favored_side(up, down) is None  # tie
    down.clear()
    assert favored_side(up, down) is None


def test_latency_model_is_seeded_deterministic_and_quantiles_reasonable():
    params = shifted_lognormal_params(190, 260, 440)
    rng = __import__("random").Random(1)
    samples = [sample_latency(params, rng) for _ in range(2000)]
    assert min(samples) >= 190
    # p50 around 260, p95 around 440 (loose bounds for stochastic test)
    ordered = sorted(samples)
    p50 = ordered[len(ordered) // 2]
    p95 = ordered[int(len(ordered) * 0.95)]
    assert 230 <= p50 <= 300
    assert 380 <= p95 <= 520

    m1 = LatencyModel(42)
    m2 = LatencyModel(42)
    assert m1.submit_ms("o1") == m2.submit_ms("o1")
    assert m1.cancel_ms("o1", "timeout") == m2.cancel_ms("o1", "timeout")
    assert m1.cancel_ms("o1", "retrace_45pct") != m1.cancel_ms("o1", "timeout")
    assert m1.settlement_lag_sec("w", "BTC") == m2.settlement_lag_sec("w", "BTC")
    assert 60 <= m1.settlement_lag_sec("w", "BTC") <= 150
    assert derive_seed(42, "a", "b") == derive_seed(42, "a", "b")
    assert derive_seed(42, "a", "b") != derive_seed(43, "a", "b")


def test_historical_summary_and_validation():
    assert historical_summary([])["count"] == 0.0
    s = historical_summary([1, 2, 3, 4, 100])
    assert s["min"] == 1.0 and s["max"] == 100.0 and s["median"] == 3.0
    with pytest.raises(ValueError):
        shifted_lognormal_params(100, 50, 10)


def test_volatility_sigma_requires_30_returns_and_positive_finite():
    closes = [100 + (0.1 if i % 2 == 0 else -0.1) for i in range(31)]
    sigma = closes_to_sigma(closes)
    assert sigma is not None and sigma > 0
    assert closes_to_sigma(closes[:30]) is None
    flat = [100.0] * 31
    assert closes_to_sigma(flat) is None
    bad = [100.0] * 30 + [-1.0]
    assert log_returns(bad) == []
    assert compute_sigma_1m([0.001] * 29) is None
    assert sigma_remaining(sigma, 450) is not None
    assert sigma_remaining(sigma, 0) is None
    assert sigma_remaining(None, 100) is None
