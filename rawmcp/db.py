"""
Postgres access, with every safety rule in one place.

Each tool call runs inside its own transaction, set up like this:

  BEGIN READ ONLY                      1. Postgres itself refuses INSERT/UPDATE/DELETE/DDL
  set_config('statement_timeout')      2. a runaway query is cancelled by the server
  <statement, as a prepared statement> 3. "SELECT 1; DROP TABLE x" is rejected: one statement only
  ROLLBACK                             4. always; nothing a call does is ever committed

No single rule is trusted alone. Scoped auth (auth.py) adds two more: a scope
check using the planner (tables_read_by), and a per-principal Postgres role
that only has SELECT grants on what it may read.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg

log = logging.getLogger(__name__)

# Prepended to the model's SQL for the scope check. Error positions Postgres reports
# for that statement are shifted by its length.
EXPLAIN_PREFIX = "EXPLAIN (VERBOSE, FORMAT JSON) "


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool  # more rows existed than we returned
    status: str      # Postgres's command tag, e.g. "SELECT 3" or "SHOW"

    def to_dict(self) -> dict[str, Any]:
        return {
            "columns": self.columns,
            "rows": self.rows,
            "row_count": len(self.rows),
            "truncated": self.truncated,
        }


class ReadSession:
    """Run statements inside one read-only transaction."""

    def __init__(self, cursor: psycopg.Cursor):
        self._cur = cursor

    def run(self, query: str, params: Any = None, *, max_rows: int = 1000) -> QueryResult:
        # prepare=True makes psycopg use the extended query protocol (Parse/Bind/Execute).
        # Postgres only accepts one statement per Parse message, which closes the
        # "SELECT 1; DROP TABLE x" trick. Without it, psycopg sends parameterless
        # queries with the simple protocol, which runs every statement in the string.
        self._cur.execute(query, params, prepare=True)  # type: ignore[arg-type]

        if self._cur.description is None:  # e.g. SET, which returns no rows
            return QueryResult([], [], False, self._cur.statusmessage or "")

        columns = [col.name for col in self._cur.description]
        # Fetch one more than allowed so we can tell the model the result was cut off.
        fetched = self._cur.fetchmany(max_rows + 1)
        rows = [[_jsonable(v) for v in row] for row in fetched[:max_rows]]
        return QueryResult(columns, rows, len(fetched) > max_rows, self._cur.statusmessage or "")

    def tables_read_by(self, query: str) -> set[tuple[str, str]]:
        """Every (schema, table) a statement reads, according to Postgres's own planner.

        EXPLAIN plans the statement without running it. Postgres has already resolved
        everything a hand-written SQL parser would get wrong: quoted names, search_path,
        CTEs, subqueries, and views (which the planner expands to their base tables).

        What it can't see is SQL hidden inside a function call, such as
        query_to_xml('select * from hr.employees', ...). That is why each principal
        also runs as its own Postgres role: the GRANTs catch what this check misses.

        Only statements EXPLAIN accepts (SELECT, WITH, VALUES, TABLE...) pass. SHOW or
        EXPLAIN itself raise a syntax error, so they fail closed.
        """
        self._cur.execute(EXPLAIN_PREFIX + query, prepare=True)
        plan = self._cur.fetchone()[0]  # type: ignore[index]  # psycopg decodes the JSON
        found: set[tuple[str, str]] = set()
        stack = [plan[0]["Plan"]]
        while stack:  # walk the plan tree: each node lists its children under "Plans"
            node = stack.pop()
            if "Relation Name" in node:
                found.add((node["Schema"], node["Relation Name"]))
            stack.extend(node.get("Plans", []))
        return found


class Database:
    def __init__(self, dsn: str, *, statement_timeout_ms: int = 5000):
        self.dsn = dsn
        self.statement_timeout_ms = statement_timeout_ms
        self._conn: psycopg.Connection | None = None

    def _connection(self) -> psycopg.Connection:
        # Connect lazily: the server can start and answer initialize even if the
        # database is down. The model then gets a readable error on its first call.
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self.dsn, autocommit=False, application_name="rawmcp")
            # Every transaction psycopg starts on this connection is BEGIN READ ONLY.
            self._conn.read_only = True
            log.info("Connected to Postgres")
        return self._conn

    @contextmanager
    def read_only(self) -> Iterator[ReadSession]:
        conn = self._connection()
        try:
            with conn.cursor() as cur:
                # The `true` makes this SET LOCAL: it ends with the transaction. Running
                # this SELECT first also means the model's statement can't switch the
                # transaction back to READ WRITE: Postgres only allows that before any query.
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (f"{self.statement_timeout_ms}ms",),
                )
                yield ReadSession(cur)
        finally:
            if conn.broken or conn.closed:
                self._conn = None  # reconnect on the next call
            else:
                conn.rollback()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def _jsonable(value: Any) -> Any:
    """Make a Postgres value safe for JSON. Most types (dates, Decimal, UUID) are
    stringified later by json.dumps(default=str). bytea needs care, or it would show
    as a Python repr."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    return value


def describe_pg_error(exc: psycopg.Error, *, position_offset: int = 0) -> str:
    """Turn a driver exception into a message written for the model to act on.

    position_offset: characters we prepended to the model's SQL, so the reported
    position points into the SQL the model actually wrote.
    """
    diag = exc.diag
    if diag.message_primary is None:  # connection-level failures carry no diagnostics
        return f"Database error: {str(exc).strip()}"
    parts = [f"{diag.severity or 'ERROR'} {diag.sqlstate}: {diag.message_primary}"]
    if diag.statement_position:
        position = int(diag.statement_position) - position_offset
        if position > 0:
            parts.append(f"at character {position}")
    if diag.message_detail:
        parts.append(f"Detail: {diag.message_detail}")
    if diag.message_hint:
        parts.append(f"Hint: {diag.message_hint}")
    return "\n".join(parts)
