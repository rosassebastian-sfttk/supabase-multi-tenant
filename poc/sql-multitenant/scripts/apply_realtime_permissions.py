#!/usr/bin/env python3
"""Idempotently apply Realtime permissions to existing tenant databases.

The `init/` scripts only run when a Postgres volume is created empty. Volumes
that already exist never receive grants or policies added later, so Realtime
CDC can silently stop working on them. This script brings those databases up
to date without dropping tables, rows, slots, or publications.

Every statement is safe to run repeatedly:
- GRANT and ALTER DEFAULT PRIVILEGES are naturally idempotent.
- Policies are recreated only after a DROP POLICY IF EXISTS of the same name.
- Schemas and tables are only created if missing.

Run it with `python3 scripts/apply_realtime_permissions.py`, or let
`full-stack.sh up` and `verify` call it before Realtime readiness checks.
"""

from __future__ import annotations

import sys

from common import compose, load_env, require_compose_success
from tenant_catalog import Tenant, load_tenants


def realtime_permissions_sql(tenant: Tenant) -> str:
    """SQL that mirrors init/zz-fix-realtime-schema-permissions.sh and the
    realtime_select policy from init/full-stack-project-{a,b}.sql."""
    policy = f"tenant_owned_records_realtime_select_{tenant.env_suffix.lower()}"
    return f"""
DO $$
BEGIN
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
    DROP POLICY IF EXISTS {policy} ON public.tenant_owned_records;
    CREATE POLICY {policy}
      ON public.tenant_owned_records FOR SELECT TO supabase_realtime_admin
      USING (true);
  END IF;

  -- Stop streaming DELETE events for tenant tables. Realtime does not apply RLS
  -- to DELETE payloads, so they would reach other tenants. This only changes
  -- what the publication streams; stored rows are untouched.
  IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime') THEN
    ALTER PUBLICATION supabase_realtime SET (publish = 'insert, update, truncate');
  END IF;
END
$$;
"""


def apply_tenant(tenant: Tenant, env: dict[str, str]) -> None:
    db_name = tenant.resolve_db_name(env)
    password = env.get(tenant.env_key("ADMIN_PASSWORD"), "")
    require_compose_success(
        compose(
            "exec",
            "-T",
            "-e",
            f"PGPASSWORD={password}",
            tenant.db_host,
            "psql",
            "-X",
            "-w",
            "--set=ON_ERROR_STOP=1",
            "-U",
            "supabase_admin",
            "-d",
            db_name,
            "-c",
            realtime_permissions_sql(tenant),
        ),
        f"apply realtime permissions for {tenant.id}",
    )
    print(f"PASS: Realtime permissions applied for {tenant.id} in {db_name}")


def main() -> int:
    env = load_env()
    for tenant in load_tenants():
        apply_tenant(tenant, env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
