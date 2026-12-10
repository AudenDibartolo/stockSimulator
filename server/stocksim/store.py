"""Persistence: an in-memory working set backed by SQLite.

The app keeps every portfolio and bot in memory as plain dicts (they're small,
and the trading code mutates them constantly). Changes are written to SQLite
shortly afterwards in a single transaction (see :meth:`Store.save`), which
keeps the write path simple and the database consistent even if the process
is killed mid-way.

Portfolios, positions, orders, transactions and equity snapshots are stored in
normalized tables. Bot configs, state and scan results are nested documents
that are only ever read and written whole, so they're stored as JSON columns.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .errors import NotFound

log = logging.getLogger(__name__)

SERVER_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = SERVER_DIR / "data" / "stocksim.db"
LEGACY_JSON_PATH = SERVER_DIR / "data" / "db.json"  # written by the earlier Node.js server
DEFAULT_WATCHLIST = ["AAPL", "MSFT", "NVDA", "TSLA", "SPY"]
SAVE_DELAY = 0.25  # seconds; batches bursts of changes into one write

SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolios (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    starting_cash REAL NOT NULL,
    commission    REAL NOT NULL DEFAULT 0,
    cash          REAL NOT NULL,
    realized_pnl  REAL NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL,
    sort_order    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
    symbol       TEXT NOT NULL,
    qty          REAL NOT NULL,          -- negative for a short position
    avg_cost     REAL NOT NULL,
    PRIMARY KEY (portfolio_id, symbol)
);
CREATE TABLE IF NOT EXISTS orders (
    id             TEXT PRIMARY KEY,
    portfolio_id   TEXT NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
    symbol         TEXT NOT NULL,
    side           TEXT NOT NULL,
    type           TEXT NOT NULL,
    qty            REAL NOT NULL,
    limit_price    REAL,
    stop_price     REAL,
    status         TEXT NOT NULL,        -- open | filled | cancelled | rejected
    created_at     INTEGER NOT NULL,
    closed_at      INTEGER,
    filled_price   REAL,
    transaction_id TEXT,
    reject_reason  TEXT
);
CREATE TABLE IF NOT EXISTS transactions (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,  -- insertion order, newest = highest
    id           TEXT NOT NULL UNIQUE,
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
    time         INTEGER NOT NULL,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL,
    qty          REAL NOT NULL,
    price        REAL NOT NULL,
    total        REAL NOT NULL,
    commission   REAL NOT NULL,
    realized_pnl REAL NOT NULL,
    order_type   TEXT,
    source       TEXT,                   -- manual | bot | system
    bot_id       TEXT,
    reason       TEXT
);
CREATE INDEX IF NOT EXISTS transactions_by_portfolio ON transactions (portfolio_id, seq);
CREATE TABLE IF NOT EXISTS equity_history (
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
    time         INTEGER NOT NULL,
    value        REAL NOT NULL,
    PRIMARY KEY (portfolio_id, time)
);
CREATE TABLE IF NOT EXISTS bots (
    id           TEXT PRIMARY KEY,
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    template_id  TEXT,
    config       TEXT NOT NULL,          -- JSON
    active       INTEGER NOT NULL,
    status       TEXT,
    state        TEXT NOT NULL,          -- JSON
    last_scan    TEXT,                   -- JSON
    last_error   TEXT,
    created_at   INTEGER NOT NULL,
    sort_order   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_log (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    id      TEXT NOT NULL UNIQUE,
    bot_id  TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
    time    INTEGER NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS bot_log_by_bot ON bot_log (bot_id, seq);
CREATE TABLE IF NOT EXISTS watchlist (
    position INTEGER PRIMARY KEY,
    symbol   TEXT NOT NULL
);
"""


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def now_ms() -> int:
    return int(time.time() * 1000)


def create_portfolio(name: str, starting_cash: float = 100_000, commission: float = 0) -> dict[str, Any]:
    return {
        "id": new_id(),
        "name": name,
        "startingCash": starting_cash,
        "commission": commission,
        "cash": starting_cash,
        "realizedPnl": 0,
        "positions": {},  # symbol -> {qty, avgCost}
        "orders": [],  # newest first: pending and historical limit/stop orders
        "transactions": [],  # newest first
        "equityHistory": [],  # oldest first: {time, value} snapshots
        "createdAt": now_ms(),
    }


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, separators=(",", ":"))


def _ids_json(rows: list[dict[str, Any]], key: str = "id") -> str:
    return json.dumps([r[key] for r in rows])


class Store:
    def __init__(self, path: str | os.PathLike | None = None) -> None:
        self.path = Path(path or os.environ.get("DATABASE_PATH") or DEFAULT_DB_PATH)
        self.portfolios: list[dict[str, Any]] = []
        self.bots: list[dict[str, Any]] = []
        self.watchlist: list[str] = []
        self._conn: sqlite3.Connection | None = None
        self._save_handle: asyncio.TimerHandle | None = None

    # ---- lifecycle -------------------------------------------------------------

    def open(self) -> Store:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, isolation_level=None)  # explicit BEGIN/COMMIT below
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        self._conn = conn
        self._load()
        if not self.portfolios:
            self._seed()  # written on the next save, after any legacy bots are migrated
        return self

    def close(self) -> None:
        if self._conn is not None:
            self.flush()
            self._conn.close()
            self._conn = None

    def _seed(self) -> None:
        """First run: import data from the old Node.js server if present, else start fresh."""
        legacy = LEGACY_JSON_PATH if self.path == DEFAULT_DB_PATH else None
        if legacy and legacy.exists():
            try:
                data = json.loads(legacy.read_text())
                self.portfolios = data.get("portfolios") or []
                self.bots = data.get("bots") or []
                self.watchlist = data.get("watchlist") or list(DEFAULT_WATCHLIST)
                for b in self.bots:
                    for entry in b.setdefault("log", []):
                        entry.setdefault("id", new_id())
                log.info("Imported %d portfolios and %d bots from %s", len(self.portfolios), len(self.bots), legacy)
                if self.portfolios:
                    return
            except (OSError, ValueError) as err:
                log.warning("Could not import %s: %s", legacy, err)
        self.portfolios = [create_portfolio("Main")]
        self.bots = []
        self.watchlist = list(DEFAULT_WATCHLIST)

    # ---- lookups -------------------------------------------------------------------

    def find_portfolio(self, portfolio_id: str | None) -> dict[str, Any]:
        for p in self.portfolios:
            if p["id"] == portfolio_id:
                return p
        raise NotFound("Portfolio not found")

    def find_bot(self, bot_id: str | None) -> dict[str, Any]:
        for b in self.bots:
            if b["id"] == bot_id:
                return b
        raise NotFound("Bot not found")

    # ---- saving --------------------------------------------------------------------

    def save(self) -> None:
        """Schedule a write shortly; many changes in a burst become one transaction."""
        if self._save_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # not inside the server (scripts, tests): write now
            self.flush()
            return
        self._save_handle = loop.call_later(SAVE_DELAY, self.flush)

    def flush(self) -> None:
        if self._save_handle is not None:
            self._save_handle.cancel()
            self._save_handle = None
        if self._conn is None:
            return
        c = self._conn
        c.execute("BEGIN")
        try:
            self._write_all(c)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def _write_all(self, c: sqlite3.Connection) -> None:
        # Deleting a portfolio or bot cascades to its child rows.
        c.execute("DELETE FROM portfolios WHERE id NOT IN (SELECT value FROM json_each(?))", (_ids_json(self.portfolios),))
        c.execute("DELETE FROM bots WHERE id NOT IN (SELECT value FROM json_each(?))", (_ids_json(self.bots),))
        for i, p in enumerate(self.portfolios):
            self._write_portfolio(c, p, i)
        for i, b in enumerate(self.bots):
            self._write_bot(c, b, i)
        c.execute("DELETE FROM watchlist")
        c.executemany("INSERT INTO watchlist (position, symbol) VALUES (?, ?)", list(enumerate(self.watchlist)))

    @staticmethod
    def _write_portfolio(c: sqlite3.Connection, p: dict[str, Any], sort_order: int) -> None:
        pid = p["id"]
        c.execute(
            """INSERT INTO portfolios (id, name, starting_cash, commission, cash, realized_pnl, created_at, sort_order)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (id) DO UPDATE SET name = excluded.name, starting_cash = excluded.starting_cash,
                 commission = excluded.commission, cash = excluded.cash, realized_pnl = excluded.realized_pnl,
                 created_at = excluded.created_at, sort_order = excluded.sort_order""",
            (pid, p["name"], p["startingCash"], p.get("commission") or 0, p["cash"], p.get("realizedPnl") or 0,
             p["createdAt"], sort_order),
        )
        c.execute("DELETE FROM positions WHERE portfolio_id = ?", (pid,))
        c.executemany(
            "INSERT INTO positions (portfolio_id, symbol, qty, avg_cost) VALUES (?, ?, ?, ?)",
            [(pid, s, pos["qty"], pos["avgCost"]) for s, pos in p["positions"].items()],
        )

        # Orders change status over time, so upsert them; drop any no longer in memory.
        c.execute(
            "DELETE FROM orders WHERE portfolio_id = ? AND id NOT IN (SELECT value FROM json_each(?))",
            (pid, _ids_json(p["orders"])),
        )
        c.executemany(
            """INSERT INTO orders (id, portfolio_id, symbol, side, type, qty, limit_price, stop_price, status,
                 created_at, closed_at, filled_price, transaction_id, reject_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (id) DO UPDATE SET status = excluded.status, closed_at = excluded.closed_at,
                 filled_price = excluded.filled_price, transaction_id = excluded.transaction_id,
                 reject_reason = excluded.reject_reason""",
            [
                (o["id"], pid, o["symbol"], o["side"], o["type"], o["qty"], o.get("limitPrice"), o.get("stopPrice"),
                 o["status"], o["createdAt"], o.get("closedAt"), o.get("filledPrice"), o.get("transactionId"),
                 o.get("rejectReason"))
                for o in p["orders"]
            ],
        )

        # Transactions are immutable: insert new ones (oldest first, so seq follows time)
        # and delete any that were trimmed or reset away in memory.
        c.execute(
            "DELETE FROM transactions WHERE portfolio_id = ? AND id NOT IN (SELECT value FROM json_each(?))",
            (pid, _ids_json(p["transactions"])),
        )
        c.executemany(
            """INSERT OR IGNORE INTO transactions (id, portfolio_id, time, symbol, side, qty, price, total,
                 commission, realized_pnl, order_type, source, bot_id, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (t["id"], pid, t["time"], t["symbol"], t["side"], t["qty"], t["price"], t["total"],
                 t.get("commission") or 0, t.get("realizedPnl") or 0, t.get("orderType"), t.get("source"),
                 t.get("botId"), t.get("reason"))
                for t in reversed(p["transactions"])
            ],
        )

        c.execute(
            "DELETE FROM equity_history WHERE portfolio_id = ? AND time NOT IN (SELECT value FROM json_each(?))",
            (pid, _ids_json(p["equityHistory"], "time")),
        )
        c.executemany(
            "INSERT OR REPLACE INTO equity_history (portfolio_id, time, value) VALUES (?, ?, ?)",
            [(pid, e["time"], e["value"]) for e in p["equityHistory"]],
        )

    @staticmethod
    def _write_bot(c: sqlite3.Connection, b: dict[str, Any], sort_order: int) -> None:
        c.execute(
            """INSERT INTO bots (id, portfolio_id, name, template_id, config, active, status, state, last_scan,
                 last_error, created_at, sort_order)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (id) DO UPDATE SET portfolio_id = excluded.portfolio_id, name = excluded.name,
                 template_id = excluded.template_id, config = excluded.config, active = excluded.active,
                 status = excluded.status, state = excluded.state, last_scan = excluded.last_scan,
                 last_error = excluded.last_error, sort_order = excluded.sort_order""",
            (b["id"], b["portfolioId"], b["name"], b.get("templateId"), _json(b["config"]), int(bool(b["active"])),
             b.get("status"), _json(b["state"]), _json(b.get("lastScan")), b.get("lastError"), b["createdAt"],
             sort_order),
        )
        c.execute(
            "DELETE FROM bot_log WHERE bot_id = ? AND id NOT IN (SELECT value FROM json_each(?))",
            (b["id"], _ids_json(b["log"])),
        )
        c.executemany(
            "INSERT OR IGNORE INTO bot_log (id, bot_id, time, level, message) VALUES (?, ?, ?, ?, ?)",
            [(e["id"], b["id"], e["time"], e["level"], e["message"]) for e in reversed(b["log"])],
        )

    # ---- loading -------------------------------------------------------------------

    def _load(self) -> None:
        c = self._conn
        assert c is not None
        portfolios = {}
        for r in c.execute("SELECT * FROM portfolios ORDER BY sort_order"):
            portfolios[r["id"]] = {
                "id": r["id"], "name": r["name"], "startingCash": r["starting_cash"], "commission": r["commission"],
                "cash": r["cash"], "realizedPnl": r["realized_pnl"], "positions": {}, "orders": [],
                "transactions": [], "equityHistory": [], "createdAt": r["created_at"],
            }
        for r in c.execute("SELECT * FROM positions"):
            portfolios[r["portfolio_id"]]["positions"][r["symbol"]] = {"qty": r["qty"], "avgCost": r["avg_cost"]}
        for r in c.execute("SELECT * FROM orders ORDER BY created_at DESC"):
            order = {
                "id": r["id"], "symbol": r["symbol"], "side": r["side"], "type": r["type"], "qty": r["qty"],
                "status": r["status"], "createdAt": r["created_at"],
            }
            optional = {
                "limitPrice": r["limit_price"], "stopPrice": r["stop_price"], "closedAt": r["closed_at"],
                "filledPrice": r["filled_price"], "transactionId": r["transaction_id"],
                "rejectReason": r["reject_reason"],
            }
            order.update({k: val for k, val in optional.items() if val is not None})
            portfolios[r["portfolio_id"]]["orders"].append(order)
        for r in c.execute("SELECT * FROM transactions ORDER BY seq DESC"):
            portfolios[r["portfolio_id"]]["transactions"].append({
                "id": r["id"], "time": r["time"], "symbol": r["symbol"], "side": r["side"], "qty": r["qty"],
                "price": r["price"], "total": r["total"], "commission": r["commission"],
                "realizedPnl": r["realized_pnl"], "orderType": r["order_type"], "source": r["source"],
                "botId": r["bot_id"], "reason": r["reason"],
            })
        for r in c.execute("SELECT * FROM equity_history ORDER BY time"):
            portfolios[r["portfolio_id"]]["equityHistory"].append({"time": r["time"], "value": r["value"]})
        self.portfolios = list(portfolios.values())

        bots = {}
        for r in c.execute("SELECT * FROM bots ORDER BY sort_order"):
            bots[r["id"]] = {
                "id": r["id"], "name": r["name"], "portfolioId": r["portfolio_id"], "templateId": r["template_id"],
                "config": json.loads(r["config"]), "active": bool(r["active"]), "status": r["status"],
                "state": json.loads(r["state"]), "log": [],
                "lastScan": json.loads(r["last_scan"]) if r["last_scan"] else None,
                "lastError": r["last_error"], "createdAt": r["created_at"],
            }
        for r in c.execute("SELECT * FROM bot_log ORDER BY seq DESC"):
            bots[r["bot_id"]]["log"].append(
                {"id": r["id"], "time": r["time"], "level": r["level"], "message": r["message"]}
            )
        self.bots = list(bots.values())
        self.watchlist = [r["symbol"] for r in c.execute("SELECT symbol FROM watchlist ORDER BY position")]


db = Store()  # the app-wide instance; opened by the API on startup
