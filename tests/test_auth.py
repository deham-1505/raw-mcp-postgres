"""Tokens, scopes and config loading. No database needed."""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from rawmcp.auth import ConfigError, Principal, TokenStore, hash_token
from rawmcp.server import McpServer
from rawmcp.tools import Tool
from tests.helpers import run_server, write_config


def principal(*scopes: str) -> Principal:
    return Principal("p", frozenset(scopes))


class ScopeTests(unittest.TestCase):
    def test_tool_scopes(self):
        p = principal("tool:list_tables", "tool:describe_*")
        self.assertTrue(p.can_use_tool("list_tables"))
        self.assertTrue(p.can_use_tool("describe_table"))
        self.assertFalse(p.can_use_tool("query"))
        self.assertTrue(principal("tool:*").can_use_tool("query"))

    def test_table_scopes(self):
        p = principal("table:public.*", "table:hr.org_chart")
        self.assertTrue(p.can_read_table("public", "orders"))
        self.assertTrue(p.can_read_table("hr", "org_chart"))
        self.assertFalse(p.can_read_table("hr", "employees"))

    def test_schema_with_a_dot_in_its_name_does_not_match(self):
        # Joined into "public.x.secrets", this would match "public.*". Matched part by part, it doesn't.
        self.assertFalse(principal("table:public.*").can_read_table("public.x", "secrets"))

    def test_nothing_granted_means_nothing_allowed(self):
        p = principal()
        self.assertFalse(p.can_use_tool("query"))
        self.assertFalse(p.can_read_table("public", "orders"))

    def test_reads_all_tables(self):
        self.assertTrue(principal("table:*.*").reads_all_tables)
        self.assertFalse(principal("table:public.*").reads_all_tables)


class TokenStoreTests(unittest.TestCase):
    def load(self, toml: str) -> TokenStore:
        fd, path = tempfile.mkstemp(suffix=".toml")
        with os.fdopen(fd, "w") as f:
            f.write(toml)
        self.addCleanup(os.unlink, path)
        return TokenStore.from_file(path)

    def test_authenticate(self):
        path, tokens = write_config({"a": {"scopes": ["tool:*"]}, "b": {"scopes": []}})
        self.addCleanup(os.unlink, path)
        store = TokenStore.from_file(path)
        self.assertEqual(store.authenticate(tokens["a"]).name, "a")
        self.assertEqual(store.authenticate(tokens["b"]).name, "b")
        self.assertIsNone(store.authenticate("rmcp_wrong"))
        self.assertIsNone(store.authenticate(""))
        self.assertIsNone(store.authenticate(None))

    def test_config_errors(self):
        good_hash = hash_token("x")
        cases = {
            "no principals": "",
            "bad hash": '[[principals]]\nname = "a"\ntoken_sha256 = "REPLACE_ME"',
            "typo in key": f'[[principals]]\nname = "a"\ntoken_sha256 = "{good_hash}"\nscope = ["tool:*"]',
            "bad scope": f'[[principals]]\nname = "a"\ntoken_sha256 = "{good_hash}"\nscopes = ["tables:*"]',
            "duplicate name": (
                f'[[principals]]\nname = "a"\ntoken_sha256 = "{good_hash}"\n'
                f'[[principals]]\nname = "a"\ntoken_sha256 = "{hash_token("y")}"'
            ),
            "invalid toml": "[[principals]\n",
        }
        for label, toml in cases.items():
            with self.subTest(label), self.assertRaises(ConfigError):
                self.load(toml)

    def test_missing_file(self):
        with self.assertRaises(ConfigError):
            TokenStore.from_file("/nonexistent/rawmcp.toml")


class ToolVisibilityTests(unittest.TestCase):
    """The server hides tools a principal may not use."""

    def setUp(self):
        tools = [
            Tool(name, "", {"type": "object"}, lambda args: "ok") for name in ("list_tables", "query")
        ]
        self.server = McpServer("t", "0", tools, principal=principal("tool:list_tables"))
        self.server.handle(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"},
        }))

    def rpc(self, method, params=None):
        return self.server.handle(json.dumps({"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}))

    def test_forbidden_tool_is_not_listed(self):
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["list_tables"])

    def test_forbidden_tool_looks_like_an_unknown_tool(self):
        forbidden = self.rpc("tools/call", {"name": "query", "arguments": {}})
        missing = self.rpc("tools/call", {"name": "no_such_tool", "arguments": {}})
        self.assertEqual(forbidden["error"]["code"], missing["error"]["code"])
        self.assertEqual(forbidden["error"]["message"], "Unknown tool: query")

    def test_calls_are_audited(self):
        with self.assertLogs("rawmcp.audit", "INFO") as logs:
            self.rpc("tools/call", {"name": "list_tables", "arguments": {}})
            self.rpc("tools/call", {"name": "query", "arguments": {}})
        self.assertIn("principal=p tool=list_tables ok=True", logs.output[0])
        self.assertIn("DENIED principal=p tool=query", logs.output[1])


class StartupTests(unittest.TestCase):
    """The real process refuses to start without valid credentials (fail closed)."""

    def setUp(self):
        self.config, self.tokens = write_config({"explorer": {"scopes": ["tool:list_tables"]}})
        self.addCleanup(os.unlink, self.config)

    def test_missing_token(self):
        proc = run_server([], RAWMCP_CONFIG=self.config, RAWMCP_TOKEN="")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("RAWMCP_TOKEN is missing or not recognised", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_wrong_token(self):
        proc = run_server([], RAWMCP_CONFIG=self.config, RAWMCP_TOKEN="rmcp_guess")
        self.assertNotEqual(proc.returncode, 0)

    def test_missing_config(self):
        proc = run_server([], RAWMCP_CONFIG="/nonexistent.toml", RAWMCP_TOKEN=self.tokens["explorer"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("can't read", proc.stderr)

    def test_scoped_token_sees_only_its_tools(self):
        proc = run_server(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ],
            RAWMCP_CONFIG=self.config,
            RAWMCP_TOKEN=self.tokens["explorer"],
        )
        tools = json.loads(proc.stdout.splitlines()[1])["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["list_tables"])
        self.assertIn("Authenticated as principal 'explorer'", proc.stderr)


if __name__ == "__main__":
    unittest.main()
