"""Evaluates a rule-based bot against one stock at one bar and decides what (if
anything) to do. Shared by live bots, the preview scan and the backtester.

Order of evaluation for each stock:

1. safety exits (stop-loss / take-profit) on an open position;
2. the universe filters, for stocks the bot doesn't hold yet;
3. the cooldown after the bot's last trade in this stock;
4. the rules, top to bottom; the first one whose conditions pass and that can
   be sized becomes the order ("intent"). Each rule fires at most once per bar.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..accounting import SHORT_MARGIN, round_qty
from ..fmt import fixed, num
from ..indicators import Candle, Indicators
from .metrics import (
    OPERATORS,
    EvalContext,
    Operand,
    bars_since_trade,
    evaluate_operand,
    format_value,
    operand_label,
    position_pnl_pct,
)

FLAT_POSITION = {"qty": 0, "avgCost": 0, "openedAt": None}


@dataclass(frozen=True)
class Account:
    equity: float
    buying_power: float
    open_positions: int


def _describe_operand(operand: Operand, value: float | None, unit_metric: str | None) -> str:
    if operand["type"] == "value":
        return format_value(unit_metric, operand["value"])
    return f"{operand_label(operand)}: {format_value(operand['metric'], value)}"


def evaluate_condition(cond: Mapping[str, Any], ctx: EvalContext, explain: bool = True) -> dict[str, Any]:
    """Returns {"pass", "text"}; with explain=False the (costly) text is left as None."""
    op = OPERATORS[cond["op"]]
    left, right = cond["left"], cond["right"]
    a = evaluate_operand(left, ctx, ctx.end)
    b = evaluate_operand(right, ctx, ctx.end)
    passed = False
    if a is not None and b is not None:
        if op.cross:
            a0 = evaluate_operand(left, ctx, ctx.end - 1)
            b0 = evaluate_operand(right, ctx, ctx.end - 1)
            if a0 is not None and b0 is not None:
                if cond["op"] == "crosses_above":
                    passed = a0 <= b0 and a > b
                else:
                    passed = a0 >= b0 and a < b
        else:
            passed = op.test(a, b)
    if not explain:
        return {"pass": passed, "text": None}
    unit_metric = left["metric"] if left["type"] == "metric" else right.get("metric")
    text = f"{_describe_operand(left, a, unit_metric)} {op.label} {_describe_operand(right, b, unit_metric)}"
    return {"pass": passed, "text": text}


def evaluate_group(group: Mapping[str, Any] | None, ctx: EvalContext, explain: bool = True) -> dict[str, Any]:
    """An empty group passes. Mode "all" needs every condition, "any" needs one."""
    results = [evaluate_condition(c, ctx, explain) for c in (group or {}).get("conditions", [])]
    if not results:
        passed = True
    elif group.get("mode") == "any":
        passed = any(r["pass"] for r in results)
    else:
        passed = all(r["pass"] for r in results)
    return {"pass": passed, "results": results}


def check_safety_exits(limits: Mapping[str, Any], position: Mapping[str, Any], price: float) -> dict | None:
    """Built-in stop-loss / take-profit, applied before any rule."""
    pnl = position_pnl_pct(position, price)
    if pnl is None:
        return None
    side = "sell" if position["qty"] > 0 else "cover"
    qty = abs(position["qty"])
    stop, target = limits.get("stopLossPct", 0), limits.get("takeProfitPct", 0)
    if stop > 0 and pnl <= -stop:
        return {"side": side, "qty": qty, "reason": f"Stop-loss: position {fixed(pnl, 2)}% (limit -{num(stop)}%)"}
    if target > 0 and pnl >= target:
        return {"side": side, "qty": qty, "reason": f"Take-profit: position +{fixed(pnl, 2)}% (target {num(target)}%)"}
    return None


def size_action(
    action: Mapping[str, Any],
    *,
    price: float,
    position: Mapping[str, Any],
    account: Account,
    limits: Mapping[str, Any],
    commission: float = 0.0,
) -> dict[str, Any]:
    """Turn an action into a share quantity ({"qty"}) or explain why it can't run ({"error"}).

    Respects position direction, the bot's limits and the account's buying power.
    """
    kind, sizing, amount = action["type"], action.get("sizing"), action.get("amount", 0)
    q = position["qty"]
    if kind == "buy" and q < 0:
        return {"error": "Bot is short this stock — cover first"}
    if kind == "short" and q > 0:
        return {"error": "Bot is long this stock — sell first"}
    if kind == "sell" and not q > 0:
        return {"error": "No long position to sell"}
    if kind == "cover" and not q < 0:
        return {"error": "No short position to cover"}

    if kind in ("sell", "cover"):
        held = abs(q)
        want = held if sizing == "all" else held * amount / 100 if sizing == "pct_position" else amount
        qty = round_qty(min(want, held))
        return {"qty": qty} if qty > 0 else {"error": "Order size rounds to zero shares"}

    if q == 0 and account.open_positions >= limits["maxPositions"]:
        return {"error": f"Already holding the maximum of {limits['maxPositions']} positions"}
    room = account.equity * limits["maxPositionPct"] / 100 - abs(q) * price
    if room <= 0:
        return {"error": f"Position already at the {num(limits['maxPositionPct'])}%-of-equity limit"}
    spendable = account.buying_power - commission
    affordable = spendable if kind == "buy" else spendable / SHORT_MARGIN
    if affordable <= 0:
        return {"error": "Not enough buying power"}
    cap_qty = min(room, affordable) / price

    if sizing == "shares":
        qty = amount
    elif sizing == "dollars":
        qty = amount / price
    elif sizing == "pct_cash":
        qty = max(0.0, account.buying_power) * amount / 100 / price
    else:  # pct_equity
        qty = account.equity * amount / 100 / price
    qty = round_qty(min(qty, cap_qty))
    return {"qty": qty} if qty > 0 else {"error": "Order size rounds to zero shares"}


def evaluate_symbol(
    *,
    config: Mapping[str, Any],
    symbol: str,
    candles: list[Candle],
    account: Account,
    bars_per_year: int,
    end: int | None = None,
    fundamentals: Mapping[str, Any] | None = None,
    position: Mapping[str, Any] | None = None,
    last_trade_time: int | None = None,
    fired_rules: Mapping[str, int] | None = None,
    commission: float = 0.0,
    indicators: Indicators | None = None,
    explain: bool = True,
) -> dict[str, Any]:
    """Evaluate one stock for one bot at bar `end` (default: the latest bar).

    Returns a breakdown of every filter and rule (shown in the preview UI) plus
    the order to place under "intent", if any. Pass a shared `indicators` when
    evaluating many bars of the same history so series are computed once, and
    explain=False to skip building condition text (only the fired rule's reason is
    written then), which roughly halves the cost of a backtest.
    """
    end = len(candles) - 1 if end is None else end
    position = position or FLAT_POSITION
    fired_rules = fired_rules or {}
    ctx = EvalContext(
        candles=candles,
        end=end,
        bars_per_year=bars_per_year,
        fundamentals=fundamentals or {},
        position=position,
        last_trade_time=last_trade_time,
        ind=indicators or Indicators(candles),
    )
    price = candles[end]["close"]
    bar_time = candles[end]["time"]
    out: dict[str, Any] = {
        "symbol": symbol, "price": price, "held": position["qty"],
        "filters": None, "rules": [], "intent": None, "note": None,
    }

    safety = check_safety_exits(config["limits"], position, price)
    if safety:
        out["intent"] = safety
        out["note"] = safety["reason"]
        return out

    # Stocks the bot already holds skip the universe filters so their exit rules always run.
    filters = config["universe"].get("filters") or {}
    if position["qty"] == 0 and filters.get("conditions"):
        out["filters"] = evaluate_group(filters, ctx, explain)
        if not out["filters"]["pass"]:
            out["note"] = "Excluded by stock filters"
            return out

    cooldown = config["limits"].get("cooldownBars", 0)
    cooling = cooldown > 0 and bars_since_trade(ctx, end) < cooldown

    for rule in config["rules"]:
        res = evaluate_group(rule["when"], ctx, explain)
        entry = {
            "id": rule["id"], "name": rule["name"], "pass": res["pass"],
            "conditions": res["results"], "skipped": None, "fired": False,
        }
        out["rules"].append(entry)
        if not res["pass"] or out["intent"]:
            continue  # keep evaluating so the UI can show every rule's state
        if cooling:
            entry["skipped"] = f"Cooling down ({cooldown} bars after each trade)"
            continue
        if fired_rules.get(rule["id"]) == bar_time:
            entry["skipped"] = "Already acted on this bar"
            continue
        sized = size_action(
            rule["action"], price=price, position=position, account=account,
            limits=config["limits"], commission=commission,
        )
        if "error" in sized:
            entry["skipped"] = sized["error"]
            continue
        if not explain:
            res = evaluate_group(rule["when"], ctx)
        why = ", ".join(r["text"] for r in res["results"] if r["pass"])
        out["intent"] = {
            "side": rule["action"]["type"],
            "qty": sized["qty"],
            "reason": f"{rule['name']} ({why})" if why else rule["name"],
            "ruleId": rule["id"],
        }
        entry["fired"] = True

    if not out["intent"] and not out["note"]:
        skipped = any(r["skipped"] for r in out["rules"])
        out["note"] = "Rule matched but was skipped" if skipped else "Waiting: no rule conditions met"
    return out
