"""Exceptions that carry an HTTP status, so the API layer can turn any of them
into a JSON error response without knowing where it came from."""

from __future__ import annotations


class AppError(Exception):
    status: int = 500

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status


class BadRequest(AppError):
    status = 400


class NotFound(AppError):
    status = 404


class TradeError(AppError):
    """An order the simulated broker refuses (not enough cash, wrong side, ...)."""

    status = 400


class MarketDataError(AppError):
    """The market data provider failed or returned nothing useful."""

    status = 502
