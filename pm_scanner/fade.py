"""The "nothing ever happens" test (memo 23b, no money): politics YES at 30-70c, read a fixed number of
days before the *scheduled* end, against how it resolved; NO bought at one minus that close plus a cost.

Reads the affect census cache: markets.jsonl, meta.jsonl (scheduled end, start, close), history.jsonl (the
sample the lead was found in) and history_holdout.jsonl (prices pulled after the rule was registered).
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .affect import SERIES_Q, read_jsonl
from .polymarket import parse_dt

COST = 0.02  # registered: 1c of half-spread, 1c of fee
MAX_STALE_DAYS = 3
DEADLINE_Q = re.compile(r"\bby\b|\bbefore\b|\bin 20\d\d\b|this (year|month|week)|\bthrough\b|\buntil\b|by end of", re.I)


def _ts(s: Any) -> float | None:
    if not s:
        return None
    try:
        return parse_dt(s).timestamp()
    except Exception:  # noqa: BLE001
        return None


@dataclass
class Trade:
    market_id: str
    event: str
    question: str
    p: float  # YES close at entry
    y: int
    entry_ts: float
    days_held: float  # entry to the actual close
    neg_risk: bool
    volume: float

    @property
    def bias(self) -> float:
        return self.y - self.p

    def pnl(self, cost: float = COST) -> float:
        """Per NO share bought at 1 - p + cost."""
        return self.p - self.y - cost

    def ret(self, cost: float = COST) -> float:
        return self.pnl(cost) / (1.0 - self.p + cost)


def entry(row: dict[str, Any], meta: dict[str, Any], closes: list[list[float]], days: int) -> Trade | None:
    """The trade the calendar rule would have made `days` before the scheduled end, or None: the market must
    be open by then, not yet closed, and its last daily close no more than MAX_STALE_DAYS old."""
    end, closed = _ts(meta.get("end")), _ts(meta.get("closed"))
    start = _ts(meta.get("start")) or _ts(meta.get("created"))
    if end is None or closed is None:
        return None
    t0 = end - days * 86400
    if closed <= t0 or (start is not None and start > t0):
        return None
    best = None
    for t, p in closes:
        if t <= t0:
            best = (t, p)
        else:
            break
    if best is None or t0 - best[0] > MAX_STALE_DAYS * 86400:
        return None
    return Trade(market_id=row["market_id"], event=row["event"], question=row["question"], p=float(best[1]), y=int(row["y"]), entry_ts=t0,
                 days_held=(closed - t0) / 86400.0, neg_risk=bool(meta.get("neg_risk")), volume=float(row.get("volume") or 0.0))


def clustered(values: Iterable[tuple[float, str]]) -> tuple[int, int, float, float]:
    """n, clusters, mean and the cluster-robust standard error of the mean."""
    items = list(values)
    n = len(items)
    if n == 0:
        return 0, 0, float("nan"), float("nan")
    mu = sum(v for v, _ in items) / n
    sums: dict[str, float] = defaultdict(float)
    for v, c in items:
        sums[c] += v - mu
    g = len(sums)
    se = math.sqrt(sum(x * x for x in sums.values())) / n * (math.sqrt(g / (g - 1)) if g > 1 else 1.0)
    return n, g, mu, se


def load(out_dir: Path) -> tuple[list[dict], dict[str, dict], dict[str, list], dict[str, list]]:
    rows = [r for r in read_jsonl(out_dir / "markets.jsonl") if r["group"] == "politics"]
    meta = {m["market_id"]: m for m in read_jsonl(out_dir / "meta.jsonl")}
    seen = {h["token"]: h["closes"] for h in read_jsonl(out_dir / "history.jsonl")}
    hold = {h["token"]: h["closes"] for h in read_jsonl(out_dir / "history_holdout.jsonl")} if (out_dir / "history_holdout.jsonl").exists() else {}
    return rows, meta, seen, hold


def trades(rows: list[dict], meta: dict[str, dict], hist: dict[str, list], days: int, *, lo: float = 0.30, hi: float = 0.70, ids: set[str] | None = None) -> list[Trade]:
    out = []
    for r in rows:
        if r["label"] != "neutral" or SERIES_Q.search(r["question"]) or (ids is not None and r["market_id"] not in ids):
            continue
        m, c = meta.get(r["market_id"]), hist.get(r["token"])
        if not m or not c:
            continue
        t = entry(r, m, c, days)
        if t is not None and lo <= t.p < hi:
            out.append(t)
    return out


def verdict(bias: float, se: float, pnl: float) -> str:
    if bias <= -2 * se and pnl > 0:
        return "confirmed"
    if bias >= -se:
        return "refuted"
    return "inconclusive"


def _line(name: str, ts: list[Trade], cost: float) -> str:
    n, g, b, se = clustered((t.bias, t.event) for t in ts)
    if n == 0:
        return f"  {name:34s}      0"
    _, _, pnl, pse = clustered((t.pnl(cost), t.event) for t in ts)
    _, _, ret, rse = clustered((t.ret(cost), t.event) for t in ts)
    days = sum(t.days_held for t in ts) / n
    return f"  {name:34s} {n:6d} {g:6d}  {100 * b:+6.2f} ± {100 * se:4.2f}   {100 * pnl:+6.2f} ± {100 * pse:4.2f}   {100 * ret:+6.1f}% ± {100 * rse:4.1f}   {days:5.1f}"


def render(rows: list[dict], meta: dict[str, dict], hist: dict[str, list], *, title: str, ids: set[str] | None = None, cost: float = COST, days: int = 30) -> str:
    head = f"  {'cell':34s} {'mkts':>6s} {'events':>6s}  {'bias c':>13s}   {'NO P&L c/share':>13s}   {'return/trade':>14s}   {'days':>5s}"
    main = trades(rows, meta, hist, days, ids=ids)
    n, g, b, se = clustered((t.bias, t.event) for t in main)
    _, _, pnl, _ = clustered((t.pnl(cost), t.event) for t in main)
    out = [f"NOTHING EVER HAPPENS, {title}", f"neutral one-off politics, YES close {days} days before the scheduled end, NO bought at 1 - close + {100 * cost:.0f}c, errors clustered by event", "",
           head, _line(f"registered cell: {days}d, 30-70c", main, cost)]
    if n:
        out.append(f"  verdict by the registered rule: {verdict(b, se, pnl).upper()}")
    out += ["", "beside it (deciding nothing):", head]
    for h in (60, 45, 21, 14, 7):
        out.append(_line(f"{h}d, 30-70c", trades(rows, meta, hist, h, ids=ids), cost))
    for lo, hi in ((0.10, 0.30), (0.70, 0.90)):
        out.append(_line(f"{days}d, {100 * lo:.0f}-{100 * hi:.0f}c", trades(rows, meta, hist, days, lo=lo, hi=hi, ids=ids), cost))
    out.append(_line("multi-candidate (neg-risk)", [t for t in main if t.neg_risk], cost))
    out.append(_line("stand-alone", [t for t in main if not t.neg_risk], cost))
    out.append(_line("deadline wording", [t for t in main if DEADLINE_Q.search(t.question)], cost))
    out.append(_line("other wording", [t for t in main if not DEADLINE_Q.search(t.question)], cost))
    out.append(_line("stand-alone, deadline wording", [t for t in main if not t.neg_risk and DEADLINE_Q.search(t.question)], cost))
    if main:
        mid = sorted(t.entry_ts for t in main)[len(main) // 2]
        out.append(_line("earlier half by entry date", [t for t in main if t.entry_ts < mid], cost))
        out.append(_line("later half", [t for t in main if t.entry_ts >= mid], cost))
        out.append(_line("volume $10k or more (registered)", [t for t in main if t.volume >= 10_000], cost))
        for lo_v, hi_v, nm in ((0, 10_000, "volume under $10k"), (10_000, 100_000, "volume $10k-$100k"), (100_000, float("inf"), "volume over $100k")):
            out.append(_line(nm, [t for t in main if lo_v <= t.volume < hi_v], cost))
        per: dict[str, list[Trade]] = defaultdict(list)
        for t in main:
            per[t.event].append(t)
        ev = [(sum(x.bias for x in v) / len(v), k) for k, v in per.items()]
        n2, _, b2, se2 = clustered(ev)
        out.append(f"  {'one value per event':34s} {n2:6d} {n2:6d}  {100 * b2:+6.2f} ± {100 * se2:4.2f}")
        tot_days = sum(t.days_held for t in main)
        tot_ret = sum(t.ret(cost) for t in main)
        out.append("")
        out.append(f"  money: {n} trades, mean lock {tot_days / n:.1f} days, mean return {100 * tot_ret / n:+.1f}% a trade, {100 * tot_ret / tot_days:+.3f}% a day locked")
        wins = sum(1 for t in main if t.y == 0)
        out.append(f"  NO won {wins} of {n} ({100 * wins / n:.0f}%); mean YES price {100 * sum(t.p for t in main) / n:.1f}c")
    return "\n".join(out)


# ---------------------------------------------------------------- the paper leg (memo 23c)
GAMMA_URL = "https://gamma-api.polymarket.com"
POLITICS_TAG_ID = "2"
WINDOW_DAYS = (28.0, 32.0)  # a market is read the first night it sits in this window; one reading per market
MAX_ASK_OVER_MID = 0.05  # a NO ask further than this from the mid is recorded, not bought
STAKE = 20.0


def fetch_open_politics(http, *, page_size: int = 100, max_pages: int = 400) -> list[dict[str, Any]]:
    """Every open politics event on Gamma, raw."""
    out: dict[str, dict[str, Any]] = {}
    for page in range(max_pages):
        data = http.get_json(f"{GAMMA_URL}/events", {"tag_id": POLITICS_TAG_ID, "closed": "false", "active": "true", "limit": page_size, "offset": page * page_size, "order": "id", "ascending": "true"})
        items = data if isinstance(data, list) else []
        for ev in items:
            if isinstance(ev, dict) and ev.get("id") is not None:
                out.setdefault(str(ev["id"]), ev)
        if len(items) < page_size:
            break
    return list(out.values())


def _f(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def candidates(events: Iterable[dict[str, Any]], now_ts: float, *, window: tuple[float, float] = WINDOW_DAYS, seen_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Tonight's new readings: neutral one-off politics markets whose scheduled end is `window` days away and
    whose YES mid is 30-70c, with the NO side's ask as Gamma shows it (1 - YES bid)."""
    from .affect import label_politics

    seen_ids = seen_ids or set()
    out = []
    for ev in events:
        for m in ev.get("markets") or []:
            mid_ = str(m.get("id"))
            if mid_ in seen_ids or m.get("closed") or not m.get("acceptingOrders", True):
                continue
            end = _ts(m.get("endDate"))
            if end is None:
                continue
            days = (end - now_ts) / 86400.0
            if not (window[0] <= days < window[1]):
                continue
            q = m.get("question") or ""
            if SERIES_Q.search(q) or label_politics(q)[0] != "neutral":
                continue
            bid, ask = _f(m.get("bestBid")), _f(m.get("bestAsk"))
            if bid is None or ask is None or bid <= 0 or ask >= 1 or ask < bid:
                continue
            mid = (bid + ask) / 2
            if not (0.30 <= mid < 0.70):
                continue
            fee = _f((m.get("feeSchedule") or {}).get("rate")) or 0.0
            out.append({"ts": int(now_ts), "market_id": mid_, "condition_id": m.get("conditionId"), "yes_token": None, "question": q, "event": ev.get("title") or "", "end": m.get("endDate"),
                        "days_to_end": round(days, 2), "yes_bid": bid, "yes_ask": ask, "volume": _f(m.get("volumeNum")) or 0.0, "liquidity": _f(m.get("liquidityNum")) or 0.0,
                        "fee_rate": fee, "neg_risk": bool(m.get("negRisk")), "deadline": bool(DEADLINE_Q.search(q)), "tokens": m.get("clobTokenIds")})
    return out


def fill(row: dict[str, Any], yes_bid_size: float | None, *, stake: float = STAKE) -> dict[str, Any]:
    """The paper buy of NO at its ask (1 - YES bid), cut to the size resting there; `leg` is 'buy_no' when
    the ask is within MAX_ASK_OVER_MID of the mid, else 'record'."""
    no_ask = 1.0 - row["yes_bid"]
    mid_no = 1.0 - (row["yes_bid"] + row["yes_ask"]) / 2
    depth = yes_bid_size if yes_bid_size is not None else 0.0
    shares = min(stake / no_ask, depth) if depth > 0 else 0.0
    leg = "buy_no" if (no_ask - mid_no) <= MAX_ASK_OVER_MID + 1e-9 and shares > 0 else "record"
    fee = row["fee_rate"] * no_ask * (1.0 - no_ask)
    return {**row, "no_ask": round(no_ask, 4), "depth": depth, "shares": round(shares, 2), "fee_share": round(fee, 5), "leg": leg}


def paper_score(record: list[dict[str, Any]], resolutions: dict[str, dict[str, Any]]) -> str:
    first: dict[str, dict[str, Any]] = {}
    for r in record:
        first.setdefault(r["market_id"], r)
    rows = list(first.values())
    done = [(r, resolutions[r["condition_id"]]["y"]) for r in rows if r.get("condition_id") in resolutions and resolutions[r["condition_id"]].get("y") is not None]
    out = [f"FADE PAPER LEG (memo 23c): {len(rows)} markets read, {sum(1 for r in rows if r['leg'] == 'buy_no')} paper buys of NO, {len(done)} resolved", "",
           f"  {'cell':30s} {'n':>5s} {'events':>6s}  {'NO won':>7s}  {'net c/share':>14s}  {'$ on stake':>10s}"]

    def line(name: str, sel: list[tuple[dict[str, Any], int]]) -> str:
        n, g, mu, se = clustered((((1 - y) - r["no_ask"] - r["fee_share"]), r["event"]) for r, y in sel)
        if n == 0:
            return f"  {name:30s}     0"
        wins = sum(1 for _, y in sel if y == 0)
        dollars = sum(r["shares"] * ((1 - y) - r["no_ask"] - r["fee_share"]) for r, y in sel)
        return f"  {name:30s} {n:5d} {g:6d}  {100 * wins / n:6.0f}%  {100 * mu:+6.2f} ± {100 * se:4.2f}  {dollars:+10.2f}"

    buys = [(r, y) for r, y in done if r["leg"] == "buy_no"]
    out.append(line("buy_no (registered)", buys))
    out.append(line("  volume at entry >= $10k", [(r, y) for r, y in buys if r["volume"] >= 10_000]))
    out.append(line("  volume at entry < $10k", [(r, y) for r, y in buys if r["volume"] < 10_000]))
    out.append(line("  deadline wording", [(r, y) for r, y in buys if r.get("deadline")]))
    out.append(line("  other wording", [(r, y) for r, y in buys if not r.get("deadline")]))
    out.append(line("record only (ask far from mid)", [(r, y) for r, y in done if r["leg"] != "buy_no"]))
    return "\n".join(out)


# ---------------------------------------------------------------- the trade tape (memo 23d)
DATA_API_V2 = "https://data-api.polymarket.com/v2"
TAPE_HALF_WINDOW = 36 * 3600.0  # the 72 hours centred on the entry
TAPE_MAX_PAGES = 60  # a longer walk back to the entry is not made; that market is priced at the close plus 1c
TAPE_FEE = 0.01  # today's politics taker rate, applied to every year
DEEP_COST = 0.01
Y2026 = 1767225600.0  # 1 Jan 2026 UTC: the deciding cell is entries from here on


def fetch_window(http, condition_id: str, lo: float, hi: float, *, max_pages: int = TAPE_MAX_PAGES) -> tuple[list[list[Any]], bool]:
    """Taker fills of one market with lo <= ts <= hi as [ts, side, token_id, price, size], and whether the
    walk reached lo. The feed is newest-first with no date filter, so it is walked back from the close."""
    out: list[list[Any]] = []
    cursor = None
    for _ in range(max_pages):
        params: dict[str, Any] = {"condition": condition_id, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        page = http.get_json(f"{DATA_API_V2}/trades", params) or {}
        data = page.get("data") or []
        for f in data:
            ts = float(f.get("timestamp") or 0)
            if lo <= ts <= hi:
                out.append([ts, f.get("side"), str(f.get("token_id")), float(f.get("price") or 0), float(f.get("size") or 0)])
        cursor = (page.get("pagination") or {}).get("next_cursor")
        if not cursor or (data and float(data[-1].get("timestamp") or 0) < lo):
            return out, True
    return out, False


def paid(fills: Iterable[list[Any]], yes_token: str) -> tuple[float, float] | None:
    """Size-weighted NO price of the fills that buy NO (taker BUY of NO at q, or taker SELL of YES at p,
    read as 1 - p), and the NO shares behind it; None when no fill does."""
    num = den = 0.0
    for _ts_, side, token, price, size in fills:
        is_yes = str(token) == str(yes_token)
        if side == "SELL" and is_yes:
            q = 1.0 - price
        elif side == "BUY" and not is_yes:
            q = price
        else:
            continue
        if size > 0 and 0.0 < q < 1.0:
            num += q * size
            den += size
    return (num / den, den) if den > 0 else None


def tape_pnl(q: float, y: int, fee: float = TAPE_FEE) -> float:
    return (1 - y) - q - fee * q * (1.0 - q)


def render_tape(main: list[Trade], tape: dict[str, dict[str, Any]], yes_token: dict[str, str], *, fee: float = TAPE_FEE) -> str:
    """`tape`: market_id -> {"fills": [...], "reached": bool}. One line per cell, P&L at the price paid."""
    priced: list[tuple[Trade, float, str]] = []  # trade, NO price, how
    none = missing = 0
    for t in main:
        rec = tape.get(t.market_id)
        if rec is None:
            missing += 1
            continue
        if not rec.get("reached"):
            priced.append((t, 1.0 - t.p + DEEP_COST, "deep"))
            continue
        got = paid(rec.get("fills") or [], yes_token[t.market_id])
        if got is None:
            none += 1
        else:
            priced.append((t, got[0], "tape"))

    def line(name: str, sel: list[tuple[Trade, float, str]], f: float = fee) -> str:
        n, g, pnl, se = clustered((tape_pnl(q, t.y, f), t.event) for t, q, _ in sel)
        if n == 0:
            return f"  {name:36s}      0"
        gap = sum(q - (1.0 - t.p) for t, q, _ in sel) / n
        wins = sum(1 for t, _, _ in sel if t.y == 0)
        return f"  {name:36s} {n:6d} {g:6d}   {100 * pnl:+6.2f} ± {100 * se:4.2f}   {100 * gap:+6.2f}   {100 * wins / n:5.1f}%   {100 * sum(q for _, q, _ in sel) / n:5.1f}"

    new = [x for x in priced if x[0].entry_ts >= Y2026]
    n, _, pnl, se = clustered((tape_pnl(q, t.y, fee), t.event) for t, q, _ in new)
    if n == 0:
        word = "NO TRADES"
    elif pnl > 2 * se:
        word = "PROPOSE A LIVE TEST"
    elif pnl <= 0:
        word = "LINE CLOSED"
    else:
        word = "IN BETWEEN: the paper leg runs"
    head = f"  {'cell':36s} {'mkts':>6s} {'events':>6s}   {'net c/share':>13s}   {'paid-mid':>6s}   {'NO won':>6s}   {'paid c':>5s}"
    out = ["NOTHING EVER HAPPENS AT THE PRICE PAID (memo 23d)",
           f"the registered 30d, 30-70c holdout cell; NO priced at what takers paid in the 72h around the entry; fee {fee:.2f} x q x (1-q); errors clustered by event", "",
           f"  trades in the cell {len(main)}; priced {len(priced)} ({sum(1 for x in priced if x[2] == 'deep')} of them too deep to walk, priced at close + 1c); "
           f"no NO buyer in the window {none} ({100 * none / max(1, len(main) - missing):.0f}%); tape not pulled {missing}", "",
           head, line("DECIDING: entered 2026", new), f"  decision by the registered rule: {word}", "", "beside it (deciding nothing):", head,
           line("entered 2026, fee 0.05", new, 0.05), line("all years", priced), line("entered 2025", [x for x in priced if x[0].entry_ts < Y2026]),
           line("2026, volume under $10k", [x for x in new if x[0].volume < 10_000]), line("2026, volume $10k or more", [x for x in new if x[0].volume >= 10_000]),
           line("2026, volume over $100k", [x for x in new if x[0].volume >= 100_000]),
           line("2026, tape-priced only", [x for x in new if x[2] == "tape"]), line("2026, stand-alone", [x for x in new if not x[0].neg_risk]),
           line("2026, multi-candidate", [x for x in new if x[0].neg_risk]),
           line("2026, deadline wording", [x for x in new if DEADLINE_Q.search(x[0].question)])]
    unb = [t for t in main if t.market_id in tape and tape[t.market_id].get("reached") and paid(tape[t.market_id].get("fills") or [], yes_token[t.market_id]) is None]
    if unb:
        n2, _, b2, se2 = clustered((t.bias, t.event) for t in unb)
        out += ["", f"  the {n2} with no NO buyer in the window: bias at the close {100 * b2:+.2f} ± {100 * se2:.2f}c (a price nobody took)"]
    return "\n".join(out)
