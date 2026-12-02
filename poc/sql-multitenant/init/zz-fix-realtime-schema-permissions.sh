#!/bin/sh
set -eu

# Realtime applies migrations in a project-local `realtime` schema. The default
# Supabase migrations create this schema and set the realtime extension, but the
# dedicated replication role used by Realtime needs explicit privileges on it.
# This script runs after all migrations so the schema already exists.

: "${POSTGRES_DB:?Missing POSTGRES_DB}"

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=ON_ERROR_STOP=1 <<'SQL'
DO $$
DECLARE
  func record;
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.schemata WHERE schema_name = 'realtime') THEN
    -- Allow Realtime's replication role to manage its own schema_migrations.
    GRANT USAGE, CREATE ON SCHEMA realtime TO supabase_realtime_admin;
    GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA realtime TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES IN SCHEMA realtime GRANT ALL ON TABLES TO supabase_realtime_admin;
    GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA realtime TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES IN SCHEMA realtime GRANT ALL ON SEQUENCES TO supabase_realtime_admin;

    -- realtime.list_changes sets log_min_messages, which requires elevated
    -- privileges. Run Realtime's core functions as the bootstrap superuser so
    -- the dedicated replication role can execute them.
    FOR func IN
      SELECT p.oid::regprocedure AS proc
      FROM pg_proc p
      JOIN pg_namespace n ON n.oid = p.pronamespace
      WHERE n.nspname = 'realtime'
        AND p.proname IN ('list_changes', 'apply_rls')
    LOOP
      EXECUTE format('ALTER FUNCTION %s OWNER TO supabase_admin', func.proc);
      EXECUTE format('ALTER FUNCTION %s SECURITY DEFINER', func.proc);
    END LOOP;
  END IF;
END
$$;
SQL
