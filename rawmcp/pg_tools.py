"""
The Postgres tools the model sees.

Typical flow for a model answering "who are our best customers?":
  list_tables        -> learns customers, orders, order_items exist
  describe_table     -> learns orders.customer_id references customers.id
  query              -> writes the JOIN

Tool descriptions are prompts: the model reads them to decide what to call and how.

Every tool respects the caller's table scopes:
  list_tables     only shows tables the caller may read
  describe_table  treats a forbidden table exactly like a missing one
  query           asks the planner which tables the SQL reads, and refuses if any is out of scope
"""
from __future__ import annotations

import functools
from typing import Any, Callable

import psycopg

from .auth import Principal
from .db import EXPLAIN_PREFIX, Database, describe_pg_error
from .tools import Tool, ToolError

DEFAULT_ROWS = 100
MAX_ROWS = 1000


def _pg_errors(handler: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
    """Database failures become tool errors, so the model sees them and can fix its query."""

    @functools.wraps(handler)
    def wrapper(args: dict[str, Any]) -> Any:
        try:
            return handler(args)
        except psycopg.Error as exc:
            raise ToolError(describe_pg_error(exc)) from exc

    return wrapper


_LIST_TABLES_SQL = """
SELECT n.nspname AS schema,
       c.relname AS name,
       CASE c.relkind
           WHEN 'r' THEN 'table' WHEN 'p' THEN 'table'
           WHEN 'v' THEN 'view'  WHEN 'm' THEN 'materialized view'
           WHEN 'f' THEN 'foreign table'
       END AS kind,
       NULLIF(c.reltuples, -1)::bigint AS estimated_rows,
       obj_description(c.oid, 'pg_class') AS comment
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND NOT c.relispartition
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\\_toast%%'
  AND (%(schema)s::text IS NULL OR n.nspname = %(schema)s::text)
ORDER BY 1, 2
"""

# format('%I.%I') quotes identifiers the Postgres way; to_regclass returns NULL
# instead of raising when the table doesn't exist. (%% escapes % for psycopg.)
_RESOLVE_TABLE_SQL = "SELECT to_regclass(format('%%I.%%I', %s::text, %s::text))::oid"

_COLUMNS_SQL = """
SELECT a.attname AS name,
       format_type(a.atttypid, a.atttypmod) AS type,
       NOT a.attnotnull AS nullable,
       pg_get_expr(d.adbin, d.adrelid) AS default,
       col_description(a.attrelid, a.attnum) AS comment
FROM pg_attribute a
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""

# pg_get_constraintdef prints constraints as readable SQL, e.g.
# "FOREIGN KEY (customer_id) REFERENCES customers(id)".
_CONSTRAINTS_SQL = """
SELECT conname AS name, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE conrelid = %s
ORDER BY CASE contype WHEN 'p' THEN 0 WHEN 'f' THEN 1 WHEN 'u' THEN 2 ELSE 3 END, conname
"""

_REFERENCED_BY_SQL = """
SELECT conrelid::regclass::text AS from_table, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE confrelid = %s AND contype = 'f'
ORDER BY 1
"""

_INDEXES_SQL = "SELECT pg_get_indexdef(indexrelid) AS definition FROM pg_index WHERE indrelid = %s ORDER BY 1"


def _records(result) -> list[dict[str, Any]]:
    return [dict(zip(result.columns, row)) for row in result.rows]


def build_pg_tools(db: Database, principal: Principal) -> list[Tool]:
    @_pg_errors
    def list_tables(args: dict[str, Any]) -> Any:
        with db.read_only() as s:
            tables = _records(s.run(_LIST_TABLES_SQL, {"schema": args.get("schema")}, max_rows=MAX_ROWS))
        return [t for t in tables if principal.can_read_table(t["schema"], t["name"])]

    @_pg_errors
    def describe_table(args: dict[str, Any]) -> Any:
        schema, table = args.get("schema", "public"), args["table"]
        if not principal.can_read_table(schema, table):
            # Same message as a missing table, so callers can't probe for what exists.
            raise ToolError(f"Table {schema}.{table} not found. Use list_tables to see what exists.")
        with db.read_only() as s:
            oid = s.run(_RESOLVE_TABLE_SQL, (schema, table)).rows[0][0]
            if oid is None:
                raise ToolError(f"Table {schema}.{table} not found. Use list_tables to see what exists.")
            return {
                "table": f"{schema}.{table}",
                "columns": _records(s.run(_COLUMNS_SQL, (oid,))),
                "constraints": _records(s.run(_CONSTRAINTS_SQL, (oid,))),
                "referenced_by": _records(s.run(_REFERENCED_BY_SQL, (oid,))),
                "indexes": [r[0] for r in s.run(_INDEXES_SQL, (oid,)).rows],
            }

    @_pg_errors
    def query(args: dict[str, Any]) -> Any:
        max_rows = args.get("max_rows", DEFAULT_ROWS)
        if not 1 <= max_rows <= MAX_ROWS:
            raise ToolError(f"max_rows must be between 1 and {MAX_ROWS}")
        with db.read_only() as s:
            if not principal.reads_all_tables:
                _check_table_scopes(s, args["sql"])
            result = s.run(args["sql"], max_rows=max_rows)
        out = result.to_dict()
        if result.truncated:
            out["note"] = f"Only the first {max_rows} rows are shown. Add a LIMIT or aggregate instead."
        return out

    def _check_table_scopes(session, sql: str) -> None:
        try:
            tables = session.tables_read_by(sql)
        except psycopg.Error as exc:
            message = describe_pg_error(exc, position_offset=len(EXPLAIN_PREFIX))
            if isinstance(exc, psycopg.errors.SyntaxError):
                message += (
                    "\nWith this token, only statements Postgres can EXPLAIN (SELECT, WITH, VALUES, "
                    "TABLE) are allowed, because their tables must be checked first."
                )
            raise ToolError(message) from exc
        denied = sorted(f"{sch}.{tbl}" for sch, tbl in tables if not principal.can_read_table(sch, tbl))
        if denied:
            raise ToolError(
                f"Permission denied: this token can't read {', '.join(denied)}. "
                "Use list_tables to see what you can read."
            )

    return [
        Tool(
            name="list_tables",
            description=(
                "List tables and views in the database with their schema, kind, approximate row "
                "count and comment. Start here to learn what data exists."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "schema": {"type": "string", "description": "Only list this schema, e.g. 'public'. Omit for all."}
                },
                "additionalProperties": False,
            },
            handler=list_tables,
        ),
        Tool(
            name="describe_table",
            description=(
                "Show a table's columns (type, nullability, default, comment), constraints "
                "(primary key, foreign keys, checks), the tables that reference it, and its indexes. "
                "Use it before writing a query, to get column names and join keys right."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "table": {"type": "string", "description": "Table name without schema, e.g. 'orders'"},
                    "schema": {"type": "string", "description": "Schema name. Defaults to 'public'."},
                },
                "required": ["table"],
                "additionalProperties": False,
            },
            handler=describe_table,
        ),
        Tool(
            name="query",
            description=(
                "Run one read-only SQL statement (SELECT, WITH, EXPLAIN, SHOW) and get the rows back "
                "as JSON. Writes are rejected and only one statement per call is allowed. Long-running "
                f"statements are cancelled. Returns at most max_rows rows (default {DEFAULT_ROWS}), so "
                "prefer aggregates and LIMIT over fetching whole tables."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "A single SQL statement"},
                    "max_rows": {
                        "type": "integer",
                        "description": f"Most rows to return, 1-{MAX_ROWS}. Default {DEFAULT_ROWS}.",
                    },
                },
                "required": ["sql"],
                "additionalProperties": False,
            },
            handler=query,
        ),
    ]
