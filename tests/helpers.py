"""Shared test helpers."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from rawmcp.auth import hash_token, new_token

ROOT = Path(__file__).resolve().parent.parent


def write_config(principals: dict[str, dict]) -> tuple[str, dict[str, str]]:
    """Write a temporary principals file. Returns (path, {principal name: token})."""
    tokens, blocks = {}, []
    for name, fields in principals.items():
        tokens[name] = new_token()
        lines = [f'name = "{name}"', f'token_sha256 = "{hash_token(tokens[name])}"']
        lines += [f"{key} = {json.dumps(value)}" for key, value in fields.items()]
        blocks.append("[[principals]]\n" + "\n".join(lines))
    fd, path = tempfile.mkstemp(suffix=".toml")
    with os.fdopen(fd, "w") as f:
        f.write("\n\n".join(blocks) + "\n")
    return path, tokens


def run_server(stdin_messages: list[dict], **env: str) -> subprocess.CompletedProcess:
    """Run `python -m rawmcp` as a real subprocess, feeding it messages over stdin."""
    return subprocess.run(
        [sys.executable, "-m", "rawmcp"],
        input="".join(json.dumps(m) + "\n" for m in stdin_messages),
        capture_output=True,
        text=True,
        cwd=ROOT,
        # The server connects to Postgres lazily, so tests that don't call a
        # database tool can point DATABASE_URL at nothing.
        env={**os.environ, "DATABASE_URL": "postgresql://nobody@127.0.0.1:1/none", **env},
        timeout=10,
    )
