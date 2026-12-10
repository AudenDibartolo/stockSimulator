"""Runs rule-based bots against live data. On every tick a bot:

1. works out which stocks to look at (its universe, plus anything it holds),
2. loads live prices and history for each one,
3. evaluates its filters and rules (rules/engine.py),
4. places market orders for any rule that fires while the market is open.

The same scan powers the "preview" dry run in the bot builder.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any, TypeVar

from . import events
from .accounting import account_snapshot, round_qty
from .broker import place_order
from .errors import AppError
from .fmt import fixed, num
from .market_data import get_history, get_quote, get_quotes, get_screener
from .rules.engine import Account, evaluate_symbol
from .rules.intervals import BOT_INTERVALS
from .rules.templates import legacy_bot_to_config
from .rules.validate import MAX_UNIVERSE, validate_bot_config
from .store import db, new_id, now_ms

log = logging.getLogger(__name__)
MAX_LOG = 300
FETCH_CONCURRENCY = 6

T = TypeVar("T")
R = TypeVar("R")


def empty_bot_state() -> dict[str, Any]:
    # positions: symbol -> {qty, avgCost, openedAt}; lastTrade / fired: when it last traded / each rule fired
    return {"positions": {}, "lastTrade": {}, "fired": {}, "tradeCount": 0, "realizedPnl": 0}


def log_bot(bot: dict[str, Any], message: str, level: str = "info") -> None:
    bot["log"].insert(0, {"id": new_id(), "time": now_ms(), "level": level, "message": message})
    del bot["log"][MAX_LOG:]
    db.save()
    events.emit("bot", bot["id"])


async def map_limited(items: Sequence[T], limit: int, fn: Callable[[T], Awaitable[R]]) -> list[R]:
    """Like asyncio.gather over fn(item), but with at most `limit` calls in flight. Keeps order."""
    semaphore = asyncio.Semaphore(limit)

    async def run(item: T) -> R:
        async with semaphore:
            return await fn(item)

    return list(await asyncio.gather(*(run(i) for i in items)))


async def resolve_universe(
    universe: dict[str, Any], portfolio: dict[str, Any], bot_positions: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Which stocks to evaluate: the configured source, plus every stock the bot currently
    holds (so its exit rules keep running even after a stock drops off a screener)."""
    source = universe["source"]
    if source == "list":
        entries = [{"symbol": s} for s in universe["symbols"]]
    elif source == "watchlist":
        entries = [{"symbol": s} for s in db.watchlist]
    elif source == "holdings":
        entries = [{"symbol": s} for s in portfolio["positions"]]
    else:
        entries = [dict(e) for e in await get_screener(universe["screener"], universe["count"])]
    entries = entries[:MAX_UNIVERSE]
    seen = {e["symbol"] for e in entries}
    for symbol, pos in (bot_positions or {}).items():
        if pos["qty"] != 0 and symbol not in seen:
            entries.append({"symbol": symbol, "heldOnly": True})
    return entries


async def load_symbol(symbol: str, interval: str) -> dict[str, Any]:
    """Live quote plus history, with the in-progress bar marked to the live price."""
    cfg = BOT_INTERVALS[interval]
    quote, history = await asyncio.gather(get_quote(symbol), get_history(symbol, cfg.history_range, interval))
    candles = list(history["candles"])  # the cached list is shared: copy before changing it
    if len(candles) < 2:
        raise AppError("Not enough price history", 404)
    last = candles[-1]
    if quote["marketOpen"] and last["time"] + cfg.seconds > time.time():
        candles[-1] = {
            **last,
            "close": quote["price"],
            "high": max(last["high"], quote["price"]),
            "low": min(last["low"], quote["price"]),
        }
    return {"quote": quote, "candles": candles}


def _account_for(portfolio: dict[str, Any], prices: dict[str, float], state: dict[str, Any]) -> Account:
    snap = account_snapshot(portfolio, prices)
    open_positions = sum(1 for p in state["positions"].values() if p["qty"] != 0)
    return Account(equity=snap.equity, buying_power=snap.buying_power, open_positions=open_positions)


async def _execute(
    bot: dict[str, Any], portfolio: dict[str, Any], symbol: str, intent: dict[str, Any], bar_time: int
) -> dict[str, Any] | None:
    state = bot["state"]
    held = portfolio["positions"].get(symbol, {}).get("qty", 0)
    side, qty = intent["side"], intent["qty"]
    # Never close more than the portfolio still has (the user may have traded it by hand).
    if side == "sell":
        qty = round_qty(min(qty, max(held, 0)))
    elif side == "cover":
        qty = round_qty(min(qty, max(-held, 0)))
    if not qty > 0:
        state["positions"].pop(symbol, None)
        log_bot(bot, f"{symbol}: wanted to {side} but the portfolio no longer has that position; "
                     "bot position reset", "warn")
        return None

    result = await place_order(
        portfolio["id"], {"symbol": symbol, "side": side, "qty": qty, "type": "market"},
        source="bot", bot_id=bot["id"], reason=f"{bot['name']}: {intent['reason']}",
    )
    tx = result["transaction"]

    pos = state["positions"].get(symbol) or {"qty": 0, "avgCost": 0, "openedAt": None}
    abs_qty = abs(pos["qty"])
    if side in ("buy", "short"):
        pos["avgCost"] = (abs_qty * pos["avgCost"] + qty * tx["price"]) / (abs_qty + qty)
        pos["qty"] = round_qty(pos["qty"] + qty) if side == "buy" else -round_qty(abs_qty + qty)
        pos["openedAt"] = pos.get("openedAt") or bar_time
        state["positions"][symbol] = pos
    else:
        remaining = round_qty(abs_qty - qty)
        if remaining <= 0:
            state["positions"].pop(symbol, None)
        else:
            state["positions"][symbol] = {**pos, "qty": remaining if pos["qty"] > 0 else -remaining}
    state["lastTrade"][symbol] = bar_time
    if intent.get("ruleId"):
        state["fired"][symbol] = {**state["fired"].get(symbol, {}), intent["ruleId"]: bar_time}
    state["tradeCount"] += 1
    state["realizedPnl"] = round(state["realizedPnl"] + tx["realizedPnl"], 2)
    log_bot(bot, f"{side.upper()} {num(qty)} {symbol} @ ${fixed(tx['price'], 2)} — {intent['reason']}", "trade")
    return tx


def _sync_holdings(state: dict[str, Any], portfolio: dict[str, Any]) -> None:
    """Holdings bots manage every position in the portfolio, including ones opened by hand."""
    positions = state["positions"]
    for symbol, pos in portfolio["positions"].items():
        opened_at = positions.get(symbol, {}).get("openedAt")
        positions[symbol] = {"qty": pos["qty"], "avgCost": pos["avgCost"], "openedAt": opened_at}
    for symbol in [s for s in positions if s not in portfolio["positions"]]:
        del positions[symbol]


async def scan_bot(
    config: dict[str, Any],
    *,
    portfolio: dict[str, Any],
    bot: dict[str, Any] | None = None,
    dry_run: bool = True,
) -> list[dict[str, Any]]:
    """Evaluate every stock in a bot's universe. Places orders only when a bot is
    given and dry_run is False; otherwise it just reports what would happen."""
    state = bot["state"] if bot else empty_bot_state()
    cfg = BOT_INTERVALS[config["interval"]]
    if config["universe"]["source"] == "holdings":
        _sync_holdings(state, portfolio)
    universe = await resolve_universe(config["universe"], portfolio, state["positions"])

    async def load(entry: dict[str, Any]) -> dict[str, Any]:
        try:
            return {**entry, **await load_symbol(entry["symbol"], config["interval"])}
        except Exception as err:  # noqa: BLE001 - report per stock, keep scanning the rest
            return {**entry, "error": err.message if isinstance(err, AppError) else str(err)}

    loaded = await map_limited(universe, FETCH_CONCURRENCY, load)

    loaded_symbols = {item["symbol"] for item in loaded}
    others = [s for s in portfolio["positions"] if s not in loaded_symbols]
    prices = {s: q["price"] for s, q in (await get_quotes(others)).items()}
    prices.update({item["symbol"]: item["quote"]["price"] for item in loaded if "quote" in item})

    # Positions the bot holds go first so exits can free cash and slots for entries (stable sort).
    ordered = sorted(loaded, key=lambda item: item["symbol"] not in state["positions"])

    results = []
    for item in ordered:
        symbol = item["symbol"]
        if "error" in item:
            results.append({"symbol": symbol, "error": item["error"]})
            continue
        quote, candles = item["quote"], item["candles"]
        res = evaluate_symbol(
            config=config,
            symbol=symbol,
            candles=candles,
            fundamentals={**(item.get("fundamentals") or {}), "dayChangePct": quote["changePercent"]},
            position=state["positions"].get(symbol),
            last_trade_time=state["lastTrade"].get(symbol),
            fired_rules=state["fired"].get(symbol),
            account=_account_for(portfolio, prices, state),
            bars_per_year=cfg.bars_per_year,
            commission=portfolio.get("commission") or 0,
        )
        res.update(name=quote["name"], marketOpen=quote["marketOpen"], heldOnly=bool(item.get("heldOnly")))

        if res["intent"] and not dry_run and bot is not None:
            if not quote["marketOpen"]:
                res["blocked"] = "Market closed"
            else:
                try:
                    tx = await _execute(bot, portfolio, symbol, res["intent"], candles[-1]["time"])
                    res["executed"] = tx is not None
                except AppError as err:
                    res["blocked"] = err.message
                    log_bot(bot, f"{symbol}: order failed — {err.message}", "error")
        results.append(res)
    return results


async def tick_bot(bot: dict[str, Any]) -> None:
    portfolio = db.find_portfolio(bot["portfolioId"])
    results = await scan_bot(bot["config"], portfolio=portfolio, bot=bot, dry_run=False)
    n = len(results)
    bot["lastScan"] = {"time": now_ms(), "results": results}
    if any(r.get("marketOpen") for r in results):
        bot["status"] = f"Watching {n} stock{'' if n == 1 else 's'}"
    else:
        bot["status"] = "Market closed — waiting"
    db.save()
    events.emit("bot", bot["id"])


_tick_lock = asyncio.Lock()


async def tick_all_bots() -> None:
    if _tick_lock.locked():
        return  # the previous tick is still running
    async with _tick_lock:
        for bot in list(db.bots):
            if not bot["active"]:
                continue
            try:
                await tick_bot(bot)
                bot["lastError"] = None
            except Exception as err:  # noqa: BLE001 - a broken bot must not stop the others
                message = err.message if isinstance(err, AppError) else str(err)
                if not isinstance(err, AppError):
                    log.exception("Bot %s crashed", bot["id"])
                bot["status"] = f"Error: {message}"
                if bot.get("lastError") != message:
                    log_bot(bot, message, "error")
                bot["lastError"] = message


def create_bot(config: dict[str, Any], portfolio_id: str, template_id: str | None = None) -> dict[str, Any]:
    db.find_portfolio(portfolio_id)
    bot = {
        "id": new_id(),
        "name": config["name"] or f"Bot {len(db.bots) + 1}",
        "portfolioId": portfolio_id,
        "templateId": template_id,
        "config": config,
        "active": True,
        "status": "Starting",
        "state": empty_bot_state(),
        "log": [],
        "lastScan": None,
        "lastError": None,
        "createdAt": now_ms(),
    }
    db.bots.append(bot)
    log_bot(bot, "Bot created")
    return bot


def update_bot(bot: dict[str, Any], config: dict[str, Any]) -> None:
    bot["config"] = config
    bot["name"] = config["name"] or bot["name"]
    bot["lastScan"] = None
    log_bot(bot, "Bot settings updated")


def preview_copy(bot: dict[str, Any]) -> dict[str, Any]:
    """A bot whose state can be scanned without touching the real one."""
    return {**bot, "state": copy.deepcopy(bot["state"])}


def migrate_legacy_bots(bots: Iterable[dict[str, Any]] | None = None) -> None:
    """Convert bots saved by the earlier single-strategy version of the app.
    Bots that can't be converted are dropped (with a warning in the server log)."""
    broken = []
    for bot in bots if bots is not None else db.bots:
        if bot.get("config"):
            continue
        try:
            bot["config"] = validate_bot_config(legacy_bot_to_config(bot))
            old = bot.get("state") or {}
            bot["state"] = empty_bot_state()
            if old.get("qty", 0) > 0:
                bot["state"]["positions"][bot["symbol"]] = {
                    "qty": old["qty"], "avgCost": old.get("avgCost", 0), "openedAt": None,
                }
            for key in ("strategy", "symbol", "interval", "params"):
                bot.pop(key, None)
            bot.setdefault("log", [])
            log_bot(bot, "Converted to a rule-based bot")
        except AppError as err:
            log.warning("Dropping bot %s, which could not be converted: %s", bot["id"], err.message)
            broken.append(bot["id"])
    db.bots = [b for b in db.bots if b["id"] not in broken]
    db.save()
