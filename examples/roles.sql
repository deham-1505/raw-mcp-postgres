-- Least-privilege Postgres roles for rawmcp. Run as a superuser, after seed.sql:
--   psql -d rawmcp_demo -f examples/roles.sql
--
-- Each principal in rawmcp.toml runs its queries as one of these roles. The app
-- checks scopes first; these GRANTs are the second, independent line of defence.
-- Safe to re-run.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'rawmcp_analyst') THEN
        CREATE ROLE rawmcp_analyst LOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'rawmcp_admin') THEN
        CREATE ROLE rawmcp_admin LOGIN;
    END IF;
END
$$;

-- No special powers, and the database enforces read-only and a timeout on its own,
-- even if the server's own settings were somehow skipped.
ALTER ROLE rawmcp_analyst NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
ALTER ROLE rawmcp_analyst SET default_transaction_read_only = on;
ALTER ROLE rawmcp_analyst SET statement_timeout = '10s';
ALTER ROLE rawmcp_admin NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
ALTER ROLE rawmcp_admin SET default_transaction_read_only = on;
ALTER ROLE rawmcp_admin SET statement_timeout = '10s';

-- Start from nothing, then grant exactly what each role needs.
REVOKE ALL ON SCHEMA hr FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA public, hr FROM rawmcp_analyst, rawmcp_admin;
REVOKE ALL ON SCHEMA public, hr FROM rawmcp_analyst, rawmcp_admin;

-- analyst: the shop data only
GRANT USAGE ON SCHEMA public TO rawmcp_analyst;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO rawmcp_analyst;

-- admin: everything, still read-only
GRANT USAGE ON SCHEMA public, hr TO rawmcp_admin;
GRANT SELECT ON ALL TABLES IN SCHEMA public, hr TO rawmcp_admin;
