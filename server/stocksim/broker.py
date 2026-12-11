"""Paper broker: executes orders against live quotes and manages pending
limit/stop orders and margin calls for every portfolio."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import Any

from . import events
from .accounting import account_snapshot, apply_fill, margin_call_needed, round_qty
from .errors import NotFound, TradeError
from .fmt import num
from .market_data import get_quote, get_quotes
from .orders import is_triggered, parse_order
from .store import db, new_id, now_ms

log = logging.getLogger(__name__)
MAX_TRANSACTIONS = 5000
MAX_EQUITY_POINTS = 5000

Quotes = Mapping[str, Mapping[str, Any]]


def _prices(quotes: Quotes) -> dict[str, float]:
    return {s: q["price"] for s, q in quotes.items()}


def record_fill(
    portfolio: dict[str, Any],
    *,
    symbol: str,
    side: str,
    qty: float,
    price: float,
    prices: Mapping[str, float] | None,
    order_type: str,
    source: str,  # manual | bot | system
    bot_id: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    fill = apply_fill(
        portfolio, symbol=symbol, side=side, qty=qty, price=price, prices=prices,
        commission=portfolio.get("commission") or 0,
    )
    tx = {
        "id": new_id(), "time": now_ms(), "symbol": symbol, "side": side, "qty": qty, "price": price,
        "total": fill.gross, "commission": fill.commission, "realizedPnl": fill.realized_pnl,
        "orderType": order_type, "source": source, "botId": bot_id, "reason": reason,
    }
    portfolio["transactions"].insert(0, tx)
    del portfolio["transactions"][MAX_TRANSACTIONS:]
    db.save()
    events.emit("portfolio", portfolio["id"])
    return tx


async def _short_prices(portfolio: dict[str, Any]) -> dict[str, float]:
    """Live prices of the portfolio's short positions, needed to compute buying power."""
    shorts = [s for s, pos in portfolio["positions"].items() if pos["qty"] < 0]
    return _prices(await get_quotes(shorts)) if shorts else {}


async def place_order(
    portfolio_id: str,
    raw: Mapping[str, Any],
    *,
    source: str = "manual",
    bot_id: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    portfolio = db.find_portfolio(portfolio_id)
    order = parse_order(raw)
    symbol = order["symbol"]
    quote = await get_quote(symbol)  # also confirms the symbol exists

    if "dollars" in order:
        ref_price = order.get("limitPrice") or order.get("stopPrice") or quote["price"]
        order["qty"] = round_qty(order["dollars"] / ref_price)
        if not order["qty"] > 0:
            raise TradeError("Dollar amount is too small for one share fraction")

    held = portfolio["positions"].get(symbol, {}).get("qty", 0)
    side, qty = order["side"], order["qty"]
    if side == "sell" and qty > max(held, 0) + 1e-9:
        raise TradeError(f"You only own {num(max(held, 0))} {symbol}. To bet against a stock, use Short.")
    if side == "cover" and qty > max(-held, 0) + 1e-9:
        raise TradeError(f"You are only short {num(max(-held, 0))} {symbol}")
    if side == "buy" and held < 0:
        raise TradeError(f"You are short {symbol}; use Cover to buy it back")
    if side == "short" and held > 0:
        raise TradeError(f"You own {symbol}; sell it before shorting")

    if order["type"] == "market":
        tx = record_fill(
            portfolio, symbol=symbol, side=side, qty=qty, price=quote["price"],
            prices=await _short_prices(portfolio), order_type="market", source=source, bot_id=bot_id,
            reason=reason or (None if quote["marketOpen"] else "Market closed: filled at last price"),
        )
        return {"status": "filled", "transaction": tx}

    pending = {
        "id": new_id(), "symbol": symbol, "side": side, "type": order["type"], "qty": qty,
        "status": "open", "createdAt": now_ms(),
    }
    for key in ("limitPrice", "stopPrice"):
        if key in order:
            pending[key] = order[key]
    portfolio["orders"].insert(0, pending)
    db.save()
    events.emit("portfolio", portfolio["id"])
    await evaluate_pending_orders({symbol: quote})  # it may already be marketable
    return {"status": pending["status"], "order": pending}


def cancel_order(portfolio_id: str, order_id: str) -> dict[str, Any]:
    portfolio = db.find_portfolio(portfolio_id)
    order = next((o for o in portfolio["orders"] if o["id"] == order_id), None)
    if order is None:
        raise NotFound("Order not found")
    if order["status"] != "open":
        raise TradeError(f"Order is already {order['status']}")
    order["status"] = "cancelled"
    order["closedAt"] = now_ms()
    db.save()
    events.emit("portfolio", portfolio["id"])
    return order


async def evaluate_pending_orders(quotes: Quotes) -> None:
    """Fill any open limit/stop orders whose trigger condition is met by the given quotes."""
    prices = _prices(quotes)
    for portfolio in db.portfolios:
        for order in portfolio["orders"]:
            quote = quotes.get(order["symbol"])
            if order["status"] != "open" or not quote or not is_triggered(order, quote["price"]):
                continue
            try:
                tx = record_fill(
                    portfolio, symbol=order["symbol"], side=order["side"], qty=order["qty"],
                    price=quote["price"], prices=prices, order_type=order["type"], source="manual",
                )
                order.update(status="filled", filledPrice=quote["price"], transactionId=tx["id"])
            except TradeError as err:
                order.update(status="rejected", rejectReason=err.message)
            order["closedAt"] = now_ms()
            db.save()
            events.emit("portfolio", portfolio["id"])


def open_order_symbols() -> set[str]:
    return {o["symbol"] for p in db.portfolios for o in p["orders"] if o["status"] == "open"}


def held_symbols() -> set[str]:
    return {s for p in db.portfolios for s in p["positions"]}


def short_symbols() -> set[str]:
    return {s for p in db.portfolios for s, pos in p["positions"].items() if pos["qty"] < 0}


def check_margin_calls(quotes: Quotes) -> None:
    """Force-cover every short in a portfolio whose equity fell below the maintenance requirement."""
    prices = _prices(quotes)
    for portfolio in db.portfolios:
        if not margin_call_needed(portfolio, prices):
            continue
        for symbol, pos in list(portfolio["positions"].items()):
            if pos["qty"] >= 0 or not prices.get(symbol):
                continue
            try:
                record_fill(
                    portfolio, symbol=symbol, side="cover", qty=-pos["qty"], price=prices[symbol], prices=prices,
                    order_type="market", source="system",
                    reason="Margin call: equity fell below 30% of short positions",
                )
            except TradeError as err:
                log.warning("Margin call cover failed for %s: %s", symbol, err.message)


async def value_portfolio(portfolio: dict[str, Any]) -> dict[str, Any]:
    """Portfolio summary enriched with live prices (falls back to cost when a quote is missing)."""
    quotes = await get_quotes(portfolio["positions"].keys())
    positions = []
    for symbol, pos in portfolio["positions"].items():
        q = quotes.get(symbol)
        price = q["price"] if q else pos["avgCost"]
        value, cost = pos["qty"] * price, pos["qty"] * pos["avgCost"]
        positions.append({
            "symbol": symbol,
            "name": q["name"] if q else symbol,
            "side": "short" if pos["qty"] < 0 else "long",
            "qty": pos["qty"],
            "avgCost": pos["avgCost"],
            "price": price,
            "value": value,
            "cost": cost,
            "unrealizedPnl": value - cost,
            "unrealizedPnlPct": (value - cost) / cost * 100 if cost else 0,
            "dayChange": pos["qty"] * q["change"] if q else 0,
            "dayChangePercent": q["changePercent"] if q else 0,
            "stale": q is None,
        })
    snap = account_snapshot(portfolio, {p["symbol"]: p["price"] for p in positions})
    positions.sort(key=lambda p: abs(p["value"]), reverse=True)
    return {
        "id": portfolio["id"],
        "name": portfolio["name"],
        "startingCash": portfolio["startingCash"],
        "commission": portfolio.get("commission") or 0,
        "cash": portfolio["cash"],
        "realizedPnl": portfolio.get("realizedPnl") or 0,
        "createdAt": portfolio["createdAt"],
        "totalValue": snap.equity,
        "longValue": snap.long_value,
        "shortValue": snap.short_value,
        "buyingPower": snap.buying_power,
        "totalPnl": snap.equity - portfolio["startingCash"],
        "totalPnlPct": (snap.equity / portfolio["startingCash"] - 1) * 100,
        "dayChange": sum(p["dayChange"] for p in positions),
        "positions": positions,
    }


async def snapshot_equity() -> None:
    """Record each portfolio's total value for the equity chart."""
    for portfolio in db.portfolios:
        try:
            summary = await value_portfolio(portfolio)
        except Exception as err:  # noqa: BLE001 - one portfolio failing shouldn't stop the rest
            log.warning("Equity snapshot failed for %s: %s", portfolio["name"], err)
            continue
        history = portfolio["equityHistory"]
        point = {"time": int(time.time()), "value": round(summary["totalValue"], 2)}
        if history and history[-1]["time"] == point["time"]:
            history[-1] = point
        else:
            history.append(point)
        del history[:-MAX_EQUITY_POINTS]
    db.save()
