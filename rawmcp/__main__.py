"""Entry point.

    rawmcp              run the server over stdio
    rawmcp new-token    print a fresh token and the hash to put in the config

Configuration comes from environment variables, which is how MCP clients pass
settings to stdio servers (the MCP spec says stdio servers take credentials
from the environment, not from an HTTP-style auth flow):

  DATABASE_URL                 required, e.g. postgresql://localhost/rawmcp_demo
  RAWMCP_TOKEN                 required, the caller's secret token
  RAWMCP_CONFIG                principals file, default ./rawmcp.toml
  RAWMCP_STATEMENT_TIMEOUT_MS  default 5000
  RAWMCP_LOG_LEVEL             default INFO
"""
from __future__ import annotations

import logging
import os
import sys

from psycopg.conninfo import make_conninfo

from . import __version__
from .auth import ConfigError, Principal, TokenStore, hash_token, new_token
from .db import Database
from .pg_tools import build_pg_tools
from .server import McpServer
from .transport import serve_stdio

log = logging.getLogger("rawmcp")

INSTRUCTIONS = (
    "Read-only access to a PostgreSQL database. Call list_tables first, then describe_table "
    "on the tables you need, then query. Every query runs in a read-only transaction, and "
    "you can only see the tables your token is scoped to."
)


def build_server(dsn: str, principal: Principal, *, statement_timeout_ms: int = 5000) -> McpServer:
    if principal.db_user:
        # Same host and database, but log in as this principal's own Postgres role.
        dsn = make_conninfo(dsn, user=principal.db_user)
    db = Database(dsn, statement_timeout_ms=statement_timeout_ms)
    return McpServer(
        name="rawmcp-postgres",
        version=__version__,
        tools=build_pg_tools(db, principal),
        instructions=INSTRUCTIONS,
        principal=principal,
        on_close=db.close,
    )


def _print_new_token() -> None:
    token = new_token()
    print(f"token:        {token}")
    print(f"token_sha256: {hash_token(token)}")
    print("\nPut token_sha256 in rawmcp.toml. Give the token to the client. It is not stored anywhere.")


def main() -> None:
    args = sys.argv[1:]
    if args == ["new-token"]:
        return _print_new_token()
    if args:
        sys.exit("usage: rawmcp [new-token]")

    logging.basicConfig(
        stream=sys.stderr,  # never stdout: that's the protocol channel
        level=os.environ.get("RAWMCP_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("rawmcp: set DATABASE_URL, e.g. postgresql://localhost/rawmcp_demo")

    # Fail closed: no valid config or no valid token means no server at all.
    config_path = os.environ.get("RAWMCP_CONFIG", "rawmcp.toml")
    try:
        store = TokenStore.from_file(config_path)
    except ConfigError as exc:
        sys.exit(f"rawmcp: {exc}")
    principal = store.authenticate(os.environ.get("RAWMCP_TOKEN"))
    if principal is None:
        sys.exit("rawmcp: RAWMCP_TOKEN is missing or not recognised")
    log.info("Authenticated as principal %r", principal.name)

    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    timeout = int(os.environ.get("RAWMCP_STATEMENT_TIMEOUT_MS", "5000"))
    server = build_server(dsn, principal, statement_timeout_ms=timeout)
    try:
        serve_stdio(server)
    finally:
        server.close()


if __name__ == "__main__":
    main()
