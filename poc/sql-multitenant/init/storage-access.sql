-- Reconcile the Storage policies installed by earlier PoC and PR revisions.
-- Application-table and Realtime policies are deliberately left untouched.
create table if not exists public.storage_bucket_members (
  bucket_id text not null references storage.buckets (id) on delete cascade,
  user_id uuid not null references auth.users (id) on delete cascade,
  role text not null default 'viewer',
  primary key (bucket_id, user_id)
);

grant usage on schema storage to viewer, editor;

alter table public.storage_bucket_members drop constraint if exists storage_bucket_members_role_check;
alter table public.storage_bucket_members
  add constraint storage_bucket_members_role_check check (role in ('viewer', 'editor', 'admin'));

alter table public.storage_bucket_members enable row level security;
revoke all on public.storage_bucket_members from public, anon, authenticated, viewer, editor;
grant select on public.storage_bucket_members to viewer, editor;
grant insert, update, delete on public.storage_bucket_members to editor;

create or replace function public.is_bucket_member(target_bucket text)
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select (auth.jwt() ->> 'role') in ('viewer', 'editor')
    and auth.uid() is not null
    and exists (
      select 1
      from public.storage_bucket_members m
      where m.bucket_id = target_bucket
        and m.user_id = auth.uid()
        and m.role in ('viewer', 'editor', 'admin')
    );
$$;

create or replace function public.is_bucket_editor(target_bucket text)
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select (auth.jwt() ->> 'role') = 'editor'
    and auth.uid() is not null
    and exists (
      select 1
      from public.storage_bucket_members m
      where m.bucket_id = target_bucket
        and m.user_id = auth.uid()
        and m.role in ('editor', 'admin')
    );
$$;

create or replace function public.is_bucket_admin(target_bucket text)
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select (auth.jwt() ->> 'role') = 'editor'
    and auth.uid() is not null
    and exists (
      select 1
      from public.storage_bucket_members m
      where m.bucket_id = target_bucket
        and m.user_id = auth.uid()
        and m.role = 'admin'
    );
$$;

revoke all on function public.is_bucket_member(text) from public, anon, authenticated;
revoke all on function public.is_bucket_editor(text) from public, anon, authenticated;
revoke all on function public.is_bucket_admin(text) from public, anon, authenticated;
grant execute on function public.is_bucket_member(text) to viewer, editor;
grant execute on function public.is_bucket_editor(text) to viewer, editor;
grant execute on function public.is_bucket_admin(text) to viewer, editor;

revoke all on storage.objects from viewer, editor;
grant select on storage.objects to viewer, editor;
grant insert, update, delete on storage.objects to editor;
revoke all on storage.buckets from viewer, editor;
grant select on storage.buckets to viewer, editor;

-- Replace every legacy object policy. OR-combined policies could otherwise
-- make the new membership checks permissive.
do $$
declare
  policy_name text;
begin
  for policy_name in
    select policyname from pg_policies where schemaname = 'storage' and tablename = 'objects'
  loop
    execute format('drop policy %I on storage.objects', policy_name);
  end loop;
  for policy_name in
    select policyname from pg_policies where schemaname = 'storage' and tablename = 'buckets'
  loop
    execute format('drop policy %I on storage.buckets', policy_name);
  end loop;
  for policy_name in
    select policyname from pg_policies where schemaname = 'public' and tablename = 'storage_bucket_members'
  loop
    execute format('drop policy %I on public.storage_bucket_members', policy_name);
  end loop;
end
$$;

alter table storage.objects enable row level security;
alter table storage.buckets enable row level security;

create policy bucket_members_read_objects on storage.objects
  for select to viewer, editor using (public.is_bucket_member(bucket_id));
create policy bucket_editors_insert_objects on storage.objects
  for insert to editor
  with check (
    public.is_bucket_admin(bucket_id)
    or (public.is_bucket_editor(bucket_id) and owner_id = (select auth.uid())::text)
  );
create policy bucket_editors_update_objects on storage.objects
  for update to editor
  using (
    public.is_bucket_admin(bucket_id)
    or (public.is_bucket_editor(bucket_id) and owner_id = (select auth.uid())::text)
  )
  with check (
    public.is_bucket_admin(bucket_id)
    or (public.is_bucket_editor(bucket_id) and owner_id = (select auth.uid())::text)
  );
create policy bucket_editors_delete_objects on storage.objects
  for delete to editor
  using (
    public.is_bucket_admin(bucket_id)
    or (public.is_bucket_editor(bucket_id) and owner_id = (select auth.uid())::text)
  );

create policy bucket_members_read_buckets on storage.buckets
  for select to viewer, editor using (public.is_bucket_member(id));

create policy bucket_members_read_memberships on public.storage_bucket_members
  for select to viewer, editor using (public.is_bucket_member(bucket_id));
create policy bucket_admins_add_members on public.storage_bucket_members
  for insert to editor
  with check (public.is_bucket_admin(bucket_id) and user_id <> (select auth.uid()));
create policy bucket_admins_change_members on public.storage_bucket_members
  for update to editor
  using (public.is_bucket_admin(bucket_id) and user_id <> (select auth.uid()))
  with check (public.is_bucket_admin(bucket_id) and user_id <> (select auth.uid()));
create policy bucket_admins_remove_members on public.storage_bucket_members
  for delete to editor
  using (public.is_bucket_admin(bucket_id) and user_id <> (select auth.uid()));

notify pgrst, 'reload schema';
