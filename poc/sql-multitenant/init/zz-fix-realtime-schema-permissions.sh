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
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.schemata WHERE schema_name = 'realtime') THEN
    -- Allow Realtime's replication role to manage its own schema_migrations.
    GRANT USAGE, CREATE ON SCHEMA realtime TO supabase_realtime_admin;
    GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA realtime TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES IN SCHEMA realtime GRANT ALL ON TABLES TO supabase_realtime_admin;
    GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA realtime TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES IN SCHEMA realtime GRANT ALL ON SEQUENCES TO supabase_realtime_admin;

    -- Realtime creates its tables (e.g. schema_migrations) when it connects as
    -- supabase_admin during tenant registration, which runs after this init.
    -- Default privileges only cover objects created by the role that set them,
    -- so they must be set FOR ROLE supabase_admin as well.
    ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA realtime GRANT ALL ON TABLES TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA realtime GRANT ALL ON SEQUENCES TO supabase_realtime_admin;
  END IF;
END
$$;
SQL
