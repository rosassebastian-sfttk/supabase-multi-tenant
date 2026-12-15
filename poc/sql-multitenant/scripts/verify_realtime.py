#!/usr/bin/env python3
"""Verify actual Realtime delivery for catalog projects."""

import argparse
import os
import subprocess
import sys
import time

from common import PROJECT_DIR, compose, load_env, require_compose_success, tenant_configs
from project_registry import get_project
from realtime_admin import RealtimeAdminClient, slot_name_for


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
