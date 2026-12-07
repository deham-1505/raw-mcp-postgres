"""Scoped access against a real database, with the roles from examples/roles.sql.

    psql -d rawmcp_demo -f examples/seed.sql
    psql -d rawmcp_demo -f examples/roles.sql

Two independent layers are tested here:
  app layer  our code checks scopes (planner-based for SQL) and refuses early, with a clear message
  db layer   each principal connects as its own Postgres role, whose GRANTs Postgres enforces
Several tests switch one layer off on purpose, to prove the other holds on its own.
"""
from __future__ import annotations

import json
import os
import unittest

import psycopg

from rawmcp.__main__ import build_server
from rawmcp.auth import Principal

DSN = os.environ.get("RAWMCP_TEST_DSN", "dbname=rawmcp_demo")
PUBLIC_ONLY = frozenset({"tool:*", "table:public.*"})


def _roles_available() -> bool:
    try:
        with psycopg.connect(DSN, user="rawmcp_analyst", connect_timeout=2) as conn:
            return conn.execute("SELECT has_table_privilege('public.orders', 'SELECT')").fetchone()[0]
    except psycopg.Error:
        return False


@unittest.skipUnless(_roles_available(), "run examples/seed.sql and examples/roles.sql first")
class ScopedSession(unittest.TestCase):
    def session(self, scopes: frozenset[str], db_user: str | None):
        server = build_server(DSN, Principal("tester", scopes, db_user), statement_timeout_ms=2000)
        self.addCleanup(server.close)
        server.handle(json.dumps({
            "jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"},
        }))
        return server

    def call(self, server, tool, **arguments):
        reply = server.handle(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments},
        }))
        if "error" in reply:
            return True, reply["error"]["message"]
        result = reply["result"]
        text = result["content"][0]["text"]
        return result["isError"], (text if result["isError"] else json.loads(text))


class AnalystTests(ScopedSession):
    """The normal setup: both layers on."""

    def setUp(self):
        self.server = self.session(PUBLIC_ONLY, db_user="rawmcp_analyst")

    def test_hr_is_invisible_in_list_tables(self):
        _, tables = self.call(self.server, "list_tables")
        self.assertIn("orders", {t["name"] for t in tables})
        self.assertNotIn("hr", {t["schema"] for t in tables})

    def test_describing_a_forbidden_table_looks_like_a_missing_one(self):
        _, forbidden = self.call(self.server, "describe_table", schema="hr", table="employees")
        _, missing = self.call(self.server, "describe_table", schema="hr", table="nope")
        self.assertEqual(forbidden.replace("employees", "X"), missing.replace("nope", "X"))

    def test_allowed_query(self):
        is_error, out = self.call(self.server, "query", sql="SELECT count(*) FROM orders")
        self.assertFalse(is_error)
        self.assertEqual(out["rows"], [[6]])

    def test_error_position_points_into_the_models_sql(self):
        sql = "SELECT name, salary_usd FROM hr.employees"
        _, message = self.call(self.server, "query", sql=sql)
        # Postgres counts from 1, so the position of "hr" is its 0-based index + 1.
        self.assertIn(f"at character {sql.index('hr.') + 1}", message)

    def test_forbidden_table_in_a_subquery(self):
        is_error, message = self.call(
            self.server, "query", sql="SELECT name, (SELECT max(salary_usd) FROM hr.employees) FROM customers"
        )
        self.assertTrue(is_error)
        self.assertIn("permission denied for schema hr", message)

    def test_sql_hidden_in_a_function_is_stopped_by_the_database(self):
        # The planner sees only a function call here, so the app-layer check passes.
        # The role has no USAGE on schema hr, so Postgres refuses when the function runs.
        is_error, message = self.call(
            self.server, "query", sql="SELECT query_to_xml('SELECT * FROM hr.employees', true, false, '')"
        )
        self.assertTrue(is_error)
        self.assertIn("permission denied for schema hr", message)

    def test_cannot_switch_to_a_more_powerful_role(self):
        is_error, message = self.call(self.server, "query", sql="SELECT set_config('role', 'rawmcp_admin', true)")
        self.assertTrue(is_error)
        self.assertIn("permission denied to set role", message)

    def test_unexplainable_statements_are_refused(self):
        is_error, message = self.call(self.server, "query", sql="SHOW server_version")
        self.assertTrue(is_error)
        self.assertIn("only statements Postgres can EXPLAIN", message)


class AppLayerAloneTests(ScopedSession):
    """Connect as the superuser, so the database would allow everything. Only our scope check stands."""

    def setUp(self):
        self.server = self.session(PUBLIC_ONLY, db_user=None)

    def test_direct_read_is_refused(self):
        is_error, message = self.call(self.server, "query", sql="SELECT * FROM hr.employees")
        self.assertTrue(is_error)
        self.assertIn("this token can't read hr.employees", message)

    def test_quoting_and_cte_tricks_are_resolved_by_the_planner(self):
        for sql in (
            'SELECT * FROM "hr"."employees"',
            "WITH e AS (SELECT * FROM hr.employees) SELECT count(*) FROM e",
            "SELECT * FROM orders WHERE customer_id IN (SELECT id FROM hr.employees)",
            "SELECT * FROM customers UNION ALL SELECT id, name, title, '', now() FROM hr.employees",
        ):
            with self.subTest(sql=sql):
                is_error, message = self.call(self.server, "query", sql=sql)
                self.assertTrue(is_error)
                self.assertIn("hr.employees", message)

    def test_catalog_tables_are_out_of_scope_too(self):
        is_error, message = self.call(self.server, "query", sql="SELECT * FROM pg_catalog.pg_authid")
        self.assertTrue(is_error)
        self.assertIn("pg_catalog.pg_authid", message)


class DatabaseLayerAloneTests(ScopedSession):
    """Scopes that allow everything, but the analyst role. Only the GRANTs stand."""

    def setUp(self):
        self.server = self.session(frozenset({"tool:*", "table:*.*"}), db_user="rawmcp_analyst")

    def test_grants_still_protect_hr(self):
        is_error, message = self.call(self.server, "query", sql="SELECT * FROM hr.employees")
        self.assertTrue(is_error)
        self.assertIn("permission denied for schema hr", message)


class AdminTests(ScopedSession):
    def test_admin_reads_hr(self):
        server = self.session(frozenset({"tool:*", "table:*.*"}), db_user="rawmcp_admin")
        is_error, out = self.call(server, "query", sql="SELECT count(*) FROM hr.employees")
        self.assertFalse(is_error)
        self.assertEqual(out["rows"], [[3]])

    def test_admin_still_cannot_write(self):
        server = self.session(frozenset({"tool:*", "table:*.*"}), db_user="rawmcp_admin")
        is_error, message = self.call(server, "query", sql="DELETE FROM hr.employees")
        self.assertTrue(is_error)
        self.assertIn("read-only transaction", message)


class ExplorerTests(ScopedSession):
    def test_explorer_has_no_query_tool(self):
        server = self.session(
            frozenset({"tool:list_tables", "tool:describe_table", "table:public.*"}), db_user="rawmcp_analyst"
        )
        is_error, message = self.call(server, "query", sql="SELECT 1")
        self.assertTrue(is_error)
        self.assertEqual(message, "Unknown tool: query")


del ScopedSession  # base class only


if __name__ == "__main__":
    unittest.main()
