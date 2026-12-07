"""
Who is calling, and what they are allowed to do.

A *principal* is one caller identity (a person, a team, an agent). Principals are
defined in a TOML file (see examples/rawmcp.example.toml):

    [[principals]]
    name = "analyst"
    token_sha256 = "<sha256 of the secret token>"   # the token itself is never stored
    db_user = "rawmcp_analyst"                       # Postgres role its queries run as
    scopes = ["tool:*", "table:public.*"]

Scopes grant access. Anything not granted is denied.

    tool:<name>              may call this tool             tool:*  = every tool
    table:<schema>.<table>   may read the matching tables   table:public.*, table:*.*

Patterns use shell-style wildcards (* and ?).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path


class ConfigError(Exception):
    """The principals file is missing or wrong. The server refuses to start."""


def new_token() -> str:
    # 32 random bytes (256 bits) from the OS's secure random source. The prefix makes
    # leaked tokens easy to spot in logs and for secret scanners.
    return "rmcp_" + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    # A plain SHA-256 is enough here. Slow hashes like bcrypt exist for human
    # passwords, which are guessable. A 256-bit random token can't be brute-forced.
    return hashlib.sha256(token.encode()).hexdigest()


_TOOL_SCOPE = re.compile(r"tool:(\S+)")
_TABLE_SCOPE = re.compile(r"table:([^\s.]+)\.(\S+)")  # schema part has no dot
_HEX64 = re.compile(r"[0-9a-f]{64}")
_KNOWN_KEYS = {"name", "token_sha256", "db_user", "scopes"}


@dataclass(frozen=True)
class Principal:
    name: str
    scopes: frozenset[str]
    db_user: str | None = None  # None: connect as the user in DATABASE_URL

    def can_use_tool(self, tool: str) -> bool:
        return any(
            fnmatchcase(tool, m.group(1)) for s in self.scopes if (m := _TOOL_SCOPE.fullmatch(s))
        )

    def _table_patterns(self) -> Iterator[tuple[str, str]]:
        for s in self.scopes:
            if m := _TABLE_SCOPE.fullmatch(s):
                yield m.group(1), m.group(2)

    def can_read_table(self, schema: str, table: str) -> bool:
        # Match schema and table separately. Joining them as "schema.table" and
        # matching once would let a schema literally named "public.x" pass "public.*".
        return any(
            fnmatchcase(schema, sp) and fnmatchcase(table, tp) for sp, tp in self._table_patterns()
        )

    @property
    def reads_all_tables(self) -> bool:
        return ("*", "*") in set(self._table_patterns())


class TokenStore:
    def __init__(self, principals_by_hash: dict[str, Principal]):
        self._by_hash = principals_by_hash

    def authenticate(self, token: str | None) -> Principal | None:
        """Return the principal this token belongs to, or None."""
        if not token:
            return None
        digest = hash_token(token)
        found = None
        # Compare against every entry in constant time, without stopping early, so
        # response timing doesn't reveal how close a guess was.
        for stored, principal in self._by_hash.items():
            if hmac.compare_digest(stored, digest):
                found = principal
        return found

    @classmethod
    def from_file(cls, path: str | Path) -> TokenStore:
        try:
            data = tomllib.loads(Path(path).read_text())
        except OSError as exc:
            raise ConfigError(f"can't read {path}: {exc.strerror}") from None
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path} is not valid TOML: {exc}") from None

        by_hash: dict[str, Principal] = {}
        names: set[str] = set()
        for i, entry in enumerate(data.get("principals", [])):
            where = f"{path}: principals[{i}]"
            unknown = set(entry) - _KNOWN_KEYS
            if unknown:  # catches typos like "scope" before they silently deny everything
                raise ConfigError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")

            name = entry.get("name")
            if not isinstance(name, str) or not name:
                raise ConfigError(f"{where}: name is required")
            if name in names:
                raise ConfigError(f"{where}: duplicate name {name!r}")

            digest = entry.get("token_sha256")
            if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
                raise ConfigError(f"{where}: token_sha256 must be 64 lowercase hex characters")
            if digest in by_hash:
                raise ConfigError(f"{where}: token_sha256 is already used by {by_hash[digest].name!r}")

            scopes = entry.get("scopes", [])
            if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
                raise ConfigError(f"{where}: scopes must be a list of strings")
            for scope in scopes:
                if not (_TOOL_SCOPE.fullmatch(scope) or _TABLE_SCOPE.fullmatch(scope)):
                    raise ConfigError(
                        f"{where}: bad scope {scope!r}, expected tool:<name> or table:<schema>.<table>"
                    )

            db_user = entry.get("db_user")
            if db_user is not None and not isinstance(db_user, str):
                raise ConfigError(f"{where}: db_user must be a string")

            names.add(name)
            by_hash[digest] = Principal(name=name, scopes=frozenset(scopes), db_user=db_user)

        if not by_hash:
            raise ConfigError(f"{path}: no [[principals]] defined")
        return cls(by_hash)
