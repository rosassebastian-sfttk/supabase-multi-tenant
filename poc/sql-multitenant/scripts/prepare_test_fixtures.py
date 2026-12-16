#!/usr/bin/env python3
"""Install idempotent project fixtures after Supabase migrations have run."""

from __future__ import annotations

import os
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

ALTER TABLE public.tenant_owned_records ENABLE ROW LEVEL SECURITY;
-- Private to the owner (ADR 0005): viewer reads, editor also writes.
REVOKE ALL ON public.tenant_owned_records FROM authenticated;
GRANT SELECT ON public.tenant_owned_records TO viewer, editor;
GRANT INSERT, UPDATE, DELETE ON public.tenant_owned_records TO editor;
DROP POLICY IF EXISTS tenant_owned_records_select ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_select
  ON public.tenant_owned_records FOR SELECT TO viewer, editor
  USING ((SELECT auth.uid()) = owner_id);
DROP POLICY IF EXISTS tenant_owned_records_insert ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_insert
  ON public.tenant_owned_records FOR INSERT TO editor
  WITH CHECK ((SELECT auth.uid()) = owner_id);
DROP POLICY IF EXISTS tenant_owned_records_update ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_update
  ON public.tenant_owned_records FOR UPDATE TO editor
  USING ((SELECT auth.uid()) = owner_id)
  WITH CHECK ((SELECT auth.uid()) = owner_id);
DROP POLICY IF EXISTS tenant_owned_records_delete ON public.tenant_owned_records;
CREATE POLICY tenant_owned_records_delete
  ON public.tenant_owned_records FOR DELETE TO editor
  USING ((SELECT auth.uid()) = owner_id);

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


def apply_sql(
    service: str,
    database: str,
    sql: str,
    user: str = "postgres",
    variables: dict[str, str] | None = None,
    stage: str = "fixture SQL",
) -> None:
    command = [
        "docker",
        "compose",
        *compose_prefix(),
        "exec",
        "-T",
        "--env",
        f"PGAPPNAME=pr8-fixture-{stage.replace(' ', '-').lower()}",
        service,
        "psql",
        "-U",
        user,
        "-d",
        database,
        "-X",
        "--set=ON_ERROR_STOP=1",
    ]
    for key, value in (variables or {}).items():
        command.append(f"--set={key}={value}")
    command.append("--file=-")
    try:
        result = subprocess.run(command, cwd=PROJECT_DIR, input=sql, capture_output=True, text=True, timeout=45)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"{stage} timed out after {error.timeout}s in {service} while psql applied the fixture SQL"
        ) from error
    require_compose_success(result, f"applying {stage} in {service}")


def main() -> int:
    try:
        # Feed SQL directly to each tenant database. The admin role is available
        # only inside this local development stack.
        env = load_env()
        tenants = (
            ("postgres-a", env.get("TENANT_A_DB_NAME", "project_a"), "a"),
            ("postgres-b", env.get("TENANT_B_DB_NAME", "project_b"), "b"),
        )
        roles_sql = (PROJECT_DIR / "init" / "roles-viewer-editor.sql").read_text(encoding="utf-8")
        storage_sql = (PROJECT_DIR / "init" / "storage-viewer-editor.sql").read_text(encoding="utf-8")

        def install(
            service: str,
            database: str,
            project_sql: str,
            variables: dict[str, str] | None = None,
            scope: str = "project",
        ) -> None:
            apply_sql(service, database, roles_sql, stage=f"{scope} viewer/editor role setup")
            apply_sql(service, database, project_sql, variables=variables, stage=f"{scope} schema fixture")
            apply_sql(service, database, storage_sql, user="supabase_admin", stage=f"{scope} Storage role setup")
            apply_sql(service, database, SQL, stage=f"{scope} owner RLS and Realtime publication")
            # Users created before Projects had their own login must not keep write access.
            apply_sql(
                service,
                database,
                "UPDATE auth.users SET role = 'viewer' WHERE role = 'authenticated';",
                user="supabase_admin",
                stage=f"{scope} legacy Auth role backfill",
            )

        for service, database, suffix in tenants:
            project_sql = (PROJECT_DIR / "init" / f"full-stack-project-{suffix}.sql").read_text(encoding="utf-8")
            install(service, database, project_sql, scope=f"project-{suffix}")
            print(f"PASS: project, owner-scoped RLS, and Realtime fixtures installed in {database}")
        if os.environ.get("POC_STACK") == "full":
            from project_registry import list_projects

            fixture_sql = (PROJECT_DIR / "init" / "project-test-fixtures.sql").read_text(encoding="utf-8")
            for project in list_projects():
                marker = "PROJECT_" + project["id"].replace("-", "_").upper() + "_ONLY"
                install(
                    project["service_names"]["postgres"],
                    "postgres",
                    fixture_sql,
                    variables={"project_id": project["id"], "marker": marker, "embedding": "[0,0,1]"},
                    scope=project["id"],
                )
                print(f"PASS: test-only GraphQL, pgvector, RLS, and Realtime fixtures installed for {project['id']}")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
