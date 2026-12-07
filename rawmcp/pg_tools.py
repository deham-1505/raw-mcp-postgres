"""
The Postgres tools the model sees.

Typical flow for a model answering "who are our best customers?":
  list_tables        -> learns customers, orders, order_items exist
  describe_table     -> learns orders.customer_id references customers.id
  query              -> writes the JOIN

Tool descriptions are prompts: the model reads them to decide what to call and how.
"""
from __future__ import annotations

import functools
from typing import Any, Callable

import psycopg

from .db import Database, describe_pg_error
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


def build_pg_tools(db: Database) -> list[Tool]:
    @_pg_errors
    def list_tables(args: dict[str, Any]) -> Any:
        with db.read_only() as s:
            return _records(s.run(_LIST_TABLES_SQL, {"schema": args.get("schema")}, max_rows=MAX_ROWS))

    @_pg_errors
    def describe_table(args: dict[str, Any]) -> Any:
        schema, table = args.get("schema", "public"), args["table"]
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
            result = s.run(args["sql"], max_rows=max_rows)
        out = result.to_dict()
        if result.truncated:
            out["note"] = f"Only the first {max_rows} rows are shown. Add a LIMIT or aggregate instead."
        return out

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
