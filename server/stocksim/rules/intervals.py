"""Bar sizes bots and backtests can run on: how much history to load for
indicators, and how many bars make up a trading year (for annualizing)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BotInterval:
    label: str
    history_range: str  # Yahoo range to load so long indicators have enough bars
    seconds: int
    bars_per_year: int


BOT_INTERVALS: dict[str, BotInterval] = {
    "5m": BotInterval("5-minute", "1mo", 300, 252 * 78),
    "15m": BotInterval("15-minute", "1mo", 900, 252 * 26),
    "1h": BotInterval("Hourly", "6mo", 3600, 252 * 7),
    "1d": BotInterval("Daily", "2y", 86400, 252),
}

# Historical periods available per bar size (limited by Yahoo's intraday history).
BACKTEST_RANGES: dict[str, list[str]] = {
    "5m": ["5d", "1mo"],
    "15m": ["5d", "1mo"],
    "1h": ["1mo", "6mo", "1y", "2y"],
    "1d": ["6mo", "1y", "2y", "5y", "10y"],
}


def bars_per_year(interval: str) -> int:
    found = BOT_INTERVALS.get(interval)
    return found.bars_per_year if found else 252
