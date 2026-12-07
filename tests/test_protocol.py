"""Protocol conformance tests. Run with: python -m unittest -v"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from rawmcp.server import SUPPORTED_PROTOCOL_VERSIONS, McpServer
from rawmcp.tools import Tool

ROOT = Path(__file__).resolve().parent.parent


def build_server() -> McpServer:
    """A server with one fake tool, so these tests need no database."""
    echo = Tool(
        name="echo",
        description="Echo back the given text.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        handler=lambda args: args["text"],
    )
    return McpServer(name="rawmcp-postgres", version="test", tools=[echo])


def send(server, msg: dict | str):
    return server.handle(msg if isinstance(msg, str) else json.dumps(msg))


def init_msg(version="2025-11-25", id=1):
    return {
        "jsonrpc": "2.0",
        "id": id,
        "method": "initialize",
        "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
    }


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.server = build_server()

    def test_initialize_handshake(self):
        reply = send(self.server, init_msg())
        self.assertEqual(reply["id"], 1)
        self.assertEqual(reply["result"]["protocolVersion"], "2025-11-25")
        self.assertIn("tools", reply["result"]["capabilities"])
        self.assertEqual(reply["result"]["serverInfo"]["name"], "rawmcp-postgres")

        # The follow-up notification gets no reply.
        self.assertIsNone(send(self.server, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertTrue(self.server.client_ready)

    def test_unknown_version_falls_back_to_newest(self):
        reply = send(self.server, init_msg(version="1999-01-01"))
        self.assertEqual(reply["result"]["protocolVersion"], SUPPORTED_PROTOCOL_VERSIONS[0])

    def test_requests_before_initialize_are_rejected(self):
        reply = send(self.server, {"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        self.assertEqual(reply["error"]["code"], -32600)

    def test_ping_works_before_initialize(self):
        reply = send(self.server, {"jsonrpc": "2.0", "id": "p", "method": "ping"})
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": "p", "result": {}})

    def test_double_initialize_is_rejected(self):
        send(self.server, init_msg())
        self.assertEqual(send(self.server, init_msg(id=2))["error"]["code"], -32600)


class JsonRpcTests(unittest.TestCase):
    def setUp(self):
        self.server = build_server()
        send(self.server, init_msg())

    def test_parse_error_has_null_id(self):
        reply = send(self.server, "{not json")
        self.assertEqual(reply["error"]["code"], -32700)
        self.assertIsNone(reply["id"])

    def test_batches_are_rejected(self):
        self.assertEqual(send(self.server, "[]")["error"]["code"], -32600)

    def test_wrong_jsonrpc_version(self):
        reply = send(self.server, {"jsonrpc": "1.0", "id": 3, "method": "ping"})
        self.assertEqual(reply["error"]["code"], -32600)
        self.assertEqual(reply["id"], 3)

    def test_null_id_is_rejected(self):
        self.assertEqual(send(self.server, {"jsonrpc": "2.0", "id": None, "method": "ping"})["error"]["code"], -32600)

    def test_unknown_method(self):
        self.assertEqual(send(self.server, {"jsonrpc": "2.0", "id": 4, "method": "nope"})["error"]["code"], -32601)

    def test_unknown_notification_is_silent(self):
        self.assertIsNone(send(self.server, {"jsonrpc": "2.0", "method": "notifications/whatever"}))

    def test_client_responses_are_ignored(self):
        self.assertIsNone(send(self.server, {"jsonrpc": "2.0", "id": 9, "result": {}}))


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.server = build_server()
        send(self.server, init_msg())

    def call(self, name, arguments, id=10):
        return send(
            self.server,
            {"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        )

    def test_tools_list(self):
        tools = send(self.server, {"jsonrpc": "2.0", "id": 5, "method": "tools/list"})["result"]["tools"]
        echo = next(t for t in tools if t["name"] == "echo")
        self.assertEqual(echo["inputSchema"]["type"], "object")

    def test_call_success(self):
        result = self.call("echo", {"text": "hi"})["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["content"], [{"type": "text", "text": "hi"}])

    def test_bad_arguments_are_a_tool_error_not_a_protocol_error(self):
        for args in ({}, {"text": 5}, {"text": "x", "extra": 1}):
            with self.subTest(args=args):
                result = self.call("echo", args)["result"]
                self.assertTrue(result["isError"])

    def test_unknown_tool_is_a_protocol_error(self):
        self.assertEqual(self.call("drop_database", {})["error"]["code"], -32602)


class StdioTests(unittest.TestCase):
    def test_full_session_over_a_real_pipe(self):
        lines = [
            init_msg(),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        proc = subprocess.run(
            [sys.executable, "-m", "rawmcp"],
            input="".join(json.dumps(m) + "\n" for m in lines),
            capture_output=True,
            text=True,
            cwd=ROOT,
            # The server connects lazily, so listing tools works without a reachable database.
            env={**os.environ, "DATABASE_URL": "postgresql://nobody@127.0.0.1:1/none"},
            timeout=10,
        )
        out = proc.stdout.splitlines()
        self.assertEqual(len(out), 2, "notification must not produce output")
        replies = [json.loads(line) for line in out]  # every stdout line must be valid JSON
        self.assertEqual([r["id"] for r in replies], [1, 2])
        names = {t["name"] for t in replies[1]["result"]["tools"]}
        self.assertEqual(names, {"list_tables", "describe_table", "query"})


if __name__ == "__main__":
    unittest.main()
