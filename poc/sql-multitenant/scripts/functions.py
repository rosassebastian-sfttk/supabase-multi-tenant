#!/usr/bin/env python3
"""Publish, update, and roll back Edge Functions per project without editing Compose by hand.

Examples:
  python3 scripts/functions.py publish  --project poc-a --name hello --source ./my-fn
  python3 scripts/functions.py update   --project poc-a --name hello --source ./my-fn-v2
  python3 scripts/functions.py rollback --project poc-a --name hello
  python3 scripts/functions.py list     --project poc-a
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

os.environ.setdefault("POC_STACK", "full")

import function_catalog as catalog  # noqa: E402
from function_catalog import (  # noqa: E402
    active_dir,
    active_version,
    digest,
    ensure_schema,
    functions_service,
    insert_version,
    list_versions,
    project_exists,
    set_state,
    validate_name,
    version_dir,
)
import function_config  # noqa: E402
import project_registry as registry  # noqa: E402
from project_compose import render  # noqa: E402
from project_registry import load_secret, operator_lock  # noqa: E402
from common import PROJECT_DIR, compose, compose_prefix, hs256_token, load_env, require_compose_success  # noqa: E402
from projects import ProvisioningError  # noqa: E402


ENTRYPOINT = "index.ts"
PROJECT_LIMIT = 48


def validate_source(source: Path) -> Path:
    source = source.resolve()
    if not source.is_dir():
        raise ValueError(f"Source folder does not exist: {source}")
    if not (source / ENTRYPOINT).is_file():
        raise ValueError(f"Source folder must contain {ENTRYPOINT}")
    return source


def copy_version(source: Path, target: Path) -> None:
    if target.exists():
        raise ValueError(f"Version folder already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copytree(source, target, symlinks=False)
    for path in target.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)


def next_version(project_id: str, name: str) -> int:
    versions = list_versions(project_id, name)
    return (versions[-1]["version"] + 1) if versions else 1


def serve(project_id: str, name: str, version: int) -> None:
    """Point the served copy at a stored version and restart the project's functions container.

    Served files are copied, not linked, so a stored version can never be changed in place.
    """
    source = version_dir(project_id, name, version)
    target = active_dir(project_id, name)
    staging = target.with_name(target.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(source, staging)
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging.rename(target)


def restart_functions(project_id: str, name: str) -> None:
    """Re-render Compose, recreate the project's functions container, and probe the served function.

    A version counts as working only if the function answers through its container
    (the Docker healthcheck alone does not prove the function loads).
    """
    service = functions_service(project_id)
    render()
    require_compose_success(compose("up", "-d", "--force-recreate", "--wait", service, timeout=240), f"Recreating {service}")
    probe_function(project_id, name)


def probe_function(project_id: str, name: str) -> None:
    """Call the function from inside its container with a valid project token and require a 2xx/3xx answer.

    Without a valid token the router answers 401 before the function is loaded, so that proves nothing.
    The token is sent over stdin and never printed; only the status code can appear in an error.
    """
    service = functions_service(project_id)
    now = int(time.time())
    token = hs256_token(project_jwt_secret(project_id), {"role": "anon", "iat": now, "exp": now + 300})
    # The edge-runtime image has bash but no deno binary, so the probe speaks HTTP over bash's /dev/tcp.
    # `name` has already passed validate_name, so it is safe to interpolate.
    script = (
        "read -r T; exec 3<>/dev/tcp/127.0.0.1/9000; "
        f"printf 'GET /{name} HTTP/1.0\\r\\nHost: localhost\\r\\nAuthorization: Bearer %s\\r\\n\\r\\n' \"$T\" >&3; "
        "read -r line <&3; code=$(echo \"$line\" | cut -d' ' -f2); echo \"$code\"; "
        "case \"$code\" in 2*|3*) exit 0;; *) exit 1;; esac"
    )
    result = subprocess.run(
        ["docker", "compose", *compose_prefix(), "exec", "-T", service, "bash", "-c", script],
        input=token + "\n",
        cwd=PROJECT_DIR,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    status = result.stdout.strip() or "no answer"
    if result.returncode != 0:
        raise RuntimeError(f"Function {name} did not answer 2xx in {service} (status: {status})")


def probe_tokens(jwt_secret: str, other_jwt_secret: str) -> dict[str, str]:
    """Build the three tokens used to test a function's JWT check: valid, from another project, and expired.

    The tokens are returned to the caller only; they are never printed.
    """
    now = int(time.time())
    return {
        "valid": hs256_token(jwt_secret, {"role": "anon", "iat": now, "exp": now + 300}),
        "other_project": hs256_token(other_jwt_secret, {"role": "anon", "iat": now, "exp": now + 300}),
        "expired": hs256_token(jwt_secret, {"role": "anon", "iat": now - 600, "exp": now - 300}),
    }


def project_jwt_secret(project_id: str) -> str:
    """Return a project's JWT secret. Values are used in memory only and never printed."""
    base = {config["id"]: config for config in registry.base_tenant_configs()}
    if project_id in base:
        return load_env()[f"{base[project_id]['tenant_prefix']}_JWT_SECRET"]
    project = registry.get_project(project_id)
    if project is None:
        raise ValueError(f"Unknown project {project_id}")
    return load_secret(project)[f"{project['tenant_prefix']}_JWT_SECRET"]


def http_status(url: str, token: str) -> int:
    """Call a published function through the project's API gateway and return only the status code."""
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except urllib.error.URLError as error:
        # Report the host and reason only; the request carries a token that must not be printed.
        raise RuntimeError(f"Gateway unreachable at {url.split('/functions/')[0]}: {error.reason}") from None


def verify_tokens(project_id: str, name: str, other_project_id: str) -> bool:
    """Check the JWT gate of a served function: valid token passes, foreign and expired tokens are refused."""
    validate_name(name)
    port = load_env().get("API_GW_PORT", "18000")
    url = f"http://{project_id}.localhost:{port}/functions/v1/{name}"
    tokens = probe_tokens(project_jwt_secret(project_id), project_jwt_secret(other_project_id))
    expected_ok = {"valid": lambda code: 200 <= code < 400}
    passed = True
    for kind in ("valid", "other_project", "expired"):
        code = http_status(url, tokens[kind])
        ok = expected_ok[kind](code) if kind in expected_ok else code == 401
        passed = passed and ok
        print(f"{kind}: HTTP {code} ({'ok' if ok else 'unexpected'})")
    return passed


def _activate(project_id: str, name: str, version: int) -> None:
    serve(project_id, name, version)
    restart_functions(project_id, name)


def _restore(project_id: str, name: str, version: int) -> None:
    """Best-effort return to a known-good version after a failed activation."""
    try:
        _activate(project_id, name, version)
    except Exception as error:
        raise RuntimeError(f"Could not restore v{version} of {name} after a failed update: {error}") from error


def _publish_version(project_id: str, name: str, source: Path) -> int:
    version = next_version(project_id, name)
    target = version_dir(project_id, name, version)
    copy_version(source, target)
    sha = digest(target)
    insert_version(project_id, name, version, "candidate", sha, target)
    previous = active_version(project_id, name)
    # Mark the new version active first so render() mounts it; the previous one is demoted only after success.
    if previous:
        set_state(project_id, name, previous["version"], "inactive")
    set_state(project_id, name, version, "active")
    try:
        _activate(project_id, name, version)
    except Exception:
        set_state(project_id, name, version, "failed")
        if previous:
            set_state(project_id, name, previous["version"], "active")
            _restore(project_id, name, previous["version"])
        raise
    return version


def publish(project_id: str, name: str, source: Path) -> int:
    """Create a new function, or add a version when the function already exists."""
    ensure_schema()
    validate_name(name)
    if not project_exists(project_id):
        raise ValueError(f"Unknown project {project_id}")
    source = validate_source(source)
    with operator_lock():
        version = _publish_version(project_id, name, source)
    print(f"Published {name} v{version} in {project_id}")
    return version


def update(project_id: str, name: str, source: Path) -> int:
    """Add a new version and make it active. A failed update restores the previous active version."""
    ensure_schema()
    validate_name(name)
    if active_version(project_id, name) is None:
        raise ValueError(f"No active version of {name} in {project_id}; use publish first")
    source = validate_source(source)
    with operator_lock():
        version = _publish_version(project_id, name, source)
    print(f"Updated {name} in {project_id} to v{version}")
    return version


def rollback(project_id: str, name: str) -> int:
    """Re-activate the version before the current active one."""
    ensure_schema()
    validate_name(name)
    with operator_lock():
        current = active_version(project_id, name)
        if current is None:
            raise ValueError(f"No active version of {name} in {project_id}")
        candidates = [
            item
            for item in list_versions(project_id, name)
            if item["version"] < current["version"] and item["state"] in {"inactive", "active"}
        ]
        if not candidates:
            raise ValueError(f"No earlier working version of {name} in {project_id}")
        target_version = candidates[-1]["version"]
        set_state(project_id, name, current["version"], "inactive")
        set_state(project_id, name, target_version, "active")
        try:
            _activate(project_id, name, target_version)
        except Exception:
            set_state(project_id, name, target_version, "inactive")
            set_state(project_id, name, current["version"], "active")
            _restore(project_id, name, current["version"])
            raise
    print(f"Rolled back {name} in {project_id} to v{target_version}")
    return target_version


SECRET_MARKERS = ("SECRET", "PASSWORD", "KEY", "TOKEN", "CRYPTO")


def secret_values() -> list[str]:
    """Every secret value known to the CLI: the shared env and each project's private credentials."""
    values: set[str] = set()
    for key, value in load_env().items():
        if any(marker in key for marker in SECRET_MARKERS) and len(value) >= 8:
            values.add(value)
    for project in registry.list_projects():
        for key, value in load_secret(project).items():
            if len(value) >= 8:
                values.add(value)
    return sorted(values, key=len, reverse=True)


def redact(text: str) -> str:
    """Remove secret values from any text before it is printed, including Docker and network errors."""
    for value in secret_values():
        text = text.replace(value, "[redacted]")
    return text


def apply_config(project_id: str) -> None:
    """Re-render Compose and recreate only this project's functions container."""
    service = functions_service(project_id)
    render()
    require_compose_success(compose("up", "-d", "--force-recreate", "--wait", service, timeout=240), f"Recreating {service}")
    active = [item for item in catalog.all_versions(project_id) if item["state"] == "active"]
    if active:
        probe_function(project_id, active[0]["name"])


def config_set(project_id: str, key: str, value: str) -> None:
    """Set a non-secret function setting for one project. The value is never printed."""
    ensure_schema()
    if project_id not in {item["id"] for item in registry.list_projects()} | set(base_project_ids()):
        raise ValueError(f"Unknown project {project_id}")
    with operator_lock():
        function_config.set_value(project_id, key, value)
        apply_config(project_id)
    print(f"Set {key} for {project_id} (value hidden)")


def config_unset(project_id: str, key: str) -> None:
    ensure_schema()
    with operator_lock():
        function_config.unset_value(project_id, key)
        apply_config(project_id)
    print(f"Unset {key} for {project_id}")


def config_list(project_id: str) -> None:
    """Print only the names of configured keys, never their values."""
    for key in function_config.keys(project_id):
        print(key)


def base_project_ids() -> list[str]:
    return [config["id"] for config in registry.base_tenant_configs()]


def list_functions(project_id: str) -> None:
    ensure_schema()
    rows = catalog.all_versions(project_id)
    if not rows:
        print(f"No functions in {project_id}")
        return
    print(f"{'NAME':<24} {'VERSION':<8} {'STATE':<10} SHA256")
    for item in rows:
        print(f"{item['name']:<24} v{item['version']:<7} {item['state']:<10} {item['sha256'][:12]}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("publish", "update"):
        sub = commands.add_parser(command)
        sub.add_argument("--project", required=True)
        sub.add_argument("--name", required=True)
        sub.add_argument("--source", required=True, type=Path)
    rollback_parser = commands.add_parser("rollback")
    rollback_parser.add_argument("--project", required=True)
    rollback_parser.add_argument("--name", required=True)
    list_parser = commands.add_parser("list")
    list_parser.add_argument("--project", required=True)
    verify_parser = commands.add_parser("verify-tokens", help="Test valid, foreign, and expired JWTs against a function")
    verify_parser.add_argument("--project", required=True)
    verify_parser.add_argument("--name", required=True)
    verify_parser.add_argument("--other-project", required=True)
    config_parser = commands.add_parser("config", help="Per-project, non-secret function settings")
    config_commands = config_parser.add_subparsers(dest="config_command", required=True)
    config_set_parser = config_commands.add_parser("set", help="Value is read from stdin and never printed")
    config_set_parser.add_argument("--project", required=True)
    config_set_parser.add_argument("--key", required=True)
    config_unset_parser = config_commands.add_parser("unset")
    config_unset_parser.add_argument("--project", required=True)
    config_unset_parser.add_argument("--key", required=True)
    config_list_parser = config_commands.add_parser("list")
    config_list_parser.add_argument("--project", required=True)
    args = parser.parse_args()
    try:
        if args.command == "publish":
            publish(args.project, args.name, args.source)
        elif args.command == "update":
            update(args.project, args.name, args.source)
        elif args.command == "rollback":
            rollback(args.project, args.name)
        elif args.command == "verify-tokens":
            if not verify_tokens(args.project, args.name, args.other_project):
                return 1
        elif args.command == "config":
            if args.config_command == "set":
                value = sys.stdin.readline().rstrip("\n")
                if not value:
                    raise ValueError("Empty value on stdin")
                config_set(args.project, args.key, value)
            elif args.config_command == "unset":
                config_unset(args.project, args.key)
            else:
                config_list(args.project)
        else:
            list_functions(args.project)
    except (ValueError, ProvisioningError, RuntimeError) as error:
        print(f"error: {redact(str(error))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
