"""Local project catalog and private credential storage for the full-stack PoC."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import socket
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from file_lock import LOCK_EX, LOCK_UN, flock
from init_full_env import api_key

PROJECT_DIR = Path(__file__).resolve().parents[1]
STATE_DIR = PROJECT_DIR / ".projects"
SECRET_DIR = STATE_DIR / "secrets"
RUNTIME_DIR = STATE_DIR / "runtime"
CATALOG = STATE_DIR / "catalog.sqlite3"
LOCK_FILE = STATE_DIR / "operator.lock"
CATALOG_LOCK_FILE = STATE_DIR / "catalog.lock"
ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def ensure_private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def ensure_layout() -> None:
    ensure_private_directory(STATE_DIR)
    ensure_private_directory(SECRET_DIR)
    ensure_private_directory(RUNTIME_DIR)
    with connect() as database:
        database.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                host TEXT NOT NULL UNIQUE,
                studio_port INTEGER NOT NULL UNIQUE,
                service_names TEXT NOT NULL,
                secret_ref TEXT NOT NULL,
                state TEXT NOT NULL,
                completed_steps TEXT NOT NULL DEFAULT '[]',
                last_error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admin_operations (
                project_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                state TEXT NOT NULL,
                last_error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            """
        )
        columns = {row[1] for row in database.execute("PRAGMA table_info(projects)")}
        if "creation_source" not in columns:
            database.execute(
                "ALTER TABLE projects ADD COLUMN creation_source TEXT NOT NULL DEFAULT 'cli'"
            )
        if "restored_at" not in columns:  # set once a Backup has been restored into the Project
            database.execute("ALTER TABLE projects ADD COLUMN restored_at INTEGER")
    CATALOG.chmod(0o600)


@contextlib.contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    database = sqlite3.connect(CATALOG, timeout=15)
    database.row_factory = sqlite3.Row
    database.execute("PRAGMA busy_timeout = 15000")
    database.execute("PRAGMA journal_mode = DELETE")
    try:
        yield database
        database.commit()
    except Exception:
        database.rollback()
        raise
    finally:
        database.close()


@contextlib.contextmanager
def operator_lock() -> Iterator[None]:
    ensure_layout()
    descriptor = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        flock(descriptor, LOCK_EX)
        acquired = True
        yield
    finally:
        try:
            if acquired:
                flock(descriptor, LOCK_UN)
        finally:
            os.close(descriptor)


@contextlib.contextmanager
def catalog_lock() -> Iterator[None]:
    """Serialize brief project reservations without waiting for long provisioning work."""
    ensure_layout()
    descriptor = os.open(CATALOG_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        flock(descriptor, LOCK_EX)
        acquired = True
        yield
    finally:
        try:
            if acquired:
                flock(descriptor, LOCK_UN)
        finally:
            os.close(descriptor)


def now() -> int:
    return int(time.time())


def service_names(project_id: str) -> dict[str, str]:
    return {
        component: f"{component}-{project_id}"
        for component in ("postgres", "auth", "rest", "meta", "functions", "studio")
    }


def tenant_prefix(project_id: str) -> str:
    return "TENANT_" + project_id.replace("-", "_").upper()


def project_record(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["service_names"] = json.loads(item["service_names"])
    item["completed_steps"] = json.loads(item["completed_steps"])
    item["tenant_prefix"] = tenant_prefix(item["id"])
    item["secret_path"] = str(PROJECT_DIR / item["secret_ref"])
    return item


def get_project(project_id: str) -> dict[str, Any] | None:
    ensure_layout()
    with connect() as database:
        row = database.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    return project_record(row) if row else None


def list_projects() -> list[dict[str, Any]]:
    ensure_layout()
    with connect() as database:
        rows = database.execute(
            "SELECT * FROM projects ORDER BY created_at, id"
        ).fetchall()
    return [project_record(row) for row in rows]


def operation_record(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def get_admin_operation(project_id: str) -> dict[str, Any] | None:
    ensure_layout()
    with connect() as database:
        row = database.execute(
            "SELECT * FROM admin_operations WHERE project_id = ?", (project_id,)
        ).fetchone()
    return operation_record(row) if row else None


def list_admin_operations() -> list[dict[str, Any]]:
    ensure_layout()
    with connect() as database:
        rows = database.execute(
            "SELECT * FROM admin_operations ORDER BY created_at, project_id"
        ).fetchall()
    return [operation_record(row) for row in rows]


def recover_admin_operations() -> None:
    with catalog_lock():
        timestamp = now()
        with connect() as database:
            database.execute(
                "UPDATE admin_operations SET state = 'queued', updated_at = ? WHERE state = 'processing'",
                (timestamp,),
            )
            database.execute(
                """
                INSERT OR IGNORE INTO admin_operations (
                    project_id, name, state, created_at, updated_at
                )
                SELECT id, name, 'queued', ?, ?
                FROM projects
                WHERE creation_source = 'api'
                  AND state IN ('queued', 'provisioning', 'verifying')
                """,
                (timestamp, timestamp),
            )


def update_admin_operation(project_id: str, **changes: Any) -> None:
    allowed = {"state", "last_error"}
    if not changes or set(changes) - allowed:
        raise ValueError("Invalid admin operation update")
    if "state" in changes and changes["state"] not in {
        "queued",
        "processing",
        "failed",
        "complete",
    }:
        raise ValueError("Invalid admin operation state")
    assignments = [f"{key} = ?" for key in changes]
    values = list(changes.values())
    assignments.append("updated_at = ?")
    values.extend((now(), project_id))
    with connect() as database:
        database.execute(
            f"UPDATE admin_operations SET {', '.join(assignments)} WHERE project_id = ?",
            values,
        )


def queue_admin_operation(
    project_id: str, name: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    validate_project_identity(project_id, name)
    with catalog_lock():
        with connect() as database:
            database.execute("BEGIN IMMEDIATE")
            project_row = database.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            operation_row = database.execute(
                "SELECT * FROM admin_operations WHERE project_id = ?", (project_id,)
            ).fetchone()
            if project_row:
                project = project_record(project_row)
                if project["name"] != name.strip():
                    raise ValueError(
                        f"Project {project_id} already exists with a different name"
                    )
                if project["state"] == "ready":
                    return None, project
                if (
                    project["state"] in {"provisioning", "verifying"}
                    and project["creation_source"] != "api"
                ):
                    return None, project
            if operation_row and operation_row["name"] != name.strip():
                raise ValueError(
                    f"Project {project_id} already has a request with a different name"
                )
            timestamp = now()
            if operation_row:
                if operation_row["state"] in {"queued", "processing"}:
                    return operation_record(operation_row), project_record(
                        project_row
                    ) if project_row else None
                database.execute(
                    "UPDATE admin_operations SET state = 'queued', last_error = NULL, updated_at = ? WHERE project_id = ?",
                    (timestamp, project_id),
                )
            else:
                database.execute(
                    "INSERT INTO admin_operations (project_id, name, state, created_at, updated_at) VALUES (?, ?, 'queued', ?, ?)",
                    (project_id, name.strip(), timestamp, timestamp),
                )
            operation_row = database.execute(
                "SELECT * FROM admin_operations WHERE project_id = ?", (project_id,)
            ).fetchone()
        return operation_record(operation_row), project_record(
            project_row
        ) if project_row else None


def update_project(project_id: str, **changes: Any) -> None:
    allowed = {"state", "completed_steps", "last_error", "creation_source", "restored_at"}
    if not changes or set(changes) - allowed:
        raise ValueError("Invalid project catalog update")
    values: list[Any] = []
    assignments: list[str] = []
    for key, value in changes.items():
        assignments.append(f"{key} = ?")
        values.append(json.dumps(value) if key == "completed_steps" else value)
    assignments.append("updated_at = ?")
    values.extend((now(), project_id))
    with connect() as database:
        database.execute(
            f"UPDATE projects SET {', '.join(assignments)} WHERE id = ?", values
        )


def reserve_port(used_ports: set[int]) -> int:
    for _attempt in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        if port not in used_ports:
            return port
    raise RuntimeError("Could not reserve a free loopback port for Studio")


def load_secret(project: dict[str, Any]) -> dict[str, str]:
    path = Path(project["secret_path"])
    values = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(values, dict) or any(
        not isinstance(value, str) for value in values.values()
    ):
        raise RuntimeError(f"Invalid private credential file for {project['id']}")
    return values


def base_tenant_configs() -> tuple[dict[str, Any], ...]:
    """The two built-in projects share the catalog interface with provisioned projects."""
    return tuple(
        {
            "id": f"poc-{suffix.lower()}",
            "external_id": f"poc-{suffix.lower()}",
            "name": f"Project {suffix}",
            "db_host": f"postgres-{suffix.lower()}",
            "host": f"postgres-{suffix.lower()}",
            "db_port": 5432,
            "db_database": "postgres",
            "db_database_env": f"TENANT_{suffix}_DB_NAME",
            "db_user": f"project_{suffix.lower()}_user",
            "password_key": f"TENANT_{suffix}_APP_PASSWORD",
            "tenant_prefix": f"TENANT_{suffix}",
            "suffix": suffix,
            "db": "postgres",
        }
        for suffix in ("A", "B")
    )


def tenant_config(project: dict[str, Any]) -> dict[str, Any]:
    prefix = project["tenant_prefix"]
    role_suffix = project["id"].replace("-", "_")
    return {
        "id": project["id"],
        "external_id": project["id"],
        "name": project["name"],
        "host": project["host"],
        "db": "postgres",
        "db_host": project["service_names"]["postgres"],
        "db_port": 5432,
        "db_database": "postgres",
        "db_user": f"project_{role_suffix}_user",
        "password_key": f"{prefix}_APP_PASSWORD",
        "db_database_env": f"{prefix}_DB_NAME",
        "suffix": project["id"].replace("-", "_").upper(),
        "tenant_prefix": prefix,
        "studio_port": project["studio_port"],
        "service_names": project["service_names"],
        "secret_ref": project["secret_ref"],
        "state": project["state"],
    }


def validate_project_identity(project_id: str, name: str) -> None:
    if not ID_PATTERN.fullmatch(project_id) or len(project_id) > 48:
        raise ValueError(
            "Project IDs must be DNS labels using lowercase letters, numbers, and hyphens, up to 48 characters"
        )
    if project_id in {
        tenant["id"] for tenant in base_tenant_configs()
    } or project_id in {"a", "b"}:
        raise ValueError(
            f"Project ID {project_id} is reserved for the existing base project"
        )
    if not name.strip() or len(name.strip()) > 80:
        raise ValueError("Project names must contain 1 to 80 characters")


def create_project(
    project_id: str,
    name: str,
    *,
    initial_state: str = "provisioning",
    creation_source: str = "cli",
) -> tuple[dict[str, Any], bool]:
    with catalog_lock():
        return _create_project(
            project_id,
            name,
            initial_state=initial_state,
            creation_source=creation_source,
        )


def _create_project(
    project_id: str,
    name: str,
    *,
    initial_state: str = "provisioning",
    creation_source: str = "cli",
) -> tuple[dict[str, Any], bool]:
    validate_project_identity(project_id, name)
    if initial_state not in {"queued", "provisioning"}:
        raise ValueError("Invalid initial project state")
    if creation_source not in {"api", "cli"}:
        raise ValueError("Invalid project creation source")

    existing = get_project(project_id)
    if existing:
        if existing["name"] != name.strip():
            raise ValueError(
                f"Project {project_id} already exists with a different name"
            )
        return existing, False

    records = list_projects()
    operation = get_admin_operation(project_id)
    if operation and operation["name"] != name.strip():
        raise ValueError(
            f"Project {project_id} has a pending request with a different name"
        )
    used_ports = {item["studio_port"] for item in records} | {18010, 18020}
    project = {
        "id": project_id,
        "name": name.strip(),
        "host": f"{project_id}.localhost",
        "studio_port": reserve_port(used_ports),
        "service_names": service_names(project_id),
        "secret_ref": f".projects/secrets/{project_id}.json",
        "state": initial_state,
        "creation_source": creation_source,
        "completed_steps": [],
        "last_error": None,
        "created_at": now(),
        "updated_at": now(),
    }
    if any(existing["host"] == project["host"] for existing in records):
        raise ValueError(f"Project host {project['host']} is already assigned")

    prefix = tenant_prefix(project_id)
    jwt_secret = secrets.token_hex(32)
    values = {
        f"{prefix}_ADMIN_PASSWORD": secrets.token_hex(32),
        f"{prefix}_APP_PASSWORD": secrets.token_hex(32),
        f"{prefix}_DB_NAME": "postgres",
        f"{prefix}_JWT_SECRET": jwt_secret,
        f"{prefix}_ANON_KEY": api_key(jwt_secret, "anon"),
        f"{prefix}_SERVICE_ROLE_KEY": api_key(jwt_secret, "service_role"),
        f"{prefix}_META_CRYPTO_KEY": secrets.token_hex(24),
    }
    secret_path = PROJECT_DIR / project["secret_ref"]
    runtime_path = RUNTIME_DIR / project_id
    runtime_created = not runtime_path.exists()
    try:
        write_private_json(secret_path, values, exclusive=True)
        ensure_private_directory(runtime_path)
        with connect() as database:
            database.execute(
                """
                INSERT INTO projects (
                    id, name, host, studio_port, service_names, secret_ref, state,
                    completed_steps, created_at, updated_at, creation_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?)
                """,
                (
                    project["id"],
                    project["name"],
                    project["host"],
                    project["studio_port"],
                    json.dumps(project["service_names"], sort_keys=True),
                    project["secret_ref"],
                    project["state"],
                    project["created_at"],
                    project["updated_at"],
                    creation_source,
                ),
            )
    except Exception:
        secret_path.unlink(missing_ok=True)
        if runtime_created:
            try:
                runtime_path.rmdir()
            except OSError:
                pass
        raise
    return get_project(project_id) or project, True


def write_private_json(
    relative_path: str | Path, values: dict[str, Any], *, exclusive: bool = False
) -> None:
    path = Path(relative_path)
    if not path.is_absolute():
        path = PROJECT_DIR / path
    ensure_private_directory(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if exclusive:
        flags |= os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(values, output, indent=2, sort_keys=True)
        output.write("\n")
    path.chmod(0o600)
