"""
Streamable HTTP transport (MCP spec 2025-06-18 and later), on the standard library's
http.server. No web framework.

One endpoint, /mcp:

  POST    one JSON-RPC message per HTTP request
            a request       -> 200 with Content-Type: application/json and the response
            a notification  -> 202 Accepted, no body
  GET     would open a stream for server-initiated messages. This server never sends
          any, so it answers 405, which the spec allows.
  DELETE  ends the session -> 204

Sessions
  initialize creates a session, and the response carries its id in the Mcp-Session-Id
  header. The client sends that header on every later request. Each session is its own
  McpServer with its own Postgres connection, bound to the principal that created it.

Auth
  Every request carries "Authorization: Bearer <token>". HTTP has no long-lived
  process per client, so the token is checked on every request, not once at startup.

Status codes, and what they tell the client
  400  malformed request, or missing session id         -> fix the request
  401  missing or wrong token                           -> fix the credentials
  403  browser request from a foreign Origin            -> blocked (DNS rebinding defence)
  404  unknown or expired session                       -> send initialize again
  405  GET (no server-initiated stream)
  413  body too large      415  body isn't JSON
  503  too many open sessions                           -> retry later
"""
from __future__ import annotations

import json
import logging
import secrets
import socketserver
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from . import jsonrpc
from .auth import Principal, TokenStore
from .jsonrpc import INVALID_REQUEST, JsonRpcError
from .server import McpServer

log = logging.getLogger(__name__)

ENDPOINT = "/mcp"
MAX_BODY_BYTES = 1024 * 1024
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

SessionFactory = Callable[[Principal], McpServer]


@dataclass
class Session:
    id: str
    principal: Principal
    server: McpServer
    last_used: float
    # One request at a time per session: a session owns one Postgres connection, and
    # two threads using one connection at once would mix up their transactions.
    lock: threading.Lock = field(default_factory=threading.Lock)


class SessionStore:
    """Open sessions, with an idle timeout and a cap, since each one holds a DB connection."""

    def __init__(
        self,
        factory: SessionFactory,
        *,
        idle_timeout_s: float = 30 * 60,
        max_sessions: int = 100,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.factory = factory
        self.idle_timeout_s = idle_timeout_s
        self.max_sessions = max_sessions
        self._clock = clock
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()  # guards the dict; each session has its own lock

    def is_full(self) -> bool:
        self.sweep()
        with self._lock:
            return len(self._sessions) >= self.max_sessions

    def add(self, principal: Principal, server: McpServer) -> Session | None:
        """Register an initialized server as a new session. None if the store is full."""
        # The id is the only thing linking requests to a session, so it must be
        # unguessable: 256 random bits, like the tokens.
        session = Session(secrets.token_urlsafe(32), principal, server, self._clock())
        with self._lock:
            if len(self._sessions) >= self.max_sessions:
                return None
            self._sessions[session.id] = session
        log.info("Session opened for principal %r (%d open)", principal.name, len(self._sessions))
        return session

    def get(self, session_id: str, principal: Principal) -> Session | None:
        with self._lock:
            session = self._sessions.get(session_id)
        # A session belongs to the principal that opened it. Someone who learns another
        # principal's session id still gets "not found": the id alone grants nothing.
        if session is None or session.principal.name != principal.name:
            return None
        if self._expired(session):
            self._close(session_id)
            return None
        return session

    def touch(self, session: Session) -> None:
        session.last_used = self._clock()

    def remove(self, session_id: str, principal: Principal) -> bool:
        if self.get(session_id, principal) is None:
            return False
        self._close(session_id)
        return True

    def sweep(self) -> None:
        """Close idle sessions. Runs on every request, so no background thread is needed."""
        with self._lock:
            idle = [s.id for s in self._sessions.values() if self._expired(s) and not s.lock.locked()]
        for session_id in idle:
            self._close(session_id)

    def close_all(self) -> None:
        with self._lock:
            ids = list(self._sessions)
        for session_id in ids:
            self._close(session_id)

    def _expired(self, session: Session) -> bool:
        return self._clock() - session.last_used > self.idle_timeout_s

    def _close(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            session.server.close()
            log.info("Session closed for principal %r", session.principal.name)


class McpHttpServer(ThreadingHTTPServer):
    """One thread per HTTP connection. Sessions run in parallel; each session runs one request at a time."""

    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        tokens: TokenStore,
        sessions: SessionStore,
        allowed_origins: frozenset[str] = frozenset(),
    ):
        super().__init__(address, _Handler)
        self.tokens = tokens
        self.sessions = sessions
        self.allowed_origins = allowed_origins

    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse DNS lookup (socket.getfqdn) only to
        # fill in server_name, which we never use. On some networks it stalls for
        # 30+ seconds, delaying startup. Bind the socket without it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[0], self.server_address[1]

    def server_close(self) -> None:
        self.sessions.close_all()
        super().server_close()


class _Handler(BaseHTTPRequestHandler):
    server: McpHttpServer
    protocol_version = "HTTP/1.1"  # keep-alive: many requests over one TCP connection
    server_version = "rawmcp"
    sys_version = ""  # don't advertise the Python version in the Server header

    # -- methods -------------------------------------------------------------

    def do_GET(self) -> None:
        if self.path == "/healthz":  # for load balancers and uptime checks; reveals nothing
            return self._send(HTTPStatus.OK, b"ok\n", "text/plain")
        if self._check_route():
            self._send(HTTPStatus.METHOD_NOT_ALLOWED, extra_headers={"Allow": "POST, DELETE"})

    def do_POST(self) -> None:
        if not self._check_route():
            return
        principal = self._authenticate()
        if principal is None:
            return
        body = self._read_body()
        if body is None:
            return

        try:
            msg = jsonrpc.parse(body)
        except JsonRpcError as err:
            # The spec: if the server can't accept the input, answer with an HTTP
            # error status, optionally with a JSON-RPC error that has no id.
            return self._send_json(HTTPStatus.BAD_REQUEST, jsonrpc.error(err.id, err))
        if msg is None:  # a response from the client; nothing here is waiting for it
            return self._send(HTTPStatus.ACCEPTED)

        if msg.method == "initialize" and not msg.is_notification:
            return self._initialize(msg, principal)

        session = self._find_session(principal)
        if session is None:
            return
        with session.lock:
            reply = session.server.handle_message(msg)
            self.server.sessions.touch(session)
        if reply is None:
            return self._send(HTTPStatus.ACCEPTED)
        self._send_json(HTTPStatus.OK, reply)

    def do_DELETE(self) -> None:
        if not self._check_route():
            return
        principal = self._authenticate()
        if principal is None:
            return
        session_id = self.headers.get("Mcp-Session-Id")
        if not session_id:
            return self._fail(HTTPStatus.BAD_REQUEST, "Missing Mcp-Session-Id header")
        if not self.server.sessions.remove(session_id, principal):
            return self._fail(HTTPStatus.NOT_FOUND, "Session not found")
        self._send(HTTPStatus.NO_CONTENT)

    # -- steps ---------------------------------------------------------------

    def _check_route(self) -> bool:
        if urlsplit(self.path).path != ENDPOINT:
            self._fail(HTTPStatus.NOT_FOUND, f"Not found. The MCP endpoint is {ENDPOINT}")
            return False
        # DNS rebinding: a malicious web page can make its own domain resolve to
        # 127.0.0.1 and then call this server from the user's browser. Browsers always
        # send an Origin header, so a foreign Origin is refused. Non-browser clients
        # (Claude Code, curl) send none.
        origin = self.headers.get("Origin")
        if origin is not None and not self._origin_allowed(origin):
            log.warning("Refused request from Origin %s", origin)
            self._fail(HTTPStatus.FORBIDDEN, "Origin not allowed")
            return False
        return True

    def _origin_allowed(self, origin: str) -> bool:
        if origin in self.server.allowed_origins:
            return True
        try:
            return urlsplit(origin).hostname in LOOPBACK_HOSTS
        except ValueError:
            return False

    def _authenticate(self) -> Principal | None:
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        principal = self.server.tokens.authenticate(token.strip()) if scheme.lower() == "bearer" else None
        if principal is None:
            # WWW-Authenticate is how HTTP tells a client which kind of credentials to send.
            challenge = 'Bearer realm="rawmcp"' + (', error="invalid_token"' if token else "")
            self._fail(HTTPStatus.UNAUTHORIZED, "Missing or invalid bearer token", {"WWW-Authenticate": challenge})
        return principal

    def _read_body(self) -> str | None:
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._fail(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json")
            return None
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._fail(HTTPStatus.LENGTH_REQUIRED, "Content-Length is required")
            return None
        if not 0 <= length <= MAX_BODY_BYTES:
            # Refuse before reading, so a huge body never reaches memory.
            self._fail(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"Body is limited to {MAX_BODY_BYTES} bytes")
            return None
        try:
            return self.rfile.read(length).decode("utf-8")
        except UnicodeDecodeError:
            self._fail(HTTPStatus.BAD_REQUEST, "Body must be UTF-8")
            return None

    def _initialize(self, msg: jsonrpc.Message, principal: Principal) -> None:
        sessions = self.server.sessions
        if sessions.is_full():
            return self._fail(HTTPStatus.SERVICE_UNAVAILABLE, "Too many open sessions, try again later")

        server = sessions.factory(principal)
        reply = server.handle_message(msg)
        if reply is None or "error" in reply:  # e.g. no protocolVersion: no session is created
            server.close()
            return self._send_json(HTTPStatus.OK, reply or {})

        session = sessions.add(principal, server)
        if session is None:  # filled up while we were initializing
            server.close()
            return self._fail(HTTPStatus.SERVICE_UNAVAILABLE, "Too many open sessions, try again later")
        self._send_json(HTTPStatus.OK, reply, {"Mcp-Session-Id": session.id})

    def _find_session(self, principal: Principal) -> Session | None:
        session_id = self.headers.get("Mcp-Session-Id")
        if not session_id:
            self._fail(HTTPStatus.BAD_REQUEST, "Missing Mcp-Session-Id header. Send initialize first.")
            return None
        session = self.server.sessions.get(session_id, principal)
        if session is None:
            # 404 is the spec's signal to the client: start over with a new initialize.
            self._fail(HTTPStatus.NOT_FOUND, "Session not found or expired. Send initialize again.")
            return None
        # After initialize, clients send the negotiated version on every request.
        version = self.headers.get("MCP-Protocol-Version")
        if version is not None and version != session.server.protocol_version:
            self._fail(
                HTTPStatus.BAD_REQUEST,
                f"MCP-Protocol-Version {version} doesn't match this session's {session.server.protocol_version}",
            )
            return None
        return session

    # -- responses -----------------------------------------------------------

    def _fail(self, status: HTTPStatus, message: str, extra_headers: dict[str, str] | None = None) -> None:
        body = jsonrpc.error(None, JsonRpcError(INVALID_REQUEST, message))
        self._send_json(status, body, extra_headers)

    def _send_json(self, status: HTTPStatus, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        self._send(status, body, "application/json", extra_headers)

    def _send(
        self,
        status: HTTPStatus,
        body: bytes = b"",
        content_type: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if status >= 400:
            # On an error we may not have read the request body. Closing the
            # connection keeps leftover bytes from being read as the next request.
            self.send_header("Connection", "close")
            self.close_connection = True
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        # Route access logs through logging (stderr) instead of print. Headers,
        # including Authorization, are never logged.
        log.debug("%s %s", self.address_string(), format % args)
