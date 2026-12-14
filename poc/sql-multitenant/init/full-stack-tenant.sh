#!/bin/sh
# Creates, for one tenant database: the application role, the identity marker,
# and the probe tables (RLS, vector, graphql, tenant-owned records) used by
# verify_services.mjs. Every value comes from tenants.json through
# render_stack.py, so the same script serves every project.
set -eu

: "${TENANT_APP_PASSWORD:?Missing TENANT_APP_PASSWORD}"
: "${TENANT_DB_USER:?Missing TENANT_DB_USER}"
: "${TENANT_SUFFIX:?Missing TENANT_SUFFIX}"
: "${TENANT_ID:?Missing TENANT_ID}"
: "${TENANT_VECTOR:?Missing TENANT_VECTOR}"
: "${POSTGRES_DB:?Missing POSTGRES_DB}"

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=ON_ERROR_STOP=1 \
  --set=app_password="$TENANT_APP_PASSWORD" \
  --set=db_user="$TENANT_DB_USER" \
  --set=project_id="$TENANT_SUFFIX" \
  --set=tenant_id="$TENANT_ID" \
  --set=marker="SQL_POC_${TENANT_SUFFIX}_ONLY" \
  --set=probe_marker="PROJECT_${TENANT_SUFFIX}_ONLY" \
  --set=probe_vector="$TENANT_VECTOR" \
  --set=database_name="$POSTGRES_DB" <<'SQL'
CREATE ROLE :"db_user"
  LOGIN PASSWORD :'app_password'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
GRANT CONNECT ON DATABASE :"database_name" TO :"db_user";
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE TABLE public.sql_poc_identity (
  project_id text PRIMARY KEY,
  marker text NOT NULL
);
ALTER TABLE public.sql_poc_identity ENABLE ROW LEVEL SECURITY;
INSERT INTO public.sql_poc_identity (project_id, marker)
VALUES (:'project_id', :'marker');
CREATE POLICY tenant_identity_read
  ON public.sql_poc_identity FOR SELECT TO :"db_user"
  USING (project_id = :'project_id');
GRANT USAGE ON SCHEMA public TO :"db_user";
GRANT SELECT ON public.sql_poc_identity TO :"db_user";

-- Probe objects. Each tenant has its own database, so the names are fixed.
CREATE SCHEMA IF NOT EXISTS extensions AUTHORIZATION postgres;
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;
CREATE EXTENSION IF NOT EXISTS pg_graphql;
CREATE SCHEMA IF NOT EXISTS graphql_public;
GRANT USAGE ON SCHEMA public, graphql_public TO anon, authenticated, service_role;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA graphql_public TO anon, authenticated, service_role;

CREATE TABLE IF NOT EXISTS public.tenant_probe (
  project_id text PRIMARY KEY,
  marker text NOT NULL
);
ALTER TABLE public.tenant_probe ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_probe_read ON public.tenant_probe;
CREATE POLICY tenant_probe_read
  ON public.tenant_probe FOR SELECT TO anon, authenticated
  USING (project_id = :'tenant_id');
INSERT INTO public.tenant_probe (project_id, marker)
VALUES (:'tenant_id', :'probe_marker')
ON CONFLICT (project_id) DO UPDATE SET marker = EXCLUDED.marker;
GRANT SELECT ON public.tenant_probe TO anon, authenticated, service_role;

CREATE TABLE IF NOT EXISTS public.vector_probe (
  id integer PRIMARY KEY,
  project_id text NOT NULL,
  embedding extensions.vector(3) NOT NULL
);
ALTER TABLE public.vector_probe ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS vector_probe_read ON public.vector_probe;
CREATE POLICY vector_probe_read
  ON public.vector_probe FOR SELECT TO anon, authenticated
  USING (project_id = :'tenant_id');
INSERT INTO public.vector_probe (id, project_id, embedding)
VALUES (1, :'tenant_id', :'probe_vector')
ON CONFLICT (id) DO UPDATE SET project_id = EXCLUDED.project_id, embedding = EXCLUDED.embedding;
GRANT SELECT ON public.vector_probe TO anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.nearest_vector_probe(query_embedding text)
RETURNS TABLE (project_id text, id integer, distance double precision)
LANGUAGE sql
STABLE
SECURITY INVOKER
SET search_path = public, extensions
AS $$
  SELECT v.project_id, v.id, v.embedding <-> query_embedding::extensions.vector
  FROM public.vector_probe AS v
  ORDER BY v.embedding <-> query_embedding::extensions.vector
  LIMIT 1
$$;
GRANT EXECUTE ON FUNCTION public.nearest_vector_probe(text) TO anon, authenticated, service_role;

CREATE TABLE IF NOT EXISTS public.tenant_owned_records (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id uuid NOT NULL,
  project_id text NOT NULL,
  payload text NOT NULL
);
ALTER TABLE public.tenant_owned_records ENABLE ROW LEVEL SECURITY;
SQL
