#!/usr/bin/env bash
# Create (or reset) the demo database and the least-privilege roles.
#   ./examples/setup_demo.sh [database_name]
set -euo pipefail

DB="${1:-rawmcp_demo}"
cd "$(dirname "$0")"
export PGOPTIONS="-c client_min_messages=warning"  # hide "table does not exist, skipping" notices

createdb "$DB" 2>/dev/null || echo "Database $DB already exists: resetting its demo data"
psql -q -v ON_ERROR_STOP=1 -d "$DB" -f seed.sql
psql -q -v ON_ERROR_STOP=1 -d "$DB" -f roles.sql
echo "Ready: postgresql://localhost/$DB (roles rawmcp_analyst, rawmcp_admin)"
