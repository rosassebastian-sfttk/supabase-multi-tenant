-- Core Supabase roles used by Auth and Realtime.
CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE service_role NOLOGIN BYPASSRLS;
CREATE ROLE authenticator LOGIN NOINHERIT;
GRANT anon, authenticated, service_role TO authenticator;

-- Realtime's dedicated admin role. It needs LOGIN and REPLICATION so Realtime
-- can connect directly to project databases for logical replication CDC. It
-- must NOT have BYPASSRLS if Postgres Changes are expected to respect RLS.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'supabase_realtime_admin') THEN
    CREATE ROLE supabase_realtime_admin LOGIN REPLICATION INHERIT;
  END IF;
END
$$;
GRANT anon, authenticated, service_role TO supabase_realtime_admin;

CREATE SCHEMA _realtime AUTHORIZATION postgres;
-- DELETE is not streamed: Realtime does not apply RLS to DELETE payloads, so
-- they would reach other users. Matches apply_realtime_permissions.py.
CREATE PUBLICATION supabase_realtime WITH (publish = 'insert, update, truncate');
