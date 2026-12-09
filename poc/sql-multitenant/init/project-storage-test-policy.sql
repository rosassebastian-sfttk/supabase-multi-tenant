DROP POLICY IF EXISTS project_user_storage_insert ON storage.objects;
CREATE POLICY project_user_storage_insert
  ON storage.objects FOR INSERT TO authenticated
  WITH CHECK (
    bucket_id = 'project-user-storage'
    AND (storage.foldername(name))[1] = (SELECT auth.uid()::text)
  );

DROP POLICY IF EXISTS project_user_storage_select ON storage.objects;
CREATE POLICY project_user_storage_select
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'project-user-storage'
    AND owner_id = (SELECT auth.uid()::text)
  );

DROP POLICY IF EXISTS project_user_storage_delete ON storage.objects;
CREATE POLICY project_user_storage_delete
  ON storage.objects FOR DELETE TO authenticated
  USING (
    bucket_id = 'project-user-storage'
    AND owner_id = (SELECT auth.uid()::text)
  );
