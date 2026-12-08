"""Streamable HTTP transport tests, over real HTTP on a random local port.

Most tests use fake tools so they need no database. RealDatabaseTests at the end
runs the full stack: HTTP, auth, scopes and Postgres roles.
"""
from __future__ import annotations

import http.client
import json
import os
import threading
import time
import unittest

import psycopg

from rawmcp.__main__ import build_server
from rawmcp.auth import Principal, TokenStore, hash_token
from rawmcp.http_transport import McpHttpServer, SessionStore
from rawmcp.server import McpServer
from rawmcp.tools import Tool

ALICE = Principal("alice", frozenset({"tool:*"}))
BOB = Principal("bob", frozenset({"tool:echo"}))
TOKENS = {"alice": "rmcp_alice_token", "bob": "rmcp_bob_token"}
INIT_PARAMS = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}


class FakeBackend:
    """Builds a small McpServer per session and records what happened."""

    def __init__(self):
        self.closed = 0
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def slow(self, args):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(0.05)
        with self._lock:
            self.active -= 1
        return "done"

    def factory(self, principal: Principal) -> McpServer:
        schema = {"type": "object"}
        tools = [
            Tool("echo", "", schema, lambda args: args.get("text", "")),
            Tool("whoami", "", schema, lambda args: principal.name),
            Tool("slow", "", schema, self.slow),
        ]

        def on_close():
            self.closed += 1

        return McpServer("test", "0", tools, principal=principal, on_close=on_close)


class HttpTestCase(unittest.TestCase):
    idle_timeout_s = 60.0
    max_sessions = 10

    def setUp(self):
        self.backend = FakeBackend()
        self.now = 0.0
        tokens = TokenStore({hash_token(TOKENS["alice"]): ALICE, hash_token(TOKENS["bob"]): BOB})
        self.sessions = SessionStore(
            self.backend.factory,
            idle_timeout_s=self.idle_timeout_s,
            max_sessions=self.max_sessions,
            clock=lambda: self.now,  # a fake clock, so expiry tests don't have to wait
        )
        self.httpd = McpHttpServer(
            ("127.0.0.1", 0), tokens=tokens, sessions=self.sessions,
            allowed_origins=frozenset({"https://inspector.example"}),
        )
        # A short poll interval makes shutdown() return quickly between tests.
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    # -- helpers -------------------------------------------------------------

    def request(self, method="POST", body=None, *, token="alice", session=None, headers=None, path="/mcp"):
        """Send one HTTP request. Returns (status, response headers, parsed body or None)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        h = {"Accept": "application/json, text/event-stream"}
        if body is not None:
            h["Content-Type"] = "application/json"
        if token:
            h["Authorization"] = f"Bearer {TOKENS.get(token, token)}"
        if session:
            h["Mcp-Session-Id"] = session
        h.update(headers or {})
        data = body if isinstance(body, (str, bytes)) or body is None else json.dumps(body)
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        content_type = resp.getheader("Content-Type") or ""
        return resp.status, resp, (json.loads(raw) if raw and "json" in content_type else None)

    def initialize(self, token="alice") -> str:
        status, resp, body = self.request(body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS}, token=token)
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["protocolVersion"], "2025-11-25")
        session = resp.getheader("Mcp-Session-Id")
        self.assertTrue(session)
        return session

    def call(self, session, tool, token="alice", **arguments):
        return self.request(
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
            token=token, session=session,
        )


class SessionFlowTests(HttpTestCase):
    def test_full_session(self):
        session = self.initialize()
        status, _, body = self.request(body={"jsonrpc": "2.0", "method": "notifications/initialized"}, session=session)
        self.assertEqual((status, body), (202, None))

        status, _, body = self.request(
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session=session,
            headers={"MCP-Protocol-Version": "2025-11-25"},
        )
        self.assertEqual(status, 200)
        self.assertEqual({t["name"] for t in body["result"]["tools"]}, {"echo", "whoami", "slow"})

        status, _, body = self.call(session, "echo", text="over http")
        self.assertEqual(body["result"]["content"][0]["text"], "over http")

    def test_sessions_are_isolated_and_bound_to_their_principal(self):
        alice, bob = self.initialize("alice"), self.initialize("bob")
        self.assertNotEqual(alice, bob)
        self.assertEqual(self.call(alice, "whoami")[2]["result"]["content"][0]["text"], "alice")
        # Bob's own scopes apply in his session: he only has tool:echo.
        self.assertEqual(self.call(bob, "whoami", token="bob")[2]["error"]["message"], "Unknown tool: whoami")

    def test_session_id_alone_is_not_enough(self):
        alice_session = self.initialize("alice")
        status, _, _ = self.call(alice_session, "echo", token="bob")  # bob holds alice's session id
        self.assertEqual(status, 404)

    def test_missing_and_unknown_session(self):
        self.assertEqual(self.call(None, "echo")[0], 400)
        self.assertEqual(self.call("made-up-session-id", "echo")[0], 404)

    def test_delete_ends_the_session_and_releases_it(self):
        session = self.initialize()
        self.assertEqual(self.request("DELETE", session=session)[0], 204)
        self.assertEqual(self.backend.closed, 1)
        self.assertEqual(self.call(session, "echo")[0], 404)
        self.assertEqual(self.request("DELETE", session=session)[0], 404)

    def test_failed_initialize_creates_no_session(self):
        status, resp, body = self.request(body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(body["error"]["code"], -32602)
        self.assertIsNone(resp.getheader("Mcp-Session-Id"))
        self.assertEqual(self.backend.closed, 1)

    def test_protocol_version_header_must_match_the_session(self):
        session = self.initialize()
        status, _, _ = self.request(
            body={"jsonrpc": "2.0", "id": 2, "method": "ping"}, session=session,
            headers={"MCP-Protocol-Version": "2025-03-26"},
        )
        self.assertEqual(status, 400)

    def test_client_responses_are_accepted(self):
        self.assertEqual(self.request(body={"jsonrpc": "2.0", "id": 5, "result": {}})[0], 202)


class AuthTests(HttpTestCase):
    def test_missing_token(self):
        status, resp, _ = self.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None)
        self.assertEqual(status, 401)
        self.assertEqual(resp.getheader("WWW-Authenticate"), 'Bearer realm="rawmcp"')

    def test_wrong_token(self):
        status, resp, _ = self.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="rmcp_guess")
        self.assertEqual(status, 401)
        self.assertIn('error="invalid_token"', resp.getheader("WWW-Authenticate"))

    def test_wrong_scheme(self):
        status, _, _ = self.request(
            body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None,
            headers={"Authorization": f"Basic {TOKENS['alice']}"},
        )
        self.assertEqual(status, 401)

    def test_token_is_checked_on_every_request(self):
        session = self.initialize()
        self.assertEqual(self.call(session, "echo", token=None)[0], 401)

    def test_delete_needs_a_token(self):
        session = self.initialize()
        self.assertEqual(self.request("DELETE", session=session, token=None)[0], 401)


class HttpRulesTests(HttpTestCase):
    def test_get_is_not_offered(self):
        status, resp, _ = self.request("GET")
        self.assertEqual(status, 405)
        self.assertEqual(resp.getheader("Allow"), "POST, DELETE")

    def test_other_paths(self):
        self.assertEqual(self.request(body={}, path="/")[0], 404)

    def test_healthz_needs_no_token(self):
        self.assertEqual(self.request("GET", token=None, path="/healthz")[0], 200)

    def test_malformed_json_is_a_400_with_a_jsonrpc_error(self):
        status, _, body = self.request(body="{oops")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32700)
        self.assertIsNone(body["id"])

    def test_content_type_must_be_json(self):
        status, _, _ = self.request(body="{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_body_size_limit(self):
        # Announce a 100 MB body but send none of it: the server must refuse from the
        # Content-Length header alone, before reading anything.
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        conn.putrequest("POST", "/mcp")
        conn.putheader("Authorization", f"Bearer {TOKENS['alice']}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(100 * 1024 * 1024))
        conn.endheaders()
        resp = conn.getresponse()
        self.assertEqual(resp.status, 413)
        self.assertEqual(resp.getheader("Connection"), "close")
        conn.close()

    def test_foreign_origin_is_refused(self):
        status, _, _ = self.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_local_and_configured_origins_are_allowed(self):
        for origin in ("http://localhost:6274", "http://127.0.0.1:3000", "https://inspector.example"):
            with self.subTest(origin=origin):
                status, _, _ = self.request(
                    body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS},
                    headers={"Origin": origin},
                )
                self.assertEqual(status, 200)


class ConcurrencyTests(HttpTestCase):
    def test_requests_in_one_session_run_one_at_a_time(self):
        session = self.initialize()
        threads = [threading.Thread(target=self.call, args=(session, "slow")) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.backend.max_active, 1)

    def test_different_sessions_run_in_parallel(self):
        sessions = [self.initialize() for _ in range(5)]
        threads = [threading.Thread(target=self.call, args=(s, "slow")) for s in sessions]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertGreater(self.backend.max_active, 1)


class ExpiryTests(HttpTestCase):
    idle_timeout_s = 10.0

    def test_idle_session_expires_and_is_closed(self):
        session = self.initialize()
        self.now += 5
        self.assertEqual(self.call(session, "echo")[0], 200)  # activity resets the clock
        self.now += 11
        self.assertEqual(self.call(session, "echo")[0], 404)
        self.assertEqual(self.backend.closed, 1)

    def test_idle_sessions_are_swept_when_others_arrive(self):
        self.initialize()
        self.now += 11
        self.initialize()  # opening a new session sweeps the old one
        self.assertEqual(self.backend.closed, 1)


class CapacityTests(HttpTestCase):
    max_sessions = 2

    def test_too_many_sessions(self):
        self.initialize()
        self.initialize()
        status, _, _ = self.request(body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS})
        self.assertEqual(status, 503)


DSN = os.environ.get("RAWMCP_TEST_DSN", "dbname=rawmcp_demo")


def _roles_available() -> bool:
    try:
        with psycopg.connect(DSN, user="rawmcp_analyst", connect_timeout=2):
            return True
    except psycopg.Error:
        return False


@unittest.skipUnless(_roles_available(), "run examples/seed.sql and examples/roles.sql first")
class RealDatabaseTests(HttpTestCase):
    """The whole stack: two principals, one HTTP server, real Postgres roles."""

    def setUp(self):
        super().setUp()
        analyst = Principal("analyst", frozenset({"tool:*", "table:public.*"}), "rawmcp_analyst")
        admin = Principal("admin", frozenset({"tool:*", "table:*.*"}), "rawmcp_admin")
        self.httpd.tokens = TokenStore({hash_token(TOKENS["alice"]): analyst, hash_token(TOKENS["bob"]): admin})
        self.sessions.factory = lambda principal: build_server(DSN, principal)

    def test_same_question_two_tokens_two_answers(self):
        sql = "SELECT count(*) FROM hr.employees"
        analyst, admin = self.initialize("alice"), self.initialize("bob")

        _, _, body = self.call(analyst, "query", token="alice", sql=sql)
        self.assertTrue(body["result"]["isError"])
        self.assertIn("hr", body["result"]["content"][0]["text"])

        _, _, body = self.call(admin, "query", token="bob", sql=sql)
        self.assertFalse(body["result"]["isError"])
        self.assertEqual(json.loads(body["result"]["content"][0]["text"])["rows"], [[3]])


if __name__ == "__main__":
    unittest.main()
