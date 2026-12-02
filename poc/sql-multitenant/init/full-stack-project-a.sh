#!/bin/sh
set -eu

: "${TENANT_A_APP_PASSWORD:?Missing TENANT_A_APP_PASSWORD}"
: "${TENANT_A_ADMIN_PASSWORD:?Missing TENANT_A_ADMIN_PASSWORD}"
: "${POSTGRES_DB:?Missing POSTGRES_DB}"

# Escape single quotes for safe SQL string interpolation. PostgreSQL escapes a
# single quote inside a string literal as two single quotes.
admin_password_escaped=$(printf '%s' "$TENANT_A_ADMIN_PASSWORD" | sed "s/'/''/g")
app_password_escaped=$(printf '%s' "$TENANT_A_APP_PASSWORD" | sed "s/'/''/g")

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=ON_ERROR_STOP=1 \
  --set=database_name="$POSTGRES_DB" <<SQL
CREATE ROLE project_a_user
  LOGIN PASSWORD '$app_password_escaped'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
GRANT CONNECT ON DATABASE :"database_name" TO project_a_user;

-- Prepare Realtime's replication role if the Supabase migrations have not
-- already created it. It needs LOGIN and REPLICATION to connect for CDC, and
-- should not have BYPASSRLS so Postgres Changes can respect RLS policies.
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'supabase_realtime_admin') THEN
    CREATE ROLE supabase_realtime_admin LOGIN REPLICATION INHERIT NOBYPASSRLS PASSWORD '$admin_password_escaped';
  ELSE
    ALTER ROLE supabase_realtime_admin WITH LOGIN REPLICATION INHERIT NOBYPASSRLS PASSWORD '$admin_password_escaped';
  END IF;
END
\$\$;
GRANT CONNECT ON DATABASE :"database_name" TO supabase_realtime_admin;
GRANT USAGE ON SCHEMA public TO supabase_realtime_admin;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE TABLE public.sql_poc_identity (
  project_id text PRIMARY KEY,
  marker text NOT NULL
);
ALTER TABLE public.sql_poc_identity ENABLE ROW LEVEL SECURITY;
INSERT INTO public.sql_poc_identity (project_id, marker)
VALUES ('A', 'SQL_POC_A_ONLY');
CREATE POLICY project_a_identity_read
  ON public.sql_poc_identity FOR SELECT TO project_a_user
  USING (project_id = 'A');
GRANT USAGE ON SCHEMA public TO project_a_user;
GRANT SELECT ON public.sql_poc_identity TO project_a_user;
SQL
