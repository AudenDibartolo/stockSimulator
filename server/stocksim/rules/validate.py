"""Validates and normalizes a bot configuration coming from the browser.

Errors are written for the person building the bot ("Rule 2, condition 1:
unknown metric ...") because the bot builder shows them as-is. That's why this
is hand-written rather than a schema library's generic messages.
"""

from __future__ import annotations

import math
from typing import Any

from ..errors import BadRequest
from ..fmt import num
from ..symbols import SCREENERS, normalize_symbol
from .intervals import BOT_INTERVALS
from .metrics import METRICS, OPERATORS

MAX_UNIVERSE = 30
MAX_CONDITIONS = 10
MAX_RULES = 20

ACTIONS: dict[str, dict[str, Any]] = {
    "buy": {"label": "Buy", "sizings": ["shares", "dollars", "pct_cash", "pct_equity"]},
    "sell": {"label": "Sell", "sizings": ["all", "pct_position", "shares"]},
    "short": {"label": "Short", "sizings": ["shares", "dollars", "pct_equity"]},
    "cover": {"label": "Cover", "sizings": ["all", "pct_position", "shares"]},
}

SIZINGS: dict[str, str] = {
    "shares": "shares",
    "dollars": "dollars",
    "pct_cash": "% of buying power",
    "pct_equity": "% of portfolio value",
    "pct_position": "% of position",
    "all": "entire position",
}

UNIVERSE_SOURCES: dict[str, str] = {
    "list": "Specific stocks",
    "screener": "Live screener",
    "watchlist": "My watchlist",
    "holdings": "Portfolio's current holdings",
}

DEFAULT_LIMITS: dict[str, float] = {
    "stopLossPct": 0, "takeProfitPct": 0, "maxPositions": 10, "maxPositionPct": 100, "cooldownBars": 0,
}

_MISSING = object()


def _to_number(value: Any) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip() or "nan")
        except ValueError:
            return math.nan
    return math.nan


def number(
    value: Any,
    label: str,
    *,
    min: float | None = None,
    max: float | None = None,
    integer: bool = False,
    fallback: Any = _MISSING,
) -> int | float:
    """Parse a user-entered number. Whole numbers come back as int so they print cleanly."""
    if value is None or value == "":
        value = fallback
    n = math.nan if value is _MISSING else _to_number(value)
    if not math.isfinite(n):
        raise BadRequest(f"{label} must be a number")
    if integer and not n.is_integer():
        raise BadRequest(f"{label} must be a whole number")
    if min is not None and n < min:
        raise BadRequest(f"{label} must be at least {num(min)}")
    if max is not None and n > max:
        raise BadRequest(f"{label} must be at most {num(max)}")
    return int(n) if n.is_integer() else n


def _operand(raw: Any, where: str) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    if raw.get("type") == "value":
        return {"type": "value", "value": number(raw.get("value"), f"{where}: value")}
    if raw.get("type") == "metric":
        metric = METRICS.get(raw.get("metric"))
        if metric is None:
            raise BadRequest(f'{where}: unknown metric "{raw.get("metric")}"')
        out: dict[str, Any] = {"type": "metric", "metric": raw["metric"]}
        for p in metric.params:
            out[p.key] = number(
                raw.get(p.key), f"{where}: {metric.label} {p.label.lower()}",
                min=p.min, max=p.max, integer=True, fallback=p.default,
            )
        return out
    raise BadRequest(f"{where}: choose a metric or a number")


def _group(raw: Any, where: str) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    conditions = raw.get("conditions") or []
    if not isinstance(conditions, list):
        raise BadRequest(f"{where}: conditions must be a list")
    if len(conditions) > MAX_CONDITIONS:
        raise BadRequest(f"{where}: at most {MAX_CONDITIONS} conditions")
    out = []
    for i, c in enumerate(conditions, start=1):
        at = f"{where}, condition {i}"
        c = c if isinstance(c, dict) else {}
        if c.get("op") not in OPERATORS:
            raise BadRequest(f'{at}: unknown comparison "{c.get("op")}"')
        cond = {"left": _operand(c.get("left"), at), "op": c["op"], "right": _operand(c.get("right"), at)}
        if cond["left"]["type"] == "value" and cond["right"]["type"] == "value":
            raise BadRequest(f"{at}: compare at least one metric")
        out.append(cond)
    return {"mode": "any" if raw.get("mode") == "any" else "all", "conditions": out}


def _action(raw: Any, where: str) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    definition = ACTIONS.get(raw.get("type"))
    if definition is None:
        raise BadRequest(f"{where}: action must be buy, sell, short or cover")
    sizing = raw.get("sizing") or definition["sizings"][0]
    if sizing not in definition["sizings"]:
        raise BadRequest(f"{where}: \"{SIZINGS.get(sizing, sizing)}\" isn't valid for {definition['label']}")
    if sizing == "all":
        return {"type": raw["type"], "sizing": sizing, "amount": 0}
    is_pct = sizing.startswith("pct_")
    amount = number(raw.get("amount"), f"{where}: amount", min=0.0001, max=100 if is_pct else 1e9)
    return {"type": raw["type"], "sizing": sizing, "amount": amount}


def validate_bot_config(raw: Any = None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    interval = raw.get("interval") or "1d"
    if interval not in BOT_INTERVALS:
        raise BadRequest(f"Bar size must be one of {', '.join(BOT_INTERVALS)}")

    u = raw.get("universe") if isinstance(raw.get("universe"), dict) else {}
    source = u.get("source")
    if source not in UNIVERSE_SOURCES:
        raise BadRequest("Choose which stocks the bot trades")
    universe: dict[str, Any] = {"source": source, "filters": _group(u.get("filters"), "Stock filters")}
    if source == "list":
        symbols = list(dict.fromkeys(normalize_symbol(s) for s in (u.get("symbols") or [])))
        if not symbols:
            raise BadRequest("Add at least one stock for the bot to trade")
        if len(symbols) > MAX_UNIVERSE:
            raise BadRequest(f"A bot can follow at most {MAX_UNIVERSE} stocks")
        universe["symbols"] = symbols
    elif source == "screener":
        if u.get("screener") not in SCREENERS:
            raise BadRequest("Choose a screener")
        universe["screener"] = u["screener"]
        universe["count"] = number(u.get("count"), "Screener size", min=1, max=MAX_UNIVERSE, integer=True, fallback=15)

    rules_in = raw.get("rules") or []
    if not isinstance(rules_in, list) or not rules_in:
        raise BadRequest("Add at least one rule")
    if len(rules_in) > MAX_RULES:
        raise BadRequest(f"A bot can have at most {MAX_RULES} rules")
    rules = []
    for i, r in enumerate(rules_in, start=1):
        r = r if isinstance(r, dict) else {}
        where = f"Rule {i}"
        rules.append({
            "id": str(r.get("id") or f"r{i}")[:20],
            "name": str(r.get("name") or where)[:60],
            "when": _group(r.get("when"), where),
            "action": _action(r.get("action"), where),
        })
    if len({r["id"] for r in rules}) != len(rules):
        for i, r in enumerate(rules, start=1):
            r["id"] = f"r{i}"

    lim = {**DEFAULT_LIMITS, **(raw.get("limits") or {})}
    limits = {
        "stopLossPct": number(lim["stopLossPct"], "Stop-loss %", min=0, max=99),
        "takeProfitPct": number(lim["takeProfitPct"], "Take-profit %", min=0, max=10000),
        "maxPositions": number(lim["maxPositions"], "Max open positions", min=1, max=50, integer=True),
        "maxPositionPct": number(lim["maxPositionPct"], "Max position size %", min=1, max=100),
        "cooldownBars": number(lim["cooldownBars"], "Cooldown bars", min=0, max=1000, integer=True),
    }

    name = str(raw.get("name") or "").strip()[:60]
    return {"name": name, "interval": interval, "universe": universe, "rules": rules, "limits": limits}
