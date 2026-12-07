"""Does the market overshoot announced weather changes? (memo 23e)

For each daily-high event: the bracket prices at 18:00 local on the eve give the temperature the
market expects (mu); the eve's own high is the reference. If forecasts exaggerate and traders
follow them, the actual change is smaller than the expected one and the brackets beyond mu are
overpriced. Read-only: Gamma for the events, the data-api v2 tape for the prices.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .fade import DATA_API_V2
from .polymarket import parse_event
from .weather import STATIONS, BracketMarket, bracket_markets

GAMMA = "https://gamma-api.polymarket.com"
EVE_HOUR = 18
MAX_STALE = 12 * 3600
BIG = 2.0  # degrees C of expected change that makes a "big change" day
SLIP = 0.01
FEE = 0.05
SUFFIXES = ("-daily-weather", "-daily-highest-temperature")


def load_events(http, city: str) -> list[Any]:
    out = []
    for suffix in SUFFIXES:
        offset = 0
        while True:
            page = http.get_json(f"{GAMMA}/events", {"series_slug": city + suffix, "closed": "true", "limit": 100, "offset": offset}) or []
            out.extend(parse_event(d) for d in page)
            if len(page) < 100:
                break
            offset += 100
    return out


def eve_cutoff(city: str, day: date) -> float:
    local = datetime.combine(day - timedelta(days=1), time(hour=EVE_HOUR), tzinfo=ZoneInfo(STATIONS[city].tz))
    return local.astimezone(timezone.utc).timestamp()


def eve_price(http, condition_id: str, yes_token: str, cutoff: float, *, max_pages: int = 80) -> float | None:
    """YES-equivalent price of the last taker fill at or before the cutoff (the feed is newest-first)."""
    cursor = None
    for _ in range(max_pages):
        params: dict[str, Any] = {"condition": condition_id, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        page = http.get_json(f"{DATA_API_V2}/trades", params) or {}
        for f in page.get("data") or []:
            ts = float(f.get("timestamp") or 0)
            if ts <= cutoff:
                if cutoff - ts > MAX_STALE:
                    return None
                p = float(f.get("price") or 0)
                return p if str(f.get("token_id")) == str(yes_token) else 1.0 - p
        cursor = (page.get("pagination") or {}).get("next_cursor")
        if not cursor:
            return None
    return None


def build_days(rows: Iterable[BracketMarket], prices: dict[str, float | None]) -> list[dict[str, Any]]:
    """One record per city-day with mu, the actual and the eve's actual, plus its priced brackets."""
    by: dict[tuple[str, date], list[BracketMarket]] = defaultdict(list)
    for r in rows:
        by[(r.city, r.day)].append(r)
    actual: dict[tuple[str, date], float] = {}
    for key, rs in by.items():
        win = [r for r in rs if r.resolved_yes is True]
        if len(win) == 1:
            actual[key] = win[0].midpoint
    out = []
    for (city, day), rs in sorted(by.items()):
        prev = actual.get((city, day - timedelta(days=1)))
        if (city, day) not in actual or prev is None:
            continue
        priced = [(r, prices.get(r.market.condition_id)) for r in rs]
        priced = [(r, p) for r, p in priced if p is not None and 0.0 < p < 1.0]
        total = sum(p for _, p in priced)
        if len(priced) < 3 or not 0.8 <= total <= 1.2:
            continue
        mu = sum(p * r.midpoint for r, p in priced) / total
        out.append({"city": city, "day": day.isoformat(), "mu": mu, "actual": actual[(city, day)], "prev": prev,
                    "brackets": [[r.midpoint, p, 1 if r.resolved_yes else 0] for r, p in priced]})
    return out


def far_trades(day: dict[str, Any], *, slip: float = SLIP, fee: float = FEE) -> list[float]:
    """P&L per NO share of selling each 5-95c bracket that lies beyond mu, away from the eve's high."""
    c = day["mu"] - day["prev"]
    if c == 0:
        return []
    s = 1.0 if c > 0 else -1.0
    out = []
    for mid, p, y in day["brackets"]:
        if 0.05 <= p <= 0.95 and s * (mid - day["mu"]) > 0:
            out.append((1 - y) - (1 - p) - slip - fee * p * (1 - p))
    return out


def _mean_se(xs: list[float]) -> tuple[float, float]:
    n = len(xs)
    if n < 2:
        return (xs[0] if xs else float("nan")), float("nan")
    m = sum(xs) / n
    return m, math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1) / n)


def _clustered(groups: list[list[float]]) -> tuple[float, float, int]:
    """Mean per trade with a standard error clustered by day."""
    groups = [g for g in groups if g]
    n = sum(len(g) for g in groups)
    if not n:
        return float("nan"), float("nan"), 0
    m = sum(sum(g) for g in groups) / n
    k = len(groups)
    if k < 2:
        return m, float("nan"), n
    var = sum((sum(g) - m * len(g)) ** 2 for g in groups) * k / (k - 1) / n ** 2
    return m, math.sqrt(var), n


def summarise(days: list[dict[str, Any]], *, big: float = BIG) -> dict[str, Any]:
    cs = [d["mu"] - d["prev"] for d in days]
    rs = [d["actual"] - d["prev"] for d in days]
    n = len(days)
    out: dict[str, Any] = {"days": n}
    if n < 3:
        return out
    mc, mr = sum(cs) / n, sum(rs) / n
    sxx = sum((c - mc) ** 2 for c in cs)
    slope = sum((c - mc) * (r - mr) for c, r in zip(cs, rs)) / sxx if sxx else float("nan")
    resid = [r - mr - slope * (c - mc) for c, r in zip(cs, rs)]
    out["slope"] = slope
    out["slope_se"] = math.sqrt(sum(e * e for e in resid) / (n - 2) / sxx) if sxx else float("nan")
    out["bias"], out["bias_se"] = _mean_se([d["mu"] - d["actual"] for d in days])
    bigd = [d for d in days if abs(d["mu"] - d["prev"]) >= big]
    out["big_days"] = len(bigd)
    out["overshoot"], out["overshoot_se"] = _mean_se([math.copysign(1, d["mu"] - d["prev"]) * (d["mu"] - d["actual"]) for d in bigd])
    for name, sel in (("up", [d for d in bigd if d["mu"] > d["prev"]]), ("down", [d for d in bigd if d["mu"] < d["prev"]])):
        out[f"overshoot_{name}"], out[f"overshoot_{name}_se"] = _mean_se([math.copysign(1, d["mu"] - d["prev"]) * (d["mu"] - d["actual"]) for d in sel])
        out[f"{name}_days"] = len(sel)
    out["pnl_big"], out["pnl_big_se"], out["trades_big"] = _clustered([far_trades(d) for d in bigd])
    out["pnl_all"], out["pnl_all_se"], out["trades_all"] = _clustered([far_trades(d) for d in days])
    return out


def render(days: list[dict[str, Any]], test_city: str = "tel-aviv") -> str:
    def pm(s, k, f="+.2f", scale=1.0):
        v, e = s.get(k), s.get(k + "_se")
        if v is None or v != v:
            return "n/a"
        return f"{v * scale:{f}} ± {e * scale:.2f}" if e == e else f"{v * scale:{f}}"

    cities = sorted({d["city"] for d in days}, key=lambda c: (c != test_city, c))
    groups = [(c, [d for d in days if d["city"] == c]) for c in cities]
    groups.append(("controls pooled", [d for d in days if d["city"] != test_city]))
    lines = [f"Expected change at {EVE_HOUR}:00 on the eve against the actual change; big = |expected change| >= {BIG:g}C.",
             "P&L = cents per NO share from selling the 5-95c brackets beyond the expected high, after 1c slip and the 5% fee.", "",
             "| city | days | slope | mu - actual | big days | overshoot | up: n, overshoot | down: n, overshoot | P&L big (trades) | P&L all days (trades) |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for name, ds in groups:
        s = summarise(ds)
        if s["days"] < 3:
            lines.append(f"| {name} | {s['days']} | | | | | | | | |")
            continue
        lines.append(f"| {name} | {s['days']} | {pm(s, 'slope', '.2f')} | {pm(s, 'bias')} | {s['big_days']} | {pm(s, 'overshoot')} | {s['up_days']}, {pm(s, 'overshoot_up')} | {s['down_days']}, {pm(s, 'overshoot_down')} | {pm(s, 'pnl_big', '+.1f', 100)} ({s['trades_big']}) | {pm(s, 'pnl_all', '+.1f', 100)} ({s['trades_all']}) |")
    return "\n".join(lines)
