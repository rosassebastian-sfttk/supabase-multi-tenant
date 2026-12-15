#!/bin/sh
set -eu

: "${PROJECT_DB_USER:?Missing PROJECT_DB_USER}"
: "${PROJECT_APP_PASSWORD:?Missing PROJECT_APP_PASSWORD}"
: "${POSTGRES_DB:?Missing POSTGRES_DB}"

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=ON_ERROR_STOP=1 \
  --set=project_db_user="$PROJECT_DB_USER" \
  --set=project_app_password="$PROJECT_APP_PASSWORD" \
  --set=database_name="$POSTGRES_DB" <<'SQL'
CREATE ROLE :"project_db_user"
  LOGIN PASSWORD :'project_app_password'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
GRANT CONNECT ON DATABASE :"database_name" TO :"project_db_user";
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SQL
