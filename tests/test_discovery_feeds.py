import asyncio
import json
from decimal import Decimal

import pytest

import turbo_edge.feeds_binance as feeds_binance
from turbo_edge.discovery import (
    DiscoveryError,
    GammaClient,
    MalformedOutcomePrices,
    desired_windows,
    outcome_prices_to_side,
    parse_gamma_event,
    parse_outcome_prices,
    window_from_gamma,
    windows_ready_to_open,
)
from turbo_edge.domain import Side, Window
from turbo_edge.feeds_binance import (
    parse_binance_message,
    parse_klines_rest,
    stream_names,
    subscription_message,
)
from turbo_edge.feeds_polymarket import (
    TokenRegistry,
    build_subscription,
    is_feed_silent,
    parse_polymarket_message,
)


class FakeResp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
    def get(self, url):
        self.calls.append(url)
        return self.responses.pop(0)


def sample_gamma(up_first=True):
    outcomes = ["Up", "Down"] if up_first else ["Down", "Up"]
    ids = ["tok-up", "tok-down"] if up_first else ["tok-down", "tok-up"]
    return {
        "slug": "btc-updown-15m-1700000100",
        "title": "BTC Up or Down",
        "markets": [{"outcomes": json.dumps(outcomes), "clobTokenIds": json.dumps(ids)}],
    }


def test_gamma_parse_maps_by_outcome_name_not_position():
    ev = parse_gamma_event(sample_gamma(up_first=False), "BTC", 1_700_000_100)
    assert ev.up_token_id == "tok-up"
    assert ev.down_token_id == "tok-down"
    w = window_from_gamma(sample_gamma(up_first=True), "BTC", 1_700_000_100, now_ms=123)
    assert w.up_token_id == "tok-up" and w.down_token_id == "tok-down"
    assert w.slug == "btc-updown-15m-1700000100"
    assert w.window_id == w.slug
    with pytest.raises(DiscoveryError):
        parse_gamma_event({"markets": [{"outcomes": "[\"Maybe\"]", "clobTokenIds": "[\"1\"]"}]}, "BTC", 1)
    with pytest.raises(DiscoveryError):
        parse_gamma_event({"slug": "wrong", "markets": [{"outcomes": "[\"Up\",\"Down\"]", "clobTokenIds": "[\"1\",\"2\"]"}]}, "BTC", 1_700_000_100)


def test_outcome_prices_mapping_and_prefetch():
    assert outcome_prices_to_side(["1", "0"]) == Side.UP
    assert outcome_prices_to_side("[\"0\",\"1\"]") == Side.DOWN
    assert outcome_prices_to_side(["0.5", "0.5"]) is None
    assert desired_windows(1_700_000_100)[0][0] == 1_700_000_100
    assert desired_windows(1_700_000_100)[1][0] == 1_700_001_000


def test_prefetched_window_opens_when_it_becomes_current():
    window = Window(
        window_id="btc-updown-15m-900",
        asset="BTC",
        t_start=900,
        t_end=1800,
        slug="btc-updown-15m-900",
        up_token_id="UP",
        down_token_id="DOWN",
    )
    opened = set()

    assert windows_ready_to_open([window], 899_999, opened) == []
    assert windows_ready_to_open([window], 900_000, opened) == [window]
    opened.add(window.window_id)
    assert windows_ready_to_open([window], 900_001, opened) == []


def test_gamma_client_backoff_404_then_success():
    sleeps = []
    http = FakeHttp([FakeResp(404), FakeResp(404), FakeResp(200, sample_gamma())])
    client = GammaClient(http, sleep=sleeps.append, max_attempts=5)
    event = client.fetch_event("BTC", 1_700_000_100)
    assert event["slug"] == "btc-updown-15m-1700000100"
    assert sleeps == [1.0, 2.0]
    assert len(http.calls) == 3


def test_parse_outcome_prices_validates_and_detects_malformed():
    assert parse_outcome_prices(["1", "0"]) is Side.UP
    assert parse_outcome_prices('["0", "1"]') is Side.DOWN
    assert parse_outcome_prices(["0.999", "0.001"]) is Side.UP
    assert parse_outcome_prices(["0.5", "0.5"]) is None
    assert parse_outcome_prices(["0.6", "0.4"]) is None
    for bad in (
        None,
        "not json",
        "{\"a\": 1}",
        ["1"],
        ["1", "0", "0"],
        ["not-a-number", "0"],
        ["1.2", "-0.2"],
        ["0.5", "0.2"],
        [True, False],
    ):
        with pytest.raises(MalformedOutcomePrices):
            parse_outcome_prices(bad)


def test_gamma_fetch_outcome_and_unresolved_values():
    payload = sample_gamma()
    payload["markets"][0]["outcomePrices"] = "[\"1\",\"0\"]"
    client = GammaClient(FakeHttp([FakeResp(200, payload)]), sleep=lambda _: None)
    assert client.fetch_outcome("BTC", 1_700_000_100) is Side.UP

    ambiguous = sample_gamma()
    ambiguous["markets"][0]["outcomePrices"] = "[\"0.5\",\"0.5\"]"
    client = GammaClient(FakeHttp([FakeResp(200, ambiguous)]), sleep=lambda _: None)
    assert client.fetch_outcome("BTC", 1_700_000_100) is None

    corrupt = sample_gamma()
    corrupt["markets"][0]["outcomePrices"] = "not json"
    client = GammaClient(FakeHttp([FakeResp(200, corrupt)]), sleep=lambda _: None)
    with pytest.raises(MalformedOutcomePrices):
        client.fetch_outcome("BTC", 1_700_000_100)

    missing_prices = sample_gamma()
    client = GammaClient(FakeHttp([FakeResp(200, missing_prices)]), sleep=lambda _: None)
    with pytest.raises(MalformedOutcomePrices):
        client.fetch_outcome("BTC", 1_700_000_100)

    empty = sample_gamma()
    empty["markets"] = []
    client = GammaClient(FakeHttp([FakeResp(200, empty)]), sleep=lambda _: None)
    with pytest.raises(MalformedOutcomePrices):
        client.fetch_outcome("BTC", 1_700_000_100)


def test_gamma_client_fails_closed_after_retries():
    sleeps = []
    http = FakeHttp([FakeResp(500), FakeResp(500)])
    client = GammaClient(http, sleep=sleeps.append, max_attempts=2)
    with pytest.raises(DiscoveryError):
        client.fetch_event("BTC", 1_700_000_100)
    assert sleeps == [1.0]


def test_binance_parsers_and_subscription():
    names = stream_names()
    assert "btcusdt@bookTicker" in names and "btcusdt@kline_1m" in names
    msg = json.loads(subscription_message(request_id=7))
    assert msg["method"] == "SUBSCRIBE" and msg["id"] == 7
    spot = parse_binance_message(json.dumps({"stream": "btcusdt@bookTicker", "data": {"s": "BTCUSDT", "b": "100.0", "a": "100.1"}}), 1000)
    assert spot and spot.kind == "spot" and spot.asset == "BTC" and spot.bid == Decimal("100.0")
    k = parse_binance_message(json.dumps({"data": {"e": "kline", "E": 2000, "s": "ETHUSDT", "k": {"t": 60000, "T": 119999, "i": "1m", "o": "10", "c": "11", "x": True}}}), 1000)
    assert k and k.kind == "kline" and k.asset == "ETH" and k.open_time_sec == 60 and k.close_price == Decimal("11")
    # non-closed kline ignored
    assert parse_binance_message({"data": {"e": "kline", "s": "ETHUSDT", "k": {"t": 0, "o": "1", "c": "2", "x": False}}}, 1) is None
    # malformed ignored
    assert parse_binance_message("not-json", 1) is None
    seeds = parse_klines_rest([[60000, "1", "2", "0.5", "1.5", "9", 119999, "x"]], "BTC", now_ms=120000)
    assert len(seeds) == 1 and seeds[0].close_price == Decimal("1.5")
    # still-open candle discarded
    assert parse_klines_rest([[60000, "1", "2", "0.5", "1.5", "9", 999999]], "BTC", now_ms=120000) == []


def test_binance_feed_uses_epoch_milliseconds_for_received_events(monkeypatch):
    import websockets

    expected_ts = 1_798_382_700_125

    class FakeWs:
        def __init__(self):
            self.frames = [
                json.dumps(
                    {
                        "stream": "btcusdt@bookTicker",
                        "data": {"s": "BTCUSDT", "b": "100", "a": "101"},
                    }
                )
            ]

        async def send(self, _message):
            pass

        async def recv(self):
            if self.frames:
                return self.frames.pop(0)
            raise asyncio.CancelledError

    class FakeConnection:
        async def __aenter__(self):
            return ws

        async def __aexit__(self, *_args):
            return False

    ws = FakeWs()
    monkeypatch.setattr(feeds_binance.time, "time", lambda: expected_ts / 1000)
    monkeypatch.setattr(websockets, "connect", lambda *_args, **_kwargs: FakeConnection())
    connected = []
    spots = []
    feed = feeds_binance.BinanceFeed(
        on_spot=lambda *args: spots.append(args),
        on_kline=lambda *_args: None,
        on_connect=connected.append,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(feed.run())

    assert connected == [expected_ts]
    assert spots == [("BTC", expected_ts, Decimal("100"), Decimal("101"))]


def test_polymarket_parser_registry_and_watchdog():
    reg = TokenRegistry()
    w = Window(window_id="btc-updown-15m-1", asset="BTC", t_start=1, t_end=901, slug="btc-updown-15m-1", up_token_id="UPTOK", down_token_id="DOWNTOK")
    assert sorted(reg.register(w)) == ["DOWNTOK", "UPTOK"]
    ref = reg.resolve("UPTOK")
    assert ref and ref.asset == "BTC" and ref.side == Side.UP
    assert reg.resolve("missing") is None
    sub = json.loads(build_subscription(reg.tokens()))
    assert set(sub["assets_ids"]) == {"UPTOK", "DOWNTOK"} and sub["type"] == "market"
    assert sub["initial_dump"] is True

    # PONG first
    assert parse_polymarket_message("PONG")[0].kind == "pong"
    # book snapshot
    book = parse_polymarket_message(json.dumps({"event_type": "book", "asset_id": "UPTOK", "bids": [{"price": "0.49", "size": "10"}], "asks": [{"price": "0.51", "size": "11"}]}))
    assert book[0].kind == "book" and book[0].bids[0] == (Decimal("0.49"), 10)
    # price change
    pc = parse_polymarket_message(json.dumps({"event_type": "price_change", "price_changes": [{"asset_id": "UPTOK", "price": "0.50", "size": "0", "side": "BUY"}]}))
    assert pc[0].kind == "price_change" and pc[0].book_side == "bid" and pc[0].size == 0
    # last trade
    tr = parse_polymarket_message(json.dumps({"event_type": "last_trade_price", "asset_id": "UPTOK", "price": "0.55", "size": "7", "side": "BUY"}))
    assert tr[0].kind == "last_trade_price" and tr[0].price == Decimal("0.55")
    # tick size change
    ts = parse_polymarket_message(json.dumps({"event_type": "tick_size_change", "asset_id": "UPTOK", "new_tick_size": "0.01"}))
    assert ts[0].kind == "tick_size_change" and ts[0].tick_size == Decimal("0.01")
    # invalid
    assert parse_polymarket_message("not json") == []

    assert not is_feed_silent(100.0, 114.9, threshold=15.0)
    assert is_feed_silent(100.0, 115.1, threshold=15.0)


def test_polymarket_registry_prunes_expired_window_tokens():
    reg = TokenRegistry()
    current = Window(
        window_id="btc-updown-15m-current",
        asset="BTC",
        t_start=1,
        t_end=901,
        slug="btc-updown-15m-current",
        up_token_id="UP-CURRENT",
        down_token_id="DOWN-CURRENT",
    )
    next_window = Window(
        window_id="btc-updown-15m-next",
        asset="BTC",
        t_start=901,
        t_end=1801,
        slug="btc-updown-15m-next",
        up_token_id="UP-NEXT",
        down_token_id="DOWN-NEXT",
    )
    reg.register(current)
    reg.register(next_window)
    reg.prune({"btc-updown-15m-next"})
    assert reg.resolve("UP-CURRENT") is None
    assert reg.resolve("UP-NEXT") is not None


def test_polymarket_registry_tracks_active_tick_size_per_token():
    reg = TokenRegistry()
    assert reg.active_tick_size("UPTOK") == Decimal("0.01")
    reg.set_tick_size("UPTOK", Decimal("0.001"))
    assert reg.active_tick_size("UPTOK") == Decimal("0.001")
