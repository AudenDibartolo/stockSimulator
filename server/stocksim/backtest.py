"""Replays a rule-based bot over historical bars for every stock in its universe,
sharing one cash balance like a real portfolio. Orders fill at the close of the
bar that triggered them."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, TypedDict

from .accounting import account_snapshot, apply_fill, margin_call_needed, new_portfolio_state, round_money
from .errors import BadRequest, TradeError
from .indicators import Candle, Indicators
from .rules.engine import Account, evaluate_symbol
from .rules.intervals import bars_per_year as bars_per_year_for


class History(TypedDict, total=False):
    symbol: str
    candles: list[Candle]
    fundamentals: dict[str, Any] | None


def run_backtest(
    *,
    config: dict[str, Any],
    histories: Sequence[History],
    starting_cash: float = 10_000,
    commission: float = 0.0,
) -> dict[str, Any]:
    series = [h for h in histories if h.get("candles")]
    if not series:
        raise BadRequest("No historical data to backtest")
    bpy = bars_per_year_for(config["interval"])

    times = sorted({c["time"] for h in series for c in h["candles"]})
    cursor = {h["symbol"]: -1 for h in series}
    indicators = {h["symbol"]: Indicators(h["candles"]) for h in series}
    portfolio = new_portfolio_state(starting_cash)
    meta: dict[str, dict[str, int | None]] = {}  # symbol -> {openedAt, lastTrade}
    last_price: dict[str, float] = {}
    trades: list[dict[str, Any]] = []
    equity: list[dict[str, float]] = []
    benchmark: list[dict[str, float]] = []

    # Benchmark: split the starting cash equally and buy & hold every stock from its first bar.
    slice_cash = starting_cash / len(series)
    bench_shares: dict[str, float] = {}
    bench_cash = starting_cash

    def fill(symbol: str, side: str, qty: float, price: float, time: int, reason: str) -> None:
        res = apply_fill(portfolio, symbol=symbol, side=side, qty=qty, price=price, commission=commission, prices=last_price)
        m = meta.setdefault(symbol, {"openedAt": None, "lastTrade": None})
        m["lastTrade"] = time
        if symbol not in portfolio["positions"]:
            m["openedAt"] = None
        elif m["openedAt"] is None:
            m["openedAt"] = time
        trades.append({
            "time": time, "symbol": symbol, "side": side, "qty": qty, "price": price,
            "realizedPnl": res.realized_pnl, "reason": reason,
        })

    for t in times:
        fresh: list[tuple[History, int]] = []
        for h in series:
            sym, candles = h["symbol"], h["candles"]
            i = cursor[sym]
            while i + 1 < len(candles) and candles[i + 1]["time"] <= t:
                i += 1
            cursor[sym] = i
            if i < 0:
                continue
            last_price[sym] = candles[i]["close"]
            if sym not in bench_shares:
                bench_shares[sym] = slice_cash / candles[i]["close"]
                bench_cash -= slice_cash
            if candles[i]["time"] == t:
                fresh.append((h, i))

        if margin_call_needed(portfolio, last_price):
            for sym, pos in list(portfolio["positions"].items()):
                if pos["qty"] < 0:
                    fill(sym, "cover", -pos["qty"], last_price[sym], t, "Margin call")

        # Held stocks first so exits free up cash and position slots for entries (stable sort).
        fresh.sort(key=lambda item: item[0]["symbol"] not in portfolio["positions"])

        for h, i in fresh:
            sym = h["symbol"]
            held = portfolio["positions"].get(sym)
            snap = account_snapshot(portfolio, last_price)
            result = evaluate_symbol(
                config=config,
                symbol=sym,
                candles=h["candles"],
                end=i,
                fundamentals=h.get("fundamentals"),
                position=(
                    {"qty": held["qty"], "avgCost": held["avgCost"], "openedAt": meta.get(sym, {}).get("openedAt")}
                    if held else None
                ),
                last_trade_time=meta.get(sym, {}).get("lastTrade"),
                account=Account(snap.equity, snap.buying_power, len(portfolio["positions"])),
                bars_per_year=bpy,
                commission=commission,
                indicators=indicators[sym],
                explain=False,
            )
            intent = result["intent"]
            if not intent:
                continue
            try:
                fill(sym, intent["side"], intent["qty"], h["candles"][i]["close"], t, intent["reason"])
            except TradeError:
                pass  # e.g. buying power changed between sizing and fill: skip, like a rejected order

        equity.append({"time": t, "value": round_money(account_snapshot(portfolio, last_price).equity)})
        bench = bench_cash + sum(shares * last_price[s] for s, shares in bench_shares.items())
        benchmark.append({"time": t, "value": round_money(bench)})

    symbols = []
    for h in series:
        own = [tr for tr in trades if tr["symbol"] == h["symbol"]]
        candles = h["candles"]
        symbols.append({
            "symbol": h["symbol"],
            "trades": len(own),
            "realizedPnl": round_money(sum(tr["realizedPnl"] for tr in own)),
            "openQty": portfolio["positions"].get(h["symbol"], {}).get("qty", 0),
            "buyHoldPct": (candles[-1]["close"] / candles[0]["close"] - 1) * 100,
        })

    return {
        "trades": trades,
        "equity": equity,
        "benchmark": benchmark,
        "symbols": symbols,
        "metrics": compute_metrics(
            equity=equity, benchmark=benchmark, trades=trades, starting_cash=starting_cash, bars_per_year=bpy
        ),
    }


def compute_metrics(
    *,
    equity: list[dict[str, float]],
    benchmark: list[dict[str, float]],
    trades: list[dict[str, Any]],
    starting_cash: float,
    bars_per_year: int = 252,
) -> dict[str, Any]:
    final_value = equity[-1]["value"]

    peak = -math.inf
    max_drawdown = 0.0
    for point in equity:
        peak = max(peak, point["value"])
        max_drawdown = min(max_drawdown, (point["value"] / peak - 1) * 100)

    returns = [equity[i]["value"] / equity[i - 1]["value"] - 1 for i in range(1, len(equity))]
    n = len(returns) or 1
    mean = sum(returns) / n
    std = math.sqrt(sum((r - mean) ** 2 for r in returns) / n)
    sharpe = mean / std * math.sqrt(bars_per_year) if std > 0 else 0.0

    years = (equity[-1]["time"] - equity[0]["time"]) / (365.25 * 86400)
    cagr = ((final_value / starting_cash) ** (1 / years) - 1) * 100 if years > 0.05 and final_value > 0 else None

    closed = [t for t in trades if t["side"] in ("sell", "cover")]
    wins = sum(1 for t in closed if t["realizedPnl"] > 0)

    return {
        "startingCash": starting_cash,
        "finalValue": final_value,
        "totalReturnPct": (final_value / starting_cash - 1) * 100,
        "benchmarkReturnPct": (benchmark[-1]["value"] / starting_cash - 1) * 100,
        "cagrPct": cagr,
        "maxDrawdownPct": max_drawdown,
        "sharpe": sharpe,
        "tradeCount": len(trades),
        "closedTrades": len(closed),
        "winRatePct": wins / len(closed) * 100 if closed else None,
    }
