"""HTTP API (FastAPI): market data, portfolios and orders, bots, backtests, a
Server-Sent Events stream for live updates, and the built React client.

Run with ``python -m stocksim`` (see __main__.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import events, market_data
from .backtest import run_backtest
from .bot_runner import (
    create_bot,
    empty_bot_state,
    log_bot,
    map_limited,
    migrate_legacy_bots,
    preview_copy,
    scan_bot,
    tick_all_bots,
    update_bot,
)
from .broker import (
    cancel_order,
    check_margin_calls,
    evaluate_pending_orders,
    held_symbols,
    open_order_symbols,
    place_order,
    short_symbols,
    snapshot_equity,
    value_portfolio,
)
from .errors import AppError, BadRequest
from .rules.intervals import BACKTEST_RANGES, BOT_INTERVALS
from .rules.metrics import OPERATORS, metric_catalog
from .rules.templates import SYMBOL_LISTS, TEMPLATES
from .rules.validate import ACTIONS, DEFAULT_LIMITS, MAX_UNIVERSE, SIZINGS, UNIVERSE_SOURCES, validate_bot_config
from .store import create_portfolio, db, now_ms
from .symbols import SCREENERS, normalize_symbol

log = logging.getLogger("stocksim")

QUOTE_TICK = 10  # seconds: pending orders, margin calls and live prices
BOT_TICK = 30
EQUITY_SNAPSHOT = 5 * 60
CLIENT_DIST = Path(__file__).resolve().parents[2] / "client" / "dist"


def ok(data: Any, status: int = 200) -> JSONResponse:
    # Returning a Response skips FastAPI's recursive jsonable_encoder pass, which
    # matters for large payloads like backtest equity curves (already plain JSON types).
    return JSONResponse(data, status_code=status)


# ---- live stream (Server-Sent Events) ---------------------------------------------


class StreamClient:
    def __init__(self, symbols: set[str]) -> None:
        self.symbols = symbols
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=200)

    def send(self, event: str | None, data: Any = None) -> None:
        message = f"event: {event}\ndata: {json.dumps(data)}\n\n" if event else ": ping\n\n"
        with contextlib.suppress(asyncio.QueueFull):  # a stalled browser just misses updates
            self.queue.put_nowait(message)


clients: set[StreamClient] = set()


def _broadcast(kind: str, item_id: str) -> None:
    for c in clients:
        c.send(kind, {"id": item_id})


async def push_quotes(targets: Iterable[StreamClient] | None = None) -> None:
    targets = list(clients if targets is None else targets)
    wanted = {s for c in targets for s in c.symbols}
    if not wanted:
        return
    quotes = await market_data.get_quotes(wanted)
    for c in targets:
        c.send("quotes", {s: quotes[s] for s in c.symbols if s in quotes})


# ---- background loops -----------------------------------------------------------------


async def quote_tick() -> None:
    shorts = short_symbols()
    symbols = open_order_symbols() | shorts
    if symbols:
        await evaluate_pending_orders(await market_data.get_quotes(symbols))
        if shorts:
            check_margin_calls(await market_data.get_quotes(held_symbols()))
    await push_quotes()
    for c in clients:
        c.send(None)  # keep-alive comment so proxies don't close idle streams


async def equity_tick() -> None:
    if held_symbols() or any(not p["equityHistory"] for p in db.portfolios):
        await snapshot_equity()


async def every(seconds: float, job: Callable[[], Awaitable[None]], first_delay: float | None = None) -> None:
    await asyncio.sleep(seconds if first_delay is None else first_delay)
    while True:
        try:
            await job()
        except Exception:  # noqa: BLE001 - keep the loop alive; the next run may succeed
            log.warning("%s failed", job.__name__, exc_info=True)
        await asyncio.sleep(seconds)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    db.open()
    migrate_legacy_bots()
    db.flush()
    unsubscribe = events.subscribe(_broadcast)
    tasks = [
        asyncio.create_task(every(QUOTE_TICK, quote_tick)),
        asyncio.create_task(every(BOT_TICK, tick_all_bots, first_delay=2)),
        asyncio.create_task(every(EQUITY_SNAPSHOT, equity_tick)),
    ]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        unsubscribe()
        db.close()
        await market_data.close()


app = FastAPI(title="Stock Simulator API", lifespan=lifespan)


# ---- errors: always {"error": message}, which the client shows to the user ------------


@app.exception_handler(AppError)
async def app_error(_: Request, err: AppError) -> JSONResponse:
    return ok({"error": err.message}, err.status)


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, err: RequestValidationError) -> JSONResponse:
    first = err.errors()[0] if err.errors() else {}
    field = ".".join(str(p) for p in first.get("loc", ())[1:])
    return ok({"error": f"{field}: {first.get('msg', 'invalid value')}" if field else "Invalid request"}, 400)


@app.exception_handler(StarletteHTTPException)
async def http_error(_: Request, err: StarletteHTTPException) -> JSONResponse:
    return ok({"error": "Not found" if err.status_code == 404 else str(err.detail)}, err.status_code)


@app.exception_handler(Exception)
async def unexpected_error(_: Request, err: Exception) -> JSONResponse:
    log.exception("Unhandled error")
    return ok({"error": str(err) or "Internal error"}, 500)


# ---- market data -------------------------------------------------------------------------


@app.get("/api/search")
async def search(q: str = "") -> JSONResponse:
    return ok(await market_data.search(q))


@app.get("/api/quote/{symbol}")
async def quote(symbol: str) -> JSONResponse:
    return ok(await market_data.get_quote(symbol))


@app.get("/api/quotes")
async def quotes(symbols: str = "") -> JSONResponse:
    return ok(await market_data.get_quotes(s for s in symbols.split(",") if s))


@app.get("/api/history/{symbol}")
async def history(
    symbol: str,
    preset: str | None = None,
    range_: str = Query("1y", alias="range"),
    interval: str = "1d",
) -> JSONResponse:
    chosen = market_data.HISTORY_PRESETS.get(preset or "")
    if chosen:
        range_, interval = chosen["range"], chosen["interval"]
    return ok(await market_data.get_history(symbol, range_, interval))


# ---- watchlist ---------------------------------------------------------------------------


@app.get("/api/watchlist")
async def get_watchlist() -> JSONResponse:
    return ok(db.watchlist)


@app.put("/api/watchlist")
async def put_watchlist(symbols: Any = Body(None)) -> JSONResponse:
    if not isinstance(symbols, list):
        raise BadRequest("Expected an array of symbols")
    db.watchlist = list(dict.fromkeys(normalize_symbol(s) for s in symbols))[:50]
    db.save()
    return ok(db.watchlist)


# ---- portfolios & orders -------------------------------------------------------------------


class NewPortfolio(BaseModel):
    name: str = ""
    startingCash: float = 100_000
    commission: float = 0


@app.get("/api/portfolios")
async def list_portfolios() -> JSONResponse:
    return ok(list(await asyncio.gather(*(value_portfolio(p) for p in db.portfolios))))


@app.post("/api/portfolios")
async def add_portfolio(body: NewPortfolio) -> JSONResponse:
    name = body.name.strip()
    if not name:
        raise BadRequest("Name is required")
    if not 100 <= body.startingCash <= 1e9:
        raise BadRequest("Starting cash must be between $100 and $1,000,000,000")
    if body.commission < 0:
        raise BadRequest("Commission cannot be negative")
    p = create_portfolio(name, body.startingCash, body.commission)
    p["equityHistory"].append({"time": int(time.time()), "value": body.startingCash})
    db.portfolios.append(p)
    db.save()
    return ok({"id": p["id"]}, 201)


@app.get("/api/portfolios/{portfolio_id}")
async def get_portfolio(portfolio_id: str) -> JSONResponse:
    p = db.find_portfolio(portfolio_id)
    return ok({
        **await value_portfolio(p),
        "orders": p["orders"][:100],
        "transactions": p["transactions"][:200],
        "equityHistory": p["equityHistory"],
    })


@app.delete("/api/portfolios/{portfolio_id}")
async def delete_portfolio(portfolio_id: str) -> Response:
    db.find_portfolio(portfolio_id)
    if len(db.portfolios) == 1:
        raise BadRequest("Cannot delete your only portfolio")
    db.portfolios = [p for p in db.portfolios if p["id"] != portfolio_id]
    db.bots = [b for b in db.bots if b["portfolioId"] != portfolio_id]
    db.save()
    return Response(status_code=204)


@app.post("/api/portfolios/{portfolio_id}/reset")
async def reset_portfolio(portfolio_id: str) -> JSONResponse:
    p = db.find_portfolio(portfolio_id)
    fresh = create_portfolio(p["name"], p["startingCash"], p.get("commission") or 0)
    p.update({**fresh, "id": p["id"]})
    p["equityHistory"].append({"time": int(time.time()), "value": p["startingCash"]})
    for bot in db.bots:
        if bot["portfolioId"] == p["id"]:
            bot["state"] = empty_bot_state()
            log_bot(bot, "Portfolio was reset; bot position cleared")
    db.save()
    events.emit("portfolio", p["id"])
    return ok({"ok": True})


@app.post("/api/portfolios/{portfolio_id}/orders")
async def new_order(portfolio_id: str, order: dict[str, Any] = Body(...)) -> JSONResponse:
    return ok(await place_order(portfolio_id, order), 201)


@app.delete("/api/portfolios/{portfolio_id}/orders/{order_id}")
async def remove_order(portfolio_id: str, order_id: str) -> JSONResponse:
    return ok(cancel_order(portfolio_id, order_id))


# ---- bot builder, bots & backtests -----------------------------------------------------------


@app.get("/api/bot-builder")
async def bot_builder() -> JSONResponse:
    """Everything the bot builder UI needs: metrics, operators, actions, templates..."""
    return ok({
        "metrics": metric_catalog(),
        "operators": [{"id": k, "label": o.label} for k, o in OPERATORS.items()],
        "actions": [{"id": k, **a} for k, a in ACTIONS.items()],
        "sizings": SIZINGS,
        "sources": UNIVERSE_SOURCES,
        "screeners": SCREENERS,
        "symbolLists": SYMBOL_LISTS,
        "intervals": {k: i.label for k, i in BOT_INTERVALS.items()},
        "backtestRanges": BACKTEST_RANGES,
        "defaultLimits": DEFAULT_LIMITS,
        "maxUniverse": MAX_UNIVERSE,
        "templates": TEMPLATES,
    })


def bot_summary(bot: dict[str, Any]) -> dict[str, Any]:
    return {**bot, "log": bot["log"][:100]}


class BotBody(BaseModel):
    config: dict[str, Any] | None = None
    portfolioId: str | None = None
    templateId: str | None = None
    botId: str | None = None


class BotPatch(BaseModel):
    active: bool | None = None


@app.get("/api/bots")
async def list_bots() -> JSONResponse:
    return ok([bot_summary(b) for b in db.bots])


@app.post("/api/bots")
async def add_bot(body: BotBody) -> JSONResponse:
    config = validate_bot_config(body.config)
    bot = create_bot(config, body.portfolioId, body.templateId)
    return ok(bot_summary(bot), 201)


# Registered before /api/bots/{bot_id} routes for clarity; methods differ anyway.
@app.post("/api/bots/preview")
async def preview_bot(body: BotBody) -> JSONResponse:
    """Dry run: evaluate a (possibly unsaved) bot against live data without trading."""
    config = validate_bot_config(body.config)
    portfolio = db.find_portfolio(body.portfolioId)
    bot = preview_copy(db.find_bot(body.botId)) if body.botId else None
    results = await scan_bot(config, portfolio=portfolio, bot=bot, dry_run=True)
    return ok({"time": now_ms(), "results": results})


@app.put("/api/bots/{bot_id}")
async def replace_bot(bot_id: str, body: BotBody) -> JSONResponse:
    bot = db.find_bot(bot_id)
    update_bot(bot, validate_bot_config(body.config))
    return ok(bot_summary(bot))


@app.patch("/api/bots/{bot_id}")
async def patch_bot(bot_id: str, body: BotPatch) -> JSONResponse:
    bot = db.find_bot(bot_id)
    if body.active is not None and body.active != bot["active"]:
        bot["active"] = body.active
        bot["status"] = "Starting" if body.active else "Paused"
        log_bot(bot, "Bot resumed" if body.active else "Bot paused")
    db.save()
    return ok(bot_summary(bot))


@app.delete("/api/bots/{bot_id}")
async def delete_bot(bot_id: str) -> Response:
    db.find_bot(bot_id)
    db.bots = [b for b in db.bots if b["id"] != bot_id]
    db.save()
    return Response(status_code=204)


class BacktestBody(BaseModel):
    config: dict[str, Any] | None = None
    range: str = "2y"
    startingCash: float = 10_000
    commission: float = 0


SCREENER_BIAS_WARNING = (
    "Screener backtests use the stocks on today's screener for the whole period, so they're biased toward "
    "stocks that recently did well (look-ahead bias). Fundamentals are also today's values."
)


@app.post("/api/backtest")
async def backtest(body: BacktestBody) -> JSONResponse:
    config = validate_bot_config(body.config)
    interval = config["interval"]
    if body.range not in BACKTEST_RANGES.get(interval, []):
        raise BadRequest(f"A {body.range} period is not available for {interval} bars")
    if body.startingCash < 100:
        raise BadRequest("Starting cash must be at least $100")
    if body.commission < 0:
        raise BadRequest("Commission cannot be negative")

    warnings: list[str] = []
    universe = config["universe"]
    if universe["source"] == "list":
        entries = [{"symbol": s} for s in universe["symbols"]]
    elif universe["source"] == "watchlist":
        entries = [{"symbol": s} for s in db.watchlist[:MAX_UNIVERSE]]
    elif universe["source"] == "screener":
        entries = await market_data.get_screener(universe["screener"], universe["count"])
        warnings.append(SCREENER_BIAS_WARNING)
    else:
        raise BadRequest("A bot that trades current holdings can't be backtested. Choose specific stocks instead.")
    if not entries:
        raise BadRequest("The bot has no stocks to backtest")

    async def load(entry: dict[str, Any]) -> dict[str, Any]:
        try:
            hist = await market_data.get_history(entry["symbol"], body.range, interval)
            return {"symbol": entry["symbol"], "candles": hist["candles"], "fundamentals": entry.get("fundamentals")}
        except AppError as err:
            warnings.append(f"{entry['symbol']}: {err.message}")
            return {"symbol": entry["symbol"], "candles": []}

    histories = await map_limited(entries, 6, load)
    # CPU-bound: run it in a worker thread so live quotes and other requests aren't blocked.
    result = await asyncio.to_thread(
        run_backtest, config=config, histories=histories, starting_cash=body.startingCash, commission=body.commission
    )
    traded = {t["symbol"] for t in result["trades"]}
    prices = {
        h["symbol"]: [{"time": c["time"], "value": c["close"]} for c in h["candles"]]
        for h in histories
        if h["candles"] and (h["symbol"] in traded or len(histories) == 1)
    }
    return ok({"range": body.range, "interval": interval, "warnings": warnings, "prices": prices, **result})


@app.get("/api/stream")
async def stream(symbols: str = "") -> StreamingResponse:
    wanted: set[str] = set()
    for s in symbols.split(","):
        with contextlib.suppress(AppError):  # ignore bad symbols in the subscription
            if s:
                wanted.add(normalize_symbol(s))
    client = StreamClient(wanted)

    async def messages() -> AsyncIterator[str]:
        clients.add(client)
        try:
            yield "retry: 3000\n\n"
            await push_quotes([client])
            while True:
                yield await client.queue.get()
        finally:
            clients.discard(client)

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(messages(), media_type="text/event-stream", headers=headers)


# ---- the built React client (production) ----------------------------------------------------


@app.get("/{path:path}", include_in_schema=False)
async def client_app(path: str) -> FileResponse:
    if path == "api" or path.startswith("api/") or not CLIENT_DIST.is_dir():
        raise StarletteHTTPException(404)
    file = (CLIENT_DIST / path).resolve()
    if path and file.is_file() and CLIENT_DIST in file.parents:
        return FileResponse(file)
    return FileResponse(CLIENT_DIST / "index.html")  # client-side routes
