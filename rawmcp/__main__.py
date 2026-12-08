"""Entry point.

    rawmcp                        serve one client over stdio
    rawmcp http [--host] [--port] serve many clients over Streamable HTTP
    rawmcp new-token              print a fresh token and the hash to put in the config

Configuration comes from environment variables, which is how MCP clients pass
settings to stdio servers:

  DATABASE_URL                 required, e.g. postgresql://localhost/rawmcp_demo
  RAWMCP_CONFIG                principals file, default ./rawmcp.toml
  RAWMCP_TOKEN                 stdio only: the caller's token. Over HTTP, each request
                               brings its own in the Authorization header instead.
  RAWMCP_ALLOWED_ORIGINS       HTTP only: extra browser origins to accept, comma-separated
  RAWMCP_STATEMENT_TIMEOUT_MS  default 5000
  RAWMCP_LOG_LEVEL             default INFO
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys

from psycopg.conninfo import make_conninfo

from . import __version__
from .auth import ConfigError, Principal, TokenStore, hash_token, new_token
from .db import Database
from .http_transport import LOOPBACK_HOSTS, McpHttpServer, SessionStore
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


def _setup_logging() -> None:
    logging.basicConfig(
        stream=sys.stderr,  # never stdout: in stdio mode that's the protocol channel
        level=os.environ.get("RAWMCP_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _load_settings() -> tuple[str, TokenStore, int]:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("rawmcp: set DATABASE_URL, e.g. postgresql://localhost/rawmcp_demo")
    # Fail closed: no valid config means no server at all.
    try:
        store = TokenStore.from_file(os.environ.get("RAWMCP_CONFIG", "rawmcp.toml"))
    except ConfigError as exc:
        sys.exit(f"rawmcp: {exc}")
    timeout = int(os.environ.get("RAWMCP_STATEMENT_TIMEOUT_MS", "5000"))
    return dsn, store, timeout


def run_stdio() -> None:
    dsn, store, timeout = _load_settings()
    principal = store.authenticate(os.environ.get("RAWMCP_TOKEN"))
    if principal is None:
        sys.exit("rawmcp: RAWMCP_TOKEN is missing or not recognised")
    log.info("Authenticated as principal %r", principal.name)

    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    server = build_server(dsn, principal, statement_timeout_ms=timeout)
    try:
        serve_stdio(server)
    finally:
        server.close()


def run_http(host: str, port: int) -> None:
    dsn, store, timeout = _load_settings()
    origins = frozenset(o.strip() for o in os.environ.get("RAWMCP_ALLOWED_ORIGINS", "").split(",") if o.strip())
    # Each new session gets its own server, for the principal whose token opened it.
    sessions = SessionStore(lambda principal: build_server(dsn, principal, statement_timeout_ms=timeout))
    httpd = McpHttpServer((host, port), tokens=store, sessions=sessions, allowed_origins=origins)

    if host not in LOOPBACK_HOSTS:
        log.warning(
            "Listening on %s, which other machines can reach. Bearer tokens travel in plain "
            "text over HTTP: put a TLS-terminating proxy in front before exposing this.",
            host,
        )
    log.info("MCP endpoint: http://%s:%d/mcp", host, httpd.server_address[1])

    def on_sigterm(signum, frame):
        # Docker, systemd and `kill` stop services with SIGTERM, not Ctrl+C. Handle it the
        # same way, so open sessions close their database connections cleanly.
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_sigterm)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
    finally:
        httpd.server_close()  # also closes every session's DB connection


def main() -> None:
    parser = argparse.ArgumentParser(prog="rawmcp", description="MCP server for PostgreSQL, no SDK.")
    commands = parser.add_subparsers(dest="command")
    http = commands.add_parser("http", help="serve over Streamable HTTP")
    http.add_argument("--host", default="127.0.0.1", help="address to listen on (default: 127.0.0.1)")
    http.add_argument("--port", type=int, default=8765, help="port to listen on (default: 8765)")
    commands.add_parser("new-token", help="print a fresh token and its hash")
    args = parser.parse_args()

    if args.command == "new-token":
        return _print_new_token()
    _setup_logging()
    if args.command == "http":
        run_http(args.host, args.port)
    else:
        run_stdio()


if __name__ == "__main__":
    main()
