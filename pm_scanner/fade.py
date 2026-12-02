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
