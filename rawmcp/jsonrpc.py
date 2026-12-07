"""
JSON-RPC 2.0: the message format MCP is built on.

Every MCP message has one of three shapes:

  request       {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {...}}
  notification  {"jsonrpc": "2.0", "method": "notifications/initialized"}   <- no id, so no reply
  response      {"jsonrpc": "2.0", "id": 1, "result": {...}}
                {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "..."}}

This module knows nothing about MCP. It only parses and builds these shapes.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

# Standard error codes defined by the JSON-RPC 2.0 spec.
PARSE_ERROR = -32700       # the text was not valid JSON
INVALID_REQUEST = -32600   # valid JSON, but not a valid request
METHOD_NOT_FOUND = -32601  # we don't implement that method
INVALID_PARAMS = -32602    # the method exists, the params are wrong
INTERNAL_ERROR = -32603    # we crashed

RequestId = str | int


class JsonRpcError(Exception):
    """Raise this from anywhere in a handler; the server turns it into an error response."""

    def __init__(self, code: int, message: str, data: Any = None, *, id: RequestId | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        # Only set when parsing fails before we have a Message to take the id from.
        self.id = id

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


@dataclass(frozen=True)
class Message:
    """An incoming request or notification."""

    method: str
    params: dict[str, Any] = field(default_factory=dict)
    id: RequestId | None = None  # None means notification: the sender expects no reply

    @property
    def is_notification(self) -> bool:
        return self.id is None


def parse(raw: str) -> Message | None:
    """Turn one line of text into a Message.

    Returns None for *responses*: the client answering a request the server sent.
    This server never sends requests, so nothing is waiting on them.
    Raises JsonRpcError for anything malformed.
    """
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise JsonRpcError(PARSE_ERROR, "Parse error", str(exc)) from None

    # JSON-RPC allows batches (a JSON array of messages). MCP removed batching in 2025-06-18.
    if not isinstance(obj, dict):
        raise JsonRpcError(INVALID_REQUEST, "Expected a single JSON object (batches are not supported)")

    has_id = "id" in obj
    msg_id = obj.get("id")
    # MCP is stricter than plain JSON-RPC: an id must be a string or integer, never null.
    # (bool is a subclass of int in Python, so rule it out explicitly.)
    if has_id and (isinstance(msg_id, bool) or not isinstance(msg_id, (str, int))):
        raise JsonRpcError(INVALID_REQUEST, "id must be a string or an integer")

    if obj.get("jsonrpc") != "2.0":
        raise JsonRpcError(INVALID_REQUEST, 'jsonrpc must be exactly "2.0"', id=msg_id)

    if "method" not in obj:
        if has_id and ("result" in obj or "error" in obj):
            return None
        raise JsonRpcError(INVALID_REQUEST, "Missing method", id=msg_id)

    method = obj["method"]
    if not isinstance(method, str):
        raise JsonRpcError(INVALID_REQUEST, "method must be a string", id=msg_id)

    params = obj.get("params", {})
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_REQUEST, "params must be an object", id=msg_id)

    return Message(method=method, params=params, id=msg_id if has_id else None)


def result(id: RequestId, value: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id, "result": value}


def error(id: RequestId | None, err: JsonRpcError) -> dict[str, Any]:
    # id is null only when we couldn't read the request's id at all.
    return {"jsonrpc": "2.0", "id": id, "error": err.to_dict()}
