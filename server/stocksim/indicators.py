"""Technical indicators, computed as whole series in a single pass.

Each function returns a list the same length as its input, with ``None`` where
there isn't enough history yet. The rule engine evaluates the same indicator at
every bar of a backtest, so computing the series once (O(n)) and indexing into
it is far cheaper than recomputing a window at each bar (O(n * period)).

:class:`Indicators` wraps one stock's candles and memoizes every series it is
asked for, keyed by indicator and period.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Sequence
from functools import cached_property
from typing import TypedDict

Series = list[float | None]


class Candle(TypedDict):
    time: int  # unix seconds, start of the bar
    open: float
    high: float
    low: float
    close: float
    volume: float


def sma(values: Sequence[float], period: int) -> Series:
    out: Series = [None] * len(values)
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= period:
            total -= values[i - period]
        if i >= period - 1:
            out[i] = total / period
    return out


def ema(values: Sequence[float], period: int) -> Series:
    """Exponential moving average, seeded with the SMA of the first `period` values."""
    out: Series = [None] * len(values)
    if len(values) < period:
        return out
    k = 2 / (period + 1)
    value = sum(values[:period]) / period
    out[period - 1] = value
    for i in range(period, len(values)):
        value = values[i] * k + value * (1 - k)
        out[i] = value
    return out


def rsi(closes: Sequence[float], period: int = 14) -> Series:
    """Relative Strength Index (0-100) with Wilder's smoothing."""
    out: Series = [None] * len(closes)
    if len(closes) <= period:
        return out
    gain = loss = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gain += max(d, 0.0)
        loss += max(-d, 0.0)
    gain /= period
    loss /= period

    def value() -> float:
        return 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)

    out[period] = value()
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        gain = (gain * (period - 1) + max(d, 0.0)) / period
        loss = (loss * (period - 1) + max(-d, 0.0)) / period
        out[i] = value()
    return out


def highest_before(highs: Sequence[float], period: int) -> Series:
    """Highest value of the `period` bars *before* each bar (the bar itself excluded)."""
    return [max(highs[i - period : i]) if i >= period else None for i in range(len(highs))]


def lowest_before(lows: Sequence[float], period: int) -> Series:
    return [min(lows[i - period : i]) if i >= period else None for i in range(len(lows))]


def rolling_max(values: Sequence[float], period: int) -> Series:
    """Highest value of the last `period` bars, including the current one."""
    return [max(values[i - period + 1 : i + 1]) if i >= period - 1 else None for i in range(len(values))]


def return_stdev(closes: Sequence[float], period: int) -> Series:
    """Population standard deviation of the last `period` bar-to-bar % returns."""
    n = len(closes)
    out: Series = [None] * n
    rets = [0.0] + [closes[i] / closes[i - 1] - 1 for i in range(1, n)]
    s = s2 = 0.0
    for i in range(1, n):
        s += rets[i]
        s2 += rets[i] ** 2
        if i > period:
            s -= rets[i - period]
            s2 -= rets[i - period] ** 2
        if i >= period:
            mean = s / period
            out[i] = math.sqrt(max(s2 / period - mean * mean, 0.0))
    return out


def average_true_range(candles: Sequence[Candle], period: int) -> Series:
    n = len(candles)
    true_ranges = [0.0] * n
    for i in range(1, n):
        c, prev = candles[i], candles[i - 1]["close"]
        true_ranges[i] = max(c["high"] - c["low"], abs(c["high"] - prev), abs(c["low"] - prev))
    out: Series = [None] * n
    total = 0.0
    for i in range(1, n):
        total += true_ranges[i]
        if i > period:
            total -= true_ranges[i - period]
        if i >= period:
            out[i] = total / period
    return out


class Indicators:
    """Lazily computed, memoized indicator series for one stock's candle history."""

    def __init__(self, candles: Sequence[Candle]) -> None:
        self.candles = candles
        self._memo: dict[tuple, Series] = {}

    def _get(self, key: tuple, build: Callable[[], Series]) -> Series:
        if key not in self._memo:
            self._memo[key] = build()
        return self._memo[key]

    @cached_property
    def closes(self) -> list[float]:
        return [c["close"] for c in self.candles]

    @cached_property
    def times(self) -> list[int]:
        return [c["time"] for c in self.candles]

    @cached_property
    def volumes(self) -> list[float]:
        return [c["volume"] for c in self.candles]

    def sma(self, period: int) -> Series:
        return self._get(("sma", period), lambda: sma(self.closes, period))

    def volume_sma(self, period: int) -> Series:
        return self._get(("vsma", period), lambda: sma(self.volumes, period))

    def ema(self, period: int) -> Series:
        return self._get(("ema", period), lambda: ema(self.closes, period))

    def rsi(self, period: int) -> Series:
        return self._get(("rsi", period), lambda: rsi(self.closes, period))

    def highest_before(self, period: int) -> Series:
        return self._get(("hb", period), lambda: highest_before([c["high"] for c in self.candles], period))

    def lowest_before(self, period: int) -> Series:
        return self._get(("lb", period), lambda: lowest_before([c["low"] for c in self.candles], period))

    def peak(self, period: int) -> Series:
        """Highest high (or close, if data is odd) of the last `period` bars, inclusive."""
        return self._get(
            ("peak", period), lambda: rolling_max([max(c["high"], c["close"]) for c in self.candles], period)
        )

    def return_stdev(self, period: int) -> Series:
        return self._get(("sd", period), lambda: return_stdev(self.closes, period))

    def atr(self, period: int) -> Series:
        return self._get(("atr", period), lambda: average_true_range(self.candles, period))

    def bars_since(self, end: int, time: int | None) -> int | None:
        """Number of bars up to `end` whose start time is after `time` (None if `time` is None)."""
        if time is None:
            return None
        return end + 1 - bisect_right(self.times, time, 0, end + 1)
