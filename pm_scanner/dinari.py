"""Dinari dShares: the primary price (mint and redeem at the exchange's price, during US hours) against
the secondary book, read every 30-60 seconds, paper only (memo section 22, 4 Nov 2026).

Nothing here moves money and nothing here needs a Dinari account. The secondary side needs no key:
Hyperliquid's public `info` endpoint gives the HyperCore spot book of the one Dinari-backed token that
trades anywhere (SPCX.dw, the wrapped SpaceX dShare, pair `@465`), and DexScreener plus the Uniswap v3
factories say there is no AMM pool for any 24/7 dShare on Arbitrum, Base, Avalanche or Ethereum
(4 Nov 2026 reading; `discover` re-checks, so a pool that appears later is noticed). The exchange
quote needs one of the keys named in `.env.example` (Alpaca, Polygon, Twelve Data); without one the
reading records the book and leaves the deviation empty rather than using a delayed quote. Dinari's
own quote and price (enterprise API, key optional) are recorded when `DINARI_API_KEY_ID` is set.

What a reading holds, per symbol and per size ($200, $500, $1,000): the book's executable average
price for a buy and a sell of that size; the exchange bid and ask; the net dollars of the two cycles,

* buy_redeem: buy on the book (taker fee), move the token to HyperEVM (200k gas), unwrap and redeem
  with Dinari, whose market sell fills at the exchange bid, less Dinari's flat and percentage fee;
* mint_sell: pay Dinari (flat and percentage fee), whose market buy fills at the exchange ask,
  wrap, move to HyperCore (one EVM transfer) and sell into the book (taker fee);

and how many dollars the book would absorb before each cycle stops paying (`capturable`). The
report counts how often each cycle is net positive, merges adjacent positive readings into events,
the dollars per event the depth allowed, the hours until Dinari could fill (the session calendar,
the docs' 30 minutes for a regular-session market order), and the worst single cycle when the exit
is read at that later time instead of the entry's quote.

Costs are flags with defaults from the 4 Nov readings and the docs: Hyperliquid spot taker 0.07%
(base tier), Dinari $0.20 flat plus 0.50% (the top of the FAQ's 0.25-0.50% range; the paused
v0.4.2 order processors read $0.20 and 5000/1e6 on chain), gas as 200k units for the HyperCore to
HyperEVM transfer plus 250k each for the unwrap and the order, at the HyperEVM gas price and the
HYPE/USDC mid of the reading. Change them on the command line when the venues do.
"""
from __future__ import annotations

import json
import os
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from .http import HttpClient, HttpError

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HYPEREVM_RPC = "https://rpc.hyperliquid.xyz/evm"
DEXSCREENER_URL = "https://api.dexscreener.com"
DINARI_API_URL = "https://api-enterprise.sbt.dinari.com/api/v2"
ALPACA_DATA_URL = "https://data.alpaca.markets/v2"
POLYGON_URL = "https://api.polygon.io"
TWELVEDATA_URL = "https://api.twelvedata.com"
ET = ZoneInfo("America/New_York")

# The nine dShares Dinari lists for the Open (24/7) session (docs/24-7-trading, 14 Oct 2026) with
# the token addresses CoinGecko carries per chain (4 Nov 2026). AAPL on Arbitrum and SPCX on
# HyperEVM were read back on chain (symbol, name, supply); the Arbitrum factory's DShareAdded logs
# list 251 tokens and include these. Ethereum is left out: Dinari's bridging guide says it is not a
# destination for most dShares, and its $10 flat fee rules it out for the sizes here anyway.
DSHARES_247: dict[str, dict[str, str]] = {
    "SPY": {"arbitrum": "0xf4bd09b048248876e39fcf2e0cdf1aee1240a9d2", "base": "0x8a768ef1d44939e2c6e36b83a948295962d6f795", "avalanche": "0x82e9e5725da9050e121d12802fcc302752abaa1a", "hyperevm": "0x82e9e5725da9050e121d12802fcc302752abaa1a"},
    "QQQ": {"arbitrum": "0xad84746c961bc3142b0aefeb0a51a2880bbe4795", "base": "0x0d404bc1a63f7fb5c0500772dc3c3d5444cafa3a", "avalanche": "0xd1234e7dc6c710e9f95c4eec5f90907d0db2daf1", "hyperevm": "0xd1234e7dc6c710e9f95c4eec5f90907d0db2daf1"},
    "AAPL": {"arbitrum": "0xce38e140fc3982a6bcebc37b040913ef2cd6c5a7", "base": "0x41f7a63713e76c0ab800be03bae9f17b8a356348", "avalanche": "0xb6b0149009eb78239213b97a960b5c793c03373b", "hyperevm": "0xb6b0149009eb78239213b97a960b5c793c03373b"},
    "AMZN": {"arbitrum": "0x8240affe697cde618ad05c3c8963f5bfe152650b", "base": "0xf393d07e6ca9818a601055b4bb3c48a5bb98e701", "avalanche": "0xaba4a08c36404f6eff79dc85b0b4c5172a095504", "hyperevm": "0xaba4a08c36404f6eff79dc85b0b4c5172a095504"},
    "META": {"arbitrum": "0x519062155b0591627c8a0c0958110a8c5639dca6", "base": "0xf6e697f80a2c0c77e9c896a23542efab2f0d16df", "avalanche": "0x5183efabdda4f872788307b705163982036ba962", "hyperevm": "0x5183efabdda4f872788307b705163982036ba962"},
    "MSTR": {"arbitrum": "0xdf7a6ce3b9087251f5859f42ca79ce34f4a88460", "base": "0x5de98c65a9a3c414550e6663666bc725c23c2e7b", "avalanche": "0x7944e6f238f13740121323f837f2f1022b38525e"},
    "NVDA": {"arbitrum": "0x4dafffddea93ddf1e0e7b61e844331455053ce5c", "base": "0x92ecf64fdb76e60b76d78a29ad4bf9d38b7b1b97", "avalanche": "0x4b16f5251cd4c853f28998809dca61cccbcb898b", "hyperevm": "0x4b16f5251cd4c853f28998809dca61cccbcb898b"},
    "SPCX": {"arbitrum": "0x9b4db2271eb1fa0aee1aba7ed55e51c38ce514a3", "base": "0x9b4db2271eb1fa0aee1aba7ed55e51c38ce514a3", "avalanche": "0x9b4db2271eb1fa0aee1aba7ed55e51c38ce514a3", "hyperevm": "0x9b4db2271eb1fa0aee1aba7ed55e51c38ce514a3"},
    "TSLA": {"arbitrum": "0x36d37b6cbca364cf1d843eff8c2f6824491bcf81", "base": "0x74ed07d83999bc5db0ffd850da0a6bd782abd39c", "avalanche": "0x4193c2b9b176763f48b1ef5266aed71f6348ba81", "hyperevm": "0x4193c2b9b176763f48b1ef5266aed71f6348ba81"},
}
DEX_CHAINS = ("arbitrum", "base", "avalanche")

# The HyperCore pairs whose token is a WrappedDShare vault over a Dinari dShare on HyperEVM, read on
# 4 Nov 2026 by calling asset() on every HyperCore token's linked EVM contract: one of 511.
# `discover_hypercore` repeats that check for the 24/7 tickers so a new listing is picked up.
HYPERCORE_PAIRS: dict[str, dict[str, Any]] = {
    "SPCX": {"pair": "@465", "token_index": 610, "hl_name": "SPCXD", "wrapped": "0x95687557c66bc799a850ba7037673528238ae763", "dshare": "0x9b4db2271eb1fa0aee1aba7ed55e51c38ce514a3"},
}

# NYSE full closures from docs/trading-hours (Dinari's own copy of the NYSE calendar), 2026-2027,
# and the 13:00 ET early closes. Dinari's Regular, Extended and Open sessions all close on these days.
NYSE_HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
}
EARLY_CLOSES = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}
REGULAR_OPEN = dtime(9, 30)
REGULAR_CLOSE = dtime(16, 0)
EARLY_CLOSE = dtime(13, 0)
FILL_ALLOWANCE_HOURS = 0.5  # docs/trading-hours: a regular-session market order's dShares "appear in wallet within 30 minutes"

SIZES_DEFAULT = (200.0, 500.0, 1000.0)
EVENT_GAP_MINUTES = 5.0


@dataclass
class Costs:
    hl_taker: float = 0.0007      # Hyperliquid spot, base tier taker (docs/trading/fees, 4 Nov 2026)
    dinari_pct: float = 0.005     # top of the FAQ's 0.25-0.50%; 5000/1e6 on the paused v0.4.2 processors
    dinari_flat: float = 0.20     # L2 flat order fee (docs/fees, FAQ, on chain)
    gas_units: int = 700_000      # 200k HyperCore->HyperEVM credit + 250k unwrap + 250k order permit
    fill_hours: float = FILL_ALLOWANCE_HOURS

    def gas_usd(self, gas_price_wei: float | None, hype_usd: float | None) -> float | None:
        if gas_price_wei is None or hype_usd is None:
            return None
        return self.gas_units * gas_price_wei / 1e18 * hype_usd


@dataclass
class Quote:
    bid: float
    ask: float
    bid_size: float | None
    ask_size: float | None
    ts: str | None
    feed: str

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2


Level = tuple[float, float]  # (price, size in tokens)


# ---------------------------------------------------------------- book arithmetic

def walk(levels: Iterable[Level], dollars: float) -> tuple[float | None, float, float]:
    """Fill `dollars` through the levels in order (asks ascending for a buy, bids descending for a
    sell). Returns (average price, dollars filled, tokens); average is None when nothing fills."""
    left = dollars
    spent = 0.0
    qty = 0.0
    for px, sz in levels:
        if left <= 0:
            break
        take = min(sz, left / px)
        spent += take * px
        qty += take
        left -= take * px
    return ((spent / qty) if qty else None, spent, qty)


def capturable(levels: Iterable[Level], limit: float, buy: bool) -> float:
    """Dollars the book absorbs at prices that still pay: asks at or under `limit` for a buy,
    bids at or over `limit` for a sell."""
    total = 0.0
    for px, sz in levels:
        if (buy and px > limit) or (not buy and px < limit):
            break
        total += px * sz
    return total


def net_buy_redeem(dollars: float, asks: list[Level], exch_bid: float, c: Costs, gas_usd: float) -> dict[str, float | None]:
    """Buy `dollars` of the token on the book, redeem with Dinari at the exchange bid."""
    avg, spent, qty = walk(asks, dollars)
    if avg is None or spent < dollars * 0.999:
        return {"exec": avg, "net": None, "capturable": 0.0}
    cost = spent * (1 + c.hl_taker) + gas_usd
    proceeds = qty * exch_bid * (1 - c.dinari_pct) - c.dinari_flat
    # the book pays while the ask is under what Dinari returns per token after its percentage fee
    # and the taker fee; the flat fee and gas come off whatever size is taken
    limit = exch_bid * (1 - c.dinari_pct) / (1 + c.hl_taker)
    return {"exec": avg, "net": proceeds - cost, "capturable": capturable(asks, limit, buy=True)}


def net_mint_sell(dollars: float, bids: list[Level], exch_ask: float, c: Costs, gas_usd: float) -> dict[str, float | None]:
    """Pay Dinari `dollars`, which mints at the exchange ask after its fees, then sell into the book."""
    qty = (dollars - c.dinari_flat) / (exch_ask * (1 + c.dinari_pct))
    if qty <= 0:
        return {"exec": None, "net": None, "capturable": 0.0}
    # sell qty tokens down the bids
    got = 0.0
    left = qty
    for px, sz in bids:
        if left <= 0:
            break
        take = min(sz, left)
        got += take * px
        left -= take
    if left > 1e-12:
        return {"exec": (got / (qty - left)) if qty - left > 0 else None, "net": None, "capturable": 0.0}
    avg = got / qty
    proceeds = got * (1 - c.hl_taker) - gas_usd
    limit = exch_ask * (1 + c.dinari_pct) / (1 - c.hl_taker)
    return {"exec": avg, "net": proceeds - dollars, "capturable": capturable(bids, limit, buy=False)}


# ---------------------------------------------------------------- the session calendar

def session_at(now: datetime) -> tuple[str, float]:
    """Dinari's session at `now` (regular, extended, overnight, open) and the hours until the next
    regular session opens (0 inside one). docs/trading-hours: regular 9:30-16:00 ET weekdays;
    extended 4:00-9:30 and 16:00-20:00; overnight 20:00 (T-1) to 4:00 on nights before a trading
    day, from Sunday 20:00; open (24/7) at all other times. Holidays close everything but open."""
    et = now.astimezone(ET)
    d = et.date()
    t = et.time()

    def trading_day(x: date) -> bool:
        return x.weekday() < 5 and x not in NYSE_HOLIDAYS

    def close_of(x: date) -> dtime:
        return EARLY_CLOSE if x in EARLY_CLOSES else REGULAR_CLOSE

    name = "open"
    if trading_day(d):
        if REGULAR_OPEN <= t < close_of(d):
            name = "regular"
        elif dtime(4, 0) <= t < REGULAR_OPEN or close_of(d) <= t < dtime(20, 0):
            name = "extended"
        elif t < dtime(4, 0):
            name = "overnight"
    if name == "open" and t >= dtime(20, 0):
        nxt = d + timedelta(days=1)
        if trading_day(nxt):
            name = "overnight"
    # next regular open
    if name == "regular":
        return name, 0.0
    probe = d if (trading_day(d) and t < REGULAR_OPEN) else d + timedelta(days=1)
    for _ in range(14):
        if trading_day(probe):
            open_dt = datetime.combine(probe, REGULAR_OPEN, tzinfo=ET)
            return name, max(0.0, (open_dt - et).total_seconds() / 3600)
        probe += timedelta(days=1)
    return name, float("nan")


# ---------------------------------------------------------------- venues

def hl_info(http: HttpClient, body: dict[str, Any]) -> Any:
    return http.post_json(HL_INFO_URL, body)


def hl_book(http: HttpClient, pair: str) -> tuple[list[Level], list[Level], int | None]:
    """HyperCore L2 book: (bids descending, asks ascending, venue time ms)."""
    b = hl_info(http, {"type": "l2Book", "coin": pair})
    bids = [(float(x["px"]), float(x["sz"])) for x in b["levels"][0]]
    asks = [(float(x["px"]), float(x["sz"])) for x in b["levels"][1]]
    return bids, asks, b.get("time")


def hl_context(http: HttpClient) -> dict[str, Any]:
    """Per pair: mark, mid, day notional volume; plus the HYPE/USDC mid from allMids (for gas in
    dollars) and a token index -> name map. The context list is matched to the universe by each
    context's own `coin` key, not by position: on 4 Nov 2026 the two lists were offset."""
    meta, ctxs = hl_info(http, {"type": "spotMetaAndAssetCtxs"})
    names = {t["index"]: t["name"] for t in meta["tokens"]}
    by_coin = {c.get("coin"): c for c in ctxs if isinstance(c, dict) and c.get("coin")}
    out: dict[str, Any] = {"pairs": {}, "hype_usd": None, "token_names": names, "tokens": meta["tokens"], "universe": meta["universe"]}
    for i, u in enumerate(meta["universe"]):
        c = by_coin.get(u["name"]) or (ctxs[i] if i < len(ctxs) and not by_coin else {})
        legs = [names.get(i) for i in u["tokens"]]
        out["pairs"][u["name"]] = {"legs": legs, "mark": _f(c.get("markPx")), "mid": _f(c.get("midPx")), "day_volume_usd": _f(c.get("dayNtlVlm")), "prev_day": _f(c.get("prevDayPx"))}
    try:
        mids = hl_info(http, {"type": "allMids"})
        out["hype_usd"] = _f(mids.get("HYPE")) if isinstance(mids, dict) else None
    except HttpError:
        pass
    return out


def evm_call(http: HttpClient, to: str, data: str, rpc: str = HYPEREVM_RPC) -> str | None:
    r = http.post_json(rpc, {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]})
    res = r.get("result")
    return res if isinstance(res, str) and res.startswith("0x") else None


def evm_gas_price(http: HttpClient, rpc: str = HYPEREVM_RPC) -> float | None:
    try:
        r = http.post_json(rpc, {"jsonrpc": "2.0", "id": 1, "method": "eth_gasPrice", "params": []})
        return float(int(r["result"], 16))
    except (HttpError, KeyError, ValueError):
        return None


ASSET_SELECTOR = "0x38d52e0f"  # keccak("asset()")[:4]


def discover_hypercore(http: HttpClient, meta_tokens: list[dict[str, Any]], symbols: Iterable[str] = DSHARES_247, log: Callable[[str], None] = lambda s: None) -> dict[str, dict[str, Any]]:
    """Which HyperCore tokens are WrappedDShare vaults over a Dinari dShare on HyperEVM: for every
    token whose name starts with a 24/7 ticker and has a linked EVM contract, read asset() and match
    it against the dShare's HyperEVM address. Returns the same shape as HYPERCORE_PAIRS."""
    found: dict[str, dict[str, Any]] = {}
    wanted = {s: DSHARES_247[s].get("hyperevm", "").lower() for s in symbols if DSHARES_247.get(s, {}).get("hyperevm")}
    for t in meta_tokens:
        ev = t.get("evmContract") or {}
        addr = ev.get("address")
        name = (t.get("name") or "").upper()
        hit = [s for s in wanted if name.startswith(s)]
        if not addr or not hit:
            continue
        try:
            res = evm_call(http, addr, ASSET_SELECTOR)
        except HttpError as exc:
            log(f"discover: asset() on {addr} failed: {exc}")
            continue
        if not res or len(res) != 66:
            continue
        underlying = "0x" + res[-40:]
        for s in hit:
            if underlying.lower() == wanted[s]:
                found[s] = {"token_index": t["index"], "hl_name": t["name"], "wrapped": addr.lower(), "dshare": underlying.lower(), "pair": None}
    return found


def pair_names_for(found: dict[str, dict[str, Any]], universe: list[dict[str, Any]], token_names: dict[int, str]) -> None:
    """Fill `pair` for each discovered token: the USDC-quoted universe entry that lists it."""
    for s, row in found.items():
        for u in universe:
            if u["tokens"][0] == row["token_index"] and token_names.get(u["tokens"][1]) == "USDC":
                row["pair"] = u["name"]
                break


def dexscreener_pools(http: HttpClient, symbols: Iterable[str] = DSHARES_247, chains: Iterable[str] = DEX_CHAINS, log: Callable[[str], None] = lambda s: None) -> list[dict[str, Any]]:
    """Every DexScreener pair for the dShares' addresses on the EVM chains: chain, dex, pool address,
    fee tier label, liquidity, 24h volume. Empty on 4 Nov 2026 for all nine tokens on all chains."""
    pools: list[dict[str, Any]] = []
    for s in symbols:
        for ch in chains:
            addr = DSHARES_247.get(s, {}).get(ch)
            if not addr:
                continue
            try:
                ps = http.get_json(f"{DEXSCREENER_URL}/token-pairs/v1/{ch}/{addr}")
            except HttpError as exc:
                log(f"dexscreener {s} {ch}: {exc}")
                continue
            for p in ps if isinstance(ps, list) else []:
                pools.append({
                    "symbol": s, "chain": p.get("chainId"), "dex": p.get("dexId"), "pool": p.get("pairAddress"), "labels": p.get("labels"),
                    "base": (p.get("baseToken") or {}).get("symbol"), "quote": (p.get("quoteToken") or {}).get("symbol"),
                    "liquidity_usd": (p.get("liquidity") or {}).get("usd"), "volume_24h_usd": (p.get("volume") or {}).get("h24"), "price_usd": _f(p.get("priceUsd")), "url": p.get("url"),
                })
    return pools


# ---------------------------------------------------------------- exchange quotes (key required)

class QuoteSource:
    name = "none"

    def quote(self, symbol: str) -> Quote | None:  # pragma: no cover - interface
        return None


class AlpacaQuotes(QuoteSource):
    """GET /v2/stocks/{sym}/quotes/latest?feed=iex|sip. The free key serves IEX only: a real-time
    quote from one exchange, not the NBBO. `ALPACA_FEED=sip` needs the paid data plan."""

    def __init__(self, key_id: str, secret: str, feed: str = "iex", http: HttpClient | None = None) -> None:
        self.http = http or HttpClient(timeout=10, retries=1)
        self.http.session.headers.update({"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret})
        self.feed = feed
        self.name = f"alpaca-{feed}"

    def quote(self, symbol: str) -> Quote | None:
        d = self.http.get_json(f"{ALPACA_DATA_URL}/stocks/{symbol}/quotes/latest", {"feed": self.feed})
        return parse_alpaca(d, self.name)


def parse_alpaca(d: dict[str, Any], feed: str) -> Quote | None:
    q = d.get("quote") or {}
    if not q.get("bp") or not q.get("ap"):
        return None
    return Quote(float(q["bp"]), float(q["ap"]), _f(q.get("bs")), _f(q.get("as")), q.get("t"), feed)


class PolygonQuotes(QuoteSource):
    """GET /v2/last/nbbo/{sym}. The free plan is delayed 15 minutes; the response's `t` says when."""

    name = "polygon-nbbo"

    def __init__(self, api_key: str, http: HttpClient | None = None) -> None:
        self.http = http or HttpClient(timeout=10, retries=1)
        self.api_key = api_key

    def quote(self, symbol: str) -> Quote | None:
        d = self.http.get_json(f"{POLYGON_URL}/v2/last/nbbo/{symbol}", {"apiKey": self.api_key})
        return parse_polygon(d, self.name)


def parse_polygon(d: dict[str, Any], feed: str) -> Quote | None:
    r = d.get("results") or {}
    if not r.get("p") or not r.get("P"):
        return None
    ts = r.get("t")
    when = datetime.fromtimestamp(ts / 1e9, tz=timezone.utc).isoformat() if isinstance(ts, (int, float)) else None
    return Quote(float(r["p"]), float(r["P"]), _f(r.get("s")), _f(r.get("S")), when, feed)


class TwelveDataQuotes(QuoteSource):
    """GET /quote?symbol=. Returns a last price and, on plans that carry it, bid and ask; when they
    are missing the last price stands in for both and the row says so (`feed` = twelvedata-last)."""

    def __init__(self, api_key: str, http: HttpClient | None = None) -> None:
        self.http = http or HttpClient(timeout=10, retries=1)
        self.api_key = api_key
        self.name = "twelvedata"

    def quote(self, symbol: str) -> Quote | None:
        d = self.http.get_json(f"{TWELVEDATA_URL}/quote", {"symbol": symbol, "apikey": self.api_key})
        return parse_twelvedata(d)


def parse_twelvedata(d: dict[str, Any]) -> Quote | None:
    bid, ask = _f(d.get("bid")), _f(d.get("ask"))
    if bid and ask:
        return Quote(bid, ask, None, None, d.get("datetime"), "twelvedata")
    last = _f(d.get("close")) or _f(d.get("price"))
    if last:
        return Quote(last, last, None, None, d.get("datetime"), "twelvedata-last")
    return None


def quote_source_from_env(env: dict[str, str] | None = None) -> QuoteSource | None:
    e = os.environ if env is None else env
    if e.get("APCA_API_KEY_ID") and e.get("APCA_API_SECRET_KEY"):
        return AlpacaQuotes(e["APCA_API_KEY_ID"], e["APCA_API_SECRET_KEY"], e.get("ALPACA_FEED", "iex"))
    if e.get("POLYGON_API_KEY"):
        return PolygonQuotes(e["POLYGON_API_KEY"])
    if e.get("TWELVEDATA_API_KEY"):
        return TwelveDataQuotes(e["TWELVEDATA_API_KEY"])
    return None


# ---------------------------------------------------------------- Dinari's own price (key optional)

class DinariPrimary:
    """Dinari enterprise API, market data only: the stock id per symbol, then current_quote and
    current_price. Headers as the official SDK sends them. Sandbox keys are free but the sandbox's
    prices are the sandbox's; set DINARI_BASE_URL to point there knowingly."""

    def __init__(self, key_id: str, secret: str, base_url: str = DINARI_API_URL, http: HttpClient | None = None) -> None:
        self.http = http or HttpClient(timeout=10, retries=1)
        self.http.session.headers.update({"X-API-Key-Id": key_id, "X-API-Secret-Key": secret})
        self.base = base_url.rstrip("/")
        self.ids: dict[str, str] = {}

    def resolve(self, symbols: Iterable[str]) -> None:
        d = self.http.get_json(f"{self.base}/market_data/stocks/", {"symbols": ",".join(symbols), "page_size": 50})
        for s in d if isinstance(d, list) else d.get("data", []):
            if s.get("symbol") and s.get("id"):
                self.ids[s["symbol"].upper()] = s["id"]

    def read(self, symbol: str) -> dict[str, Any] | None:
        sid = self.ids.get(symbol.upper())
        if not sid:
            return None
        q = self.http.get_json(f"{self.base}/market_data/stocks/{sid}/current_quote")
        p = self.http.get_json(f"{self.base}/market_data/stocks/{sid}/current_price")
        return {"bid": _f(q.get("bid")), "ask": _f(q.get("ask")), "quote_ts": q.get("timestamp"), "price": _f(p.get("price")), "price_ts": p.get("timestamp")}


def dinari_from_env(env: dict[str, str] | None = None) -> DinariPrimary | None:
    e = os.environ if env is None else env
    if e.get("DINARI_API_KEY_ID") and e.get("DINARI_API_SECRET_KEY"):
        return DinariPrimary(e["DINARI_API_KEY_ID"], e["DINARI_API_SECRET_KEY"], e.get("DINARI_BASE_URL", DINARI_API_URL))
    return None


# ---------------------------------------------------------------- one reading

def reading(symbol: str, pair: str, bids: list[Level], asks: list[Level], quote: Quote | None, now: datetime, costs: Costs,
            gas_price_wei: float | None, hype_usd: float | None, sizes: Iterable[float] = SIZES_DEFAULT,
            ctx: dict[str, Any] | None = None, dinari: dict[str, Any] | None = None, venue_ms: int | None = None) -> dict[str, Any]:
    session, hours_to_regular = session_at(now)
    gas = costs.gas_usd(gas_price_wei, hype_usd)
    row: dict[str, Any] = {
        "ts": now.isoformat(timespec="seconds"), "symbol": symbol, "pair": pair, "session": session, "hours_to_regular": round(hours_to_regular, 3),
        "lockup_hours": round(hours_to_regular + costs.fill_hours, 3),
        "book_bid": bids[0][0] if bids else None, "book_ask": asks[0][0] if asks else None,
        "book_bid_usd_top5": round(sum(p * s for p, s in bids[:5]), 2), "book_ask_usd_top5": round(sum(p * s for p, s in asks[:5]), 2),
        "venue_ms": venue_ms, "mark": (ctx or {}).get("mark"), "day_volume_usd": (ctx or {}).get("day_volume_usd"),
        "gas_price_wei": gas_price_wei, "hype_usd": hype_usd, "gas_usd": round(gas, 4) if gas is not None else None,
        "quote": asdict(quote) if quote else None, "dinari": dinari, "sizes": {},
    }
    for n in sizes:
        key = str(int(n))
        buy_avg = walk(asks, n)[0]
        sell_avg, sell_got, sell_qty = _sell_walk(bids, n)
        cell: dict[str, Any] = {"exec_buy": buy_avg, "exec_sell": sell_avg}
        if quote and gas is not None:
            br = net_buy_redeem(n, asks, quote.bid, costs, gas)
            ms = net_mint_sell(n, bids, quote.ask, costs, gas)
            cell.update({"net_buy_redeem": _r(br["net"]), "capturable_buy_redeem": _r(br["capturable"]), "net_mint_sell": _r(ms["net"]), "capturable_mint_sell": _r(ms["capturable"])})
        row["sizes"][key] = cell
    if quote and bids and asks:
        row["book_vs_quote_pct"] = round(((bids[0][0] + asks[0][0]) / 2 / quote.mid - 1) * 100, 4)
    return row


def _sell_walk(bids: list[Level], dollars: float) -> tuple[float | None, float, float]:
    """Sell `dollars` worth (at the touch) down the bids: average price, dollars got, tokens sold."""
    if not bids:
        return None, 0.0, 0.0
    qty = dollars / bids[0][0]
    got, left = 0.0, qty
    for px, sz in bids:
        if left <= 0:
            break
        take = min(sz, left)
        got += take * px
        left -= take
    sold = qty - left
    return ((got / sold) if sold else None, got, sold)


# ---------------------------------------------------------------- the loop

@dataclass
class Collector:
    http: HttpClient
    quotes: QuoteSource | None
    dinari: DinariPrimary | None
    costs: Costs = field(default_factory=Costs)
    sizes: tuple[float, ...] = SIZES_DEFAULT
    symbols: tuple[str, ...] = tuple(DSHARES_247)
    log: Callable[[str], None] = lambda s: None
    pairs: dict[str, dict[str, Any]] = field(default_factory=lambda: dict(HYPERCORE_PAIRS))
    pools: list[dict[str, Any]] = field(default_factory=list)

    def discover(self) -> None:
        ctx = hl_context(self.http)
        found = discover_hypercore(self.http, ctx["tokens"], self.symbols, self.log)
        pair_names_for(found, ctx["universe"], ctx["token_names"])
        for s, row in found.items():
            if row.get("pair"):
                self.pairs[s] = row
        self.pools = dexscreener_pools(self.http, self.symbols, log=self.log)
        self.log(f"discover: hypercore pairs {sorted(self.pairs)}; dexscreener pools {len(self.pools)}")
        if self.dinari:
            try:
                self.dinari.resolve(self.symbols)
                self.log(f"dinari api: {len(self.dinari.ids)} stock ids")
            except HttpError as exc:
                self.log(f"dinari api: {exc}")

    def once(self, now: datetime) -> list[dict[str, Any]]:
        rows = []
        try:
            ctx = hl_context(self.http)
        except HttpError as exc:
            self.log(f"hyperliquid context: {exc}")
            ctx = {"pairs": {}, "hype_usd": None}
        gas_price = evm_gas_price(self.http)
        for s, row in sorted(self.pairs.items()):
            pair = row["pair"]
            try:
                bids, asks, venue_ms = hl_book(self.http, pair)
            except HttpError as exc:
                self.log(f"book {s} {pair}: {exc}")
                continue
            quote = None
            if self.quotes:
                try:
                    quote = self.quotes.quote(s)
                except HttpError as exc:
                    self.log(f"quote {s}: {exc}")
            dn = None
            if self.dinari:
                try:
                    dn = self.dinari.read(s)
                except HttpError as exc:
                    self.log(f"dinari {s}: {exc}")
            rows.append(reading(s, pair, bids, asks, quote, now, self.costs, gas_price, ctx.get("hype_usd"), self.sizes, ctx["pairs"].get(pair), dn, venue_ms))
        return rows


def append_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("a") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
            n += 1
    return n


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def one_line(r: dict[str, Any]) -> str:
    q = r.get("quote")
    qs = f"quote {q['bid']}/{q['ask']} ({q['feed']})" if q else "no quote"
    cells = []
    for k, c in r["sizes"].items():
        br, ms = c.get("net_buy_redeem"), c.get("net_mint_sell")
        if "net_buy_redeem" in c:
            cells.append(f"${k}: br {_fmt(br)} ms {_fmt(ms)}")
    dev = f" book/quote {r['book_vs_quote_pct']:+.3f}%" if r.get("book_vs_quote_pct") is not None else ""
    head = f"{r['ts']} {r['symbol']} {r['pair']} {r['session']} book {r['book_bid']}/{r['book_ask']} top5 ${r['book_bid_usd_top5']:.0f}/${r['book_ask_usd_top5']:.0f} {qs}{dev} gas ${r['gas_usd']}"
    return head + (" | " + ", ".join(cells) if cells else "")


def collect(coll: Collector, record: Path, poll_seconds: float, now_fn: Callable[[], datetime], stop_when: Callable[[datetime], bool], sleep: Callable[[float], None] = time.sleep, rediscover_minutes: float = 60.0) -> int:
    """Poll until `stop_when(now)`; re-run discovery every `rediscover_minutes`. Returns readings written."""
    coll.discover()
    last_discover = now_fn()
    total = 0
    while True:
        now = now_fn()
        if stop_when(now):
            return total
        if (now - last_discover).total_seconds() > rediscover_minutes * 60:
            coll.discover()
            last_discover = now
        rows = coll.once(now)
        total += append_jsonl(record, rows)
        for r in rows:
            print(one_line(r), flush=True)
        if coll.pools:
            print(f"  dexscreener pools: " + "; ".join(f"{p['symbol']} {p['chain']} {p['dex']} {p['pool']} liq ${p['liquidity_usd']} v24 ${p['volume_24h_usd']}" for p in coll.pools), flush=True)
        sleep(poll_seconds)


# ---------------------------------------------------------------- the report

@dataclass
class CycleStats:
    symbol: str
    size: str
    cycle: str
    readings: int = 0
    with_quote: int = 0
    in_regular: int = 0
    positive: int = 0
    positive_regular: int = 0
    events: int = 0
    event_minutes: list[float] = field(default_factory=list)
    net_when_positive: list[float] = field(default_factory=list)
    capturable_when_positive: list[float] = field(default_factory=list)
    lockup_hours: list[float] = field(default_factory=list)
    exit_nets: list[float] = field(default_factory=list)
    exits_missing: int = 0
    best: float | None = None
    worst_exit: float | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k in ("event_minutes", "net_when_positive", "capturable_when_positive", "lockup_hours", "exit_nets"):
            v = d.pop(k)
            d[k + "_median"] = round(statistics.median(v), 3) if v else None
            d[k + "_max"] = round(max(v), 3) if v else None
        return d


def exit_net(entry: dict[str, Any], exit_row: dict[str, Any], size: str, cycle: str, costs: Costs) -> float | None:
    """The cycle's net when the Dinari leg fills at the exit reading's quote (buy_redeem: the entry's
    book buy, the exit's bid) or the book leg fills at the exit's book (mint_sell: the entry's ask
    mint, the exit's bids). Needs both readings' quotes and gas."""
    q0, q1 = entry.get("quote"), exit_row.get("quote")
    gas = entry.get("gas_usd")
    if not q0 or not q1 or gas is None:
        return None
    n = float(size)
    c0 = entry["sizes"].get(size) or {}
    if cycle == "buy_redeem":
        avg = c0.get("exec_buy")
        if not avg:
            return None
        qty = n / avg
        return qty * q1["bid"] * (1 - costs.dinari_pct) - costs.dinari_flat - n * (1 + costs.hl_taker) - gas
    avg1 = (exit_row["sizes"].get(size) or {}).get("exec_sell")
    if not avg1:
        return None
    qty = (n - costs.dinari_flat) / (q0["ask"] * (1 + costs.dinari_pct))
    return qty * avg1 * (1 - costs.hl_taker) - gas - n


def report(rows: list[dict[str, Any]], costs: Costs, event_gap_minutes: float = EVENT_GAP_MINUTES) -> list[CycleStats]:
    by_sym: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_sym.setdefault(r["symbol"], []).append(r)
    out: list[CycleStats] = []
    for sym, rs in sorted(by_sym.items()):
        rs.sort(key=lambda r: r["ts"])
        times = [datetime.fromisoformat(r["ts"]) for r in rs]
        sizes = sorted({k for r in rs for k in r["sizes"]}, key=float)
        for size in sizes:
            for cycle in ("buy_redeem", "mint_sell"):
                st = CycleStats(sym, size, cycle)
                prev_pos_t: datetime | None = None
                event_start: datetime | None = None
                for i, r in enumerate(rs):
                    cell = r["sizes"].get(size) or {}
                    st.readings += 1
                    if r.get("quote"):
                        st.with_quote += 1
                    reg = r.get("session") == "regular"
                    if reg:
                        st.in_regular += 1
                    net = cell.get(f"net_{cycle}")
                    if net is None or net <= 0:
                        if event_start is not None and prev_pos_t is not None:
                            st.event_minutes.append((prev_pos_t - event_start).total_seconds() / 60)
                        event_start = None
                        continue
                    st.positive += 1
                    if reg:
                        st.positive_regular += 1
                    st.net_when_positive.append(net)
                    st.capturable_when_positive.append(cell.get(f"capturable_{cycle}") or 0.0)
                    st.lockup_hours.append(r.get("lockup_hours") or 0.0)
                    st.best = net if st.best is None else max(st.best, net)
                    t = times[i]
                    if prev_pos_t is None or (t - prev_pos_t).total_seconds() > event_gap_minutes * 60:
                        st.events += 1
                        event_start = t
                        # exit at the lock-up horizon: the first later reading at or past it
                        horizon = t + timedelta(hours=r.get("lockup_hours") or 0.0)
                        exit_row = next((rs[j] for j in range(i + 1, len(rs)) if times[j] >= horizon), None)
                        if exit_row is None:
                            st.exits_missing += 1
                        else:
                            en = exit_net(r, exit_row, size, cycle, costs)
                            if en is None:
                                st.exits_missing += 1
                            else:
                                st.exit_nets.append(en)
                                st.worst_exit = en if st.worst_exit is None else min(st.worst_exit, en)
                    prev_pos_t = t
                if event_start is not None and prev_pos_t is not None:
                    st.event_minutes.append((prev_pos_t - event_start).total_seconds() / 60)
                out.append(st)
    return out


def render_report(stats: list[CycleStats], rows: list[dict[str, Any]], pools: list[dict[str, Any]] | None = None) -> str:
    lines = []
    n = len(rows)
    syms = sorted({r["symbol"] for r in rows})
    with_q = sum(1 for r in rows if r.get("quote"))
    first = min((r["ts"] for r in rows), default="-")
    last = max((r["ts"] for r in rows), default="-")
    feeds = sorted({r["quote"]["feed"] for r in rows if r.get("quote")})
    lines.append(f"dinari paper study: {n} readings of {', '.join(syms) or 'nothing'} from {first} to {last}; {with_q} with an exchange quote ({', '.join(feeds) or 'none: no key, deviation not computed'})")
    sessions = {}
    for r in rows:
        sessions[r["session"]] = sessions.get(r["session"], 0) + 1
    lines.append("readings by session: " + ", ".join(f"{k} {v}" for k, v in sorted(sessions.items())))
    devs = [r["book_vs_quote_pct"] for r in rows if r.get("book_vs_quote_pct") is not None]
    if devs:
        lines.append(f"book mid vs quote mid: median {statistics.median(devs):+.3f}%, min {min(devs):+.3f}%, max {max(devs):+.3f}% over {len(devs)} readings")
    dn = [r["dinari"] for r in rows if r.get("dinari")]
    if dn:
        lines.append(f"dinari api readings: {len(dn)} (bid/ask/price recorded)")
    lines.append("")
    lines.append(f"{'symbol':6} {'size':>5} {'cycle':11} {'read':>5} {'quote':>5} {'reg':>4} {'pos':>4} {'pos reg':>7} {'events':>6} {'min/ev':>6} {'net med':>8} {'net max':>8} {'capt med':>9} {'capt max':>9} {'lockup h':>8} {'exit med':>8} {'exit worst':>10} {'no exit':>7}")
    for s in stats:
        d = s.to_dict()
        lines.append(f"{s.symbol:6} {s.size:>5} {s.cycle:11} {s.readings:5d} {s.with_quote:5d} {s.in_regular:4d} {s.positive:4d} {s.positive_regular:7d} {s.events:6d} {_fmt(d['event_minutes_median'], 1):>6} {_fmt(d['net_when_positive_median']):>8} {_fmt(d['net_when_positive_max']):>8} {_fmt(d['capturable_when_positive_median'], 0):>9} {_fmt(d['capturable_when_positive_max'], 0):>9} {_fmt(d['lockup_hours_median'], 1):>8} {_fmt(d['exit_nets_median']):>8} {_fmt(s.worst_exit):>10} {s.exits_missing:7d}")
    lines.append("")
    lines.append("net = dollars after the book's taker fee, Dinari's flat and percentage fee, gas at the reading's HyperEVM price, with Dinari's leg at the exchange bid (buy_redeem) or ask (mint_sell); capt = dollars the book absorbs before the cycle stops paying; exit = the same cycle with its Dinari leg read lockup hours later (session calendar plus the docs' 30-minute fill)")
    if pools is not None:
        lines.append(f"dexscreener pools for the 24/7 dShares on {', '.join(DEX_CHAINS)}: {len(pools)}" + ("" if not pools else "; " + "; ".join(f"{p['symbol']} {p['chain']} {p['dex']} {p['pool']} liq ${p['liquidity_usd']} v24 ${p['volume_24h_usd']}" for p in pools)))
    return "\n".join(lines)


def _fmt(v: float | None, nd: int = 2) -> str:
    return "-" if v is None else f"{v:.{nd}f}"


def _f(x: Any) -> float | None:
    try:
        return float(x) if x is not None and x != "" else None
    except (TypeError, ValueError):
        return None


def _r(x: float | None, nd: int = 4) -> float | None:
    return None if x is None else round(x, nd)
