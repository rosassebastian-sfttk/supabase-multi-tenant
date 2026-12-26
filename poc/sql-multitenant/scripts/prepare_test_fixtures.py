#!/usr/bin/env python3
"""Install idempotent project fixtures after Supabase migrations have run."""

from __future__ import annotations

import os
import sys
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

from common import PROJECT_DIR, compose_prefix, load_env, require_compose_success, tenant_configs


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


REMOVE_FIXTURES_SQL = """
DROP FUNCTION IF EXISTS public.nearest_vector_probe(text);
DROP TABLE IF EXISTS public.tenant_probe, public.vector_probe;
DO $$
BEGIN
  IF to_regclass('public.tenant_owned_records') IS NOT NULL THEN
    IF EXISTS (SELECT 1 FROM public.tenant_owned_records) THEN
      RAISE EXCEPTION 'public.tenant_owned_records holds rows that are not test data; left in place';
    END IF;
    DROP TABLE public.tenant_owned_records CASCADE;
  END IF;
END
$$;
NOTIFY pgrst, 'reload schema';
"""

GUARD_FIXTURES_SQL = """
DO $$
BEGIN
  IF to_regclass('public.tenant_owned_records') IS NOT NULL THEN
    IF EXISTS (SELECT 1 FROM public.tenant_owned_records) THEN
      RAISE EXCEPTION 'public.tenant_owned_records already holds rows; refusing to install test fixtures';
    END IF;
  END IF;
END
$$;
"""

EMPTY_CHECK_SQL = """
SELECT 'auth.users|' || count(*) FROM auth.users
UNION ALL SELECT 'auth.identities|' || count(*) FROM auth.identities
UNION ALL SELECT 'cron.job|' || count(*) FROM cron.job
UNION ALL SELECT 'pgmq.meta|' || count(*) FROM pgmq.meta
UNION ALL
SELECT format('%I.%I|', n.nspname, c.relname)
  || (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', n.nspname, c.relname), false, true, '')))[1]::text
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p')
  AND n.nspname NOT IN ('auth', 'storage', 'realtime', 'extensions', 'graphql', 'graphql_public', 'vault',
                        'pgsodium', 'pgsodium_masks', 'net', 'pgbouncer', '_analytics', '_realtime',
                        'supabase_functions', 'cron', 'pgmq', 'information_schema')
  AND n.nspname NOT LIKE 'pg\\_%'
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e');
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


def install_fixtures(service: str, database: str, project_sql: str, variables=None, scope: str = "project") -> None:
    apply_sql(service, database, project_sql, variables=variables, stage=f"{scope} schema fixture")
    apply_sql(service, database, SQL, stage=f"{scope} owner RLS and Realtime publication")
    # Users created before Projects had their own login must not keep write access.
    apply_sql(
        service,
        database,
        "UPDATE auth.users SET role = 'viewer' WHERE role = 'authenticated';",
        user="supabase_admin",
        stage=f"{scope} legacy Auth role backfill",
    )


def catalog_projects() -> list[dict]:
    """Projects verification touches: every ready Catalog Project, plus any being provisioned or verified.

    A Project a Backup was restored into holds real data, so test fixtures never go there."""
    from project_registry import list_projects

    return [
        p for p in list_projects()
        if p["state"] in ("ready", "provisioning", "verifying") and not p.get("restored_at")
    ]


def wait_for_rest_table(project: dict, config: dict) -> None:
    """PostgREST reloads its schema cache asynchronously after NOTIFY; wait until it serves the fixture table."""
    from common import tenant_env

    key = tenant_env(config)[f"{config['tenant_prefix']}_SERVICE_ROLE_KEY"]
    url = f"http://{project['host']}:{load_env().get('API_GW_PORT', '18000')}/rest/v1/tenant_owned_records?limit=0"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + 30
    while True:
        try:
            with opener.open(urllib.request.Request(url, headers={"apikey": key, "Authorization": f"Bearer {key}"}), timeout=5):
                return
        except (urllib.error.URLError, TimeoutError):
            if time.monotonic() > deadline:
                raise RuntimeError(f"{project['id']} REST did not pick up the test fixtures within 30 seconds") from None
            time.sleep(0.5)


def install_catalog_fixtures() -> None:
    """Verification-only: give each Catalog Project the test data the checks read."""
    from apply_realtime_permissions import apply_tenant

    fixture_sql = (PROJECT_DIR / "init" / "project-test-fixtures.sql").read_text(encoding="utf-8")
    configs = {config["id"]: config for config in tenant_configs()}
    for project in catalog_projects():
        apply_sql(project["service_names"]["postgres"], "postgres", GUARD_FIXTURES_SQL, stage=f"{project['id']} fixture guard")
    for project in catalog_projects():
        marker = "PROJECT_" + project["id"].replace("-", "_").upper() + "_ONLY"
        install_fixtures(
            project["service_names"]["postgres"],
            "postgres",
            fixture_sql,
            variables={"project_id": project["id"], "marker": marker, "embedding": "[0,0,1]"},
            scope=project["id"],
        )
        apply_tenant(configs[project["id"]])  # Realtime grants, policy and publication need the table
        wait_for_rest_table(project, configs[project["id"]])
        print(f"PASS: test-only GraphQL, pgvector, RLS, and Realtime fixtures installed for {project['id']}")


def remove_catalog_fixtures() -> None:
    """Undo install_catalog_fixtures; safe to repeat and to run after a failed check."""
    errors = []
    for project in catalog_projects():
        try:
            apply_sql(project["service_names"]["postgres"], "postgres", REMOVE_FIXTURES_SQL, stage=f"{project['id']} fixture removal")
            print(f"PASS: test-only fixtures removed from {project['id']}")
        except Exception as error:  # keep going so one broken Project does not leave the others dirty
            errors.append(f"{project['id']}: {error}")
    if errors:
        raise RuntimeError("; ".join(errors))


@contextmanager
def catalog_fixtures():
    """Install the fixtures for the block and remove them after it, also when it fails."""
    try:
        install_catalog_fixtures()
        yield
    finally:
        try:
            remove_catalog_fixtures()
        except Exception as error:  # do not hide the failure that ended the block
            print(f"FAIL: {error}", file=sys.stderr)


def non_empty(service: str) -> list[str]:
    """Return the "<source>|<count>" lines of a Project database that hold rows."""
    command = ["docker", "compose", *compose_prefix(), "exec", "-T", service, "psql", "-U", "supabase_admin",
               "-d", "postgres", "-X", "-At", "--set=ON_ERROR_STOP=1", "--file=-"]
    result = subprocess.run(command, cwd=PROJECT_DIR, input=EMPTY_CHECK_SQL, capture_output=True, text=True, timeout=45)
    require_compose_success(result, f"checking {service} is empty")
    return [line for line in result.stdout.splitlines() if line and not line.endswith("|0")]


def main() -> int:
    if sys.argv[1:2] == ["catalog-fixtures"]:
        try:
            {"install": install_catalog_fixtures, "remove": remove_catalog_fixtures}[sys.argv[2]]()
            return 0
        except Exception as error:
            print(f"FAIL: {error}", file=sys.stderr)
            return 1
    try:
        # Feed SQL directly to each tenant database. The admin role is available
        # only inside this local development stack.
        env = load_env()
        tenants = (
            ("postgres-a", env.get("TENANT_A_DB_NAME", "postgres"), "a"),
            ("postgres-b", env.get("TENANT_B_DB_NAME", "postgres"), "b"),
        )
        roles_sql = (PROJECT_DIR / "init" / "roles-viewer-editor.sql").read_text(encoding="utf-8")
        cron_queues_sql = (PROJECT_DIR / "init" / "project-cron-queues.sql").read_text(encoding="utf-8")

        def setup(service: str, database: str, scope: str) -> None:
            apply_sql(service, database, roles_sql, stage=f"{scope} viewer/editor role setup")
            apply_sql(service, database, cron_queues_sql, stage=f"{scope} Cron and Queues permissions")

        def install(service: str, database: str, project_sql: str, variables=None, scope: str = "project") -> None:
            setup(service, database, scope)
            install_fixtures(service, database, project_sql, variables, scope)

        for service, database, suffix in tenants:
            project_sql = (PROJECT_DIR / "init" / f"full-stack-project-{suffix}.sql").read_text(encoding="utf-8")
            install(service, database, project_sql, scope=f"project-{suffix}")
            print(f"PASS: project, owner-scoped RLS, and Realtime fixtures installed in {database}")
        if os.environ.get("POC_STACK") == "full":
            from project_registry import list_projects

            # Catalog Projects start empty: only Roles and permissions, no test data.
            for project in list_projects():
                setup(project["service_names"]["postgres"], "postgres", project["id"])
                print(f"PASS: viewer/editor Roles and Cron/Queues permissions ready for {project['id']}")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
