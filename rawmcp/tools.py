"""
Tools: the things the model can actually *do* through this server.

A tool is four things: a name, a description (written for the LLM, since it reads it
to decide when to call the tool), a JSON Schema for its arguments, and a Python function.

There are two kinds of failure, and the difference matters:

  * Protocol error -> JSON-RPC error response.
      The request itself was broken: unknown tool, params not an object.
      The client app handles these; the model usually never sees them.

  * Tool error -> a normal result with "isError": true.
      The tool ran and failed: bad SQL, permission denied, a missing argument.
      This goes back to the *model* as text, so it can read the message and retry.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable


class ToolError(Exception):
    """Raise inside a tool handler to send the model a readable failure."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]

    def describe(self) -> dict[str, Any]:
        """How this tool appears in a tools/list response."""
        return {"name": self.name, "description": self.description, "inputSchema": self.input_schema}

    def call(self, arguments: dict[str, Any]) -> dict[str, Any]:
        validate_arguments(arguments, self.input_schema)
        return text_result(self.handler(arguments))


def text_result(value: Any, *, is_error: bool = False) -> dict[str, Any]:
    """Wrap a value as an MCP tool result: a list of content blocks, here one text block."""
    text = value if isinstance(value, str) else json.dumps(value, indent=2, default=str)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


_JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "object": dict,
    "array": list,
}


def validate_arguments(args: dict[str, Any], schema: dict[str, Any]) -> None:
    """A deliberately small JSON Schema check: required keys, extra keys, top-level types.

    Enough for flat tool arguments. A full validator would be a dependency, and the point
    of this project is to own the protocol surface.
    """
    for key in schema.get("required", []):
        if key not in args:
            raise ToolError(f"Missing required argument: {key!r}")

    props: dict[str, Any] = schema.get("properties", {})
    if schema.get("additionalProperties") is False:
        extra = sorted(set(args) - set(props))
        if extra:
            raise ToolError(f"Unexpected argument(s): {', '.join(extra)}")

    for key, value in args.items():
        expected = props.get(key, {}).get("type")
        if expected is None:
            continue
        ok = isinstance(value, _JSON_TYPES[expected])
        if isinstance(value, bool) and expected in ("integer", "number"):
            ok = False  # True is an int in Python, but not in JSON
        if not ok:
            raise ToolError(f"Argument {key!r} must be of type {expected}")
