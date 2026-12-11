"""Pure portfolio bookkeeping, shared by the live broker and the backtester.

Positions use signed quantities: ``qty > 0`` is long, ``qty < 0`` is short.
Short sales credit the proceeds to cash, but follow Reg-T style margin rules:

* initial margin: the proceeds plus 50% of the short's value are locked up,
  so buying power = cash - 1.5 x (market value of shorts);
* maintenance: if equity falls below 30% of the shorts' value, they are
  force-covered (a margin call).

A portfolio here is any dict with ``cash``, ``positions`` ({symbol: {qty, avgCost}})
and ``realizedPnl``. Keys are camelCase because the same dicts are stored and
sent to the browser as JSON.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .errors import TradeError
from .fmt import fixed, num

Side = Literal["buy", "sell", "short", "cover"]
Portfolio = dict[str, Any]
Prices = Mapping[str, float]

SHORT_MARGIN = 0.5  # extra collateral required on top of the short proceeds
SHORT_MAINTENANCE = 0.3


def round_qty(q: float) -> float:
    """Truncate to 4 decimal places (fractional shares). Never rounds up."""
    return math.floor(q * 1e4 + 1e-6) / 1e4


def round_money(m: float) -> float:
    """Round to cents, halves away from zero like a cash register (not banker's rounding)."""
    return math.copysign(math.floor(abs(m) * 100 + 0.5) / 100, m)


def new_portfolio_state(starting_cash: float) -> Portfolio:
    return {"cash": starting_cash, "positions": {}, "realizedPnl": 0.0}


@dataclass(frozen=True)
class AccountSnapshot:
    cash: float
    long_value: float
    short_value: float
    equity: float
    buying_power: float


def _price_of(portfolio: Portfolio, prices: Prices | None, symbol: str) -> float:
    if prices and prices.get(symbol) is not None:
        return prices[symbol]
    return portfolio["positions"].get(symbol, {}).get("avgCost", 0.0)


def account_snapshot(portfolio: Portfolio, prices: Prices | None = None) -> AccountSnapshot:
    """Value the account. Positions without a price in `prices` are valued at cost."""
    long_value = short_value = 0.0
    for symbol, pos in portfolio["positions"].items():
        value = pos["qty"] * _price_of(portfolio, prices, symbol)
        if value >= 0:
            long_value += value
        else:
            short_value -= value
    cash = portfolio["cash"]
    return AccountSnapshot(
        cash=cash,
        long_value=long_value,
        short_value=short_value,
        equity=cash + long_value - short_value,
        buying_power=cash - (1 + SHORT_MARGIN) * short_value,
    )


def margin_call_needed(portfolio: Portfolio, prices: Prices) -> bool:
    snap = account_snapshot(portfolio, prices)
    return snap.short_value > 0 and snap.equity < SHORT_MAINTENANCE * snap.short_value


@dataclass(frozen=True)
class Fill:
    gross: float
    commission: float
    realized_pnl: float


def apply_fill(
    portfolio: Portfolio,
    *,
    symbol: str,
    side: Side,
    qty: float,
    price: float,
    commission: float = 0.0,
    prices: Prices | None = None,
) -> Fill:
    """Mutate `portfolio` to reflect a fill, or raise TradeError if it isn't allowed.

    `prices` values the account's other positions for the buying-power check
    (they default to average cost).
    """
    if not qty > 0:
        raise TradeError("Quantity must be greater than zero")
    if not price > 0:
        raise TradeError("Invalid price")

    positions = portfolio["positions"]
    pos = dict(positions.get(symbol) or {"qty": 0.0, "avgCost": 0.0})
    gross = round_money(qty * price)
    realized = 0.0

    if side in ("buy", "short"):
        if side == "buy" and pos["qty"] < 0:
            raise TradeError(f"You are short {symbol}; cover the short before buying")
        if side == "short" and pos["qty"] > 0:
            raise TradeError(f"You own {symbol}; sell it before shorting")
        buying_power = account_snapshot(portfolio, {**(prices or {}), symbol: price}).buying_power
        available = f"${fixed(max(0.0, buying_power), 2)}"
        if side == "buy" and gross + commission > buying_power + 1e-6:
            raise TradeError(f"Insufficient buying power: need ${fixed(gross + commission, 2)}, have {available}")
        if side == "short" and SHORT_MARGIN * gross + commission > buying_power + 1e-6:
            need = fixed(SHORT_MARGIN * gross + commission, 2)
            raise TradeError(f"Insufficient buying power to short: need ${need} margin, have {available}")
        held = abs(pos["qty"])
        pos["avgCost"] = (held * pos["avgCost"] + gross) / (held + qty)
        pos["qty"] = round_qty(pos["qty"] + qty) if side == "buy" else -round_qty(held + qty)
        positions[symbol] = pos
        portfolio["cash"] = round_money(portfolio["cash"] + (-gross if side == "buy" else gross) - commission)

    elif side in ("sell", "cover"):
        is_sell = side == "sell"
        held = max(pos["qty"], 0) if is_sell else max(-pos["qty"], 0)
        if held == 0:
            raise TradeError(
                f"No {symbol} shares to sell (use Short to sell shares you don't own)"
                if is_sell
                else f"No short position in {symbol} to cover"
            )
        if qty > held + 1e-9:
            raise TradeError(f"Cannot {side} {num(qty)} {symbol}: position is only {num(held)} shares")
        per_share = price - pos["avgCost"] if is_sell else pos["avgCost"] - price
        realized = round_money(per_share * qty - commission)
        remaining = round_qty(held - qty)
        if remaining <= 0:
            positions.pop(symbol, None)
        else:
            positions[symbol] = {**pos, "qty": remaining if is_sell else -remaining}
        portfolio["cash"] = round_money(portfolio["cash"] + (gross if is_sell else -gross) - commission)
        portfolio["realizedPnl"] = round_money(portfolio.get("realizedPnl", 0.0) + realized)

    else:
        raise TradeError(f'Invalid side "{side}"')

    return Fill(gross=gross, commission=commission, realized_pnl=realized)
