#!/usr/bin/env python3
"""Health and log inspection helpers for the local multitenant Supabase admin API."""

from __future__ import annotations

import json
import os
import re
import subprocess
import selectors
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from common import PROJECT_DIR, compose_project_name, load_env
from projects import redact
import function_secrets
from project_registry import list_projects, base_tenant_configs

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
    "supavisor": ["curl", "-fsS", "http://127.0.0.1:4000/api/health", "-o", "/dev/null"],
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


def _redact_patterns(value: str) -> str:
    # Drop complete lines containing credential fields, including JSON and cookie headers.
    sensitive = re.compile(
        r"password|passwd|secret|token|authorization|cookie|api[_-]?key|"
        r"service[_-]?role|credential|x-amz-|postgres(?:ql)?://|"
        r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|"
        r"\b(?:sb_secret_|sb_publishable_)", re.I
    )
    values = []
    for project in [p["id"] for p in base_tenant_configs()] + [p["id"] for p in list_projects()]:
        values.extend(function_secrets.load(project).values())
    output = []
    for line in value.splitlines():
        line = redact(line)
        if sensitive.search(line) or any(v and v in line for v in values):
            output.append("[redacted]")
        else:
            output.append(line[:4096])
    return "\n".join(output)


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


def service_responds(service: str, component: str, timeout: float = 5) -> bool:
    probe = _SERVICE_PROBES.get(component)
    if not probe:
        return False
    try:
        code, _, _ = _run_compose("exec", "-T", service, *probe, timeout=timeout)
        return code == 0
    except (OSError, subprocess.SubprocessError):
        return False


def project_services(project_id: str, *, is_base: bool = False) -> list[dict[str, Any]]:
    from project_registry import get_project
    if is_base:
        suffix = BASE_SUFFIXES[project_id]
        names = {component: f"{component}-{suffix}" for component in DEDICATED_COMPONENTS}
    else:
        project = get_project(project_id)
        if not project:
            raise ValueError("Unknown project")
        names = project["service_names"]
    return [
        {"name": names[component], "component": component, "shared": False}
        for component in DEDICATED_COMPONENTS if component in names
    ] + [{"name": name, "component": name, "shared": True} for name in SHARED_SERVICES]


def project_health(project_id: str, *, is_base: bool = False) -> dict[str, Any]:
    statuses = container_status()
    services = project_services(project_id, is_base=is_base)

    def check(service):
        name = service["name"]
        status = statuses.get(name, {"state": "missing", "health": "", "status": "not created"})
        state = status["state"]
        started = state == "running"
        responds = started and service_responds(name, service["component"])
        healthy = responds and (not status["health"] or status["health"].lower() == "healthy")
        return {**service, "state": state, "healthy": healthy, "responds": responds,
                "status": status["status"]}

    with ThreadPoolExecutor(max_workers=8) as pool:
        checked = list(pool.map(check, services))
    return {"project_id": project_id, "services": checked,
            "healthy": all(service["healthy"] for service in checked)}


def _bounded_logs(service: str, limit: int, timeout: float) -> str:
    command = _compose_command("logs", "--no-color", "--no-log-prefix", f"--tail={limit}", service)
    process = subprocess.Popen(command, cwd=PROJECT_DIR, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    data = bytearray()
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Log request timed out")
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        data.extend(chunk)
                        if len(data) > 262144:
                            raise RuntimeError("Log output exceeds limit")
            if process.wait(timeout=max(0.01, deadline-time.monotonic())):
                raise RuntimeError("Could not read logs")
        return data.decode("utf-8", errors="replace")
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        if process.stdout:
            process.stdout.close()


def service_logs(service: str, *, project_id: str, limit: int = 100,
                 timeout: float = 30) -> dict[str, Any]:
    if not 1 <= limit <= 1000 or not 1 <= timeout <= 120:
        raise ValueError("Invalid log limits")
    allowed = project_services(project_id, is_base=project_id in BASE_SUFFIXES)
    entry = next((item for item in allowed if item["name"] == service), None)
    if not entry:
        raise ValueError("Unknown service")
    # Shared container logs have no trusted tenant provenance in this stack.
    # Never return unscoped lines as project logs.
    if entry["shared"]:
        return {"service": service, "shared": True, "lines": []}
    lines = _redact_patterns(_bounded_logs(service, limit, timeout)).splitlines()
    return {"service": service, "shared": False, "lines": lines[-limit:]}
