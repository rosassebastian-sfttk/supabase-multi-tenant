#!/usr/bin/env python3
"""Health and log inspection helpers for the local multitenant Supabase admin API."""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any

from common import PROJECT_DIR, compose_project_name, load_env
from projects import redact

SHARED_SERVICES = (
    "metadata-db",
    "control-db",
    "supavisor",
    "realtime",
    "storage",
    "imgproxy",
    "rustfs",
    "api-gw",
)

DEDICATED_COMPONENTS = ("postgres", "auth", "rest", "meta", "functions", "studio")

BASE_SUFFIXES = {"poc-a": "a", "poc-b": "b"}

# Service-specific probes that confirm the container is actually serving traffic.
# These mirror the Compose health checks so the admin API reports real readiness.
_SERVICE_PROBES: dict[str, list[str]] = {
    "auth": [
        "wget",
        "--no-verbose",
        "--tries=1",
        "--spider",
        "http://127.0.0.1:9999/health",
    ],
    "rest": ["postgrest", "--ready"],
    "meta": [
        "node",
        "-e",
        "fetch('http://localhost:8080/health').then(r=>{if(!r.ok)process.exit(1)})",
    ],
    "functions": [
        "timeout",
        "1",
        "bash",
        "-c",
        "</dev/tcp/127.0.0.1/9000",
    ],
    "studio": [
        "node",
        "-e",
        "fetch('http://localhost:3000/api/platform/profile').then(r=>{if(!r.ok)process.exit(1)})",
    ],
    "postgres": ["pg_isready", "-U", "supabase_admin", "-d", "postgres"],
    "storage": [
        "wget",
        "--no-verbose",
        "--tries=1",
        "--spider",
        "http://127.0.0.1:5000/status",
    ],
    "realtime": [
        "sh",
        "-c",
        "curl -fsS http://127.0.0.1:4000/healthcheck -o /dev/null",
    ],
    "imgproxy": ["imgproxy", "health"],
    "rustfs": ["curl", "-fsS", "http://127.0.0.1:9000/health"],
    "api-gw": ["sh", "-c", "timeout 1 bash -c '</dev/tcp/127.0.0.1/8000'"],
    "metadata-db": ["pg_isready", "-U", "postgres"],
    "control-db": ["pg_isready", "-U", "postgres"],
}

# Common secret patterns that can appear in service logs and should never leak.
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(password[:=]\s*)\S+", re.IGNORECASE), r"\1[redacted]"),
    (re.compile(r"(passwd[:=]\s*)\S+", re.IGNORECASE), r"\1[redacted]"),
    (re.compile(r"(token[:=]\s*)\S+", re.IGNORECASE), r"\1[redacted]"),
    (re.compile(r"(cookie[:=]\s*)\S+", re.IGNORECASE), r"\1[redacted]"),
    (re.compile(r"(secret[:=]\s*)\S+", re.IGNORECASE), r"\1[redacted]"),
    (re.compile(r"(api[_-]?key[:=]\s*)\S+", re.IGNORECASE), r"\1[redacted]"),
    (re.compile(r"(Bearer\s+)\S+", re.IGNORECASE), r"\1[redacted]"),
    (re.compile(r"(postgresql://[^:/@]+:)[^@]+(@)", re.IGNORECASE), r"\1[redacted]\2"),
]


def _compose_command(*arguments: str) -> list[str]:
    return [
        "docker",
        "compose",
        "--project-name",
        compose_project_name(),
        "--env-file",
        str(PROJECT_DIR / ".env.dev"),
        "--file",
        "compose.yaml",
        "--file",
        "compose.full.yaml",
        "--file",
        ".projects/compose.generated.json",
        *arguments,
    ]


def _run_compose(*arguments: str, timeout: float = 30) -> tuple[int, str, str]:
    env = os.environ.copy()
    env["POC_STACK"] = "full"
    result = subprocess.run(
        _compose_command(*arguments),
        cwd=PROJECT_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return result.returncode, redact(result.stdout), redact(result.stderr)


def _component_for(service: str) -> str:
    """Map a service name to its component type for probe selection."""
    base = service.rsplit("-", 1)[0]
    return base if base in _SERVICE_PROBES else service


def _redact_patterns(value: str) -> str:
    """Apply pattern-based redaction on top of the value-based redactor."""
    for pattern, replacement in _SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def container_status() -> dict[str, dict[str, Any]]:
    """Return a mapping of service name to container status from docker compose ps."""
    code, stdout, stderr = _run_compose(
        "ps", "--all", "--format", "json", timeout=30
    )
    if code != 0:
        raise RuntimeError(f"Could not list containers: {stderr[:200]}")

    try:
        entries = json.loads(stdout)
    except json.JSONDecodeError:
        # Some Docker Compose versions emit one JSON object per line.
        entries = [
            json.loads(line)
            for line in stdout.splitlines()
            if line.strip()
        ]

    if isinstance(entries, dict):
        entries = [entries]

    status: dict[str, dict[str, Any]] = {}
    for entry in entries:
        service = (
            entry.get("Service")
            or entry.get("service")
            or entry.get("Name")
            or entry.get("name")
        )
        if not service:
            continue
        status[service] = {
            "state": entry.get("State") or entry.get("state") or "unknown",
            "health": entry.get("Health") or entry.get("health") or "",
            "status": entry.get("Status") or entry.get("status") or "",
        }
    return status


def service_responds(service: str, timeout: float = 10) -> bool:
    """Confirm a running container passes its component-specific probe."""
    code, _, _ = _run_compose("exec", "-T", service, "true", timeout=5)
    if code != 0:
        return False

    probe = _SERVICE_PROBES.get(_component_for(service))
    if not probe:
        return True

    code, _, _ = _run_compose("exec", "-T", service, *probe, timeout=timeout)
    return code == 0


def project_services(project_id: str, *, is_base: bool = False) -> list[dict[str, Any]]:
    """Return the services associated with a project, marking shared ones."""
    services: list[dict[str, Any]] = []
    if is_base:
        suffix = BASE_SUFFIXES.get(project_id, project_id)
    else:
        suffix = project_id

    for component in DEDICATED_COMPONENTS:
        services.append(
            {
                "name": f"{component}-{suffix}",
                "component": component,
                "shared": False,
            }
        )

    for name in SHARED_SERVICES:
        services.append(
            {
                "name": name,
                "component": name,
                "shared": True,
            }
        )

    return services


def project_health(project_id: str, *, is_base: bool = False) -> dict[str, Any]:
    """Inspect every service for a project and report real responsiveness."""
    statuses = container_status()
    services = project_services(project_id, is_base=is_base)
    checked: list[dict[str, Any]] = []

    for service in services:
        name = service["name"]
        status = statuses.get(
            name, {"state": "missing", "health": "", "status": "not created"}
        )
        state = status["state"]
        healthy = state == "running" and (
            not status["health"] or status["health"].lower() == "healthy"
        )
        responds = False
        if healthy:
            try:
                responds = service_responds(name)
            except Exception:
                responds = False

        checked.append(
            {
                "name": name,
                "component": service["component"],
                "shared": service["shared"],
                "state": state,
                "healthy": healthy and responds,
                "responds": responds,
                "status": status["status"],
            }
        )

    return {
        "project_id": project_id,
        "services": checked,
        "healthy": all(service["healthy"] for service in checked),
    }


def service_logs(
    service: str,
    *,
    project_id: str | None = None,
    limit: int = 100,
    timeout: float = 30,
) -> dict[str, Any]:
    """Read recent logs for a service, redacting secrets and optionally filtering by project."""
    code, stdout, stderr = _run_compose(
        "logs",
        "--no-color",
        "--no-log-prefix",
        f"--tail={limit}",
        service,
        timeout=timeout,
    )
    if code != 0:
        raise RuntimeError(f"Could not read logs for {service}: {stderr[:200]}")

    shared = service in SHARED_SERVICES
    lines = _redact_patterns(redact(stdout)).splitlines()

    if project_id and shared:
        # Shared services that include the project host/id in a log line can be
        # filtered; lines without any project marker remain shared infrastructure
        # diagnostics and are still returned under the shared service.
        markers = {project_id, f"{project_id}.localhost"}
        filtered = [line for line in lines if any(marker in line for marker in markers)]
        if filtered:
            lines = filtered

    return {
        "service": service,
        "shared": shared,
        "lines": lines,
    }
