"""
The MCP layer: session lifecycle and method routing, built on jsonrpc.py.

Every MCP session goes through the same lifecycle:

  1. client -> initialize                  agree on a protocol version, swap capabilities
  2. client -> notifications/initialized   "I've read your answer, let's go"
  3. normal operation                      tools/list, tools/call, ping, ...

The server is transport-agnostic: handle() takes one raw message and returns one
reply (or None). stdio, HTTP, or a unit test can all drive it the same way.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from . import jsonrpc
from .jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    JsonRpcError,
    Message,
)
from .auth import Principal
from .tools import Tool, ToolError, text_result

log = logging.getLogger(__name__)
# A separate logger, so audit records can be routed or kept apart from debug noise.
audit = logging.getLogger("rawmcp.audit")

# Newest first. If the client asks for one of these we agree to it. Otherwise we answer
# with our newest, and the client decides whether it can work with that or disconnect.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

Handler = Callable[[dict[str, Any]], dict[str, Any]]


class McpServer:
    def __init__(
        self,
        name: str,
        version: str,
        tools: list[Tool],
        instructions: str | None = None,
        principal: Principal | None = None,
        on_close: Callable[[], None] | None = None,
    ):
        self.name = name
        self.version = version
        self.instructions = instructions
        self._tools = {tool.name: tool for tool in tools}
        # Who this session belongs to. None means no auth layer (used by protocol tests).
        self.principal = principal
        self._on_close = on_close  # releases what the session holds, e.g. its DB connection

        # Session state
        self.protocol_version: str | None = None  # set by initialize
        self.client_info: dict[str, Any] = {}
        self.client_ready = False  # set by notifications/initialized

        self._methods: dict[str, Handler] = {
            "initialize": self._initialize,
            "ping": self._ping,
            "tools/list": self._tools_list,
            "tools/call": self._tools_call,
        }

    def close(self) -> None:
        if self._on_close is not None:
            self._on_close()

    # -- entry point ---------------------------------------------------------

    def handle(self, raw: str) -> dict[str, Any] | None:
        """Take one raw message and return the reply to send, or None. Never raises."""
        try:
            msg = jsonrpc.parse(raw)
        except JsonRpcError as err:
            return jsonrpc.error(err.id, err)

        if msg is None:
            return None
        return self.handle_message(msg)

    def handle_message(self, msg: Message) -> dict[str, Any] | None:
        """Like handle(), for a message the transport has already parsed. The HTTP
        transport parses first, because it needs the method to pick a session."""
        if msg.is_notification:
            self._on_notification(msg)
            return None

        try:
            return jsonrpc.result(msg.id, self._dispatch(msg))
        except JsonRpcError as err:
            return jsonrpc.error(msg.id, err)
        except Exception:
            # Log the traceback, but never send internals to the client.
            log.exception("Unhandled error in %s", msg.method)
            return jsonrpc.error(msg.id, JsonRpcError(INTERNAL_ERROR, "Internal error"))

    def _dispatch(self, msg: Message) -> dict[str, Any]:
        handler = self._methods.get(msg.method)
        if handler is None:
            raise JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {msg.method}")
        if self.protocol_version is None and msg.method not in ("initialize", "ping"):
            raise JsonRpcError(INVALID_REQUEST, "Server not initialized: send initialize first")
        return handler(msg.params)

    def _on_notification(self, msg: Message) -> None:
        if msg.method == "notifications/initialized":
            self.client_ready = True
        elif msg.method == "notifications/cancelled":
            # We handle one request at a time, so by the time we read a cancel,
            # the request it names has already finished. Nothing to do.
            pass
        else:
            log.debug("Ignoring notification %s", msg.method)

    # -- lifecycle -----------------------------------------------------------

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.protocol_version is not None:
            raise JsonRpcError(INVALID_REQUEST, "Already initialized")

        requested = params.get("protocolVersion")
        if not isinstance(requested, str):
            raise JsonRpcError(INVALID_PARAMS, "protocolVersion is required")

        self.protocol_version = (
            requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        self.client_info = params.get("clientInfo") or {}
        log.info(
            "Session started: client=%s protocol=%s",
            self.client_info.get("name", "?"),
            self.protocol_version,
        )

        result: dict[str, Any] = {
            "protocolVersion": self.protocol_version,
            # Capabilities say which parts of MCP this server supports. We only offer
            # tools, and our tool list never changes while the session is running.
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.name, "version": self.version},
        }
        if self.instructions:
            result["instructions"] = self.instructions
        return result

    def _ping(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    # -- tools ---------------------------------------------------------------

    def _allowed(self, tool: Tool) -> bool:
        return self.principal is None or self.principal.can_use_tool(tool.name)

    def _tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        # Only list tools this caller may use. The model never learns the others exist.
        # The spec allows paginating this with a cursor. With a handful of tools we
        # return them all and omit nextCursor, which tells the client "that's everything".
        return {"tools": [tool.describe() for tool in self._tools.values() if self._allowed(tool)]}

    def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        tool = self._tools.get(name) if isinstance(name, str) else None
        who = self.principal.name if self.principal else "-"
        if tool is None or not self._allowed(tool):
            # A tool you may not use looks exactly like a tool that doesn't exist.
            if tool is not None:
                audit.warning("DENIED principal=%s tool=%s", who, name)
            raise JsonRpcError(INVALID_PARAMS, f"Unknown tool: {name}")

        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise JsonRpcError(INVALID_PARAMS, "arguments must be an object")

        try:
            result = tool.call(arguments)
        except ToolError as exc:
            result = text_result(str(exc), is_error=True)
        audit.info(
            "principal=%s tool=%s ok=%s args=%s",
            who,
            name,
            not result["isError"],
            json.dumps(arguments)[:500],
        )
        return result
