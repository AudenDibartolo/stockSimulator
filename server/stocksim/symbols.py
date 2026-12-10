"""Ticker validation and the list of live screeners (no network access here)."""

from __future__ import annotations

import re

from .errors import BadRequest

_SYMBOL_RE = re.compile(r"[A-Z0-9.\-^=]{1,15}")


def normalize_symbol(symbol: object) -> str:
    s = str(symbol if symbol is not None else "").strip().upper()
    if not _SYMBOL_RE.fullmatch(s):
        raise BadRequest(f'Invalid symbol "{symbol}"')
    return s


# Yahoo's predefined live screeners, usable as a dynamic stock source for bots.
SCREENERS: dict[str, str] = {
    "day_gainers": "Day gainers",
    "day_losers": "Day losers",
    "most_actives": "Most active",
    "small_cap_gainers": "Small caps with momentum",
    "aggressive_small_caps": "Aggressive small caps",
    "growth_technology_stocks": "Growth technology stocks",
    "undervalued_growth_stocks": "Undervalued growth stocks",
    "undervalued_large_caps": "Undervalued large caps",
    "most_shorted_stocks": "Most shorted stocks",
}
