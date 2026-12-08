# raw-mcp-postgres

[![tests](https://github.com/deham-1505/raw-mcp-postgres/actions/workflows/tests.yml/badge.svg)](https://github.com/deham-1505/raw-mcp-postgres/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.11%20|%203.12%20|%203.13-blue)
![license](https://img.shields.io/badge/license-MIT-green)

A [Model Context Protocol](https://modelcontextprotocol.io) server that gives AI assistants **safe, scoped, read-only access to PostgreSQL**.

It is written against the raw protocol: JSON-RPC 2.0 parsing, the MCP lifecycle, the stdio and Streamable HTTP transports, and token auth are all implemented by hand. **No MCP SDK and no web framework.** The only dependency is the Postgres driver.

## Demo

The same question, asked by two principals connected to the same server at the same time:

```text
analyst  → query: SELECT name, salary_usd FROM hr.employees ORDER BY 2 DESC
           ✗ ERROR 42501: permission denied for schema hr

admin    → query: SELECT name, salary_usd FROM hr.employees ORDER BY 2 DESC
           ✓ [["Priya Nair", 185000], ["Ana Lima", 110000], ["Tom Becker", 92000]]

anyone   → query: DELETE FROM orders
           ✗ ERROR 25006: cannot execute DELETE in a read-only transaction
```

In Claude Code, you ask questions in plain English. The model calls `list_tables`, then `describe_table` to learn the join keys, then writes and runs the SQL itself.

## What it does

| Tool | Purpose |
|---|---|
| `list_tables` | Tables and views the caller may read, with row estimates and comments |
| `describe_table` | Columns, types, constraints, foreign keys (both directions) and indexes |
| `query` | Runs one read-only SQL statement and returns rows as JSON, with a row limit and truncation notice |

- **Two transports:** stdio, for a local client that launches the server, and Streamable HTTP, for a shared server that many clients use at once
- **Scoped tokens:** each principal gets `tool:` and `table:` scopes and its own Postgres role
- **Errors written for the model:** a failed query comes back as a tool result the model can read and correct, not as a protocol failure
- **Audit log:** every tool call is recorded with the principal, the arguments and the outcome

## Architecture

```mermaid
flowchart LR
    subgraph clients[Clients]
        A[Claude Code<br/>stdio]
        B[Any MCP client<br/>HTTP + Bearer token]
    end
    subgraph server[rawmcp]
        T1[transport.py<br/>newline-delimited JSON]
        T2[http_transport.py<br/>sessions · auth · origin checks]
        S[server.py<br/>MCP lifecycle · routing · tool scopes]
        P[pg_tools.py<br/>tools · table scopes]
        D[db.py<br/>read-only transactions]
    end
    A --> T1 --> S
    B --> T2 --> S
    S --> P --> D
    D -->|logs in as the<br/>principal's own role| PG[(PostgreSQL)]
```

The protocol core (`jsonrpc.py`, `server.py`) knows nothing about how messages arrive. Adding HTTP meant writing one new file. The tools, database layer and auth stayed unchanged.

## Security model

The model writes SQL, so the SQL can't be trusted. A prompt-injected document can make the model write anything. Every query passes through independent layers, and none of them relies on parsing SQL:

| # | Layer | Stops | Enforced by |
|---|---|---|---|
| 1 | Bearer token, hashed with SHA-256 and compared in constant time | unknown callers | server |
| 2 | Tool scopes (`tool:query`) | using tools you weren't given. Forbidden tools aren't listed at all | server |
| 3 | Table scopes checked against Postgres's own query plan (`EXPLAIN`) | `hr.employees` behind quotes, CTEs, subqueries or views | server + planner |
| 4 | A separate Postgres login role per principal, with `GRANT`s only | SQL hidden inside functions, e.g. `query_to_xml('select … from hr.employees')` | **database** |
| 5 | `BEGIN READ ONLY` + always `ROLLBACK` | `DELETE`, `DROP`, writes hidden in CTEs | **database** |
| 6 | Single statement via the extended query protocol | `COMMIT; DELETE FROM orders` | **database** |
| 7 | `statement_timeout`, row limits, request size limits | runaway queries and memory exhaustion | both |

Layers 3 and 4 cover each other's weaknesses. The test suite proves it by turning each one off in turn (`tests/test_scopes.py`).

### Three findings worth reading

- **Read-only mode alone can be bypassed.** psycopg sends parameterless queries with Postgres's *simple* query protocol, which runs every statement in the string. So `COMMIT; DELETE FROM orders` ends the read-only transaction and then deletes in a new one. The fix is to force the *extended* protocol, which accepts exactly one statement. ([db.py](rawmcp/db.py), `test_commit_then_write`)
- **`SET ROLE` is not a security boundary for untrusted SQL.** If one connection switches roles per principal, its login must be a member of every role, and the query can switch itself to a more privileged one with `set_config('role', …)`. Each principal therefore logs in as its own role. ([auth.py](rawmcp/auth.py), `test_cannot_switch_to_a_more_powerful_role`)
- **Don't parse SQL to find out which tables it reads. Ask the planner.** `EXPLAIN (FORMAT JSON)` returns every table the statement touches, with quoting, `search_path`, CTEs and views already resolved. ([db.py](rawmcp/db.py), `tables_read_by`)

## Quickstart

Requires Python 3.11+ and PostgreSQL (tested on 16).

```bash
git clone https://github.com/deham-1505/raw-mcp-postgres.git
cd raw-mcp-postgres
python3 -m venv .venv && .venv/bin/pip install -e .

./examples/setup_demo.sh                       # demo shop data + an "hr" schema + two roles
cp examples/rawmcp.example.toml rawmcp.toml
.venv/bin/rawmcp new-token                     # once per principal
```

`new-token` prints a **token**, which you give to the client, and its **sha256**, which goes in `rawmcp.toml`. The server stores only the hash.

### Connect over stdio

The client launches the server and passes the token in the environment:

```bash
claude mcp add rawmcp \
  --env DATABASE_URL=postgresql://localhost/rawmcp_demo \
  --env RAWMCP_CONFIG=$PWD/rawmcp.toml \
  --env RAWMCP_TOKEN=rmcp_... \
  -- $PWD/.venv/bin/rawmcp
```

### Connect over HTTP

One server for many clients, each sending its own token:

```bash
DATABASE_URL=postgresql://localhost/rawmcp_demo .venv/bin/rawmcp http   # http://127.0.0.1:8765/mcp

claude mcp add --transport http rawmcp http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer rmcp_..."
```

## Configuration

Principals live in `rawmcp.toml` (see [the example](examples/rawmcp.example.toml)):

```toml
[[principals]]
name = "analyst"
token_sha256 = "da7d74e0…"          # from `rawmcp new-token`
db_user = "rawmcp_analyst"          # Postgres role its queries run as
scopes = ["tool:*", "table:public.*"]
```

| Scope | Grants |
|---|---|
| `tool:<name>` | calling a tool. `tool:*` grants all tools |
| `table:<schema>.<table>` | reading matching tables, e.g. `table:public.*` or `table:*.*` |

Anything not granted is denied. An invalid config or token stops the server from starting.

| Variable | Default | |
|---|---|---|
| `DATABASE_URL` | required | Postgres connection string |
| `RAWMCP_CONFIG` | `./rawmcp.toml` | principals file |
| `RAWMCP_TOKEN` | stdio only | the client's token |
| `RAWMCP_ALLOWED_ORIGINS` | loopback only | HTTP: extra browser origins to accept |
| `RAWMCP_STATEMENT_TIMEOUT_MS` | `5000` | per-statement time limit |

## Tests

```bash
./examples/setup_demo.sh && .venv/bin/python -m unittest -v
```

92 tests. They cover JSON-RPC and MCP lifecycle conformance, the tools against a real database, attack attempts (stacked statements, writes in CTEs, role switching, SQL hidden in functions), each security layer on its own, and the HTTP transport over real sockets (sessions, auth, origin checks, concurrency, expiry). CI runs them on Python 3.11 to 3.13 against Postgres 16, and fails if any database test is skipped.

## Project layout

```text
rawmcp/
  jsonrpc.py          JSON-RPC 2.0 parsing and response building
  server.py           MCP lifecycle, method routing, tool visibility, audit log
  tools.py            tool definition, argument validation, result format
  transport.py        stdio transport
  http_transport.py   Streamable HTTP transport and session store
  auth.py             tokens, principals, scopes, config loading
  pg_tools.py         list_tables, describe_table, query
  db.py               read-only sessions, planner-based table discovery
examples/             demo schema, least-privilege roles, example config
tests/                protocol, auth, Postgres, scope and HTTP tests
```

## Limitations and next steps

- Static bearer tokens. MCP's OAuth 2.1 authorization flow for HTTP servers is not implemented.
- Replies are single JSON responses. There's no SSE streaming, because the server never sends server-initiated messages.
- HTTP sessions are kept in memory, so they are lost on restart. Clients recover by re-initializing.
- No built-in TLS. Run it behind a reverse proxy before exposing it beyond localhost.
- Table-level scopes only. Column-level and row-level rules (Postgres RLS) would be a natural extension.

## License

[MIT](LICENSE)
