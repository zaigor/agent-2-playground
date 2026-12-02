from __future__ import annotations

import json

from pm_scanner.affect import Cell, band_of, label_politics, label_soccer, price_at, rows_from_events, score
from pm_scanner.polymarket import parse_event


def test_label_politics_reads_one_name_and_its_direction():
    assert label_politics("Will Trump win the 2028 election?") == ("loved:for", "trump")
    assert label_politics("Will Trump be impeached by June?") == ("loved:against", "trump")
    assert label_politics("Will Netanyahu be out as PM in 2026?") == ("hated:against", "netanyahu")
    assert label_politics("Will Zelenskyy visit Washington?") == ("hated:for", "zelensky")
    assert label_politics("Will the Fed cut rates in March?") == ("neutral", "")
    assert label_politics("Will Trump and Putin meet?")[0] == "mixed"


def _market(q, item, yes_price, vol=5000.0):
    return {"id": q, "question": q, "groupItemTitle": item, "conditionId": "0x" + q[:6], "clobTokenIds": json.dumps(["y" + q[:4], "n" + q[:4]]), "outcomes": json.dumps(["Yes", "No"]),
            "outcomePrices": json.dumps([str(yes_price), str(1 - yes_price)]), "closed": True, "endDate": "2026-11-02T19:45:00Z", "closedTime": "2026-11-02 21:53:03+00", "volumeNum": vol, "feeType": "sports_fees_v3"}


def test_label_soccer_names_the_loved_side_and_the_draw():
    ev = parse_event({"id": "e", "title": "Liverpool vs. Brentford", "slug": "epl-liv-bre-2026-11-01", "tags": [{"slug": "soccer"}], "closed": True, "endDate": "2026-11-02T19:45:00Z",
                      "markets": [_market("Will Liverpool win on 2026-11-01?", "Liverpool", 1), _market("Will Liverpool vs. Brentford end in a draw?", "Draw", 0), _market("Will Brentford win on 2026-11-01?", "Brentford", 0)]})
    labels = [label_soccer(ev.title, m) for m in ev.markets]
    assert labels == [("loved", "Liverpool"), ("draw_vs_loved", "Liverpool"), ("vs_loved", "Liverpool")]
    rows = rows_from_events([ev], "soccer", "epl", min_volume=1000)
    assert [r.label for r in rows] == ["loved", "draw_vs_loved", "vs_loved"]
    assert [r.y for r in rows] == [1, 0, 0]
    assert rows[0].close_ts == 1793648700  # endDate, the earlier of the two
    assert rows[0].sports_fee
    # a prop event is left out by its slug
    ev2 = parse_event({"id": "e2", "title": "Liverpool vs. Brentford - Halftime Result", "slug": "epl-liv-bre-2026-11-01-halftime-result", "tags": [], "closed": True, "endDate": "2026-11-02T19:45:00Z", "markets": [_market("Liverpool leading at halftime?", "Liverpool", 1)]})
    assert rows_from_events([ev2], "soccer", "epl", min_volume=1000) == []
    # two loved clubs: neutral
    ev3 = parse_event({"id": "e3", "title": "Real Madrid vs. Barcelona", "slug": "lal-rma-bar-2026-11-01", "tags": [], "closed": True, "endDate": "2026-11-02T19:45:00Z", "markets": [_market("Will Real Madrid win on 2026-11-01?", "Real Madrid", 1)]})
    assert rows_from_events([ev3], "soccer", "lal", min_volume=1000)[0].label == "neutral"


def test_price_at_takes_the_last_close_before_the_horizon():
    day = 86400
    closes = [(1000 * day, 0.10), (1001 * day, 0.20), (1002 * day, 0.30), (1003 * day, 0.40)]
    close_ts = 1003 * day + 3600
    assert price_at(closes, close_ts, 1) == 0.30
    assert price_at(closes, close_ts, 3) == 0.10
    assert price_at(closes, close_ts, 7) is None


def test_band_and_cell_stats():
    assert band_of(0.05) == "00-10c" and band_of(0.10) == "10-30c" and band_of(0.95) == "90-100c"
    c = Cell()
    for p, y in [(0.2, 1), (0.2, 0), (0.2, 0), (0.2, 1)]:
        c.add(p, y, 100.0)
    assert abs(c.bias - 0.3) < 1e-9 and c.n == 4 and c.se > 0


def test_score_groups_by_label_horizon_and_band():
    day = 86400
    ev = parse_event({"id": "e", "title": "x", "slug": "x", "tags": [], "closed": True, "endDate": "2026-11-02T19:45:00Z",
                      "markets": [_market("Will Trump sign the bill?", "", 1), _market("Will the Fed cut?", "", 0)]})
    rows = rows_from_events([ev], "politics", "politics", min_volume=0)
    ts = rows[0].close_ts
    hist = {r.token: [(ts - 40 * day, 0.5), (ts - 8 * day, 0.6), (ts - 2 * day, 0.7)] for r in rows}
    sc = score(rows, hist)
    assert sc["cells"][("politics", "loved:for", 30, "30-70c")].n == 1
    assert sc["cells"][("politics", "neutral", 1, "70-90c")].bias == -0.7
    assert sc["names"][("politics", "loved:for", "trump", 7)].n == 1


def test_one_off_filter_drops_the_count_and_mention_ladders():
    day = 86400
    ev = parse_event({"id": "e", "title": "x", "slug": "x", "tags": [], "closed": True, "endDate": "2026-11-02T19:45:00Z",
                      "markets": [_market("Will Trump say 'tariff' during his speech?", "", 1), _market("Will Trump sign the bill?", "", 1), _market("Elon Musk # of tweets Nov 1-8?", "", 0)]})
    rows = rows_from_events([ev], "politics", "politics", min_volume=0)
    ts = rows[0].close_ts
    hist = {r.token: [(ts - 2 * day, 0.5)] for r in rows}
    assert score(rows, hist)["counts"][("politics", "loved:for")] == 3
    assert score(rows, hist, one_off_only=True)["counts"][("politics", "loved:for")] == 1
