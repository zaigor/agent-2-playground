from __future__ import annotations

from pm_scanner.fade import clustered, entry, trades, verdict

DAY = 86400
END = 1_800_000_000


def _meta(start_days=90, closed_after=1.0, neg=False):
    from datetime import datetime, timezone
    iso = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {"end": iso(END), "start": iso(END - start_days * DAY), "closed": iso(END + closed_after * DAY), "neg_risk": neg}


def _row(y=0, q="Will the bill pass by June 30?", mid="m1", ev="e1"):
    return {"market_id": mid, "token": "t" + mid, "event": ev, "question": q, "y": y, "label": "neutral", "volume": 5000.0, "group": "politics"}


def test_entry_reads_the_close_before_the_scheduled_end_not_the_actual_one():
    closes = [[END - 40 * DAY, 0.40], [END - 31 * DAY, 0.50], [END - 29 * DAY, 0.90]]
    t = entry(_row(), _meta(closed_after=20), closes, 30)
    assert t is not None and t.p == 0.50 and abs(t.days_held - 50) < 1e-6
    assert abs(t.pnl() - (0.50 - 0 - 0.02)) < 1e-9 and abs(t.ret() - 0.48 / 0.52) < 1e-9
    # resolved early, before the entry day: no trade
    assert entry(_row(), _meta(closed_after=-35), closes, 30) is None
    # not open yet on the entry day
    assert entry(_row(), _meta(start_days=10), closes, 30) is None
    # the last close is too old
    assert entry(_row(), _meta(), [[END - 40 * DAY, 0.5]], 30) is None


def test_trades_keeps_the_band_the_neutral_one_offs_and_the_listed_ids():
    rows = [_row(mid="a"), _row(mid="b", q="How many times will he tweet by June?"), _row(mid="c"), _row(mid="d")]
    meta = {r["market_id"]: _meta() for r in rows}
    hist = {"ta": [[END - 31 * DAY, 0.5]], "tb": [[END - 31 * DAY, 0.5]], "tc": [[END - 31 * DAY, 0.8]], "td": [[END - 31 * DAY, 0.4]]}
    assert [t.market_id for t in trades(rows, meta, hist, 30)] == ["a", "d"]
    assert [t.market_id for t in trades(rows, meta, hist, 30, ids={"d"})] == ["d"]


def test_clustered_error_is_wider_when_one_event_repeats():
    spread = [(1.0, "a"), (0.0, "b"), (1.0, "c"), (0.0, "d")]
    lumped = [(1.0, "a"), (1.0, "a"), (0.0, "b"), (0.0, "b")]
    assert clustered(lumped)[3] > clustered(spread)[3]
    assert clustered([])[0] == 0


def test_verdict_follows_the_registered_rule():
    assert verdict(-0.066, 0.016, 0.046) == "confirmed"
    assert verdict(-0.030, 0.016, 0.010) == "inconclusive"
    assert verdict(-0.010, 0.016, -0.010) == "refuted"
    assert verdict(-0.035, 0.016, -0.001) == "inconclusive"


def test_candidates_and_fill_follow_the_registered_window_band_and_ask():
    from pm_scanner.fade import candidates, fill, paper_score
    now = END - 30 * DAY
    iso = "2027-01-15T08:00:00Z"  # END
    def mk(i, q, bid, ask, end=iso):
        return {"id": i, "question": q, "endDate": end, "bestBid": bid, "bestAsk": ask, "conditionId": "c" + i, "volumeNum": 20000, "feeSchedule": {"rate": 0.01}}
    ev = {"id": "1", "title": "E", "markets": [mk("a", "Will the budget pass by January 15?", 0.44, 0.46), mk("b", "Will Trump sign it by January 15?", 0.44, 0.46),
                                                   mk("c", "Will the budget pass by January 15 again?", 0.80, 0.82), mk("d", "Will the vote happen?", 0.30, 0.50),
                                                   mk("e", "Will it pass later?", 0.44, 0.46, end="2027-03-15T08:00:00Z")]}
    got = candidates([ev], now)
    assert [c["market_id"] for c in got] == ["a", "d"]
    assert candidates([ev], now, seen_ids={"a"})[0]["market_id"] == "d"
    a = fill(got[0], 500.0)
    assert a["leg"] == "buy_no" and a["no_ask"] == 0.56 and abs(a["shares"] - 20 / 0.56) < 0.01 and abs(a["fee_share"] - 0.01 * 0.56 * 0.44) < 1e-5
    d = fill(got[1], 500.0)
    assert d["leg"] == "record"  # the NO ask is 10c from the mid
    assert fill(got[0], 0.0)["leg"] == "record"
    text = paper_score([a, d], {"ca": {"y": 0}, "cd": {"y": 1}})
    assert "1 paper buys" in text and "+43.75" in text


def test_tape_price_paid_reads_no_buys_from_both_tokens():
    from pm_scanner.fade import paid, tape_pnl
    fills = [[1.0, "SELL", "YES", 0.40, 100.0],   # taker sells YES at 40c: a NO buy at 60c
             [2.0, "BUY", "NO", 0.64, 100.0],     # taker buys NO at 64c
             [3.0, "BUY", "YES", 0.45, 500.0],    # a YES buy says nothing about the NO ask
             [4.0, "SELL", "NO", 0.50, 500.0]]
    q, size = paid(fills, "YES")
    assert abs(q - 0.62) < 1e-9 and size == 200.0
    assert paid(fills[2:], "YES") is None
    assert abs(tape_pnl(0.62, 0) - (0.38 - 0.01 * 0.62 * 0.38)) < 1e-9
    assert tape_pnl(0.62, 1) < -0.62


def test_tape_walk_stops_at_the_window_and_flags_a_deep_tape():
    from pm_scanner.fade import fetch_window

    class Http:
        def __init__(self):
            self.calls = 0

        def get_json(self, url, params=None):
            self.calls += 1
            base = 1000 - 10 * (self.calls - 1)
            return {"data": [{"timestamp": base - i, "side": "BUY", "token_id": "NO", "price": 0.6, "size": 5} for i in range(10)], "pagination": {"next_cursor": "c"}}

    h = Http()
    fills, reached = fetch_window(h, "0x", 955, 975)
    assert reached and h.calls == 5 and len(fills) == 21
    fills, reached = fetch_window(Http(), "0x", 0, 5, max_pages=3)
    assert not reached and fills == []


def test_hype_overshoot_and_far_trade():
    from pm_scanner import hype

    # eve high 20, market expects 24, actual 22: the market overshot by 2 and the 25C bracket loses
    day = {"city": "x", "day": "2026-05-02", "mu": 24.0, "actual": 22.0, "prev": 20.0,
           "brackets": [[22.0, 0.10, 1], [23.0, 0.20, 0], [24.0, 0.40, 0], [25.0, 0.25, 0], [26.0, 0.04, 0]]}
    pnl = hype.far_trades(day)
    assert len(pnl) == 1  # 25C only: 26C is under 5c, 24C is not beyond mu
    assert abs(pnl[0] - (1 - 0.75 - 0.01 - 0.05 * 0.25 * 0.75)) < 1e-9
    cold = dict(day, mu=16.0, actual=17.0, brackets=[[15.0, 0.3, 0], [16.0, 0.4, 0], [17.0, 0.3, 1]])
    assert len(hype.far_trades(cold)) == 1 and hype.far_trades(cold)[0] > 0
    s = hype.summarise([day, cold, dict(day, day="2026-05-03")])
    assert s["big_days"] == 3 and s["overshoot"] > 0
