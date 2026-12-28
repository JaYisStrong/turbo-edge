import json
from decimal import Decimal

import pytest

from turbo_edge.db import init_db
from turbo_edge.discovery import (
    DiscoveryError,
    GammaClient,
    outcome_prices_to_side,
    parse_gamma_event,
)
from turbo_edge.domain import CancelReason, OrderStatus, Side, Window
from turbo_edge.engine import Engine
from turbo_edge.feeds_binance import parse_binance_message, parse_klines_rest
from turbo_edge.feeds_polymarket import parse_polymarket_message
from turbo_edge.latency import LatencyModel

T0 = 1_700_000_100


class Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload
    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

class Http:
    def __init__(self, responses):
        self.responses = list(responses)
    def get(self, url):
        return self.responses.pop(0)


def test_gamma_client_error_paths():
    sleeps = []
    http = Http([Resp(429), Resp(200, {"slug":"btc-updown-15m-1700000100","title":"t","markets":[{"outcomes":json.dumps(["Up","Down"]),"clobTokenIds":json.dumps(["u","d"])}]})])
    c = GammaClient(http, sleep=sleeps.append, max_attempts=3)
    ev = c.fetch_event("BTC", 1700000100)
    assert ev["slug"].startswith("btc")
    assert sleeps == [1.0]

    http = Http([Resp(200, ValueError("bad json"))])
    c = GammaClient(http, sleep=lambda x: None, max_attempts=1)
    with pytest.raises(DiscoveryError):
        c.fetch_event("BTC", 1700000100)

    http = Http([Resp(418, {})])
    c = GammaClient(http, sleep=lambda x: None, max_attempts=1)
    with pytest.raises(DiscoveryError):
        c.fetch_event("BTC", 1700000100)

    with pytest.raises(DiscoveryError):
        parse_gamma_event({"markets":[]}, "BTC", 1)
    assert outcome_prices_to_side(["1"]) is None


def test_binance_parser_more_branches():
    # bad payloads
    assert parse_binance_message({"data": {"e":"kline","s":"BTCUSDT","k":"nope"}}, 1) is None
    assert parse_binance_message({"data": {"s":"BTCUSDT","b":"-1","a":"2"}}, 1) is None
    assert parse_binance_message({"data": {"s":"UNKNOWN","b":"1","a":"2"}}, 1) is None
    # non-dict
    assert parse_binance_message([1,2], 1) is None
    # rest parse skips malformed
    assert parse_klines_rest("nope", "BTC", now_ms=10) == []
    assert parse_klines_rest([[1,2,3]], "BTC", now_ms=10) == []


def test_polymarket_parser_more_branches():
    assert parse_polymarket_message(b"") == []
    assert parse_polymarket_message(b"\xff\xfe") == []
    # unknown event type
    assert parse_polymarket_message(json.dumps({"event_type":"unknown"})) == []
    # list payload
    evs = parse_polymarket_message(json.dumps([{"event_type":"last_trade_price","asset_id":"t","price":"0.5","size":"1","side":"BUY"}]))
    assert evs[0].kind == "last_trade_price"
    # price change missing side ignored
    assert parse_polymarket_message(json.dumps({"event_type":"price_change","price_changes":[{"asset_id":"t","price":"0.5","size":"1","side":"MID"}]})) == []
    # tick size bad
    assert parse_polymarket_message(json.dumps({"event_type":"tick_size_change","asset_id":"t","new_tick_size":"bad"})) == []
    # book with missing asset id
    assert parse_polymarket_message(json.dumps({"event_type":"book","bids":[],"asks":[]})) == []


def test_engine_cancel_pending_then_fill_race(tmp_path):
    db = init_db(tmp_path / "r.db", starting_equity_usdc=40_000_000, now_ms=T0*1000)
    eng = Engine(db, latency=LatencyModel(42), seed=42)
    # seed and open
    for i in range(31):
        px = Decimal("90000") * (Decimal("1.0004") if i % 2 == 0 else Decimal("0.9996"))
        eng.seed_closes("BTC", [(T0 - 60 * (31 - i), px)])
    w = Window(window_id="btc-updown-15m-1700000100", asset="BTC", t_start=T0, t_end=T0+900, slug="btc-updown-15m-1700000100", up_token_id="u", down_token_id="d")
    eng.open_window(w, T0*1000)
    eng.on_kline("BTC", T0*1000 + 60_000, w.t_start, Decimal("90000"), Decimal("90000"))
    ts = T0*1000 + 61_000
    up_mid = Decimal("90450")
    eng.on_spot("BTC", ts, up_mid*Decimal("0.999999"), up_mid*Decimal("1.000001"))
    eng.on_book("BTC", Side.UP, ts, {Decimal("0.58"): 100}, {Decimal("0.60"): 100})
    eng.on_book("BTC", Side.DOWN, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})
    o = db.list_orders()[0]
    eng.advance_to(o.arrival_ts)
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.OPEN
    # request cancel then fill before cancel arrival
    ok = eng.trigger_cancel(o.order_id, o.arrival_ts + 100, CancelReason.TIMEOUT.value)
    assert ok
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.CANCEL_PENDING
    # fill arrives via trade/book before cancel arrival
    eng.on_book("BTC", Side.UP, o.arrival_ts + 200, {Decimal("0.58"): 100}, {Decimal("0.59"): 100})
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.FILLED
    # cancel arrival after fill is harmless
    eng.advance_to(o.cancel_arrival_ts + 1000 if o.cancel_arrival_ts else o.arrival_ts + 1000)
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.FILLED
    db.close()


def test_engine_gamma_match_and_disconnect(tmp_path):
    db = init_db(tmp_path / "g.db", starting_equity_usdc=40_000_000, now_ms=T0*1000)
    eng = Engine(db, latency=LatencyModel(42), seed=42)
    for i in range(31):
        px = Decimal("90000") * (Decimal("1.0004") if i % 2 == 0 else Decimal("0.9996"))
        eng.seed_closes("BTC", [(T0 - 60 * (31 - i), px)])
    w = Window(window_id="btc-updown-15m-1700000100", asset="BTC", t_start=T0, t_end=T0+900, slug="btc-updown-15m-1700000100", up_token_id="u", down_token_id="d")
    eng.open_window(w, T0*1000)
    eng.on_kline("BTC", T0*1000 + 60_000, w.t_start, Decimal("90000"), Decimal("90000"))
    ts = T0*1000 + 61_000
    up_mid = Decimal("90450")
    eng.on_spot("BTC", ts, up_mid*Decimal("0.999999"), up_mid*Decimal("1.000001"))
    eng.on_book("BTC", Side.UP, ts, {Decimal("0.58"): 100}, {Decimal("0.60"): 100})
    eng.on_book("BTC", Side.DOWN, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})
    o = db.list_orders()[0]
    eng.advance_to(o.arrival_ts)
    eng.on_book("BTC", Side.UP, o.arrival_ts + 100, {Decimal("0.58"): 100}, {Decimal("0.59"): 100})
    # disconnect should be safe after fill (no open working order)
    eng.handle_pm_disconnect(o.arrival_ts + 200, "BTC")
    eng.on_kline("BTC", w.t_end_ms, w.t_end - 60, Decimal("90100"), Decimal("90180"), closed=True)
    ok = eng.verify_gamma("BTC", w.window_id, Side.UP, w.t_end_ms + 10_000)
    assert ok is True
    s = db.get_settlement(o.order_id)
    assert s.gamma_verified is True
    db.close()

def test_replay_validation_errors(tmp_path):
    from turbo_edge.replay import FixtureLine, ReplayError, load_fixture, write_fixture
    bad = tmp_path / "bad.jsonl"
    bad.write_text("not json\n")
    with pytest.raises(ReplayError):
        load_fixture(bad)
    bad.write_text('{"asset":"NOPE","t_start":1700000100,"scenario":"fair_value_maker_up_win"}\n')
    with pytest.raises(ReplayError):
        load_fixture(bad)
    bad.write_text('{"asset":"BTC","t_start":1700000101,"scenario":"fair_value_maker_up_win"}\n')
    with pytest.raises(ReplayError):
        load_fixture(bad)
    bad.write_text('{"asset":"BTC","t_start":1700000100,"scenario":"nope"}\n')
    with pytest.raises(ReplayError):
        load_fixture(bad)
    bad.write_text('{"asset":"BTC","scenario":"fair_value_maker_up_win"}\n')
    with pytest.raises(ReplayError):
        load_fixture(bad)
    bad.write_text('# comment\n\n')
    with pytest.raises(ReplayError):
        load_fixture(bad)
    out = tmp_path / "out.jsonl"
    write_fixture(out, [FixtureLine("BTC", 1700000100, "no_signal")])
    lines = load_fixture(out)
    assert lines[0].asset == "BTC"


def test_polymarket_more_parse_cases():
    # bytes
    evs = parse_polymarket_message(b'{"event_type":"book","asset_id":"t","bids":[],"asks":[]}')
    assert evs[0].kind == "book"
    # list with bad entries
    evs = parse_polymarket_message(json.dumps([1, {"event_type":"tick_size_change","asset_id":"t","tick_size":"0.01"}]))
    assert len(evs) == 1
    # price change uses top-level asset_id
    evs = parse_polymarket_message(json.dumps({"event_type":"price_change","asset_id":"top","price_changes":[{"price":"0.5","size":"1","side":"SELL"}]}))
    assert evs[0].token_id == "top"
    assert evs[0].book_side == "ask"
    # trade with missing fields
    assert parse_polymarket_message(json.dumps({"event_type":"last_trade_price","asset_id":"t","price":"bad"})) == []

def test_engine_and_db_small_branches(tmp_path):
    db = init_db(tmp_path / "x.db", starting_equity_usdc=40_000_000, now_ms=T0*1000)
    eng = Engine(db, latency=LatencyModel(42), seed=42)
    # unknown window verify
    assert eng.verify_gamma("BTC", "missing", Side.UP, T0*1000) is None
    # heartbeat/events empty
    assert db.get_heartbeat() is None
    assert db.list_events() == []
    assert db.get_window("missing") is None
    assert db.get_order("missing") is None
    assert db.get_settlement("missing") is None
    assert db.list_windows() == []
    # close fallback / process matured redemptions path
    eng._process_matured_redemptions(T0*1000)
    db.close()

def test_db_branches(tmp_path):
    db = init_db(tmp_path / "d.db", starting_equity_usdc=40_000_000, now_ms=T0*1000)
    # list settlements since_ts
    assert db.list_settlements(since_ts=T0*1000) == []
    # working orders empty
    assert db.working_orders() == []
    assert db.unsettled_filled_orders() == []
    db.close()


def test_engine_verify_gamma_before_outcome(tmp_path):
    db = init_db(tmp_path / "g2.db", starting_equity_usdc=40_000_000, now_ms=T0*1000)
    eng = Engine(db, latency=LatencyModel(42), seed=42)
    w = Window(window_id="btc-updown-15m-1700000100", asset="BTC", t_start=T0, t_end=T0+900, slug="btc-updown-15m-1700000100", up_token_id="u", down_token_id="d")
    eng.open_window(w, T0*1000)
    # gamma reports but no local outcome yet
    res = eng.verify_gamma("BTC", w.window_id, Side.UP, T0*1000 + 1000)
    assert res is None
    saved = db.get_window(w.window_id)
    assert saved.gamma_outcome == Side.UP
    db.close()

def test_engine_disconnect_cancels_open_maker(tmp_path):
    db = init_db(tmp_path / "d.db", starting_equity_usdc=40_000_000, now_ms=T0*1000)
    eng = Engine(db, latency=LatencyModel(42), seed=42)
    for i in range(31):
        px = Decimal("90000") * (Decimal("1.0004") if i % 2 == 0 else Decimal("0.9996"))
        eng.seed_closes("BTC", [(T0 - 60 * (31 - i), px)])
    w = Window(window_id="btc-updown-15m-1700000100", asset="BTC", t_start=T0, t_end=T0+900, slug="btc-updown-15m-1700000100", up_token_id="u", down_token_id="d")
    eng.open_window(w, T0*1000)
    eng.on_kline("BTC", T0*1000 + 60_000, w.t_start, Decimal("90000"), Decimal("90000"))
    ts = T0*1000 + 61_000
    up_mid = Decimal("90450")
    eng.on_spot("BTC", ts, up_mid*Decimal("0.999999"), up_mid*Decimal("1.000001"))
    eng.on_book("BTC", Side.UP, ts, {Decimal("0.58"): 100}, {Decimal("0.60"): 100})
    eng.on_book("BTC", Side.DOWN, ts, {Decimal("0.38"): 100}, {Decimal("0.40"): 100})
    o = db.list_orders()[0]
    eng.advance_to(o.arrival_ts)
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.OPEN
    eng.handle_pm_disconnect(o.arrival_ts + 100, "BTC")
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.CANCEL_PENDING
    assert o.cancel_reason == "feed_reset"
    # cancel arrival later
    eng.advance_to(o.cancel_arrival_ts + 1000)
    o = db.get_order(o.order_id)
    assert o.status == OrderStatus.CANCELED
    db.close()

def test_more_parser_and_discovery_edges():
    from turbo_edge.discovery import DiscoveryError, parse_gamma_event, window_id_for
    assert window_id_for("ETH", 1) == "eth-updown-15m-1"
    with pytest.raises(DiscoveryError):
        parse_gamma_event("not-a-dict", "BTC", 1)
    with pytest.raises(DiscoveryError):
        parse_gamma_event({"markets": "x"}, "BTC", 1)
    with pytest.raises(DiscoveryError):
        parse_gamma_event({"markets": ["x"]}, "BTC", 1)
    with pytest.raises(DiscoveryError):
        parse_gamma_event({"markets":[{"outcomes":"not json","clobTokenIds":"[]"}]}, "BTC", 1)
    with pytest.raises(DiscoveryError):
        parse_gamma_event({"markets":[{"outcomes":"{\"a\":1}","clobTokenIds":"[]"}]}, "BTC", 1)
    with pytest.raises(DiscoveryError):
        parse_gamma_event({"markets":[{"outcomes":"[\"Up\",\"Down\"]","clobTokenIds":"[\"1\"]"}]}, "BTC", 1)
    with pytest.raises(DiscoveryError):
        parse_gamma_event({"markets":[{"outcomes":"[\"Up\",\"Up\"]","clobTokenIds":"[\"1\",\"2\"]"}]}, "BTC", 1)

    # polymarket parse levels filters
    msg = json.dumps({"event_type":"book","asset_id":"t","bids":[{"price":"0","size":"1"},{"price":"0.5","size":"-1"},{"price":"bad","size":"1"}, "bad"],"asks":[]})
    evs = parse_polymarket_message(msg)
    assert evs[0].bids == ()

    # last trade missing token
    assert parse_polymarket_message(json.dumps({"event_type":"last_trade_price","price":"0.5"})) == []
