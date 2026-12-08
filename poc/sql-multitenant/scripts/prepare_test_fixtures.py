#!/usr/bin/env python3
"""Install idempotent project fixtures after Supabase migrations have run."""

from __future__ import annotations

import sys
import subprocess

from common import PROJECT_DIR, compose_prefix, load_env, require_compose_success


SQL = """
DO $$
BEGIN
  IF to_regprocedure('auth.uid()') IS NULL THEN
    RAISE EXCEPTION 'Auth migrations have not installed auth.uid()';
  END IF;
END
$$;

-- RLS policies and REPLICA IDENTITY are now defined in the per-project SQL
-- files (full-stack-project-a.sql / full-stack-project-b.sql). This script only
-- ensures the Realtime publication includes tenant_owned_records and refreshes
-- the PostgREST schema cache.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime') THEN
    CREATE PUBLICATION supabase_realtime;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_publication_tables
    WHERE pubname = 'supabase_realtime'
      AND schemaname = 'public'
      AND tablename = 'tenant_owned_records'
  ) THEN
    ALTER PUBLICATION supabase_realtime ADD TABLE public.tenant_owned_records;
  END IF;
END
$$;

-- Private Realtime channels are authorized by RLS policies on realtime.messages.
-- Authenticated users may read and send broadcast/presence messages on private
-- channels in their own tenant database; anon users get no access.
-- Owner topics user:<id> are excluded: policies combine with OR, so a broad
-- policy here would let any user join another user's DELETE topic. Those topics
-- are governed only by tenant_owner_topic_select (apply_realtime_permissions.py).
DO $$
BEGIN
  IF to_regclass('realtime.messages') IS NOT NULL THEN
    DROP POLICY IF EXISTS poc_authenticated_private_read ON realtime.messages;
    CREATE POLICY poc_authenticated_private_read
      ON realtime.messages FOR SELECT TO authenticated
      USING (
        extension IN ('broadcast', 'presence')
        AND realtime.topic() NOT LIKE 'user:%'
      );

    DROP POLICY IF EXISTS poc_authenticated_private_write ON realtime.messages;
    CREATE POLICY poc_authenticated_private_write
      ON realtime.messages FOR INSERT TO authenticated
      WITH CHECK (
        extension IN ('broadcast', 'presence')
        AND realtime.topic() NOT LIKE 'user:%'
      );
  END IF;
END
$$;

NOTIFY pgrst, 'reload schema';
"""


def apply_sql(service: str, database: str, sql: str) -> None:
    command = [
        "docker",
        "compose",
        *compose_prefix(),
        "exec",
        "-T",
        service,
        "psql",
        "-U",
        "postgres",
        "-d",
        database,
        "-X",
        "--set=ON_ERROR_STOP=1",
    ]
    result = subprocess.run(command, cwd=PROJECT_DIR, input=sql, capture_output=True, text=True, timeout=45)
    require_compose_success(result, f"preparing project fixtures in {service}")


def main() -> int:
    try:
        # Feed SQL directly to each tenant database. The admin role is available
        # only inside this local development stack.
        env = load_env()
        tenants = (
            ("postgres-a", env.get("TENANT_A_DB_NAME", "project_a"), "a"),
            ("postgres-b", env.get("TENANT_B_DB_NAME", "project_b"), "b"),
        )
        for service, database, suffix in tenants:
            project_sql = (PROJECT_DIR / "init" / f"full-stack-project-{suffix}.sql").read_text(encoding="utf-8")
            apply_sql(service, database, project_sql)
            apply_sql(service, database, SQL)
            print(f"PASS: project, owner-scoped RLS, and Realtime fixtures installed in {database}")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
