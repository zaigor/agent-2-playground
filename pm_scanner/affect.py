"""The affect census (memo section 23, pre-registered 2 Dec 2026): do loved and hated names move the price?

Nothing here moves money. For resolved politics markets and the match-winner markets of seven
soccer competitions, the module labels each market by the name its question carries (lists fixed
in the memo before the pull), reads the YES price at 30, 7 and 1 days before the market's last
trading moment from the CLOB's daily closes, and reports outcome minus price per label, horizon
and price band against the neutral markets of the same group. Pulled markets and histories are
cached under the census directory so a rerun is incremental.
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .polymarket import CLOB_URL, GAMMA_URL, PolyEvent, PolyMarket, parse_dt, parse_event

POLITICS_TAG_ID = "2"
LEAGUE_TAG_IDS = {"epl": "306", "la-liga": "780", "serie-a": "100618", "bundesliga": "1494", "ligue-1": "102070", "champions-league": "1234", "mls": "100100"}
MATCH_SLUG = re.compile(r"^[a-z0-9]+-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2}$")

CROWD_LOVED = {"trump": r"\btrump\b", "musk": r"\b(elon|musk)\b", "milei": r"\bmilei\b", "vance": r"\bvance\b"}
CROWD_HATED = {"biden": r"\bbiden\b", "harris": r"\b(kamala|harris)\b", "newsom": r"\bnewsom\b", "aoc": r"ocasio|\baoc\b", "starmer": r"\bstarmer\b", "macron": r"\bmacron\b",
               "putin": r"\bputin\b", "zelensky": r"\bzelensk", "netanyahu": r"\bnetanyahu\b", "khamenei": r"\bkhamenei\b"}
AGAINST = re.compile(r"impeach|resign|remov|\bout\b|step(s)? down|oust|indict|arrest|convict|\blose|\bloses\b|defeat|cease|no longer|\bfired\b|\bdie|assassin|leave office|recall", re.I)

LOVED_CLUBS = ["real madrid", "barcelona", "manchester united", "liverpool", "arsenal", "chelsea", "manchester city", "tottenham", "bayern", "dortmund", "paris saint", "psg",
               "juventus", "ac milan", "inter milan", "internazionale", "roma", "napoli", "atletico", "atlético", "celtic", "rangers", "benfica", "porto", "ajax", "marseille",
               "galatasaray", "fenerbahce", "fenerbahçe", "la galaxy", "inter miami"]

HORIZONS_DAYS = (30, 7, 1)
# Not pre-registered (added 2 Dec after the first count, before any outcome was scored): the Trump and Musk rows are
# mostly the recurring "say X", tweet-count and post-count ladders, count markets rather than affect markets, so the
# politics report is printed twice, once over everything and once over one-off questions only.
SERIES_Q = re.compile(r"\bsay\b|\bsays\b|tweet|\bposts?\b|truth social|mention|times will|how many", re.I)
BANDS = ((0.0, 0.10), (0.10, 0.30), (0.30, 0.70), (0.70, 0.90), (0.90, 1.0001))


@dataclass
class Row:
    group: str  # politics | soccer
    label: str  # politics: loved:for, loved:against, hated:for, hated:against, neutral; soccer: loved, vs_loved, draw_vs_loved, neutral
    name: str  # the listed name or club ("" for neutral)
    market_id: str
    condition_id: str
    token: str  # YES token
    question: str
    event: str
    tag: str
    close_ts: int  # last trading moment, unix seconds
    y: int
    volume: float
    sports_fee: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------- labelling

def _one_name(text: str, table: dict[str, str]) -> list[str]:
    return [k for k, pat in table.items() if re.search(pat, text, re.I)]


def label_politics(question: str) -> tuple[str, str]:
    """(label, name): one listed name and its direction, "neutral" for none, "mixed" for two or more."""
    loved = _one_name(question, CROWD_LOVED)
    hated = _one_name(question, CROWD_HATED)
    names = loved + hated
    if not names:
        return ("neutral", "")
    if len(names) > 1:
        return ("mixed", "+".join(names))
    polarity = "loved" if loved else "hated"
    direction = "against" if AGAINST.search(question) else "for"
    return (f"{polarity}:{direction}", names[0])


NOT_THESE = ("espanyol",)  # "RCD Espanyol de Barcelona" is not Barcelona: a labelling bug in the first run, fixed 2 Dec after the report showed it


def club_is_loved(name: str) -> bool:
    n = name.lower()
    if any(x in n for x in NOT_THESE):
        return False
    return any(c in n for c in LOVED_CLUBS)


def split_title(title: str) -> tuple[str, str] | None:
    parts = re.split(r"\s+vs\.?\s+", title, maxsplit=1, flags=re.I)
    if len(parts) != 2:
        return None
    return (parts[0].strip(), parts[1].strip())


def label_soccer(event_title: str, market: PolyMarket) -> tuple[str, str] | None:
    """(label, club) for a match-winner market; None when the event title is not "A vs B"."""
    teams = split_title(event_title)
    if teams is None:
        return None
    home, away = teams
    lh, la = club_is_loved(home), club_is_loved(away)
    item = (market.group_item_title or market.question).lower()
    q = market.question.lower()
    if "draw" in item or "draw" in q:
        if lh != la:
            return ("draw_vs_loved", home if lh else away)
        return ("neutral", "")
    yes_club = home if home.lower() in q or item == home.lower() else (away if away.lower() in q or item == away.lower() else "")
    if not yes_club:
        return None
    opp = away if yes_club == home else home
    ly, lo = club_is_loved(yes_club), club_is_loved(opp)
    if ly and not lo:
        return ("loved", yes_club)
    if lo and not ly:
        return ("vs_loved", opp)
    return ("neutral", "")


# ---------------------------------------------------------------- pulling

def fetch_closed_events(http, tag_id: str, lo: datetime, hi: datetime, *, page_size: int = 100, max_offset: int = 2000, step_days: int = 7, log: Callable[[str], None] | None = None) -> list[PolyEvent]:
    """Closed events with a tag whose end date falls in [lo, hi), a week of end dates per query set,
    split into days when a week hits Gamma's offset cap."""
    out: dict[str, PolyEvent] = {}

    def pull(a: datetime, b: datetime) -> bool:
        offset = 0
        while True:
            params = {"tag_id": tag_id, "closed": "true", "limit": page_size, "offset": offset, "end_date_min": a.strftime("%Y-%m-%dT%H:%M:%SZ"), "end_date_max": b.strftime("%Y-%m-%dT%H:%M:%SZ")}
            data = http.get_json(f"{GAMMA_URL}/events", params)
            items = data if isinstance(data, list) else []
            for item in items:
                if isinstance(item, dict):
                    ev = parse_event(item)
                    out.setdefault(ev.id, ev)
            if len(items) < page_size:
                return True
            offset += page_size
            if offset >= max_offset:
                return False

    a = lo
    while a < hi:
        b = min(a + timedelta(days=step_days), hi)
        if not pull(a, b) and step_days > 1:
            d = a
            while d < b:
                pull(d, min(d + timedelta(days=1), b))
                d += timedelta(days=1)
        if log:
            log(f"  tag {tag_id} {a:%Y-%m-%d}..{b:%Y-%m-%d}: {len(out)} events so far")
        a = b
    return list(out.values())


def _vol(m: PolyMarket) -> float:
    for k in ("volumeNum", "volume"):
        try:
            return float(m.raw.get(k) or 0.0)
        except (TypeError, ValueError):
            continue
    return 0.0


def _close_ts(m: PolyMarket) -> int | None:
    ct = parse_dt(m.raw.get("closedTime")) if m.raw.get("closedTime") else None
    ed = m.end_date
    cands = [t for t in (ct, ed) if t is not None]
    if not cands:
        return None
    return int(min(cands).timestamp())


def rows_from_events(events: Iterable[PolyEvent], group: str, tag: str, *, min_volume: float) -> list[Row]:
    rows: list[Row] = []
    for ev in events:
        if group == "soccer" and not MATCH_SLUG.match(ev.slug or ""):
            continue
        for m in ev.markets:
            y = m.resolved_yes
            vol = _vol(m)
            if y is None or vol < min_volume or len(m.token_ids) < 2:
                continue
            ts = _close_ts(m)
            if ts is None:
                continue
            if group == "politics":
                label, name = label_politics(m.question)
                if label == "mixed":
                    continue
            else:
                lab = label_soccer(ev.title, m)
                if lab is None:
                    continue
                label, name = lab
            rows.append(Row(group=group, label=label, name=name, market_id=m.id, condition_id=m.condition_id, token=m.token_ids[0], question=m.question, event=ev.title, tag=tag,
                            close_ts=ts, y=1 if y else 0, volume=vol, sports_fee=(m.raw.get("feeType") or "").startswith("sports")))
    return rows


def fetch_daily_closes(http, token: str) -> list[tuple[int, float]]:
    data = http.get_json(f"{CLOB_URL}/prices-history", {"market": token, "interval": "max", "fidelity": 1440})
    out = []
    for x in (data or {}).get("history") or []:
        try:
            out.append((int(x["t"]), float(x["p"])))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out)


def price_at(closes: list[tuple[int, float]], close_ts: int, days: int) -> float | None:
    """The last daily close at or before `days` before the last trading moment; None when the
    history does not reach back that far."""
    cutoff = close_ts - days * 86400
    best = None
    for t, p in closes:
        if t <= cutoff:
            best = p
        else:
            break
    return best


# ---------------------------------------------------------------- cache

def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def append_jsonl(path: Path, items: Iterable[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("a") as f:
        for it in items:
            f.write(json.dumps(it, separators=(",", ":")) + "\n")
            n += 1
    return n


def collect(http, *, since: datetime, until: datetime, out_dir: Path, min_volume: float = 2000.0, log: Callable[[str], None] | None = None, groups: tuple[str, ...] = ("politics", "soccer"), max_neutral: int | None = None) -> tuple[list[Row], dict[str, list[tuple[int, float]]]]:
    """Pull the labelled rows and their daily closes, using and extending the caches in `out_dir`."""
    markets_path = out_dir / "markets.jsonl"
    hist_path = out_dir / "history.jsonl"
    cached = {r["market_id"]: Row(**r) for r in read_jsonl(markets_path)}
    pulled_tags = {r.tag for r in cached.values()}
    new_rows: list[Row] = []
    plan = []
    if "politics" in groups:
        plan.append(("politics", "politics", POLITICS_TAG_ID))
    if "soccer" in groups:
        plan += [("soccer", slug, tid) for slug, tid in LEAGUE_TAG_IDS.items()]
    for group, tag, tid in plan:
        if tag in pulled_tags:
            if log:
                log(f"{tag}: cached")
            continue
        if log:
            log(f"{tag}: pulling closed events {since:%Y-%m-%d}..{until:%Y-%m-%d}")
        events = fetch_closed_events(http, tid, since, until, log=log)
        rows = rows_from_events(events, group, tag, min_volume=min_volume)
        fresh = [r for r in rows if r.market_id not in cached]
        for r in fresh:
            cached[r.market_id] = r
        append_jsonl(markets_path, (r.to_dict() for r in fresh))
        new_rows += fresh
        if log:
            log(f"{tag}: {len(events)} events, {len(rows)} labelled markets, {len(fresh)} new")
    rows = list(cached.values())
    hist: dict[str, list[tuple[int, float]]] = {}
    for h in read_jsonl(hist_path):
        hist[h["token"]] = [(int(t), float(p)) for t, p in h["closes"]]
    todo = [r for r in rows if r.token not in hist]
    if max_neutral is not None:
        # labelled markets first, then a seeded sample of the neutral controls per group (not pre-registered: the
        # politics tag alone carries 16,000 neutral markets and a daily-close pull is half a second each)
        import random
        rng = random.Random(23)
        labelled = [r for r in todo if r.label != "neutral"]
        neutral_have = {g: sum(1 for r in rows if r.label == "neutral" and r.group == g and r.token in hist) for g in groups}
        picked = []
        for g in groups:
            pool = [r for r in todo if r.label == "neutral" and r.group == g]
            rng.shuffle(pool)
            picked += pool[: max(0, max_neutral - neutral_have.get(g, 0))]
        todo = labelled + picked
    if log:
        log(f"histories: {len(hist)} cached, {len(todo)} to pull")
    buf = []
    for i, r in enumerate(todo, 1):
        try:
            closes = fetch_daily_closes(http, r.token)
        except Exception as exc:  # noqa: BLE001
            if log:
                log(f"  history failed for {r.market_id}: {exc}")
            continue
        hist[r.token] = closes
        buf.append({"token": r.token, "closes": closes})
        if len(buf) >= 50:
            append_jsonl(hist_path, buf)
            buf = []
        if log and i % 200 == 0:
            log(f"  {i}/{len(todo)} histories")
    if buf:
        append_jsonl(hist_path, buf)
    return rows, hist


# ---------------------------------------------------------------- scoring

def band_of(p: float) -> str:
    for lo, hi in BANDS:
        if lo <= p < hi:
            return f"{int(lo*100):02d}-{min(int(round(hi*100)),100)}c"
    return "?"


@dataclass
class Cell:
    n: int = 0
    sum_p: float = 0.0
    sum_y: float = 0.0
    sum_d: float = 0.0
    sum_d2: float = 0.0
    volume: float = 0.0
    clusters: dict | None = None  # event -> [sum of (y - p), count]

    def add(self, p: float, y: int, vol: float, cluster: str = "") -> None:
        d = y - p
        if self.clusters is None:
            self.clusters = {}
        c = self.clusters.setdefault(cluster or f"_{self.n}", [0.0, 0])
        c[0] += d
        c[1] += 1
        self.n += 1
        self.sum_p += p
        self.sum_y += y
        self.sum_d += d
        self.sum_d2 += d * d
        self.volume += vol

    @property
    def mean_p(self) -> float:
        return self.sum_p / self.n if self.n else 0.0

    @property
    def hit(self) -> float:
        return self.sum_y / self.n if self.n else 0.0

    @property
    def bias(self) -> float:
        return self.sum_d / self.n if self.n else 0.0

    @property
    def se(self) -> float:
        if self.n < 2:
            return float("nan")
        var = (self.sum_d2 - self.sum_d * self.sum_d / self.n) / (self.n - 1)
        return math.sqrt(max(var, 0.0) / self.n)

    @property
    def events(self) -> int:
        return len(self.clusters or {})

    @property
    def se_clustered(self) -> float:
        """Standard error with the markets of one event treated as one draw (a speech's thirty word
        markets, a ladder's rungs). Not pre-registered: added 2 Dec once the labels turned out to be
        dominated by ladders."""
        g = self.events
        if g < 2:
            return float("nan")
        m = self.bias
        ss = sum((sd - k * m) ** 2 for sd, k in self.clusters.values())
        return math.sqrt(ss * g / (g - 1)) / self.n


def score(rows: list[Row], hist: dict[str, list[tuple[int, float]]], *, one_off_only: bool = False) -> dict[str, Any]:
    """cells[(group, label, horizon, band)] and names[(group, name, horizon)] -> Cell; a market
    enters a horizon only when its history reaches back that far. `one_off_only` drops the
    politics questions that look like count or mention ladders (SERIES_Q)."""
    cells: dict[tuple[str, str, int, str], Cell] = defaultdict(Cell)
    names: dict[tuple[str, str, str, int], Cell] = defaultdict(Cell)
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for r in rows:
        if one_off_only and r.group == "politics" and SERIES_Q.search(r.question):
            continue
        if r.group == "soccer" and r.name and not club_is_loved(r.name):
            continue  # cached rows labelled by the Espanyol bug: the match is dropped rather than relabelled
        closes = hist.get(r.token)
        counts[(r.group, r.label)] += 1
        if not closes:
            continue
        for h in HORIZONS_DAYS:
            p = price_at(closes, r.close_ts, h)
            if p is None:
                continue
            cells[(r.group, r.label, h, band_of(p))].add(p, r.y, r.volume, r.event)
            cells[(r.group, r.label, h, "all")].add(p, r.y, r.volume, r.event)
            if r.name:
                names[(r.group, r.label, r.name, h)].add(p, r.y, r.volume, r.event)
    return {"cells": cells, "names": names, "counts": counts}


def _fmt(c: Cell) -> str:
    return f"{c.n:5d} {c.events:5d}  {c.mean_p:5.3f}  {c.hit:5.3f}  {100*c.bias:+6.2f} ± {100*c.se_clustered:5.2f}  ${c.volume/1e3:8.0f}K"


def render(sc: dict[str, Any], since: datetime, until: datetime, now: datetime, *, title: str = "", groups: tuple[str, ...] = ("politics", "soccer")) -> str:
    cells = sc["cells"]
    names = sc["names"]
    counts = sc["counts"]
    out = [f"Affect census (memo 23){title}, end dates {since:%Y-%m-%d}..{until:%Y-%m-%d}, scored {now:%Y-%m-%d %H:%M} UTC",
           "bias = hit rate minus YES price, in cents, ± one standard error clustered by event (evts = events); 'diff' = label minus neutral in the same cell",
           ""]
    for group in groups:
        labels = sorted({k[1] for k in cells if k[0] == group})
        if not labels:
            continue
        out.append(f"== {group}: " + ", ".join(f"{lab} {counts.get((group, lab), 0)}" for lab in sorted({k[1] for k in counts if k[0] == group})))
        for h in HORIZONS_DAYS:
            out.append(f"-- {h} day(s) before close")
            out.append(f"{'label':14s} {'band':8s} {'n':>5s} {'evts':>5s}  {'price':>5s}  {'hit':>5s}  {'bias':>14s}  {'volume':>10s}   diff vs neutral")
            for band in [f"{int(lo*100):02d}-{min(int(round(hi*100)),100)}c" for lo, hi in BANDS] + ["all"]:
                neutral = cells.get((group, "neutral", h, band))
                for lab in labels:
                    c = cells.get((group, lab, h, band))
                    if not c or c.n == 0:
                        continue
                    diff = ""
                    if lab != "neutral" and neutral and neutral.n > 1 and c.n > 1:
                        d = c.bias - neutral.bias
                        se = math.sqrt(c.se_clustered ** 2 + neutral.se_clustered ** 2)
                        z = d / se if se > 0 else float("nan")
                        diff = f"{100*d:+6.2f} ± {100*se:5.2f}  z={z:+.1f}"
                    out.append(f"{lab:14s} {band:8s} {_fmt(c)}   {diff}")
            out.append("")
        out.append(f"-- per name, 7 days before close (all bands)")
        for key in sorted(names, key=lambda k: (k[1], -names[k].n)):
            g, lab, name, h = key
            if g != group or h != 7:
                continue
            c = names[key]
            if c.n >= 5:
                out.append(f"{lab:14s} {name[:22]:22s} {_fmt(c)}")
        out.append("")
    return "\n".join(out)
