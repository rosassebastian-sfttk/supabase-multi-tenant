from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path

os.environ.setdefault("POC_STACK", "full")

import backup
from backup import BackupError
from backup_export import STEP_TIMEOUT, Source, _json, _psql, _run, gotrue_version, postgres_version
from common import PROJECT_DIR, compose_prefix, load_env
from prepare_test_fixtures import EMPTY_CHECK_SQL, non_empty
from project_registry import base_tenant_configs, get_project, update_project

TARGET_FACTS_SQL = """
SELECT json_build_object(
  'pg', current_setting('server_version_num'),
  'extensions', (SELECT coalesce(json_object_agg(extname, extversion), '{}') FROM pg_extension),
  'roles', (SELECT json_agg(rolname) FROM pg_roles)
);
"""

GUARD_SQL = f"""DO $guard$ BEGIN
  IF EXISTS (SELECT 1 FROM ({EMPTY_CHECK_SQL.strip().rstrip(';')}) t(x) WHERE x NOT LIKE '%|0') THEN
    RAISE EXCEPTION 'target is not empty';
  END IF;
END $guard$;
"""


def target_facts(target: Source) -> dict:
    facts = _json("reading target", _run("reading target", _psql(target), TARGET_FACTS_SQL, verb="restore").decode())
    extensions = facts["extensions"]
    return {
        "postgres": postgres_version(facts["pg"]),
        "gotrue": gotrue_version(load_env().get("AUTH_IMAGE", "")),
        "pgmq": extensions.get("pgmq", "missing"),
        "pg_cron": extensions.get("pg_cron", "missing"),
        "roles": set(facts["roles"] or []),
    }


def cron_jobs(target: Source) -> list[tuple[int, str | None]]:
    sql = "SELECT coalesce(json_agg(json_build_array(jobid, jobname) ORDER BY jobid), '[]') FROM cron.job;"
    return [tuple(job) for job in json.loads(_run("reading Cron jobs", _psql(target), sql, verb="restore"))]


def load(target: Source, sql: str) -> None:
    """One psql session, one transaction. Database output is never shown."""
    try:
        result = subprocess.run(
            [*_psql(target), "--single-transaction"], cwd=PROJECT_DIR, input=sql.encode(),
            capture_output=True, timeout=STEP_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        raise BackupError("restore failed at load: timed out; the target is unchanged") from None
    if result.returncode != 0:
        raise BackupError(f"restore failed at load (exit code {result.returncode}); the target is unchanged")


def activation_command(target: Source, job_id: int) -> str:
    sql = f"SELECT cron.alter_job({job_id}, active := true);"
    return shlex.join(
        ["docker", "compose", *compose_prefix(), "exec", "-T", target.service,
         "psql", "-U", "supabase_admin", "-d", target.database, "-c", sql]
    )


def restore_project(project_id: str, source_file: Path, passphrase: str) -> list[str]:
    """Load a Backup into an empty, ready Catalog Project. Returns one activation command per Cron job."""
    try:
        blob = source_file.read_bytes()
    except OSError:
        raise BackupError("cannot read the backup file") from None
    manifest, stream = backup.open_archive(passphrase, blob)  # MAC and version first

    if project_id in {config["id"] for config in base_tenant_configs()}:
        raise BackupError(f"refusing: {project_id} is a Base Project; restore only into a Catalog Project")
    if project_id == manifest["source_project"]:
        raise BackupError(f"refusing: {project_id} is the source Project of this Backup")
    project = get_project(project_id)
    if not project:
        raise BackupError(f"unknown Project {project_id}")
    if project["state"] != "ready":
        raise BackupError(f"Project {project_id} is not ready")
    target = Source(project_id, project["service_names"]["postgres"], "postgres")

    facts = target_facts(target)
    mismatches = backup.version_mismatches(manifest, facts)
    if mismatches:
        raise BackupError("version mismatch: " + "; ".join(mismatches))
    missing = backup.unknown_roles(manifest["roles"], facts["roles"])
    if missing:
        raise BackupError("missing role in the target: " + ", ".join(missing))
    filled = non_empty(target.service)
    if filled:
        raise BackupError("target is not empty: " + ", ".join(line.rpartition("|")[0] for line in filled))

    load(target, GUARD_SQL + stream.decode() + "\nNOTIFY pgrst, 'reload schema';\n")
    update_project(project_id, restored_at=int(time.time()))
    return [activation_command(target, job_id) for job_id, _ in cron_jobs(target)]
