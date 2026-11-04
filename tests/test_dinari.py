from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pm_scanner.dinari import (
    Costs, Quote, append_jsonl, capturable, discover_hypercore, exit_net, net_buy_redeem, net_mint_sell, pair_names_for,
    parse_alpaca, parse_polygon, parse_twelvedata, read_jsonl, reading, render_report, report, session_at, walk,
)

FIX = Path(__file__).parent / "fixtures" / "dinari_spcxd_l2book_2026-11-04.json"


def _book():
    b = json.loads(FIX.read_text())
    bids = [(float(x["px"]), float(x["sz"])) for x in b["levels"][0]]
    asks = [(float(x["px"]), float(x["sz"])) for x in b["levels"][1]]
    return bids, asks


def test_walk_fills_dollars_through_levels_and_averages():
    asks = [(100.0, 1.0), (101.0, 1.0), (102.0, 10.0)]
    avg, spent, qty = walk(asks, 150.0)
    assert spent == 150.0 and qty == 1.0 + 50 / 101
    assert abs(avg - 150.0 / qty) < 1e-9
    avg, spent, qty = walk(asks, 10_000.0)  # more than the book: partial
    assert spent < 10_000 and avg == spent / qty
    assert walk([], 100.0) == (None, 0.0, 0.0)


def test_capturable_stops_at_the_limit_on_either_side():
    asks = [(100.0, 1.0), (101.0, 2.0), (105.0, 50.0)]
    assert capturable(asks, 101.0, buy=True) == 100.0 + 202.0
    assert capturable(asks, 99.0, buy=True) == 0.0
    bids = [(100.0, 1.0), (99.0, 2.0), (90.0, 50.0)]
    assert capturable(bids, 99.0, buy=False) == 100.0 + 198.0


def test_buy_redeem_net_is_what_dinari_pays_less_what_the_book_and_gas_cost():
    c = Costs(hl_taker=0.001, dinari_pct=0.005, dinari_flat=0.20, gas_units=0)
    asks = [(100.0, 100.0)]
    out = net_buy_redeem(1000.0, asks, exch_bid=102.0, c=c, gas_usd=0.05)
    qty = 10.0
    expected = qty * 102.0 * 0.995 - 0.20 - 1000.0 * 1.001 - 0.05
    assert abs(out["net"] - expected) < 1e-9
    assert out["exec"] == 100.0
    # the whole level pays: 100 under the limit 102*0.995/1.001
    assert out["capturable"] == 100.0 * 100.0
    # a bid at or under the ask cannot pay
    assert net_buy_redeem(1000.0, asks, 100.0, c, 0.05)["net"] < 0
    # a book too thin for the size: no net, nothing capturable
    assert net_buy_redeem(1000.0, [(100.0, 1.0)], 110.0, c, 0.0)["net"] is None


def test_mint_sell_net_is_what_the_book_pays_less_what_dinari_charged():
    c = Costs(hl_taker=0.001, dinari_pct=0.005, dinari_flat=0.20, gas_units=0)
    bids = [(105.0, 100.0)]
    out = net_mint_sell(1000.0, bids, exch_ask=100.0, c=c, gas_usd=0.05)
    qty = (1000.0 - 0.20) / (100.0 * 1.005)
    expected = qty * 105.0 * 0.999 - 0.05 - 1000.0
    assert abs(out["net"] - expected) < 1e-9
    assert out["capturable"] == 105.0 * 100.0
    assert net_mint_sell(1000.0, [(105.0, 0.5)], 100.0, c, 0.0)["net"] is None  # cannot sell it all


def test_session_calendar_follows_the_docs():
    # Wednesday 4 Nov 2026, 15:49 UTC = 10:49 ET: regular
    assert session_at(datetime(2026, 11, 4, 15, 49, tzinfo=timezone.utc)) == ("regular", 0.0)
    # 21:30 UTC = 16:30 ET: extended, next open tomorrow 9:30 ET = 17 hours
    name, h = session_at(datetime(2026, 11, 4, 21, 30, tzinfo=timezone.utc))
    assert name == "extended" and abs(h - 17.0) < 1e-6
    # 02:00 UTC Thu = 21:00 ET Wed: overnight (Thursday trades)
    assert session_at(datetime(2026, 11, 5, 2, 0, tzinfo=timezone.utc))[0] == "overnight"
    # Saturday: open (24/7), next open Monday
    name, h = session_at(datetime(2026, 11, 7, 15, 0, tzinfo=timezone.utc))
    assert name == "open" and abs(h - 47.5) < 1e-6  # 10:00 ET Saturday to 9:30 ET Monday
    # Thanksgiving 26 Nov 2026 at noon ET: open; Friday 27 Nov closes at 13:00 ET
    assert session_at(datetime(2026, 11, 26, 17, 0, tzinfo=timezone.utc))[0] == "open"
    assert session_at(datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc))[0] == "extended"  # 13:30 ET after the early close
    # Sunday 20:30 ET is overnight (Monday trades); Friday 20:30 ET is open
    assert session_at(datetime(2026, 11, 9, 1, 30, tzinfo=timezone.utc))[0] == "overnight"
    assert session_at(datetime(2026, 11, 7, 1, 30, tzinfo=timezone.utc))[0] == "open"


def test_reading_prices_the_fixture_book_against_a_quote_and_records_the_costs():
    bids, asks = _book()
    now = datetime(2026, 11, 4, 15, 49, tzinfo=timezone.utc)
    q = Quote(bid=138.00, ask=138.10, bid_size=100, ask_size=100, ts="t", feed="test")
    r = reading("SPCX", "@465", bids, asks, q, now, Costs(), gas_price_wei=6.45e9, hype_usd=30.0, sizes=(200.0, 1000.0))
    assert r["session"] == "regular" and r["lockup_hours"] == 0.5
    assert r["book_bid"] == 138.25 and r["book_ask"] == 138.42
    assert abs(r["gas_usd"] - 700_000 * 6.45e9 / 1e18 * 30.0) < 1e-4  # rounded to 4 decimals
    c = r["sizes"]["200"]
    assert c["exec_buy"] == 138.42  # the first ask level is deep enough
    # the book is above the quote's bid, so buying here and redeeming at 138.00 loses
    assert c["net_buy_redeem"] < 0 and c["capturable_buy_redeem"] == 0.0
    # minting at 138.10 and selling into a 138.25 bid: 0.11% gross, under the fees
    assert c["net_mint_sell"] < 0
    assert r["book_vs_quote_pct"] > 0
    # without a quote the cells hold only the executable prices
    r2 = reading("SPCX", "@465", bids, asks, None, now, Costs(), 6.45e9, 30.0, sizes=(200.0,))
    assert "net_buy_redeem" not in r2["sizes"]["200"] and r2["quote"] is None


def test_quote_parsers():
    q = parse_alpaca({"quote": {"bp": 137.9, "ap": 138.0, "bs": 2, "as": 3, "t": "2026-11-04T15:00:00Z"}}, "alpaca-iex")
    assert q.bid == 137.9 and q.ask == 138.0 and q.mid == 137.95 and q.feed == "alpaca-iex"
    assert parse_alpaca({"quote": {"bp": 0, "ap": 0}}, "x") is None
    p = parse_polygon({"results": {"p": 137.9, "P": 138.0, "s": 1, "S": 2, "t": 1_762_268_400_000_000_000}}, "polygon")
    assert p.bid == 137.9 and p.ask == 138.0 and p.ts.startswith("2025-11-04")
    t = parse_twelvedata({"close": "138.05", "datetime": "2026-11-04"})
    assert t.bid == t.ask == 138.05 and t.feed == "twelvedata-last"
    t2 = parse_twelvedata({"bid": "137.9", "ask": "138.0"})
    assert t2.feed == "twelvedata" and t2.mid == 137.95


class _FakeHttp:
    """Answers eth_call asset() with a canned underlying per contract address."""

    def __init__(self, assets):
        self.assets = assets

    def post_json(self, url, body):
        to = body["params"][0]["to"].lower()
        a = self.assets.get(to)
        return {"result": ("0x" + "0" * 24 + a[2:]) if a else "0x"}


def test_discover_hypercore_matches_a_wrapper_to_the_dshare_on_hyperevm():
    tokens = [
        {"index": 610, "name": "SPCXD", "evmContract": {"address": "0x95687557c66bc799a850ba7037673528238ae763"}},
        {"index": 480, "name": "SPCX", "evmContract": {"address": "0xe8c8afdf7e80be51e91afa28b6ac44404d270b5d"}},  # someone else's "dStock"
        {"index": 413, "name": "AAPL", "evmContract": {"address": "0x7374dc1894fbd1bc6c42f6ebbc50b78c211a8606"}},
        {"index": 1, "name": "HYPE"},
    ]
    http = _FakeHttp({"0x95687557c66bc799a850ba7037673528238ae763": "0x9b4db2271eb1fa0aee1aba7ed55e51c38ce514a3"})
    found = discover_hypercore(http, tokens)
    assert list(found) == ["SPCX"] and found["SPCX"]["token_index"] == 610
    pair_names_for(found, [{"name": "@465", "tokens": [610, 0]}, {"name": "@590", "tokens": [480, 0]}], {0: "USDC", 610: "SPCXD", 480: "SPCX"})
    assert found["SPCX"]["pair"] == "@465"


def _row(ts, net_br, net_ms, bid=138.0, ask=138.1, exec_buy=137.5, exec_sell=138.4, session="regular", lockup=0.5, capt=500.0):
    return {"ts": ts.isoformat(timespec="seconds"), "symbol": "SPCX", "pair": "@465", "session": session, "hours_to_regular": 0.0, "lockup_hours": lockup,
            "book_bid": 138.0, "book_ask": 138.1, "book_bid_usd_top5": 1000.0, "book_ask_usd_top5": 1000.0, "gas_usd": 0.01,
            "quote": {"bid": bid, "ask": ask, "bid_size": None, "ask_size": None, "ts": None, "feed": "test"},
            "sizes": {"200": {"exec_buy": exec_buy, "exec_sell": exec_sell, "net_buy_redeem": net_br, "capturable_buy_redeem": capt if (net_br or 0) > 0 else 0.0, "net_mint_sell": net_ms, "capturable_mint_sell": capt if (net_ms or 0) > 0 else 0.0}}}


def test_report_counts_positives_merges_events_and_reads_the_exit_at_the_lockup(tmp_path):
    t0 = datetime(2026, 11, 4, 14, 30, tzinfo=timezone.utc)
    rows = [
        _row(t0, 1.0, -1.0), _row(t0 + timedelta(minutes=1), 2.0, -1.0),           # one event, two readings
        _row(t0 + timedelta(minutes=2), -0.5, -1.0),
        _row(t0 + timedelta(minutes=20), 0.5, -1.0),                               # a second event
        _row(t0 + timedelta(minutes=31), -1.0, -1.0, bid=130.0),                   # the exit for event 1 (30 min later): bid fell to 130
        _row(t0 + timedelta(minutes=60), None, None, session="extended"),          # no quote cells
    ]
    rows[-1]["quote"] = None
    rec = tmp_path / "readings.jsonl"
    assert append_jsonl(rec, rows) == 6 and len(read_jsonl(rec)) == 6
    stats = report(rows, Costs(gas_units=0))
    br = next(s for s in stats if s.cycle == "buy_redeem")
    assert (br.readings, br.with_quote, br.in_regular, br.positive, br.events) == (6, 5, 5, 3, 2)
    assert br.best == 2.0 and sorted(br.capturable_when_positive) == [500.0, 500.0, 500.0]
    assert br.exits_missing == 1  # event 2 has no reading 30 minutes later
    # event 1's exit: bought 200/137.5 tokens, redeemed at 130 less fees
    expect = exit_net(rows[0], rows[4], "200", "buy_redeem", Costs(gas_units=0))
    assert br.worst_exit == expect and expect < 0
    ms = next(s for s in stats if s.cycle == "mint_sell")
    assert ms.positive == 0 and ms.events == 0 and ms.worst_exit is None
    text = render_report(stats, rows, pools=[])
    assert "6 readings of SPCX" in text and "dexscreener pools" in text and "buy_redeem" in text
