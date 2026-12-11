"""Live market data from Yahoo Finance's public chart/search endpoints (no API key).

Responses are cached briefly so many browser tabs and bots don't hammer the
upstream API. Concurrent requests for the same key share one in-flight fetch.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, TypeVar
from urllib.parse import quote

import httpx

from .errors import BadRequest, MarketDataError, NotFound
from .symbols import SCREENERS, normalize_symbol

__all__ = [
    "OFFLINE_MESSAGE", "HISTORY_PRESETS", "SCREENERS", "normalize_symbol", "is_market_open",
    "get_quote", "get_quotes", "get_history", "search", "get_screener", "close",
]

BASE = "https://query1.finance.yahoo.com"
HEADERS = {"User-Agent": "Mozilla/5.0 (StockSimulator)"}
QUOTE_TTL = 10.0
OFFLINE_MESSAGE = "Cannot perform this action because there is no internet connection."
TIMEOUT_MESSAGE = (
    "The market data service took too long to respond. Check your internet connection and try again."
)

T = TypeVar("T")
_cache: dict[str, tuple[float, asyncio.Task]] = {}
_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=BASE, headers=HEADERS, timeout=10.0)
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def clear_cache() -> None:
    _cache.clear()


async def _cached(key: str, ttl: float, fetch: Callable[[], Awaitable[T]]) -> T:
    now = time.monotonic()
    hit = _cache.get(key)
    if hit is None or hit[0] <= now:
        if len(_cache) > 2000:  # drop expired entries now and then
            for k in [k for k, (expires, _) in _cache.items() if expires <= now]:
                del _cache[k]
        task = asyncio.ensure_future(fetch())

        def forget_failures(t: asyncio.Task, key: str = key) -> None:
            # Errors aren't cached: the next caller retries. Reading the exception
            # also stops asyncio warning about it if every waiter was cancelled.
            if t.cancelled() or t.exception() is not None:
                if _cache.get(key, (0, None))[1] is t:
                    del _cache[key]

        task.add_done_callback(forget_failures)
        hit = (now + ttl, task)
        _cache[key] = hit
    # shield: one caller disconnecting must not cancel a fetch others are waiting on.
    return await asyncio.shield(hit[1])


async def _fetch_json(path: str, params: dict[str, Any]) -> Any:
    try:
        res = await _http().get(path, params=params)
    except httpx.TimeoutException:
        raise MarketDataError(TIMEOUT_MESSAGE, 503) from None
    except httpx.TransportError:
        # No answer at all: no network, DNS failure, connection refused...
        raise MarketDataError(OFFLINE_MESSAGE, 503) from None
    if res.status_code == 404:
        raise NotFound("Unknown symbol")
    if not res.is_success:
        raise MarketDataError(f"Market data provider returned {res.status_code}")
    return res.json()


async def _fetch_chart(symbol: str, range_: str, interval: str) -> dict[str, Any]:
    data = await _fetch_json(
        f"/v8/finance/chart/{quote(symbol, safe='')}",
        {"range": range_, "interval": interval, "includePrePost": "false"},
    )
    chart = (data or {}).get("chart") or {}
    result = (chart.get("result") or [None])[0]
    if not result:
        raise NotFound((chart.get("error") or {}).get("description") or "No data for symbol")
    return result


def _to_candles(result: dict[str, Any]) -> list[dict[str, Any]]:
    timestamps = result.get("timestamp") or []
    q = ((result.get("indicators") or {}).get("quote") or [{}])[0]

    def col(name: str) -> list:
        return q.get(name) or [None] * len(timestamps)

    opens, highs, lows, closes, volumes = col("open"), col("high"), col("low"), col("close"), col("volume")
    candles = []
    for i, t in enumerate(timestamps):
        close_ = closes[i]
        if close_ is None:
            continue  # Yahoo pads gaps with nulls
        candles.append({
            "time": t,
            "open": opens[i] if opens[i] is not None else close_,
            "high": highs[i] if highs[i] is not None else close_,
            "low": lows[i] if lows[i] is not None else close_,
            "close": close_,
            "volume": volumes[i] or 0,
        })
    return candles


def is_market_open(meta: dict[str, Any] | None, now: float | None = None) -> bool:
    # Dev/testing switch: treat markets as always open so bots can trade at the last price.
    if os.environ.get("FORCE_MARKET_OPEN") == "1":
        return True
    regular = ((meta or {}).get("currentTradingPeriod") or {}).get("regular")
    now = time.time() if now is None else now
    return bool(regular and regular["start"] <= now < regular["end"])


async def get_quote(symbol: str) -> dict[str, Any]:
    sym = normalize_symbol(symbol)

    async def fetch() -> dict[str, Any]:
        meta = (await _fetch_chart(sym, "1d", "2m"))["meta"]
        price = meta.get("regularMarketPrice")
        if price is None:
            raise NotFound(f"No price available for {sym}")
        previous = meta.get("previousClose") or meta.get("chartPreviousClose") or price
        change = price - previous
        return {
            "symbol": meta.get("symbol") or sym,
            "name": meta.get("longName") or meta.get("shortName") or sym,
            "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
            "currency": meta.get("currency") or "USD",
            "type": meta.get("instrumentType"),
            "price": price,
            "previousClose": previous,
            "change": change,
            "changePercent": change / previous * 100 if previous else 0,
            "dayHigh": meta.get("regularMarketDayHigh"),
            "dayLow": meta.get("regularMarketDayLow"),
            "volume": meta.get("regularMarketVolume"),
            "fiftyTwoWeekHigh": meta.get("fiftyTwoWeekHigh"),
            "fiftyTwoWeekLow": meta.get("fiftyTwoWeekLow"),
            "marketTime": meta.get("regularMarketTime"),
            "marketOpen": is_market_open(meta),
            "fetchedAt": int(time.time() * 1000),
        }

    return await _cached(f"quote:{sym}", QUOTE_TTL, fetch)


async def get_quotes(symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Quotes for every symbol that could be fetched; failures are left out."""
    unique = list(dict.fromkeys(normalize_symbol(s) for s in symbols))
    results = await asyncio.gather(*(get_quote(s) for s in unique), return_exceptions=True)
    return {s: r for s, r in zip(unique, results, strict=True) if isinstance(r, dict)}


# Valid Yahoo range/interval combinations used by the chart.
HISTORY_PRESETS: dict[str, dict[str, str]] = {
    "1d": {"range": "1d", "interval": "2m"},
    "5d": {"range": "5d", "interval": "15m"},
    "1mo": {"range": "1mo", "interval": "1h"},
    "6mo": {"range": "6mo", "interval": "1d"},
    "1y": {"range": "1y", "interval": "1d"},
    "5y": {"range": "5y", "interval": "1wk"},
}
VALID_RANGES = {"1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"}
VALID_INTERVALS = {"1m", "2m", "5m", "15m", "30m", "60m", "1h", "1d", "1wk", "1mo"}


async def get_history(symbol: str, range_: str = "1y", interval: str = "1d") -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    if range_ not in VALID_RANGES:
        raise BadRequest(f'Invalid range "{range_}"')
    if interval not in VALID_INTERVALS:
        raise BadRequest(f'Invalid interval "{interval}"')
    intraday = bool(re.search(r"[mh]$", interval))

    async def fetch() -> dict[str, Any]:
        result = await _fetch_chart(sym, range_, interval)
        return {"symbol": sym, "range": range_, "interval": interval, "candles": _to_candles(result)}

    return await _cached(f"hist:{sym}:{range_}:{interval}", 30.0 if intraday else 600.0, fetch)


async def search(query: str | None) -> list[dict[str, Any]]:
    q = (query or "").strip()
    if not q:
        return []

    async def fetch() -> list[dict[str, Any]]:
        data = await _fetch_json("/v1/finance/search", {"q": q, "quotesCount": 10, "newsCount": 0})
        return [
            {
                "symbol": r["symbol"],
                "name": r.get("longname") or r.get("shortname") or r["symbol"],
                "exchange": r.get("exchDisp"),
                "type": r.get("typeDisp"),
            }
            for r in data.get("quotes") or []
            if r.get("quoteType") in ("EQUITY", "ETF", "INDEX", "MUTUALFUND")
        ]

    return await _cached(f"search:{q.lower()}", 300.0, fetch)


async def get_screener(screener_id: str, count: int = 25) -> list[dict[str, Any]]:
    """Today's members of a predefined screener, with the fundamentals Yahoo reports."""
    if screener_id not in SCREENERS:
        raise BadRequest(f'Unknown screener "{screener_id}"')

    async def fetch() -> list[dict[str, Any]]:
        data = await _fetch_json(
            "/v1/finance/screener/predefined/saved", {"scrIds": screener_id, "count": count}
        )
        quotes = ((((data or {}).get("finance") or {}).get("result") or [{}])[0] or {}).get("quotes") or []
        return [
            {
                "symbol": q["symbol"],
                "name": q.get("longName") or q.get("shortName") or q["symbol"],
                "fundamentals": {
                    "marketCap": q.get("marketCap"),
                    "pe": q.get("trailingPE"),
                    "dividendYield": q.get("dividendYield"),
                },
            }
            for q in quotes
            if q.get("quoteType") in ("EQUITY", "ETF")
        ]

    return await _cached(f"screener:{screener_id}:{count}", 300.0, fetch)
