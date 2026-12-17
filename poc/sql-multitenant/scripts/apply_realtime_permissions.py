#!/usr/bin/env python3
"""Idempotently apply Realtime permissions to existing tenant databases.

The `init/` scripts only run when a Postgres volume is created empty. Volumes
that already exist never receive grants or policies added later, so Realtime
CDC can silently stop working on them. This script brings those databases up
to date without dropping tables, rows, slots, or publications. It also owns
the tenant table's Realtime grants so fixtures can run before the role exists.

Every statement is safe to run repeatedly:
- GRANT and ALTER DEFAULT PRIVILEGES are naturally idempotent.
- Policies are recreated only after a DROP POLICY IF EXISTS of the same name.
- Schemas and tables are only created if missing.

Run it with `python3 scripts/apply_realtime_permissions.py`, or let
`full-stack.sh up` and `verify` call it before Realtime readiness checks.
"""

from __future__ import annotations

import sys

import argparse
import subprocess

from common import PROJECT_DIR, compose_prefix, require_compose_success, tenant_configs


def realtime_permissions_sql() -> str:
    """SQL that mirrors init/zz-fix-realtime-schema-permissions.sh and the
    realtime_select policy for every catalog project."""
    return """
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'supabase_realtime_admin') THEN
    CREATE ROLE supabase_realtime_admin NOLOGIN REPLICATION NOBYPASSRLS;
  END IF;
  IF EXISTS (SELECT 1 FROM information_schema.schemata WHERE schema_name = 'realtime') THEN
    GRANT USAGE, CREATE ON SCHEMA realtime TO supabase_realtime_admin;
    GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA realtime TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES IN SCHEMA realtime GRANT ALL ON TABLES TO supabase_realtime_admin;
    GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA realtime TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES IN SCHEMA realtime GRANT ALL ON SEQUENCES TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA realtime GRANT ALL ON TABLES TO supabase_realtime_admin;
    ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA realtime GRANT ALL ON SEQUENCES TO supabase_realtime_admin;
  END IF;

  IF EXISTS (SELECT 1 FROM information_schema.tables
             WHERE table_schema = 'public' AND table_name = 'tenant_owned_records') THEN
    GRANT SELECT ON public.tenant_owned_records TO supabase_realtime_admin;
    -- Remove policies created by earlier A/B fixtures before converging on
    -- the catalog-managed policy below.
    DROP POLICY IF EXISTS tenant_owned_records_realtime_select_a ON public.tenant_owned_records;
    DROP POLICY IF EXISTS tenant_owned_records_realtime_select_b ON public.tenant_owned_records;
    DROP POLICY IF EXISTS tenant_owned_records_realtime_select ON public.tenant_owned_records;
    CREATE POLICY tenant_owned_records_realtime_select
      ON public.tenant_owned_records FOR SELECT TO supabase_realtime_admin
      USING (true);

    -- DELETE is broadcast to the owner's private topic user:<owner_id>.
    -- Installed per tenant from the catalog, so dynamic tenants get it too.
    CREATE OR REPLACE FUNCTION public.broadcast_tenant_owned_record_delete()
    RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ''
    AS $fn$
    BEGIN
      PERFORM realtime.send(
        jsonb_build_object('id', OLD.id, 'owner_id', OLD.owner_id, 'project_id', OLD.project_id),
        'DELETE',
        'user:' || OLD.owner_id::text,
        true
      );
      RETURN OLD;
    END;
    $fn$;

    DROP TRIGGER IF EXISTS tenant_owned_records_broadcast_delete ON public.tenant_owned_records;
    CREATE TRIGGER tenant_owned_records_broadcast_delete
      AFTER DELETE ON public.tenant_owned_records
      FOR EACH ROW EXECUTE FUNCTION public.broadcast_tenant_owned_record_delete();
  END IF;

  -- Only the owner of user:<uid> may join that private topic. Requires the
  -- Realtime schema, so it is skipped until Realtime has created realtime.messages.
  IF EXISTS (SELECT 1 FROM information_schema.tables
             WHERE table_schema = 'realtime' AND table_name = 'messages') THEN
    ALTER TABLE realtime.messages ENABLE ROW LEVEL SECURITY;
    DROP POLICY IF EXISTS tenant_owner_topic_select ON realtime.messages;
    CREATE POLICY tenant_owner_topic_select
      ON realtime.messages FOR SELECT TO viewer, editor, authenticated
      USING (
        extension = 'broadcast'
        AND realtime.topic() = 'user:' || (SELECT auth.uid())::text
      );
    -- Restrictive policies also constrain older permissive policies installed on existing databases.
    DROP POLICY IF EXISTS tenant_owner_topic_guard ON realtime.messages;
    CREATE POLICY tenant_owner_topic_guard
      ON realtime.messages AS RESTRICTIVE FOR SELECT TO PUBLIC
      USING (realtime.topic() NOT LIKE 'user:%'
        OR realtime.topic() = 'user:' || (SELECT auth.uid())::text);
    DROP POLICY IF EXISTS tenant_private_read ON realtime.messages;
    CREATE POLICY tenant_private_read
      ON realtime.messages FOR SELECT TO viewer, editor, authenticated
      USING (extension IN ('broadcast', 'presence') AND realtime.topic() NOT LIKE 'user:%');
    DROP POLICY IF EXISTS tenant_private_write ON realtime.messages;
    CREATE POLICY tenant_private_write
      ON realtime.messages FOR INSERT TO viewer, editor, authenticated
      WITH CHECK (extension IN ('broadcast', 'presence') AND realtime.topic() NOT LIKE 'user:%');
    DROP POLICY IF EXISTS tenant_owner_write_guard ON realtime.messages;
    CREATE POLICY tenant_owner_write_guard
      ON realtime.messages AS RESTRICTIVE FOR INSERT TO PUBLIC
      WITH CHECK (realtime.topic() NOT LIKE 'user:%');
    GRANT USAGE ON SCHEMA realtime TO viewer, editor, authenticated;
    GRANT SELECT, INSERT ON realtime.messages TO viewer, editor, authenticated;
  END IF;

  -- Stop streaming DELETE events for tenant tables. Realtime does not apply RLS
  -- to DELETE payloads, so they would reach other tenants. This only changes
  -- what the publication streams; stored rows are untouched. Volumes created
  -- before the publication existed get it created here with the same setting.
  IF NOT EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime') THEN
    CREATE PUBLICATION supabase_realtime WITH (publish = 'insert, update, truncate');
  ELSE
    ALTER PUBLICATION supabase_realtime SET (publish = 'insert, update, truncate');
  END IF;
  IF to_regclass('public.tenant_owned_records') IS NOT NULL
     AND NOT EXISTS (
       SELECT 1 FROM pg_publication_tables
       WHERE pubname = 'supabase_realtime'
         AND schemaname = 'public'
         AND tablename = 'tenant_owned_records'
     ) THEN
    ALTER PUBLICATION supabase_realtime ADD TABLE public.tenant_owned_records;
  END IF;
END
$$;
"""


def apply_tenant(tenant: dict) -> None:
    command = [
        "docker", "compose", *compose_prefix(), "exec", "-T",
        tenant["db_host"], "psql", "-U", "supabase_admin", "-d", tenant["db_database"],
        "-X", "--set=ON_ERROR_STOP=1", "--file=-",
    ]
    result = subprocess.run(command, cwd=PROJECT_DIR, input=realtime_permissions_sql(),
                            capture_output=True, text=True, timeout=90)
    require_compose_success(result, f"applying Realtime permissions for {tenant['id']}")
    print(f"PASS: Realtime permissions applied for {tenant['id']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id")
    args = parser.parse_args()
    tenants = tenant_configs()
    if args.tenant_id:
        tenants = [tenant for tenant in tenants if tenant["id"] == args.tenant_id]
        if not tenants:
            parser.error("Unknown project")
    for tenant in tenants:
        apply_tenant(tenant)
    return 0


if __name__ == "__main__":
    sys.exit(main())
