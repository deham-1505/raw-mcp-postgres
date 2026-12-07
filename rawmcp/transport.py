"""
stdio transport: the client starts us as a subprocess and we talk over pipes.

Framing rules from the MCP spec:
  * one JSON-RPC message per line, separated by "\\n"
  * a message must not contain a raw newline (json.dumps escapes them inside strings)
  * stdout carries protocol messages *only*. Logs go to stderr, or the client
    will try to parse your log line as JSON and fail.
"""
from __future__ import annotations

import json
import sys
from typing import TextIO

from .server import McpServer


def serve_stdio(server: McpServer, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
    # iter(readline, "") hands us each line as soon as it arrives and stops at EOF.
    # The client closing our stdin is the normal way a stdio session ends.
    for line in iter(stdin.readline, ""):
        line = line.strip()
        if not line:
            continue
        reply = server.handle(line)
        if reply is not None:
            stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stdout.flush()  # without this, the reply can sit in a buffer and the client hangs
