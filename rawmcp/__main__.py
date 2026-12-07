"""Entry point: `python -m rawmcp`.

Configuration comes from environment variables, which is how MCP clients pass
settings to stdio servers:

  DATABASE_URL                 required, e.g. postgresql://localhost/rawmcp_demo
  RAWMCP_STATEMENT_TIMEOUT_MS  default 5000
  RAWMCP_LOG_LEVEL             default INFO
"""
from __future__ import annotations

import logging
import os
import sys

from . import __version__
from .db import Database
from .pg_tools import build_pg_tools
from .server import McpServer
from .transport import serve_stdio

INSTRUCTIONS = (
    "Read-only access to a PostgreSQL database. Call list_tables first, then describe_table "
    "on the tables you need, then query. Every query runs in a read-only transaction."
)


def build_server(dsn: str, *, statement_timeout_ms: int = 5000) -> McpServer:
    db = Database(dsn, statement_timeout_ms=statement_timeout_ms)
    return McpServer(
        name="rawmcp-postgres",
        version=__version__,
        tools=build_pg_tools(db),
        instructions=INSTRUCTIONS,
    )


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,  # never stdout: that's the protocol channel
        level=os.environ.get("RAWMCP_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("rawmcp: set DATABASE_URL, e.g. postgresql://localhost/rawmcp_demo")

    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    timeout = int(os.environ.get("RAWMCP_STATEMENT_TIMEOUT_MS", "5000"))
    serve_stdio(build_server(dsn, statement_timeout_ms=timeout))


if __name__ == "__main__":
    main()
