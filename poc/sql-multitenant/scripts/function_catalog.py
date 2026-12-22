"""Catalog and artifact layout for per-project Edge Functions.

Layout, per project and function name:
  .projects/functions/<project>/<name>/v<N>/   immutable published versions
  .projects/functions/<project>/active/<name>/ copy served by the project's functions container
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import project_registry as registry


FUNCTIONS_DIR = registry.STATE_DIR / "functions"
NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
RESERVED_NAMES = {"active", "main"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS function_versions (
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('candidate', 'active', 'inactive', 'failed')),
    sha256 TEXT NOT NULL,
    path TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (project_id, name, version)
);
CREATE TABLE IF NOT EXISTS function_probes (
    project_id TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
    profile TEXT NOT NULL, PRIMARY KEY (project_id, name, version)
);
"""


def ensure_schema() -> None:
    registry.ensure_layout()
    with registry.connect() as database:
        database.executescript(SCHEMA)


def validate_name(name: str) -> str:
    if not NAME_PATTERN.fullmatch(name) or len(name) > 48 or name in RESERVED_NAMES:
        raise ValueError(
            "Function names must be lowercase DNS-style labels up to 48 characters, and cannot be 'active' or 'main'"
        )
    return name


def base_functions_services() -> dict[str, str]:
    """The built-in projects A and B keep their static functions-a / functions-b services."""
    return {config["id"]: f"functions-{config['suffix'].lower()}" for config in registry.base_tenant_configs()}


def project_exists(project_id: str) -> bool:
    return project_id in base_functions_services() or registry.get_project(project_id) is not None


def functions_service(project_id: str) -> str:
    base = base_functions_services()
    if project_id in base:
        return base[project_id]
    project = registry.get_project(project_id)
    if project is None:
        raise ValueError(f"Unknown project {project_id}")
    return project["service_names"]["functions"]


def version_dir(project_id: str, name: str, version: int) -> Path:
    return FUNCTIONS_DIR / project_id / name / f"v{version}"


def active_dir(project_id: str, name: str) -> Path:
    return FUNCTIONS_DIR / project_id / "active" / name


def digest(directory: Path) -> str:
    sha = hashlib.sha256()
    for path in sorted(item for item in directory.rglob("*") if item.is_file()):
        sha.update(str(path.relative_to(directory)).encode("utf-8"))
        sha.update(path.read_bytes())
    return sha.hexdigest()


def _row(row: Any) -> dict[str, Any]:
    return dict(row)


def list_versions(project_id: str, name: str) -> list[dict[str, Any]]:
    ensure_schema()
    with registry.connect() as database:
        rows = database.execute(
            "SELECT * FROM function_versions WHERE project_id = ? AND name = ? ORDER BY version",
            (project_id, name),
        ).fetchall()
    return [_row(row) for row in rows]


def get_version(project_id: str, name: str, version: int) -> dict[str, Any] | None:
    return next((item for item in list_versions(project_id, name) if item["version"] == version), None)


def active_version(project_id: str, name: str) -> dict[str, Any] | None:
    return next((item for item in list_versions(project_id, name) if item["state"] == "active"), None)


def all_versions(project_id: str) -> list[dict[str, Any]]:
    ensure_schema()
    with registry.connect() as database:
        rows = database.execute(
            "SELECT * FROM function_versions WHERE project_id = ? ORDER BY name, version",
            (project_id,),
        ).fetchall()
    return [_row(row) for row in rows]


def active_function_names(project_id: str) -> list[str]:
    ensure_schema()
    with registry.connect() as database:
        rows = database.execute(
            "SELECT DISTINCT name FROM function_versions WHERE project_id = ? AND state = 'active' ORDER BY name",
            (project_id,),
        ).fetchall()
    return [row["name"] for row in rows]


def insert_version(project_id: str, name: str, version: int, state: str, sha: str, path: Path) -> None:
    timestamp = registry.now()
    with registry.connect() as database:
        database.execute(
            """
            INSERT INTO function_versions (project_id, name, version, state, sha256, path, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (project_id, name, version, state, sha, str(path), timestamp, timestamp),
        )


def set_state(project_id: str, name: str, version: int, state: str) -> None:
    with registry.connect() as database:
        database.execute(
            "UPDATE function_versions SET state = ?, updated_at = ? WHERE project_id = ? AND name = ? AND version = ?",
            (state, registry.now(), project_id, name, version),
        )


def function_mounts() -> dict[str, list[tuple[Path, str]]]:
    """Return {functions service: [(host active dir, container target)]} for every served function."""
    mounts: dict[str, list[tuple[Path, str]]] = {}
    project_ids = set(base_functions_services()) | {item["id"] for item in registry.list_projects()}
    for project_id in sorted(project_ids):
        service = functions_service(project_id)
        for name in active_function_names(project_id):
            source = active_dir(project_id, name)
            if source.is_dir():
                mounts.setdefault(service, []).append((source, f"/home/deno/functions/{name}"))
    return mounts



def save_probe(project_id: str, name: str, version: int, profile: dict) -> None:
    with registry.connect() as database:
        database.execute(
            "INSERT INTO function_probes VALUES (?, ?, ?, ?)",
            (project_id, name, version, json.dumps(profile)),
        )


def load_probe(project_id: str, name: str) -> dict:
    ensure_schema()
    active = active_version(project_id, name)
    if not active:
        return {"method": "GET", "auth": "anon", "body": ""}
    with registry.connect() as database:
        row = database.execute(
            "SELECT profile FROM function_probes WHERE project_id=? AND name=? AND version=?",
            (project_id, name, active["version"]),
        ).fetchone()
    return json.loads(row[0]) if row else {"method": "GET", "auth": "anon", "body": ""}
