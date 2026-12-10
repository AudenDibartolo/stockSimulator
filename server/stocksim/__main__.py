"""Start the API server: ``python -m stocksim [--reload]``.

Environment variables:
  PORT               port to listen on (default 3001; the Vite dev server proxies /api here)
  HOST               interface to bind (default 127.0.0.1; use 0.0.0.0 when deploying)
  DATABASE_PATH      SQLite file (default server/data/stocksim.db)
  FORCE_MARKET_OPEN  set to 1 to let bots trade outside market hours (testing)
"""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(prog="stocksim", description="Stock simulator API server")
    parser.add_argument("--reload", action="store_true", help="restart when code changes (development)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(
        "stocksim.app:app",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "3001")),
        reload=args.reload,
    )


if __name__ == "__main__":
    main()
