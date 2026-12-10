"""SQLite persistence: everything written comes back the same, and deletions stick."""

from __future__ import annotations

from stocksim.store import Store, create_portfolio


def make_bot(portfolio_id: str) -> dict:
    return {
        "id": "bot1", "name": "Test bot", "portfolioId": portfolio_id, "templateId": "sma",
        "config": {"interval": "1d", "rules": [{"id": "r1"}]}, "active": True, "status": "Starting",
        "state": {"positions": {"AAA": {"qty": 2, "avgCost": 10, "openedAt": 1}}, "lastTrade": {}, "fired": {},
                  "tradeCount": 1, "realizedPnl": 0},
        "log": [{"id": "l2", "time": 2, "level": "trade", "message": "BUY 2 AAA"},
                {"id": "l1", "time": 1, "level": "info", "message": "Bot created"}],
        "lastScan": None, "lastError": None, "createdAt": 1,
    }


def test_round_trip(tmp_path):
    path = tmp_path / "test.db"
    store = Store(path).open()
    assert [p["name"] for p in store.portfolios] == ["Main"]  # seeded on first open
    p = store.portfolios[0]
    p["cash"] = 900.5
    p["positions"]["AAA"] = {"qty": -3.5, "avgCost": 12.25}
    p["orders"].insert(0, {"id": "o1", "symbol": "AAA", "side": "buy", "type": "limit", "qty": 1,
                           "limitPrice": 9.5, "status": "open", "createdAt": 5})
    p["transactions"][:0] = [
        {"id": "t2", "time": 20, "symbol": "AAA", "side": "short", "qty": 3.5, "price": 12.25, "total": 42.88,
         "commission": 0, "realizedPnl": 0, "orderType": "market", "source": "manual", "botId": None, "reason": None},
        {"id": "t1", "time": 10, "symbol": "BBB", "side": "buy", "qty": 1, "price": 5, "total": 5,
         "commission": 0, "realizedPnl": 0, "orderType": "market", "source": "bot", "botId": "bot1", "reason": "x"},
    ]
    p["equityHistory"].append({"time": 100, "value": 1000})
    store.bots.append(make_bot(p["id"]))
    store.watchlist = ["SPY", "QQQ"]
    store.close()

    again = Store(path).open()
    assert again.portfolios == [p]
    assert again.bots == store.bots
    assert again.watchlist == ["SPY", "QQQ"]
    again.close()


def test_deletes_and_resets_persist(tmp_path):
    path = tmp_path / "test.db"
    store = Store(path).open()
    main = store.portfolios[0]
    second = create_portfolio("Second")
    store.portfolios.append(second)
    store.bots.append(make_bot(second["id"]))
    main["transactions"].insert(0, {"id": "t1", "time": 1, "symbol": "A", "side": "buy", "qty": 1, "price": 1,
                                    "total": 1})
    store.flush()

    # Delete the second portfolio (and its bot); reset the first one's history.
    store.portfolios.remove(second)
    store.bots.clear()
    main["transactions"].clear()
    store.close()

    again = Store(path).open()
    assert [p["name"] for p in again.portfolios] == ["Main"]
    assert again.portfolios[0]["transactions"] == []
    assert again.bots == []
    again.close()
