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
import http.client
import json
import tempfile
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
import function_secrets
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
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.is_symlink() or source.is_relative_to(target.resolve()) or target.resolve().is_relative_to(source):
        raise ValueError("Source and destination must be separate")
    if any(item.is_symlink() for item in source.rglob("*")):
        raise ValueError("Source must not contain symlinks")
    if target.exists():
        # The caller holds the operator lock and has confirmed this version is unregistered.
        shutil.rmtree(target)
    staging = Path(tempfile.mkdtemp(prefix=".copy-", dir=target.parent))
    try:
        shutil.copytree(source, staging, dirs_exist_ok=True)
        if digest(source) != digest(staging):
            raise RuntimeError("Function copy verification failed")
        for path in staging.rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)
        staging.chmod(0o755)
        staging.rename(target)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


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
    render()
    recreate(project_id)
    probe_function(project_id, name)


def recreate(project_id: str) -> None:
    service = functions_service(project_id)
    result = compose("up", "-d", "--no-deps", "--force-recreate", "--wait", service, timeout=240)
    if result.returncode:
        raise RuntimeError(f"Could not recreate {service} (exit {result.returncode})")


def probe_function(project_id: str, name: str) -> None:
    """Send a configured request to the actual worker. Never print credentials or response bodies."""
    validate_name(name)
    profile = catalog.load_probe(project_id, name)
    now = int(time.time())
    claims = {"role": profile["auth"], "iat": now, "exp": now + 300}
    if profile["auth"] == "authenticated":
        claims["sub"] = "00000000-0000-4000-8000-000000000001"
        claims["aud"] = "authenticated"
    token = hs256_token(project_jwt_secret(project_id), claims)
    body = profile["body"].encode()
    request = (
        f"{profile['method']} /{name} HTTP/1.0\r\nHost: localhost\r\n"
        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body
    script = (
        "exec 3<>/dev/tcp/127.0.0.1/9000; "
        f"head -c {len(request)} >&3; "
        "read -r line <&3; printf '%s\\n' \"$line\" | cut -d' ' -f2"
    )
    result = subprocess.run(
        ["docker", "compose", *compose_prefix(), "exec", "-T", functions_service(project_id), "bash", "-c", script],
        input=request, cwd=PROJECT_DIR, capture_output=True, timeout=60, check=False,
    )
    status = result.stdout.decode(errors="replace").strip()
    if result.returncode or not status.isdigit() or not 200 <= int(status) < 300:
        raise RuntimeError(f"Function {name} failed its probe (status {status if status.isdigit() else 'unavailable'})")


def probe_tokens(jwt_secret: str, other_jwt_secret: str, role: str = "anon") -> dict[str, str]:
    """Build short-lived tokens for the configured probe identity."""
    now = int(time.time())
    claims = {"role": role, "iat": now, "exp": now + 300}
    if role == "authenticated":
        claims.update(sub="00000000-0000-4000-8000-000000000001", aud="authenticated")
    return {
        "valid": hs256_token(jwt_secret, claims),
        "other_project": hs256_token(other_jwt_secret, claims),
        "expired": hs256_token(jwt_secret, {**claims, "iat": now - 600, "exp": now - 300}),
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


def project_anon_key(project_id: str) -> str:
    base = {config["id"]: config for config in registry.base_tenant_configs()}
    if project_id in base:
        return load_env()[f"{base[project_id]['tenant_prefix']}_ANON_KEY"]
    project = registry.get_project(project_id)
    if not project:
        raise ValueError("Unknown project")
    return load_secret(project)[f"{project['tenant_prefix']}_ANON_KEY"]


def http_status(project_id: str, name: str, token: str, apikey: str, profile: dict) -> int:
    port = int(load_env().get("API_GW_PORT", "18000"))
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        connection.request(
            profile["method"], f"/functions/v1/{name}", body=profile["body"].encode(),
            headers={"Host": f"{project_id}.localhost:{port}", "apikey": apikey,
                     "Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        return response.status
    except OSError:
        raise RuntimeError("Gateway request failed") from None
    finally:
        connection.close()


def verify_tokens(project_id: str, name: str, other_project_id: str) -> bool:
    validate_name(name)
    if project_id == other_project_id:
        raise ValueError("Choose a different project")
    profile = catalog.load_probe(project_id, name)
    tokens = probe_tokens(project_jwt_secret(project_id), project_jwt_secret(other_project_id), profile["auth"])
    key = project_anon_key(project_id)
    passed = True
    for kind, token in tokens.items():
        code = http_status(project_id, name, token, key, profile)
        ok = 200 <= code < 300 if kind == "valid" else code == 401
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


def _publish_version(project_id: str, name: str, source: Path, profile: dict | None = None) -> int:
    version = next_version(project_id, name)
    target = version_dir(project_id, name, version)
    if catalog.get_version(project_id, name, version):
        raise RuntimeError("Version already registered")
    profile = validate_profile(profile or catalog.load_probe(project_id, name))
    copy_version(source, target)
    sha = digest(target)
    insert_version(project_id, name, version, "candidate", sha, target)
    catalog.save_probe(project_id, name, version, profile)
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
        else:
            shutil.rmtree(active_dir(project_id, name), ignore_errors=True)
            render()
            recreate(project_id)
        raise
    return version


def publish(project_id: str, name: str, source: Path, profile: dict | None = None) -> int:
    """Create a new function, or add a version when the function already exists."""
    ensure_schema()
    validate_name(name)
    if not project_exists(project_id):
        raise ValueError(f"Unknown project {project_id}")
    source = validate_source(source)
    with operator_lock():
        version = _publish_version(project_id, name, source, profile)
    print(f"Published {name} v{version} in {project_id}")
    return version


def update(project_id: str, name: str, source: Path, profile: dict | None = None) -> int:
    """Add a new version and make it active. A failed update restores the previous active version."""
    ensure_schema()
    validate_name(name)
    source = validate_source(source)
    with operator_lock():
        if active_version(project_id, name) is None:
            raise ValueError(f"No active version of {name} in {project_id}; use publish first")
        version = _publish_version(project_id, name, source, profile)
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
    for project_id in set(base_project_ids()) | {p["id"] for p in registry.list_projects()}:
        values.update(function_secrets.load(project_id).values())
    return sorted(values, key=len, reverse=True)


def redact(text: str) -> str:
    """Remove secret values from any text before it is printed, including Docker and network errors."""
    for value in secret_values():
        text = text.replace(value, "[redacted]")
    return text


def apply_config(project_id: str) -> None:
    render()
    recreate(project_id)
    for name in catalog.active_function_names(project_id):
        probe_function(project_id, name)


def require_project(project_id: str) -> None:
    if not project_exists(project_id):
        raise ValueError("Unknown project")


def change_settings(project_id: str, key: str, value: str | None, *, secret: bool = False) -> None:
    ensure_schema()
    require_project(project_id)
    with operator_lock():
        store = function_secrets if secret else function_config
        previous = store.load(project_id)
        if value is None:
            store.unset_value(project_id, key)
        else:
            store.set_value(project_id, key, value)
        try:
            apply_config(project_id)
        except Exception:
            # Restore the persisted state and re-create the runtime from that state.
            store.save(project_id, previous)
            try:
                apply_config(project_id)
            except Exception:
                raise RuntimeError("Settings restored but runtime recovery failed") from None
            raise


def config_set(project_id: str, key: str, value: str) -> None:
    change_settings(project_id, key, value)
    print(f"Set {key} for {project_id} (value hidden)")


def config_unset(project_id: str, key: str) -> None:
    change_settings(project_id, key, None)
    print(f"Unset {key} for {project_id}")


def config_list(project_id: str) -> None:
    require_project(project_id)
    for key in function_config.keys(project_id):
        print(key)


def validate_profile(profile: dict) -> dict:
    if profile["method"] not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"}:
        raise ValueError("Unsupported probe method")
    if profile["auth"] not in {"anon", "authenticated", "service_role"}:
        raise ValueError("Unsupported probe identity")
    if len(profile["body"].encode()) > 65536:
        raise ValueError("Probe body exceeds 65536 bytes")
    return profile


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
        sub.add_argument("--probe-method", choices=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
        sub.add_argument("--probe-auth", choices=["anon", "authenticated", "service_role"])
        sub.add_argument("--probe-body-file", type=Path, help="Non-secret JSON request body for the probe")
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
    secret_parser = commands.add_parser("secrets", help="Manage private per-project function secrets")
    secret_commands = secret_parser.add_subparsers(dest="secret_command", required=True)
    for command in ("set", "unset", "list"):
        sub = secret_commands.add_parser(command)
        sub.add_argument("--project", required=True)
        if command != "list":
            sub.add_argument("--key", required=True)
    args = parser.parse_args()
    try:
        if args.command in {"publish", "update"}:
            profile = None
            if args.probe_method or args.probe_auth or args.probe_body_file:
                profile = catalog.load_probe(args.project, args.name)
                if args.probe_method:
                    profile["method"] = args.probe_method
                if args.probe_auth:
                    profile["auth"] = args.probe_auth
                if args.probe_body_file:
                    profile["body"] = args.probe_body_file.read_text(encoding="utf-8")
                validate_profile(profile)
            (publish if args.command == "publish" else update)(args.project, args.name, args.source, profile)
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
        elif args.command == "secrets":
            require_project(args.project)
            if args.secret_command == "list":
                for key in sorted(function_secrets.load(args.project)):
                    print(key)
            else:
                value = None
                if args.secret_command == "set":
                    value = sys.stdin.read().removesuffix("\n")
                change_settings(args.project, args.key, value, secret=True)
                print(f"Updated secret {args.key} for {args.project} (value hidden)")
        else:
            list_functions(args.project)
    except (ValueError, ProvisioningError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f"error: {redact(str(error))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
