#!/usr/bin/env python3
"""Prove repeatable setup and PostgreSQL restart preserve Cron, Queues, and app data."""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time

os.environ["POC_STACK"] = "full"

from common import (
    PROJECT_DIR,
    compose_prefix,
    compose_project_name,
    load_env,
    shell_script_command,
)
from project_registry import CATALOG, list_projects, operator_lock


def compose(*arguments: str, input_text: str | None = None, timeout: int = 90) -> str:
    command = ["docker", "compose", *compose_prefix(), *arguments]
    result = subprocess.run(
        command,
        cwd=PROJECT_DIR,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"Compose command failed for project {compose_project_name()}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout


def psql(service: str, sql: str, *, output: bool = True) -> str:
    args = [
        "exec",
        "-T",
        service,
        "psql",
        "-U",
        "postgres",
        "-d",
        "postgres",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-A",
        "-t",
        "-c",
        sql,
    ]
    return compose(*args).strip() if output else compose(*args)


def assert_compose_target() -> None:
    config = json.loads(compose("config", "--format", "json"))
    expected_project = compose_project_name()
    expected_network = load_env().get("POC_NETWORK_NAME", "supabase-multitenant-dev-net")
    actual_network = config.get("networks", {}).get("poc", {}).get("name")
    if config.get("name") != expected_project:
        raise RuntimeError(
            f"Compose ignored POC_COMPOSE_PROJECT_NAME: expected {expected_project}, "
            f"received {config.get('name')}"
        )
    if actual_network != expected_network:
        raise RuntimeError(
            f"Compose network mismatch: expected {expected_network}, received {actual_network}"
        )
    catalog = PROJECT_DIR / ".projects" / "catalog.sqlite3"
    if catalog.resolve() != CATALOG.resolve():
        raise RuntimeError("Compose and project provisioning disagree on the catalog location")
    print(
        f"PASS: upgrade test targets Compose project {expected_project}, "
        f"network {expected_network}, and catalog {catalog}"
    )


def projects() -> list[tuple[str, str]]:
    result = [("poc-a", "postgres-a"), ("poc-b", "postgres-b")]
    result.extend(
        (project["id"], project["service_names"]["postgres"])
        for project in list_projects()
        if project["state"] == "ready"
    )
    return result


def scalar(service: str, sql: str) -> str:
    return psql(service, sql)


def snapshot(service: str, app_table: str) -> dict[str, object]:
    jobs = scalar(
        service,
        "SELECT coalesce(json_agg(to_jsonb(j) ORDER BY jobid), '[]'::json) FROM cron.job j",
    )
    tables = scalar(
        service,
        "SELECT coalesce(json_agg(tablename ORDER BY tablename), '[]'::json) "
        "FROM pg_tables WHERE schemaname = 'pgmq'",
    )
    pgmq_tables = json.loads(tables)
    queue_rows: dict[str, object] = {}
    for table in pgmq_tables:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", table):
            raise RuntimeError(f"Unexpected pgmq table identifier: {table}")
        rows = scalar(
            service,
            "SELECT coalesce(json_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text), '[]'::json) "
            f'FROM pgmq."{table}" t',
        )
        queue_rows[table] = json.loads(rows)
    app_rows = scalar(
        service,
        f'SELECT coalesce(json_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text), \'[]\'::json) '
        f'FROM public."{app_table}" t',
    )
    return {
        "jobs": json.loads(jobs),
        "pgmq_tables": pgmq_tables,
        "pgmq_rows": queue_rows,
        "application_rows": json.loads(app_rows),
    }


def create_fixtures(service: str, names: dict[str, str], created: dict[str, bool]) -> None:
    app_table = names["app_table"]
    cron_table = names["cron_table"]
    queue = names["queue"]
    job = names["job"]
    collisions = scalar(
        service,
        "SELECT concat_ws('|', "
        f"(to_regclass('public.{app_table}') IS NOT NULL)::text, "
        f"(to_regclass('public.{cron_table}') IS NOT NULL)::text, "
        f"(to_regclass('pgmq.q_{queue}') IS NOT NULL)::text, "
        f"(EXISTS (SELECT 1 FROM cron.job WHERE jobname = '{job}'))::text)",
    )
    if collisions != "false|false|false|false":
        raise RuntimeError(f"Random upgrade fixture name already exists in {service}")
    psql(service, f'CREATE TABLE public."{app_table}" (name text PRIMARY KEY, value text NOT NULL)')
    created["app_table"] = True
    psql(service, f'INSERT INTO public."{app_table}" VALUES (\'application-data\', \'preserve\')')
    psql(service, f'CREATE TABLE public."{cron_table}" (ran_at timestamptz NOT NULL DEFAULT now())')
    created["cron_table"] = True
    psql(
        service,
        f"SELECT cron.schedule('{job}', '2 seconds', "
        f"$$INSERT INTO public.{cron_table} DEFAULT VALUES$$)",
    )
    created["job"] = True
    psql(service, f"SELECT pgmq.create('{queue}')")
    created["queue"] = True
    pending_id = scalar(service, f"SELECT pgmq.send('{queue}', '{{\"state\":\"pending\"}}')")
    archived_id = scalar(service, f"SELECT pgmq.send('{queue}', '{{\"state\":\"archived\"}}')")
    if not pending_id.isdigit() or not archived_id.isdigit():
        raise RuntimeError(f"Could not seed queue messages in {service}")
    if scalar(service, f"SELECT pgmq.archive('{queue}', {archived_id})") != "t":
        raise RuntimeError(f"Could not archive the upgrade fixture message in {service}")


def cleanup_fixtures(service: str, names: dict[str, str], created: dict[str, bool]) -> None:
    for key, sql in (
        ("job", f"SELECT cron.unschedule(jobid) FROM cron.job WHERE jobname = '{names['job']}'"),
        ("queue", f"SELECT pgmq.drop_queue('{names['queue']}')"),
        ("cron_table", f'DROP TABLE IF EXISTS public."{names["cron_table"]}"'),
        ("app_table", f'DROP TABLE IF EXISTS public."{names["app_table"]}"'),
    ):
        if not created.get(key):
            continue
        psql(service, sql, output=False)


def run() -> int:
    if len(sys.argv) > 1:
        print("Usage: scripts/check_upgrade_repeat.sh", file=sys.stderr)
        return 2
    names = {
        "suffix": secrets.token_hex(6),
        "app_table": "",
        "cron_table": "",
        "queue": "",
        "job": "",
    }
    names["app_table"] = "upgrade_app_" + names["suffix"]
    names["cron_table"] = "upgrade_cron_" + names["suffix"]
    names["queue"] = "upgrade_" + names["suffix"]
    names["job"] = "upgrade-" + names["suffix"]
    created_by_service: dict[str, dict[str, bool]] = {}
    with operator_lock():
        assert_compose_target()
        targets = projects()
        if len(targets) < 3:
            print("INFO: no ready catalog projects are registered yet")
        try:
            for project_id, service in targets:
                created: dict[str, bool] = {}
                created_by_service[service] = created
                create_fixtures(service, names, created)
                print(f"PASS: seeded isolated upgrade fixtures in {project_id}")
            before = {service: snapshot(service, names["app_table"]) for _, service in targets}
            environment = os.environ.copy()
            environment["POC_STACK"] = "full"
            environment["POC_PROJECT_LOCKED"] = "1"
            result = subprocess.run(
                shell_script_command("./scripts/full-stack.sh", "up"),
                cwd=PROJECT_DIR,
                env=environment,
                capture_output=True,
                text=True,
                timeout=900,
                check=False,
            )
            if result.returncode:
                raise RuntimeError(
                    "full-stack.sh up failed during repeated setup: "
                    + (result.stderr or result.stdout)[-5000:]
                )
            after_setup = {
                service: snapshot(service, names["app_table"]) for _, service in targets
            }
            for project_id, service in targets:
                if before[service] != after_setup[service]:
                    raise RuntimeError(
                        f"Repeated setup changed Cron, Queue, or application data in {project_id}"
                    )
                print(
                    f"PASS: repeated setup preserved Cron jobs, all pgmq tables/messages, "
                    f"and application data in {project_id}"
                )

            services = [service for _, service in targets]
            compose("restart", "--timeout", "30", *services, timeout=180)
            compose("up", "-d", "--wait", *services, timeout=300)
            for project_id, service in targets:
                restarted = snapshot(service, names["app_table"])
                if after_setup[service] != restarted:
                    raise RuntimeError(
                        f"PostgreSQL restart changed Cron, Queue, or application data in {project_id}"
                    )
                deadline = time.monotonic() + 25
                ran = "0"
                while time.monotonic() < deadline:
                    ran = scalar(
                        service,
                        f'SELECT count(*) FROM public."{names["cron_table"]}"',
                    )
                    if ran != "0":
                        break
                    time.sleep(1)
                if ran == "0":
                    raise RuntimeError(
                        f"Cron did not run after PostgreSQL restart in {project_id}"
                    )
                print(
                    f"PASS: Cron is running and queued/archive/application state survived "
                    f"PostgreSQL restart in {project_id}"
                )
        finally:
            errors: list[str] = []
            for _, service in reversed(targets):
                try:
                    cleanup_fixtures(service, names, created_by_service[service])
                except Exception as error:
                    errors.append(f"{service}: {error}")
            if errors:
                raise RuntimeError("Fixture cleanup failed: " + "; ".join(errors))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        raise SystemExit(1)
