from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

os.environ.setdefault("POC_STACK", "full")

import backup
from backup import BackupError
from common import PROJECT_DIR, compose_prefix, load_env, tenant_configs
from project_registry import base_tenant_configs, get_project

PASSPHRASE_ENV = "BACKUP_PASSPHRASE"
PASSPHRASE_FILE_ENV = "BACKUP_PASSPHRASE_FILE"
QUEUE_NAME = re.compile(r"^[A-Za-z0-9_]+$")
STEP_TIMEOUT = 600


@dataclass(frozen=True)
class Source:
    project_id: str
    service: str
    database: str




def read_passphrase(environ: Mapping[str, str]) -> str:
    """Passphrase from the environment or a file, never from an argument."""
    if environ.get(PASSPHRASE_ENV):
        return environ[PASSPHRASE_ENV]
    path = environ.get(PASSPHRASE_FILE_ENV)
    if path:
        try:
            text = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError:
            raise BackupError(f"cannot read {PASSPHRASE_FILE_ENV}") from None
        if text:
            return text
    raise BackupError(f"set {PASSPHRASE_ENV} or {PASSPHRASE_FILE_ENV}; a Backup is never written in the clear")


def postgres_version(server_version_num: str) -> str:
    number = int(server_version_num)
    return f"{number // 10000}.{number % 10000}"


def gotrue_version(auth_image: str) -> str:
    """`registry/gotrue:v2.180.0` -> `2.180.0`."""
    version = auth_image.split("@")[0].split("/")[-1].partition(":")[2].lstrip("v")
    if not re.match(r"\d+\.\d+", version):
        raise BackupError("AUTH_IMAGE has no version tag")
    return version


def storage_dependent(foreign_keys: list[list[str]], selected: set[str]) -> list[str]:
    """Tables to leave out: those pointing into a schema the Backup omits (other than auth),
    and, transitively, those pointing at an omitted table.

    foreign_keys rows are [table, referenced_schema, referenced_table], tables as "schema.name".
    """
    skipped = {t for t, schema, _ in foreign_keys if schema not in selected and schema != "auth"}
    grew = True
    while grew:
        grew = False
        for table, schema, ref in foreign_keys:
            if f"{schema}.{ref}" in skipped and table not in skipped:
                skipped.add(table)
                grew = True
    return sorted(skipped)


def fit_fresh_project(app_dump: bytes) -> bytes:
    """A new Catalog Project already has `public` and a few baseline functions; plain CREATE would
    abort Restore. Rewritten only before the first COPY (the schema section), so data is never touched."""
    head, copy, rest = app_dump.partition(b"\nCOPY ")
    head = head.replace(b"\nCREATE SCHEMA public;\n", b"\nCREATE SCHEMA IF NOT EXISTS public;\n", 1)
    head = re.sub(rb"(?m)^CREATE (FUNCTION|PROCEDURE) ", rb"CREATE OR REPLACE \1 ", head)
    return head + copy + rest


def quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def check_output_path(path: Path) -> None:
    """Refuse unless Git ignores the path. Runs before anything is created."""
    result = subprocess.run(
        ["git", "check-ignore", "-q", "--", str(path)], cwd=PROJECT_DIR, capture_output=True, check=False
    )
    if result.returncode != 0:
        raise BackupError(f"refusing to write: {path} is not ignored by Git (use a path under {backup.BACKUP_DIR}/)")


def write_private(path: Path, data: bytes) -> None:
    """Create the file 0600 in a 0700 folder. Never overwrites."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent == PROJECT_DIR / backup.BACKUP_DIR:
        os.chmod(path.parent, 0o700)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise BackupError(f"refusing to overwrite {path}") from None
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def resolve_source(project_id: str) -> Source:
    """Base Projects A and B or a ready Catalog Project."""
    for config in base_tenant_configs():
        if config["id"] == project_id:
            database = next(c["db_database"] for c in tenant_configs() if c["id"] == project_id)
            return Source(project_id, config["db_host"], database)
    project = get_project(project_id)
    if not project:
        raise BackupError(f"unknown Project {project_id}")
    if project["state"] != "ready":
        raise BackupError(f"Project {project_id} is not ready")
    return Source(project_id, project["service_names"]["postgres"], "postgres")




def _exec(source: Source, *tool: str) -> list[str]:
    return ["docker", "compose", *compose_prefix(), "exec", "-T", source.service, *tool]


def _psql(source: Source) -> list[str]:
    return _exec(source, "psql", "-U", "supabase_admin", "-d", source.database, "-X", "-q", "-At", "--set=ON_ERROR_STOP=1")


def _run(step: str, command: list[str], sql: str | None = None, verb: str = "export") -> bytes:
    try:
        result = subprocess.run(
            command, cwd=PROJECT_DIR, input=sql.encode() if sql is not None else None,
            capture_output=True, timeout=STEP_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        raise BackupError(f"{verb} failed at {step}: timed out") from None
    if result.returncode != 0:
        raise BackupError(f"{verb} failed at {step} (exit code {result.returncode})")
    return result.stdout


@contextmanager
def exported_snapshot(source: Source) -> Iterator[str]:
    """Hold a read-only REPEATABLE READ transaction open and yield its snapshot id."""
    holder = subprocess.Popen(
        _psql(source), cwd=PROJECT_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True,
    )
    try:
        try:
            holder.stdin.write("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\nSELECT pg_export_snapshot();\n")
            holder.stdin.flush()
        except OSError:  # psql already gone; the check below reports it
            pass
        snapshot = holder.stdout.readline().strip()
        if not re.fullmatch(r"[0-9A-F]+(-[0-9A-F]+)+", snapshot):
            raise BackupError(f"export failed at snapshot (exit code {holder.poll()})")
        yield snapshot
    finally:
        try:
            holder.stdin.close()  # ends the transaction
        except OSError:
            pass
        try:
            holder.wait(timeout=30)
        except subprocess.TimeoutExpired:
            holder.kill()
        holder.stdout.close()


def _json(step: str, text: str) -> dict:
    try:
        return json.loads(text)
    except ValueError:
        raise BackupError(f"export failed at {step}: unreadable result") from None


def snapshot_sql(source: Source, snapshot: str, step: str, sql: str) -> str:
    script = (
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
        f"SET TRANSACTION SNAPSHOT {quote_literal(snapshot)};\n{sql}\nCOMMIT;\n"
    )
    return _run(step, _psql(source), script).decode()


def _pg_dump(source: Source, snapshot: str, step: str, *options: str) -> bytes:
    return _run(
        step,
        _exec(source, "pg_dump", "-U", "supabase_admin", "-d", source.database, f"--snapshot={snapshot}", *options),
    )


FACTS_SQL = """
SELECT json_build_object(
  'pg', current_setting('server_version_num'),
  'extensions', (SELECT coalesce(json_object_agg(extname, extversion), '{}') FROM pg_extension),
  'schemas', (SELECT coalesce(json_agg(nspname), '[]') FROM pg_namespace),
  'queues', (SELECT coalesce(json_agg(queue_name ORDER BY queue_name), '[]') FROM pgmq.meta)
);
"""

CRON_SQL = """
SELECT coalesce(string_agg(CASE WHEN jobname IS NULL
  THEN format('SELECT cron.alter_job(cron.schedule(%L, %L), database := %L, active := false);', schedule, command, database)
  ELSE format('SELECT cron.alter_job(cron.schedule(%L, %L, %L), database := %L, active := false);', jobname, schedule, command, database)
  END, E'\\n' ORDER BY jobid), '')
FROM cron.job;
"""


def schema_facts_sql(selected: list[str]) -> str:
    schemas = ", ".join(quote_literal(s) for s in selected)
    return f"""
SELECT json_build_object(
  'foreign_keys', (SELECT coalesce(json_agg(json_build_array(
      tn.nspname || '.' || t.relname, fn.nspname, f.relname)), '[]')
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace tn ON tn.oid = t.relnamespace
    JOIN pg_class f ON f.oid = c.confrelid JOIN pg_namespace fn ON fn.oid = f.relnamespace
    WHERE c.contype = 'f' AND tn.nspname IN ({schemas})),
  'roles', (SELECT coalesce(json_agg(DISTINCT r.rolname), '[]') FROM pg_roles r WHERE r.oid IN (
      SELECT (aclexplode(c.relacl)).grantee FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname IN ({schemas})
      UNION SELECT (aclexplode(a.attacl)).grantee FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE a.attacl IS NOT NULL AND n.nspname IN ({schemas})
      UNION SELECT (aclexplode(p.proacl)).grantee FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname IN ({schemas})
      UNION SELECT (aclexplode(n.nspacl)).grantee FROM pg_namespace n WHERE n.nspname IN ({schemas})
      UNION SELECT (aclexplode(d.defaclacl)).grantee FROM pg_default_acl d JOIN pg_namespace n ON n.oid = d.defaclnamespace WHERE n.nspname IN ({schemas})
      UNION SELECT unnest(pol.polroles) FROM pg_policy pol JOIN pg_class c ON c.oid = pol.polrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname IN ({schemas})))
);
"""


def queue_sql(queue: str) -> str:
    """Generate SQL that re-creates one queue; rows keep msg_id, read_ct, enqueued_at, vt."""
    if not QUEUE_NAME.fullmatch(queue):
        raise BackupError("export failed: unsupported queue name")
    parts = [f"SELECT format('SELECT pgmq.create(%L);', {quote_literal(queue)});"]
    for prefix in ("q", "a"):
        table = f'pgmq."{prefix}_{queue}"'
        parts.append(
            f"SELECT format('INSERT INTO {table} OVERRIDING SYSTEM VALUE SELECT * FROM "
            f"jsonb_populate_recordset(null::{table}, %L);', "
            f"(SELECT coalesce(jsonb_agg(to_jsonb(t)), '[]'::jsonb) FROM {table} t));"
        )
    pending, archive = f'pgmq."q_{queue}"', f'pgmq."a_{queue}"'
    parts.append(
        f"SELECT format('SELECT setval(pg_get_serial_sequence(''{pending}'', ''msg_id''), %s);', m) "
        f"FROM (SELECT greatest((SELECT max(msg_id) FROM {pending}), (SELECT max(msg_id) FROM {archive})) AS m) x "
        "WHERE m IS NOT NULL;"
    )
    return "\n".join(parts)




def export_project(project_id: str, out: Path, passphrase: str) -> list[str]:
    """Write the encrypted Backup to `out`. Returns the tables skipped for depending on Storage."""
    check_output_path(out)
    source = resolve_source(project_id)
    auth_image = load_env().get("AUTH_IMAGE", "")

    with exported_snapshot(source) as snapshot:
        facts = _json("reading versions", snapshot_sql(source, snapshot, "reading versions", FACTS_SQL))
        selected = backup.select_schemas(facts["schemas"])
        schema_facts = _json("reading schemas", snapshot_sql(source, snapshot, "reading schemas", schema_facts_sql(selected)))
        skipped = storage_dependent(schema_facts["foreign_keys"], set(selected))

        auth_data = _pg_dump(
            source, snapshot, "dumping Auth data", "--data-only", "--no-owner",
            "--table=auth.users", "--table=auth.identities",
        )
        app_options = ["--format=plain", "--no-owner", "--no-publications", "--no-subscriptions"]
        app_options += [f"--schema={s}" for s in selected]
        app_options += [
            "--exclude-table=" + ".".join('"' + part.replace('"', '""') + '"' for part in t.split(".", 1))
            for t in skipped
        ]
        app_schemas = fit_fresh_project(_pg_dump(source, snapshot, "dumping app schemas", *app_options))

        cron = snapshot_sql(source, snapshot, "reading Cron jobs", CRON_SQL)
        queues = "\n".join(snapshot_sql(source, snapshot, f"reading queue {q}", queue_sql(q)) for q in facts["queues"])

    extensions = facts["extensions"]
    manifest = {
        "format_version": backup.FORMAT_VERSION,
        "postgres": postgres_version(facts["pg"]),
        "gotrue": gotrue_version(auth_image),
        "pgmq": extensions["pgmq"],
        "pg_cron": extensions["pg_cron"],
        "extensions": extensions,
        "roles": schema_facts["roles"],
        "queues": facts["queues"],
        "source_project": project_id,
        "skipped_tables": skipped,
    }
    stream = b"\n".join([auth_data, app_schemas, cron.encode(), queues.encode()]) + b"\n"
    write_private(out, backup.seal(passphrase, manifest, stream))
    return skipped
