# StockSim

A paper-trading stock simulator that uses real, live market data. You trade with virtual money, either by hand or with automated strategy bots, and you can backtest strategies on historical prices before deploying them.

## Features

- **Live quotes** for any stock, ETF or index on Yahoo Finance, streamed to the browser every 10 seconds over Server-Sent Events. No API key is needed.
- **Trading**: buy, sell, **short** and **cover**, with market, limit and stop orders. Buy by share count or dollar amount (fractional shares), with an optional per-trade commission. Shorts follow Reg-T style margin: 150% collateral, with a forced cover if equity falls below 30% of the shorts' value.
- **Multiple portfolios**, each with its own starting cash. Portfolios can be reset or deleted.
- **Rule-based bots** that you build in three steps:
  1. **Which stocks**: a hand-picked list (or ready-made lists such as the Dow 30 or sector ETFs), a live Yahoo screener (Day Gainers, Most Active, Undervalued Large Caps, …), your watchlist, or the portfolio's current holdings. Optional filters narrow this down by characteristics such as price, volatility, volume, market cap or P/E.
  2. **When**: conditions that compare metrics with numbers or with each other (`>`, `<`, `=`, `crosses above/below`), combined with all/any. Metrics include price, % change over N bars, today's change, SMA/EMA, N-bar highs and lows, RSI, an annualized volatility score, ATR %, volume and relative volume, fundamentals, and the bot's own position (shares held, profit %, bars held, bars since last trade).
  3. **What**: buy, sell, short or cover, sized by shares, dollars, % of buying power, % of portfolio value or % of the position.

  Safety limits apply on top: stop-loss, take-profit, maximum open positions, maximum position size and a cooldown between trades. Bots check their rules every 30 seconds against live prices, and each rule acts at most once per bar per stock.
- **Templates**: seven ready-made bots, each with a full explanation (how it works, what it's good for, what to watch out for). They are dollar-cost averaging, moving-average crossover, RSI mean reversion, channel breakout, screener momentum, shorting overbought spikes, and buying dips in low-volatility stocks. Every template opens in the builder so you can change it.
- **Preview (dry run)**: runs a bot once against live data without trading. For each stock it shows which filters and conditions passed, with the actual values.
- **Backtester**: replays any bot over real history for every stock in its universe, sharing one cash balance. It reports CAGR, max drawdown, Sharpe ratio and win rate, compares against an equal-weight buy & hold, breaks results down per stock, and marks trades on a price chart. You can deploy a backtested bot live in one click.
- **Bot guide** (`#/docs`): a searchable, illustrated explanation of every bot option in plain English. Each option in the bot builder has a **?** link that opens its topic in a new tab. Content lives in `client/src/docs/topics.jsx` and illustrations in `client/src/docs/figures.jsx`. When you add a metric, add a `metric-<id>` topic too.
- **Leaderboard** that compares your portfolios. Give each strategy its own portfolio to see which one performs best.

## Architecture

- **Backend: Python 3.11+, FastAPI** (`server/stocksim/`). It handles market data, the paper broker, the bot engine, the backtester and persistence. The trading logic (indicators, accounting, rules, backtests) is plain Python with no framework dependencies, so it is easy to test in isolation.
- **Frontend: React + Vite** (`client/`). In development Vite proxies `/api` to the Python server. In production the Python server also serves the built UI.
- **Storage: SQLite** (`server/data/stocksim.db`). Portfolios, positions, orders, transactions and equity history live in normalized tables. Bot configs and state, which are nested documents always read and written whole, are stored as JSON columns. Changes are batched and written in one transaction a moment after they happen.
- **Live updates**: Server-Sent Events push prices and "portfolio/bot changed" notices to the browser. Background asyncio tasks fill limit/stop orders and check margin calls every 10s, run bots every 30s and record portfolio values every 5 minutes.

## Running it

Requires Python 3.11+ (with `venv`) and Node 18+. On Debian/Ubuntu, install venv support with `sudo apt install python3-venv`.

```bash
npm run setup      # npm install + creates server/.venv and installs the Python package
npm run dev        # API on :3001 (auto-reload), UI on http://localhost:5173
```

Production build (the API server also serves the UI):

```bash
npm run build
npm start          # http://localhost:3001
```

Tests: `npm test`, or `cd server && .venv/bin/pytest`. The API tests use a fake market data feed, so they run offline.

Configuration (environment variables): `PORT` (default 3001), `HOST` (default 127.0.0.1; use `0.0.0.0` when deploying), `DATABASE_PATH` (default `server/data/stocksim.db`). For testing outside market hours, `FORCE_MARKET_OPEN=1 npm run dev` lets bots trade at the last price. On first start, data from the old Node.js server's `server/data/db.json` is imported automatically.

## Project layout

```
server/
  pyproject.toml      Package metadata and dependencies (FastAPI, uvicorn, httpx; pytest for dev)
  stocksim/
    app.py            FastAPI routes, SSE stream, background loops, error handling
    market_data.py    Yahoo Finance quotes/history/search/screeners with async caching
    broker.py         Order placement, pending limit/stop orders, margin calls, valuation
    orders.py         Order ticket validation and limit/stop trigger rules
    accounting.py     Pure fill/cash/P&L/margin bookkeeping (shared with the backtester)
    indicators.py     SMA/EMA/RSI/ATR/volatility as memoized series
    bot_runner.py     Resolves each bot's stocks, loads live data, runs rules, places orders
    backtest.py       Multi-stock historical simulation and performance metrics
    store.py          SQLite persistence (schema, load, batched writes)
    rules/
      metrics.py      Every metric a condition can use
      engine.py       Evaluates filters/rules for one stock and sizes the resulting order
      validate.py     Validates bot configs from the client, with readable errors
      templates.py    Ready-made bots with explanations
      intervals.py    Bar sizes and history ranges
  tests/              pytest: core logic, SQLite round trips, end-to-end API
client/src/           React (Vite) UI; charts use TradingView lightweight-charts
```

## Extending the bot builder

- **New metric**: add an entry to `METRICS` in `server/stocksim/rules/metrics.py` with a label, group, unit, params and a function `fn(ctx, end, operand)` that returns a number, or `None` when there isn't enough data. Indicators that need history should be added to `Indicators` in `indicators.py` so they are computed once per stock. The metric appears in the builder automatically.
- **New template**: add a config to `TEMPLATES` in `server/stocksim/rules/templates.py`. The test suite checks that every template validates and backtests.

## Notes and limitations

- Market data comes from Yahoo Finance's unofficial public API and may be delayed. If that API changes, only `market_data.py` needs updating.
- When the market is closed, manual market orders fill at the last price. Bots wait for the market to open.
- Screener backtests use today's screener members for the whole period, which biases them toward recent winners. The app shows a warning when this applies.
- Options are not supported. There is no borrow fee on shorts.
- This is a single-user app with no authentication.
