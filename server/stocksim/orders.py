"""Order parsing and trigger rules (pure; the broker does the I/O)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from .accounting import round_qty
from .errors import TradeError
from .symbols import normalize_symbol

SIDES = ("buy", "sell", "short", "cover")
ORDER_TYPES = ("market", "limit", "stop")


def _number(value: Any) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return math.nan
    return n


def _given(value: Any) -> bool:
    return value is not None and value != ""


def parse_order(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an order ticket: {symbol, side, type?, qty | dollars, limitPrice?, stopPrice?}."""
    symbol = normalize_symbol(raw.get("symbol"))
    side = raw.get("side")
    kind = raw.get("type") or "market"
    if side not in SIDES:
        raise TradeError("Side must be buy, sell, short or cover")
    if kind not in ORDER_TYPES:
        raise TradeError("Type must be market, limit or stop")
    order: dict[str, Any] = {"symbol": symbol, "side": side, "type": kind}

    if _given(raw.get("qty")):
        qty = _number(raw["qty"])
        order["qty"] = round_qty(qty) if math.isfinite(qty) else math.nan
        if not order["qty"] > 0:
            raise TradeError("Quantity must be greater than zero")
    elif _given(raw.get("dollars")):
        order["dollars"] = _number(raw["dollars"])
        if not (math.isfinite(order["dollars"]) and order["dollars"] > 0):
            raise TradeError("Dollar amount must be greater than zero")
    else:
        raise TradeError("Enter a quantity or dollar amount")

    if kind == "limit":
        order["limitPrice"] = _number(raw.get("limitPrice"))
        if not (math.isfinite(order["limitPrice"]) and order["limitPrice"] > 0):
            raise TradeError("Limit price is required")
    if kind == "stop":
        order["stopPrice"] = _number(raw.get("stopPrice"))
        if not (math.isfinite(order["stopPrice"]) and order["stopPrice"] > 0):
            raise TradeError("Stop price is required")
    return order


def is_triggered(order: Mapping[str, Any], price: float) -> bool:
    """Whether a pending order should fill at `price`. Buy and cover both buy
    shares (want a low price); sell and short both sell them (want a high price)."""
    buying = order["side"] in ("buy", "cover")
    if order["type"] == "limit":
        return price <= order["limitPrice"] if buying else price >= order["limitPrice"]
    if order["type"] == "stop":
        return price >= order["stopPrice"] if buying else price <= order["stopPrice"]
    return False
