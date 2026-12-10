GRANT USAGE ON SCHEMA storage TO viewer, editor;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON storage.objects, storage.buckets FROM viewer;
GRANT SELECT ON storage.objects, storage.buckets TO viewer, editor;
GRANT INSERT, UPDATE, DELETE ON storage.objects TO editor;
-- Buckets are created by the Project admin (service_role); neither Role writes them.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON storage.buckets FROM editor;

-- Grants alone are not enough: both tables have RLS on and no policy lets these Roles in.
DROP POLICY IF EXISTS project_user_storage_insert ON storage.objects;
DROP POLICY IF EXISTS project_user_storage_select ON storage.objects;
DROP POLICY IF EXISTS project_user_storage_delete ON storage.objects;

DROP POLICY IF EXISTS member_read_objects ON storage.objects;
CREATE POLICY member_read_objects ON storage.objects FOR SELECT TO viewer, editor
  USING (owner_id = (SELECT auth.uid())::text);
DROP POLICY IF EXISTS editor_write_objects ON storage.objects;
CREATE POLICY editor_write_objects ON storage.objects FOR ALL TO editor
  USING (owner_id = (SELECT auth.uid())::text)
  WITH CHECK (owner_id = (SELECT auth.uid())::text);
DROP POLICY IF EXISTS member_read_buckets ON storage.buckets;
CREATE POLICY member_read_buckets ON storage.buckets FOR SELECT TO viewer, editor USING (true);
