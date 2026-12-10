"""A tiny synchronous pub/sub used to tell connected browsers that a portfolio
or bot changed, so they can refetch it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

Kind = Literal["portfolio", "bot"]
Listener = Callable[[Kind, str], None]

_listeners: list[Listener] = []


def subscribe(listener: Listener) -> Callable[[], None]:
    _listeners.append(listener)
    return lambda: _listeners.remove(listener)


def emit(kind: Kind, item_id: str) -> None:
    for listener in list(_listeners):
        listener(kind, item_id)
