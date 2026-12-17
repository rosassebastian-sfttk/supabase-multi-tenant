#!/bin/sh
set -eu

# Supabase migrations create the 'authenticator' role, but their password does
# not match the per-project admin password that PostgREST is configured with in
# compose.full.yaml. This script runs after all migrations (alphabetically last
# in docker-entrypoint-initdb.d) and aligns the authenticator password so
# PostgREST can connect.

: "${TENANT_ADMIN_PASSWORD:?Missing TENANT_ADMIN_PASSWORD}"
: "${POSTGRES_DB:?Missing POSTGRES_DB}"

admin_password_escaped=$(printf '%s' "$TENANT_ADMIN_PASSWORD" | sed "s/'/''/g")

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=ON_ERROR_STOP=1 <<SQL
DO \$\$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticator') THEN
    ALTER ROLE authenticator WITH PASSWORD '$admin_password_escaped';
  END IF;
END
\$\$;
SQL
