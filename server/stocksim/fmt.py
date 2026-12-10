"""Number formatting for user-facing messages (log lines, rule explanations)."""

from __future__ import annotations


def num(x: float | int) -> str:
    """Shortest natural rendering: 500.0 -> "500", 2.5 -> "2.5"."""
    if isinstance(x, float) and x.is_integer() and abs(x) < 1e15:
        return str(int(x))
    return str(x)


def fixed(x: float, digits: int) -> str:
    return f"{x:.{digits}f}"


def trimmed(x: float, digits: int) -> str:
    """Round to `digits` decimals, then drop trailing zeros: 3.5000 -> "3.5"."""
    return num(round(float(x), digits))
