#!/usr/bin/env python3
"""Install idempotent project fixtures after Supabase migrations have run."""

from __future__ import annotations

import sys
import subprocess

from common import PROJECT_DIR, compose_prefix, load_env, load_tenants, require_compose_success


SQL = """
DO $$
BEGIN
  IF to_regprocedure('auth.uid()') IS NULL THEN
    RAISE EXCEPTION 'Auth migrations have not installed auth.uid()';
  END IF;
END
$$;

ALTER TABLE public.tenant_owned_records ENABLE ROW LEVEL SECURITY;
GRANT SELECT, INSERT ON public.tenant_owned_records TO authenticated;
DROP POLICY IF EXISTS tenant_owned_records_select ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_select
  ON public.tenant_owned_records FOR SELECT TO authenticated
  USING ((SELECT auth.uid()) = owner_id);
DROP POLICY IF EXISTS tenant_owned_records_insert ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_insert
  ON public.tenant_owned_records FOR INSERT TO authenticated
  WITH CHECK ((SELECT auth.uid()) = owner_id);

ALTER TABLE public.tenant_owned_records REPLICA IDENTITY FULL;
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
        "supabase_admin",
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
        # Probe tables are created by init/full-stack-tenant.sh at container start.
        # This step only adds the owner-scoped policies and Realtime publication.
        env = load_env()
        tenants = load_tenants()
        for tenant in tenants:
            service = tenant["service"]
            database = env.get(f"TENANT_{tenant['suffix']}_DB_NAME", tenant["db"])
            apply_sql(service, database, SQL)
            print(f"PASS: owner-scoped RLS and Realtime fixtures installed in {database}")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
