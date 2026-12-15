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
DROP POLICY IF EXISTS tenant_probe_read_a ON public.tenant_probe;
CREATE POLICY tenant_probe_read_a
  ON public.tenant_probe FOR SELECT TO anon, authenticated, viewer, editor
  USING (project_id = 'poc-a');
INSERT INTO public.tenant_probe (project_id, marker)
VALUES ('poc-a', 'PROJECT_A_ONLY')
ON CONFLICT (project_id) DO UPDATE SET marker = EXCLUDED.marker;
GRANT SELECT ON public.tenant_probe TO anon, authenticated, service_role;

CREATE TABLE IF NOT EXISTS public.vector_probe (
  id integer PRIMARY KEY,
  project_id text NOT NULL,
  embedding extensions.vector(3) NOT NULL
);
ALTER TABLE public.vector_probe ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS vector_probe_read_a ON public.vector_probe;
CREATE POLICY vector_probe_read_a
  ON public.vector_probe FOR SELECT TO anon, authenticated, viewer, editor
  USING (project_id = 'poc-a');
INSERT INTO public.vector_probe (id, project_id, embedding)
VALUES (1, 'poc-a', '[1,0,0]')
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
GRANT EXECUTE ON FUNCTION public.nearest_vector_probe(text) TO anon, authenticated, service_role, viewer;

CREATE TABLE IF NOT EXISTS public.tenant_owned_records (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id uuid NOT NULL,
  project_id text NOT NULL,
  payload text NOT NULL
);
ALTER TABLE public.tenant_owned_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tenant_owned_records REPLICA IDENTITY FULL;

-- Allow authenticated users to manage only rows they own. Realtime Postgres
-- Changes applies these policies to each subscriber (verified by verify_services.mjs).
DROP POLICY IF EXISTS tenant_owned_records_select_a ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_select_a
  ON public.tenant_owned_records FOR SELECT TO authenticated
  USING (auth.uid() = owner_id);

DROP POLICY IF EXISTS tenant_owned_records_insert_a ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_insert_a
  ON public.tenant_owned_records FOR INSERT TO authenticated
  WITH CHECK (auth.uid() = owner_id);

DROP POLICY IF EXISTS tenant_owned_records_update_a ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_update_a
  ON public.tenant_owned_records FOR UPDATE TO authenticated
  USING (auth.uid() = owner_id)
  WITH CHECK (auth.uid() = owner_id);

DROP POLICY IF EXISTS tenant_owned_records_delete_a ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_delete_a
  ON public.tenant_owned_records FOR DELETE TO authenticated
  USING (auth.uid() = owner_id);

GRANT SELECT, INSERT, UPDATE, DELETE ON public.tenant_owned_records TO authenticated;
GRANT SELECT ON public.tenant_owned_records TO anon;
GRANT SELECT ON public.tenant_owned_records TO supabase_realtime_admin;

-- Allow Realtime's replication role to read rows for CDC without needing
-- BYPASSRLS. Per-subscriber visibility is enforced by the policies above.
DROP POLICY IF EXISTS tenant_owned_records_realtime_select_a ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_realtime_select_a
  ON public.tenant_owned_records FOR SELECT TO supabase_realtime_admin
  USING (true);

-- DELETE broadcast (trigger + realtime.messages policy) is installed for every
-- tenant in the catalog by scripts/apply_realtime_permissions.py, not here, so
-- dynamically registered tenants get the same behavior.
