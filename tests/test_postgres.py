"""Postgres integration tests, run against the seeded demo database.

    createdb rawmcp_demo && psql -d rawmcp_demo -f examples/seed.sql
    RAWMCP_TEST_DSN=postgresql://localhost/rawmcp_demo python -m unittest -v

Skipped when the database can't be reached.
"""
from __future__ import annotations

import json
import os
import unittest

import psycopg

from rawmcp.auth import Principal
from rawmcp.db import Database
from rawmcp.pg_tools import build_pg_tools
from rawmcp.server import McpServer

DSN = os.environ.get("RAWMCP_TEST_DSN", "dbname=rawmcp_demo")


def _db_available() -> bool:
    try:
        with psycopg.connect(DSN, connect_timeout=2) as conn:
            return conn.execute("SELECT to_regclass('public.orders') IS NOT NULL").fetchone()[0]
    except psycopg.Error:
        return False


@unittest.skipUnless(_db_available(), f"seeded demo database not reachable at {DSN!r}")
class PostgresToolTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(DSN, statement_timeout_ms=500)
        self.addCleanup(self.db.close)
        # Full access, connecting as the superuser in DSN: these tests are about the
        # tools and the read-only layers. Scoped access is tested in test_scopes.py.
        admin = Principal("admin", frozenset({"tool:*", "table:*.*"}))
        self.server = McpServer("test", "0", build_pg_tools(self.db, admin))
        self._id = 0
        self.rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t"}})

    def rpc(self, method, params):
        self._id += 1
        return self.server.handle(json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}))

    def call(self, tool, **arguments):
        """Call a tool. Returns (is_error, payload): parsed JSON on success, the message on error."""
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments})["result"]
        text = result["content"][0]["text"]
        return result["isError"], (text if result["isError"] else json.loads(text))

    def order_count(self) -> int:
        with psycopg.connect(DSN) as conn:
            return conn.execute("SELECT count(*) FROM orders").fetchone()[0]


class DiscoveryTests(PostgresToolTests):
    def test_list_tables(self):
        is_error, tables = self.call("list_tables")
        self.assertFalse(is_error)
        names = {(t["schema"], t["name"]) for t in tables}
        self.assertTrue({("public", "orders"), ("public", "customers"), ("hr", "employees")} <= names)

    def test_list_tables_filtered_by_schema(self):
        _, tables = self.call("list_tables", schema="hr")
        self.assertEqual([t["name"] for t in tables], ["employees"])

    def test_describe_table_shows_join_keys(self):
        is_error, info = self.call("describe_table", table="orders")
        self.assertFalse(is_error)
        self.assertEqual([c["name"] for c in info["columns"]], ["id", "customer_id", "status", "ordered_at"])
        definitions = " ".join(c["definition"] for c in info["constraints"])
        self.assertIn("FOREIGN KEY (customer_id) REFERENCES customers(id)", definitions)
        self.assertEqual(info["referenced_by"][0]["from_table"], "order_items")

    def test_describe_missing_table_is_a_tool_error(self):
        is_error, message = self.call("describe_table", table="nope")
        self.assertTrue(is_error)
        self.assertIn("list_tables", message)

    def test_describe_table_name_is_not_injectable(self):
        is_error, _ = self.call("describe_table", table="orders; DROP TABLE orders")
        self.assertTrue(is_error)


class QueryTests(PostgresToolTests):
    def test_select(self):
        is_error, out = self.call("query", sql="SELECT name, country FROM customers WHERE country = 'IN'")
        self.assertFalse(is_error)
        self.assertEqual(out["columns"], ["name", "country"])
        self.assertEqual(out["rows"], [["Asha Verma", "IN"]])

    def test_percent_signs_are_not_placeholders(self):
        _, out = self.call("query", sql="SELECT count(*) FROM customers WHERE email LIKE '%@example.com'")
        self.assertEqual(out["rows"], [[5]])

    def test_truncation_is_reported(self):
        _, out = self.call("query", sql="SELECT * FROM generate_series(1, 50)", max_rows=10)
        self.assertEqual(out["row_count"], 10)
        self.assertTrue(out["truncated"])
        self.assertIn("note", out)

    def test_non_json_types_are_serialized(self):
        _, out = self.call("query", sql="SELECT now() AS ts, 1.5::numeric AS n, '\\xdead'::bytea AS b")
        self.assertIsInstance(out["rows"][0][0], str)
        self.assertEqual(out["rows"][0][2], "\\xdead")

    def test_sql_error_is_readable_and_recoverable(self):
        is_error, message = self.call("query", sql="SELECT * FROM ordrs")
        self.assertTrue(is_error)
        self.assertIn('relation "ordrs" does not exist', message)
        # The same connection must keep working after an error.
        self.assertFalse(self.call("query", sql="SELECT 1")[0])

    def test_explain_and_show_are_allowed(self):
        self.assertFalse(self.call("query", sql="EXPLAIN SELECT * FROM orders")[0])
        self.assertFalse(self.call("query", sql="SHOW server_version")[0])


class SafetyTests(PostgresToolTests):
    """Each of these is an attempt to change data. Every one must fail and change nothing."""

    def assert_blocked(self, sql, expected_message):
        before = self.order_count()
        is_error, message = self.call("query", sql=sql)
        self.assertTrue(is_error, f"{sql!r} was not blocked")
        self.assertIn(expected_message, message)
        self.assertEqual(self.order_count(), before)

    def test_plain_write(self):
        self.assert_blocked("DELETE FROM orders", "read-only transaction")

    def test_ddl(self):
        self.assert_blocked("DROP TABLE order_items", "read-only transaction")

    def test_write_hidden_in_cte(self):
        self.assert_blocked("WITH d AS (DELETE FROM orders RETURNING *) SELECT count(*) FROM d", "read-only")

    def test_stacked_statements(self):
        self.assert_blocked("SELECT 1; DELETE FROM orders", "multiple commands")

    def test_commit_then_write(self):
        self.assert_blocked("COMMIT; DELETE FROM orders", "multiple commands")

    def test_switching_transaction_to_read_write(self):
        self.assert_blocked("SET TRANSACTION READ WRITE", "must be set before any query")

    def test_statement_timeout(self):
        is_error, message = self.call("query", sql="SELECT pg_sleep(3)")
        self.assertTrue(is_error)
        self.assertIn("statement timeout", message)


del PostgresToolTests  # base class only; don't run it on its own


if __name__ == "__main__":
    unittest.main()
