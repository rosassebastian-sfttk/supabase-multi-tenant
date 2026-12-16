#!/usr/bin/env python3
"""Verify actual Realtime delivery for catalog projects."""

import argparse
import json
import os
import subprocess
import sys
import time
import uuid

from apply_realtime_permissions import apply_tenant
from common import PROJECT_DIR, compose, compose_prefix, load_env, require_compose_success, tenant_configs
from project_registry import get_project
from realtime_admin import RealtimeAdminClient, slot_name_for


def run_tenant_sql(tenant: dict, sql: str, variables: dict[str, str] | None = None) -> str:
    command = [
        "docker", "compose", *compose_prefix(), "exec", "-T", tenant["db_host"], "psql",
        "-U", "supabase_admin", "-d", tenant["db_database"], "-X", "-At",
        "--set=ON_ERROR_STOP=1",
    ]
    for name, value in (variables or {}).items():
        command.append(f"--set={name}={value}")
    command.append("--file=-")
    result = subprocess.run(
        command, cwd=PROJECT_DIR, input=sql, capture_output=True, text=True, timeout=60
    )
    require_compose_success(result, f"running Realtime verification SQL for {tenant['id']}")
    return result.stdout.strip()


def realtime_database_state(tenant: dict) -> dict:
    sql = """
      SELECT json_build_object(
        'row_count', (SELECT count(*) FROM public.tenant_owned_records),
        'row_fingerprint', (
          SELECT md5(COALESCE(string_agg(to_jsonb(records)::text, E'\\n' ORDER BY records.id), ''))
          FROM public.tenant_owned_records AS records
        ),
        'role_count', (SELECT count(*) FROM pg_roles WHERE rolname = 'supabase_realtime_admin'),
        'canonical_policy_count', (
          SELECT count(*) FROM pg_policies
          WHERE schemaname = 'public' AND tablename = 'tenant_owned_records'
            AND policyname = 'tenant_owned_records_realtime_select'
        ),
        'legacy_policy_count', (
          SELECT count(*) FROM pg_policies
          WHERE schemaname = 'public' AND tablename = 'tenant_owned_records'
            AND policyname IN ('tenant_owned_records_realtime_select_a', 'tenant_owned_records_realtime_select_b')
        ),
        'delete_trigger_count', (
          SELECT count(*) FROM pg_trigger AS trig
          JOIN pg_class AS rel ON rel.oid = trig.tgrelid
          JOIN pg_namespace AS nsp ON nsp.oid = rel.relnamespace
          WHERE nsp.nspname = 'public' AND rel.relname = 'tenant_owned_records'
            AND trig.tgname = 'tenant_owned_records_broadcast_delete' AND NOT trig.tgisinternal
        ),
        'delete_function_count', CASE WHEN to_regprocedure('public.broadcast_tenant_owned_record_delete()') IS NULL THEN 0 ELSE 1 END,
        'publication_count', (SELECT count(*) FROM pg_publication WHERE pubname = 'supabase_realtime'),
        'publication_member_count', (
          SELECT count(*) FROM pg_publication_tables
          WHERE pubname = 'supabase_realtime' AND schemaname = 'public' AND tablename = 'tenant_owned_records'
        ),
        'private_policy_count', (
          SELECT count(*) FROM pg_policies
          WHERE schemaname = 'realtime' AND tablename = 'messages'
            AND policyname IN (
              'tenant_owner_topic_select', 'tenant_owner_topic_guard', 'tenant_private_read',
              'tenant_private_write', 'tenant_owner_write_guard'
            )
        )
      )::text;
    """
    return json.loads(run_tenant_sql(tenant, sql))


def verify_permissions_are_idempotent(tenant: dict) -> None:
    record_id = str(uuid.uuid4())
    owner_id = str(uuid.uuid4())
    marker = f"realtime-permissions-{tenant['id']}-{record_id}"
    run_tenant_sql(
        tenant,
        "INSERT INTO public.tenant_owned_records (id, owner_id, project_id, payload) "
        "VALUES (:'record_id'::uuid, :'owner_id'::uuid, :'project_id', :'payload');",
        {"record_id": record_id, "owner_id": owner_id, "project_id": tenant["id"], "payload": marker},
    )
    try:
        before = realtime_database_state(tenant)
        apply_tenant(tenant)
        after_first = realtime_database_state(tenant)
        apply_tenant(tenant)
        after_second = realtime_database_state(tenant)
    finally:
        run_tenant_sql(
            tenant,
            "DELETE FROM public.tenant_owned_records WHERE id = :'record_id'::uuid;",
            {"record_id": record_id},
        )

    if before["row_count"] != after_second["row_count"] or before["row_fingerprint"] != after_second["row_fingerprint"]:
        raise RuntimeError(f"Realtime permission updates changed stored rows in {tenant['id']}")
    if after_first != after_second:
        raise RuntimeError(f"Repeating Realtime permission updates changed database objects in {tenant['id']}")
    expected_counts = {
        "role_count": 1,
        "canonical_policy_count": 1,
        "legacy_policy_count": 0,
        "delete_trigger_count": 1,
        "delete_function_count": 1,
        "publication_count": 1,
        "publication_member_count": 1,
        "private_policy_count": 5,
    }
    for key, expected in expected_counts.items():
        if after_second[key] != expected:
            raise RuntimeError(f"Unexpected Realtime {key}={after_second[key]} for {tenant['id']} (expected {expected})")
    print(f"PASS: {tenant['id']} Realtime updates preserve rows and keep one policy, trigger, function, publication, and member")


def wait_for_recovery(configs: dict, selected: list[str], timeout: int = 180) -> None:
    """Wait for Realtime to reconnect its database pools and CDC slots after a restart."""
    env = load_env()
    client = RealtimeAdminClient(api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
                                 admin_port=env.get("REALTIME_ADMIN_PORT", "14001"))
    deadline = time.monotonic() + timeout
    pending = set(selected)
    while pending and time.monotonic() < deadline:
        for project_id in list(pending):
            tenant = configs[project_id]
            slot = slot_name_for(project_id)
            query = f"SELECT EXISTS (SELECT 1 FROM pg_replication_slots WHERE active AND slot_name IN ('{slot}', '{slot}_'))"
            result = compose("exec", "-T", tenant["db_host"], "psql", "-U", "supabase_admin",
                             "-d", tenant["db_database"], "-X", "-At", "-c", query)
            if result.returncode == 0 and result.stdout.strip() == "t":
                try:
                    if client.tenant_is_healthy(project_id):
                        pending.remove(project_id)
                        print(f"PASS: {project_id} Realtime database and CDC slot recovered", flush=True)
                except RuntimeError:
                    pass
        if pending:
            time.sleep(2)
    if pending:
        raise RuntimeError(f"Realtime recovery timed out for {sorted(pending)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant_ids", nargs="*")
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--database-only", action="store_true")
    parser.add_argument("--wait-for-recovery", action="store_true")
    args = parser.parse_args()
    known = {tenant["id"] for tenant in tenant_configs()}
    selected = args.tenant_ids or sorted(known)
    if set(selected) - known:
        parser.error("Unknown project")
    try:
        if args.restart:
            require_compose_success(compose("restart", "--timeout", "30", "realtime", timeout=120),
                                    "restarting Realtime")
        configs = {tenant["id"]: tenant for tenant in tenant_configs()}
        if args.wait_for_recovery:
            wait_for_recovery(configs, selected)
        for project_id in selected:
            tenant = configs[project_id]
            verify_permissions_are_idempotent(tenant)
            sql = """
              SELECT NOT pubdelete AND pubinsert AND pubupdate AND pubtruncate
                AND EXISTS (SELECT 1 FROM pg_publication_tables
                  WHERE pubname = 'supabase_realtime' AND schemaname = 'public'
                    AND tablename = 'tenant_owned_records')
              FROM pg_publication WHERE pubname = 'supabase_realtime';
            """
            result = compose("exec", "-T", tenant["db_host"], "psql", "-U", "supabase_admin",
                             "-d", tenant["db_database"], "-X", "-At", "--set=ON_ERROR_STOP=1",
                             "-c", sql)
            require_compose_success(result, f"checking publication for {project_id}")
            if result.stdout.strip() != "t":
                raise RuntimeError(f"Incorrect Realtime publication for {project_id}")
            print(f"PASS: {project_id} publication excludes DELETE")
            if args.database_only:
                continue
            project = get_project(project_id)
            env = os.environ.copy()
            if project:
                env["PROJECT_STUDIO_PORT"] = str(project["studio_port"])
            subprocess.run(["node", "scripts/verify_project.mjs", "--id", project_id, "--phase", "realtime"],
                           cwd=PROJECT_DIR, env=env, check=True, timeout=180)
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
