"""End-to-end API tests against a fake Yahoo Finance, so they run offline and
deterministically. Requests go through FastAPI, the broker, the bot runner and
SQLite exactly as they do in the real app."""

from __future__ import annotations

import math
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from stocksim import market_data
from stocksim.app import app
from stocksim.store import db

DAY = 86400
REAL_FETCH_JSON = market_data._fetch_json  # captured before any test patches it
PRICES = {"AAA": 100.0, "BBB": 50.0}


def fake_candles(symbol: str, n: int = 300) -> tuple[list[int], list[float]]:
    start = int(time.time()) - n * DAY
    base = PRICES[symbol]
    closes = [round(base * (1 + 0.2 * math.sin(i / 15)), 2) for i in range(n)]
    closes[-1] = base
    return [start + i * DAY for i in range(n)], closes


async def fake_fetch_json(path: str, params: dict) -> dict:
    if path.startswith("/v8/finance/chart/"):
        symbol = path.rsplit("/", 1)[-1]
        if symbol not in PRICES:
            return {"chart": {"result": None, "error": {"description": "No data found, symbol may be delisted"}}}
        times, closes = fake_candles(symbol)
        now = time.time()
        meta = {
            "symbol": symbol, "longName": f"{symbol} Corp", "regularMarketPrice": PRICES[symbol],
            "previousClose": closes[-2], "currency": "USD",
            "currentTradingPeriod": {"regular": {"start": now - 3600, "end": now + 3600}},  # market open
        }
        quote = {"open": closes, "high": closes, "low": closes, "close": closes, "volume": [1000] * len(closes)}
        return {"chart": {"result": [{"meta": meta, "timestamp": times, "indicators": {"quote": [quote]}}]}}
    if path == "/v1/finance/search":
        return {"quotes": [{"symbol": "AAA", "longname": "AAA Corp", "quoteType": "EQUITY", "exchDisp": "NYSE"}]}
    raise AssertionError(f"unexpected request {path}")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(market_data, "_fetch_json", fake_fetch_json)
    market_data.clear_cache()
    db.path = tmp_path / "api.db"
    with TestClient(app) as c:
        yield c
    market_data.clear_cache()


def main_portfolio(client: TestClient) -> dict:
    pid = client.get("/api/portfolios").json()[0]["id"]
    return client.get(f"/api/portfolios/{pid}").json()


def test_quote_search_and_unknown_symbol(client):
    assert client.get("/api/quote/aaa").json()["price"] == 100
    assert client.get("/api/search", params={"q": "aaa"}).json()[0]["symbol"] == "AAA"
    res = client.get("/api/quote/ZZZ")
    assert res.status_code == 404
    assert "delisted" in res.json()["error"]
    assert client.get("/api/quote/bad symbol!").status_code == 400


def test_market_orders_update_the_portfolio(client):
    pid = main_portfolio(client)["id"]
    res = client.post(f"/api/portfolios/{pid}/orders", json={"symbol": "AAA", "side": "buy", "dollars": 1000})
    assert res.status_code == 201
    assert res.json()["transaction"]["qty"] == 10

    p = main_portfolio(client)
    assert p["cash"] == 99_000
    assert p["positions"][0]["symbol"] == "AAA"
    assert p["transactions"][0]["side"] == "buy"

    res = client.post(f"/api/portfolios/{pid}/orders", json={"symbol": "AAA", "side": "sell", "qty": 11})
    assert res.status_code == 400
    assert "only own 10 AAA" in res.json()["error"]


def test_short_and_cover(client):
    pid = main_portfolio(client)["id"]
    client.post(f"/api/portfolios/{pid}/orders", json={"symbol": "BBB", "side": "short", "qty": 10})
    p = main_portfolio(client)
    assert p["positions"][0]["side"] == "short"
    assert p["shortValue"] == 500
    res = client.post(f"/api/portfolios/{pid}/orders", json={"symbol": "BBB", "side": "buy", "qty": 1})
    assert "use Cover" in res.json()["error"]
    client.post(f"/api/portfolios/{pid}/orders", json={"symbol": "BBB", "side": "cover", "qty": 10})
    assert main_portfolio(client)["positions"] == []


def test_limit_orders_rest_until_marketable(client):
    pid = main_portfolio(client)["id"]
    resting = client.post(f"/api/portfolios/{pid}/orders",
                          json={"symbol": "AAA", "side": "buy", "type": "limit", "qty": 1, "limitPrice": 90}).json()
    assert resting["status"] == "open"
    filled = client.post(f"/api/portfolios/{pid}/orders",
                         json={"symbol": "AAA", "side": "buy", "type": "limit", "qty": 1, "limitPrice": 110}).json()
    assert filled["status"] == "filled"
    cancelled = client.delete(f"/api/portfolios/{pid}/orders/{resting['order']['id']}").json()
    assert cancelled["status"] == "cancelled"


def test_bot_lifecycle_and_preview(client):
    pid = main_portfolio(client)["id"]
    catalog = client.get("/api/bot-builder").json()
    template = next(t for t in catalog["templates"] if t["id"] == "dca")
    config = {**template["config"], "name": "My DCA", "universe": {"source": "list", "symbols": ["AAA", "BBB"]}}

    preview = client.post("/api/bots/preview", json={"config": config, "portfolioId": pid}).json()
    assert {r["symbol"] for r in preview["results"]} == {"AAA", "BBB"}
    assert all(r["intent"]["side"] == "buy" for r in preview["results"])  # never traded -> buy now

    bot = client.post("/api/bots", json={"config": config, "portfolioId": pid, "templateId": "dca"}).json()
    assert bot["name"] == "My DCA"
    paused = client.patch(f"/api/bots/{bot['id']}", json={"active": False}).json()
    assert paused["status"] == "Paused"
    assert client.delete(f"/api/bots/{bot['id']}").status_code == 204
    assert client.get("/api/bots").json() == []


def test_invalid_bot_gets_a_readable_error(client):
    pid = main_portfolio(client)["id"]
    res = client.post("/api/bots", json={"config": {"universe": {"source": "list", "symbols": ["AAA"]}},
                                         "portfolioId": pid})
    assert res.status_code == 400
    assert res.json() == {"error": "Add at least one rule"}


def test_backtest_runs_every_listed_template(client):
    templates = client.get("/api/bot-builder").json()["templates"]
    for t in templates:
        config = {**t["config"], "interval": "1d", "universe": {
            **t["config"]["universe"], "source": "list", "symbols": ["AAA", "BBB"]}}
        res = client.post("/api/backtest", json={"config": config, "range": "1y"})
        assert res.status_code == 200, (t["id"], res.text)
        body = res.json()
        assert body["metrics"]["startingCash"] == 10_000
        assert len(body["equity"]) == len(body["benchmark"]) > 200


def test_offline_errors_are_friendly(client, monkeypatch):
    class Offline:
        async def get(self, *args, **kwargs):
            raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(market_data, "_fetch_json", REAL_FETCH_JSON)  # undo the fixture's fake
    monkeypatch.setattr(market_data, "_http", lambda: Offline())
    market_data.clear_cache()
    res = client.get("/api/quote/AAA")
    assert res.status_code == 503
    assert res.json()["error"] == market_data.OFFLINE_MESSAGE


def test_unknown_api_route_is_json_404(client):
    res = client.get("/api/nope")
    assert res.status_code == 404
    assert res.json() == {"error": "Not found"}
