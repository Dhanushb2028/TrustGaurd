-- Runs once, as the Postgres superuser, when the database volume is first created
-- (mounted into /docker-entrypoint-initdb.d by docker-compose).
-- Passwords here are local development defaults. Production roles come from the
-- cloud provider's IAM database authentication or a secrets manager.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustguard_owner') THEN
        CREATE ROLE trustguard_owner LOGIN PASSWORD 'trustguard_owner' NOSUPERUSER NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustguard_app') THEN
        CREATE ROLE trustguard_app LOGIN PASSWORD 'trustguard_app' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
    END IF;
END
$$;

SELECT format('ALTER DATABASE %I OWNER TO trustguard_owner', current_database()) \gexec
ALTER SCHEMA public OWNER TO trustguard_owner;
GRANT USAGE ON SCHEMA public TO trustguard_app;

-- A separate database for the automated tests. The suite deliberately tampers with
-- an audit chain to prove the tampering is detected, and audit rows can never be
-- deleted afterwards, so tests must not share a database with demo or real data.
SELECT 'CREATE DATABASE trustguard_test OWNER trustguard_owner'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'trustguard_test') \gexec
\connect trustguard_test
ALTER SCHEMA public OWNER TO trustguard_owner;
GRANT USAGE ON SCHEMA public TO trustguard_app;
