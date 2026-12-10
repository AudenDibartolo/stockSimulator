"""The building blocks users compose into conditions.

A metric is evaluated for one stock at one bar index of its candle history,
given an :class:`EvalContext`. Metrics return ``None`` when there isn't enough
data, and a condition with a missing side never passes.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..fmt import fixed, trimmed
from ..indicators import Candle, Indicators

NEVER = 1e9  # "bars since" when something never happened

Operand = dict[str, Any]  # {"type": "metric", "metric": id, "period"?: n} or {"type": "value", "value": x}


@dataclass
class EvalContext:
    candles: list[Candle]
    end: int  # index of the bar being evaluated
    bars_per_year: int = 252
    fundamentals: Mapping[str, Any] = field(default_factory=dict)  # marketCap, pe, dividendYield, dayChangePct
    position: Mapping[str, Any] = field(default_factory=lambda: {"qty": 0, "avgCost": 0, "openedAt": None})
    last_trade_time: int | None = None  # unix seconds of the bot's last trade in this stock
    ind: Indicators = None  # type: ignore[assignment]  # filled in __post_init__ when not shared

    def __post_init__(self) -> None:
        if self.ind is None:
            self.ind = Indicators(self.candles)

    def close(self, i: int) -> float:
        return self.candles[i]["close"]


@dataclass(frozen=True)
class Param:
    key: str
    label: str
    default: int
    min: int
    max: int


def _period(default: int, max_: int = 500) -> Param:
    return Param("period", "Bars", default, 1, max_)


MetricFn = Callable[[EvalContext, int, Operand], float | None]


@dataclass(frozen=True)
class Metric:
    label: str
    group: str
    unit: str
    description: str
    fn: MetricFn
    params: tuple[Param, ...] = ()
    short: str | None = None

    def to_catalog(self, metric_id: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": metric_id,
            "label": self.label,
            "group": self.group,
            "unit": self.unit,
            "params": [p.__dict__ for p in self.params],
            "description": self.description,
        }
        if self.short:
            out["short"] = self.short
        return out


def _at(series: list[float | None], i: int) -> float | None:
    return series[i] if 0 <= i < len(series) else None


def _day_key(time: int) -> int:
    """Trading-day number (US Eastern, ignoring DST) so intraday bars can find yesterday's close."""
    return (time - 5 * 3600) // 86400


# ---- metric implementations ----------------------------------------------------


def _change_pct(ctx: EvalContext, end: int, p: Operand) -> float | None:
    start = end - p["period"]
    return None if start < 0 else (ctx.close(end) / ctx.close(start) - 1) * 100


def _day_change_pct(ctx: EvalContext, end: int, _: Operand) -> float | None:
    live = ctx.fundamentals.get("dayChangePct")
    if end == len(ctx.candles) - 1 and live is not None:
        return live
    today = _day_key(ctx.candles[end]["time"])
    for i in range(end - 1, -1, -1):
        if _day_key(ctx.candles[i]["time"]) != today:
            return (ctx.close(end) / ctx.close(i) - 1) * 100
    return None


def _pct_from_high(ctx: EvalContext, end: int, p: Operand) -> float | None:
    peak = _at(ctx.ind.peak(p["period"]), end)
    return None if peak is None else (ctx.close(end) / peak - 1) * 100


def _price_vs_sma_pct(ctx: EvalContext, end: int, p: Operand) -> float | None:
    avg = _at(ctx.ind.sma(p["period"]), end)
    return None if avg is None else (ctx.close(end) / avg - 1) * 100


def _volatility(ctx: EvalContext, end: int, p: Operand) -> float | None:
    sd = _at(ctx.ind.return_stdev(p["period"]), end)
    return None if sd is None else sd * math.sqrt(ctx.bars_per_year) * 100


def _atr_pct(ctx: EvalContext, end: int, p: Operand) -> float | None:
    atr = _at(ctx.ind.atr(p["period"]), end)
    return None if atr is None else atr / ctx.close(end) * 100


def _avg_volume(ctx: EvalContext, end: int, p: Operand) -> float | None:
    return _at(ctx.ind.volume_sma(p["period"]), end - 1)  # previous completed bars only


def _rel_volume(ctx: EvalContext, end: int, p: Operand) -> float | None:
    avg = _avg_volume(ctx, end, p)
    return ctx.candles[end]["volume"] / avg if avg else None


def _fundamental(key: str, scale: float = 1.0) -> MetricFn:
    def fn(ctx: EvalContext, _end: int, _p: Operand) -> float | None:
        value = ctx.fundamentals.get(key)
        return None if value is None else value / scale

    return fn


def _position_pnl_pct(ctx: EvalContext, end: int, _: Operand) -> float | None:
    return position_pnl_pct(ctx.position, ctx.close(end))


def _bars_held(ctx: EvalContext, end: int, _: Operand) -> float | None:
    if not ctx.position.get("qty"):
        return None
    since = ctx.ind.bars_since(end, ctx.position.get("openedAt"))
    return NEVER if since is None else since


def bars_since_trade(ctx: EvalContext, end: int, _: Operand | None = None) -> float:
    since = ctx.ind.bars_since(end, ctx.last_trade_time)
    return NEVER if since is None else since


def position_pnl_pct(position: Mapping[str, Any], price: float) -> float | None:
    """Unrealized % gain on a position; positive when a short's price has fallen."""
    qty, avg_cost = position.get("qty"), position.get("avgCost")
    if not qty or not avg_cost:
        return None
    return (price / avg_cost - 1) * 100 if qty > 0 else (avg_cost / price - 1) * 100


PRICE, MOMENTUM, VOLUME, FUNDAMENTALS, POSITION = (
    "Price & trend",
    "Momentum & volatility",
    "Volume",
    "Fundamentals (screener sources)",
    "Bot's position",
)

METRICS: dict[str, Metric] = {
    # ---- Price & trend
    "price": Metric(
        "Price", PRICE, "$",
        "The latest price (the live price for bots, the bar close in backtests).",
        lambda ctx, end, _: ctx.close(end),
    ),
    "change_pct": Metric(
        "Change %", PRICE, "%",
        "Percent price change over the last N bars. Example: Change %(5) > 10 means up more than 10% over 5 bars.",
        _change_pct, (_period(5),),
    ),
    "day_change_pct": Metric(
        "Today's change %", PRICE, "%",
        "Percent change since the previous trading day's close.",
        _day_change_pct,
    ),
    "sma": Metric(
        "Simple moving average", PRICE, "$",
        "Average closing price over the last N bars. Price above its SMA suggests an uptrend.",
        lambda ctx, end, p: _at(ctx.ind.sma(p["period"]), end), (_period(20),), short="SMA",
    ),
    "ema": Metric(
        "Exponential moving average", PRICE, "$",
        "Like the SMA but weights recent bars more, so it reacts faster to new moves.",
        lambda ctx, end, p: _at(ctx.ind.ema(p["period"]), end), (_period(20),), short="EMA",
    ),
    "high_n": Metric(
        "N-bar high", PRICE, "$",
        "Highest price of the previous N bars (excluding the current one). Price above it is a breakout.",
        lambda ctx, end, p: _at(ctx.ind.highest_before(p["period"]), end), (_period(20),),
    ),
    "low_n": Metric(
        "N-bar low", PRICE, "$",
        "Lowest price of the previous N bars (excluding the current one). Price below it is a breakdown.",
        lambda ctx, end, p: _at(ctx.ind.lowest_before(p["period"]), end), (_period(20),),
    ),
    "pct_from_high": Metric(
        "% below N-bar high", PRICE, "%",
        "How far price is below its highest point of the last N bars (0 = at the high, -20 = 20% below).",
        _pct_from_high, (_period(50),),
    ),
    "price_vs_sma_pct": Metric(
        "% above SMA", PRICE, "%",
        "How far price is above (positive) or below (negative) its N-bar simple moving average.",
        _price_vs_sma_pct, (_period(50),),
    ),
    # ---- Momentum & volatility
    "rsi": Metric(
        "RSI", MOMENTUM, "",
        'Relative Strength Index, 0–100. Below 30 is traditionally "oversold" (fell fast), '
        'above 70 "overbought" (rose fast).',
        lambda ctx, end, p: _at(ctx.ind.rsi(p["period"]), end), (_period(14, 100),), short="RSI",
    ),
    "volatility": Metric(
        "Volatility score", MOMENTUM, "%",
        "Annualized volatility: the standard deviation of bar-to-bar returns over N bars, scaled to a year. "
        "Broad index funds are often around 15%, large caps 20–40%, and speculative stocks 60% or more.",
        _volatility, (_period(20),),
    ),
    "atr_pct": Metric(
        "Average true range %", MOMENTUM, "%",
        "Average size of one bar's price range (including gaps) as a % of price. "
        "A per-bar measure of how much the stock moves.",
        _atr_pct, (_period(14),),
    ),
    # ---- Volume
    "volume": Metric(
        "Volume", VOLUME, "shares",
        "Shares traded in the current bar (still accumulating while a bar is in progress).",
        lambda ctx, end, _: ctx.candles[end]["volume"],
    ),
    "avg_volume": Metric(
        "Average volume", VOLUME, "shares",
        "Average shares traded per bar over the previous N completed bars. Useful to skip illiquid stocks.",
        _avg_volume, (_period(20),),
    ),
    "rel_volume": Metric(
        "Relative volume", VOLUME, "x",
        "Current bar volume divided by the N-bar average. 2 means twice the usual activity.",
        _rel_volume, (_period(20),),
    ),
    # ---- Fundamentals (only known for stocks that come from a screener)
    "market_cap": Metric(
        "Market cap ($B)", FUNDAMENTALS, "$B",
        "Company size in billions of dollars. Only available for stocks that come from a screener.",
        _fundamental("marketCap", 1e9),
    ),
    "pe": Metric(
        "P/E ratio", FUNDAMENTALS, "",
        "Price divided by trailing 12-month earnings. Only available for stocks that come from a screener.",
        _fundamental("pe"),
    ),
    "dividend_yield": Metric(
        "Dividend yield %", FUNDAMENTALS, "%",
        "Annual dividend as a % of price. Only available for stocks that come from a screener.",
        _fundamental("dividendYield"),
    ),
    # ---- This bot's position
    "position_qty": Metric(
        "Bot's shares", POSITION, "shares",
        'Shares this bot holds: positive = long, negative = short, 0 = no position. Use "= 0" to only enter when flat.',
        lambda ctx, _end, _p: ctx.position.get("qty", 0),
    ),
    "position_pnl_pct": Metric(
        "Position profit %", POSITION, "%",
        "Unrealized gain/loss on the bot's position vs. its average entry price (works for shorts too). Empty when flat.",
        _position_pnl_pct,
    ),
    "bars_held": Metric(
        "Bars held", POSITION, "bars",
        "How many bars since the bot opened its current position. Empty when flat. Good for time-based exits.",
        _bars_held,
    ),
    "bars_since_trade": Metric(
        "Bars since last trade", POSITION, "bars",
        "Bars since this bot last traded this stock (very large if never). "
        "Use it to act on a schedule, e.g. every 5 bars.",
        bars_since_trade,
    ),
}


@dataclass(frozen=True)
class Operator:
    label: str
    test: Callable[[float, float], bool] | None = None  # None for the cross operators
    cross: bool = False


OPERATORS: dict[str, Operator] = {
    "gt": Operator(">", lambda a, b: a > b),
    "gte": Operator("≥", lambda a, b: a >= b),
    "lt": Operator("<", lambda a, b: a < b),
    "lte": Operator("≤", lambda a, b: a <= b),
    "eq": Operator("=", lambda a, b: abs(a - b) < 1e-9),
    "neq": Operator("≠", lambda a, b: abs(a - b) >= 1e-9),
    "crosses_above": Operator("crosses above", cross=True),
    "crosses_below": Operator("crosses below", cross=True),
}


def operand_label(operand: Operand) -> str:
    if operand["type"] == "value":
        return trimmed(operand["value"], 10)
    m = METRICS[operand["metric"]]
    name = m.short or m.label
    return f"{name}({operand['period']})" if m.params else name


def format_value(metric_id: str | None, value: float | None) -> str:
    if value is None:
        return "n/a"
    if value >= NEVER:
        return "never"
    unit = METRICS[metric_id].unit if metric_id else ""
    if unit == "$":
        return f"${fixed(value, 2)}"
    if unit == "%":
        return f"{fixed(value, 2)}%"
    if unit == "$B":
        return f"${fixed(value, 1)}B"
    if unit == "shares":
        return f"{round(value):,}" if abs(value) >= 1e4 else trimmed(value, 4)
    if unit == "x":
        return f"{fixed(value, 2)}x"
    return trimmed(value, 2)


def evaluate_operand(operand: Operand, ctx: EvalContext, end: int) -> float | None:
    if operand["type"] == "value":
        return operand["value"]
    if end < 0:
        return None
    return METRICS[operand["metric"]].fn(ctx, end, operand)


def metric_catalog() -> list[dict[str, Any]]:
    """Metric definitions for the bot builder UI (everything except the functions)."""
    return [m.to_catalog(metric_id) for metric_id, m in METRICS.items()]
