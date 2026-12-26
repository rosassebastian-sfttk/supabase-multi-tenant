#!/usr/bin/env python3
"""Create and inspect isolated projects in the local full-stack Supabase PoC."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence

os.environ["POC_STACK"] = "full"

from common import (
    PROJECT_DIR,
    compose_project_name,
    load_env,
    shell_script_command,
    tenant_env,
)
from project_compose import render, validate_envoy
from prepare_test_fixtures import catalog_fixtures
from project_registry import (
    base_tenant_configs,
    create_project,
    get_admin_operation,
    get_project,
    list_projects,
    load_secret,
    operator_lock,
    tenant_config,
    update_admin_operation,
    update_project,
)

STATIC_TENANTS = tuple(
    {
        "id": tenant["id"],
        "name": tenant["name"],
        "host": f"{tenant['id']}.localhost",
        "studio_port_key": f"STUDIO_{tenant['suffix']}_PORT",
        "service": tenant["db_host"],
    }
    for tenant in base_tenant_configs()
)
STEPS = (
    "dedicated-services",
    "project-features",
    "supavisor-registration",
    "storage-registration",
    "storage-permissions",
    "realtime-registration",
    "gateway-publication",
    "functional-verification",
)


class ProvisioningError(RuntimeError):
    pass


def all_secret_values() -> list[str]:
    values: list[str] = []
    env_path = PROJECT_DIR / ".env.dev"
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            _key, separator, value = line.partition("=")
            if separator and len(value) >= 12:
                values.append(value)
    for project in list_projects():
        for value in load_secret(project).values():
            if len(value) >= 12:
                values.append(value)
    return values


def redact(value: str) -> str:
    for secret in all_secret_values():
        value = value.replace(secret, "[redacted]")
    return value


def run_checked(
    action: str,
    command: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 900,
    quiet: bool = False,
) -> str:
    process_env = os.environ.copy()
    process_env["POC_STACK"] = "full"
    process_env["POC_PROJECT_LOCKED"] = "1"
    if env:
        process_env.update(env)
    try:
        result = subprocess.run(
            list(command),
            cwd=PROJECT_DIR,
            env=process_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProvisioningError(f"{action} timed out after {timeout} seconds") from None
    output = result.stdout.strip()
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        safe_details = [redact(line.strip()) for line in detail[-3:] if line.strip()]
        summary = (
            " | ".join(safe_details)[:500]
            if safe_details
            else "command failed without diagnostic output"
        )
        raise ProvisioningError(f"{action} failed: {summary}")
    if output and not quiet:
        print(redact(output))
    return output


def compose(*arguments: str, timeout: int = 900, quiet: bool = False) -> None:
    run_checked(
        "Docker Compose",
        (
            "docker",
            "compose",
            "--project-name",
            compose_project_name(),
            "--env-file",
            ".env.dev",
            "--file",
            "compose.yaml",
            "--file",
            "compose.full.yaml",
            "--file",
            ".projects/compose.generated.json",
            *arguments,
        ),
        timeout=timeout,
        quiet=quiet,
    )


def add_step(project_id: str, step: str) -> None:
    project = get_project(project_id)
    if not project:
        raise ProvisioningError(f"Project {project_id} disappeared from the catalog")
    steps = list(project["completed_steps"])
    if step not in steps:
        steps.append(step)
    update_project(project_id, completed_steps=steps, last_error=None)


def register_service(
    project_id: str, script: str, step: str, label: str, *, quiet: bool = False
) -> None:
    run_checked(
        label,
        ("python3", f"scripts/{script}", "--tenant-id", project_id),
        quiet=quiet,
    )
    add_step(project_id, step)


def publish_gateway(project_id: str, *, quiet: bool = False) -> None:
    project = get_project(project_id)
    if not project:
        raise ProvisioningError(f"Unknown project: {project_id}")
    update_project(project_id, state="verifying", last_error=None)
    render()
    validate_envoy()
    compose(
        "up",
        "-d",
        "--force-recreate",
        "--wait",
        "storage",
        "api-gw",
        timeout=240,
        quiet=quiet,
    )
    add_step(project_id, "gateway-publication")


def verify_project(project: dict[str, object], *, quiet: bool = False) -> None:
    project_id = str(project["id"])
    config = tenant_config(project)
    env = tenant_env(config)
    env["PROJECT_STUDIO_PORT"] = str(project["studio_port"])
    run_checked(
        "project SQL isolation checks",
        ("python3", "scripts/verify_project_sql.py", "--id", project_id),
        timeout=120,
        quiet=quiet,
    )
    with catalog_fixtures():
        run_checked(
            "project service checks",
            ("node", "scripts/verify_project.mjs", "--id", project_id, "--phase", "all"),
            env=env,
            timeout=240,
            quiet=quiet,
        )


def provision(
    project_id: str,
    name: str,
    *,
    quiet: bool = False,
    creation_source: str = "cli",
) -> int:
    if not (PROJECT_DIR / ".env.dev").is_file():
        raise ProvisioningError("Missing .env.dev; run scripts/full-stack.sh env first")
    project, created = create_project(project_id, name, creation_source=creation_source)
    if project["state"] != "ready":
        update_project(project_id, state="provisioning", last_error=None)
    elif created:
        raise ProvisioningError(f"Project {project_id} already exists")

    if not quiet:
        print(
            f"Provisioning {project_id} ({'new project' if created else 'resume or verification'})"
        )
    try:
        render()
        run_checked(
            "local stack startup",
            tuple(shell_script_command("./scripts/full-stack.sh", "up")),
            timeout=900,
            quiet=quiet,
        )
        for step in ("dedicated-services", "project-features"):
            add_step(project_id, step)

        register_service(
            project_id,
            "register_tenants.py",
            "supavisor-registration",
            "Supavisor registration",
            quiet=quiet,
        )
        register_service(
            project_id,
            "register_storage_tenants.py",
            "storage-registration",
            "Storage tenant registration",
            quiet=quiet,
        )
        register_service(
            project_id,
            "apply_storage_permissions.py",
            "storage-permissions",
            "Storage membership policy setup",
            quiet=quiet,
        )
        register_service(
            project_id,
            "register_realtime_tenants.py",
            "realtime-registration",
            "Realtime tenant registration",
            quiet=quiet,
        )

        publish_gateway(project_id, quiet=quiet)
        project = get_project(project_id)
        if not project:
            raise ProvisioningError(
                f"Project {project_id} disappeared from the catalog"
            )
        verify_project(project, quiet=quiet)
        run_checked(
            "project Storage membership checks",
            ("node", "scripts/verify_storage_access.mjs", "--project-ids", project_id),
            timeout=240,
            quiet=quiet,
        )
        add_step(project_id, "functional-verification")
        update_project(project_id, state="ready", last_error=None)
        render()
    except Exception as error:  # noqa: BLE001 - surface safe CLI provisioning diagnostics
        safe_error = redact(str(error))[:500]
        update_project(project_id, state="failed", last_error=safe_error)
        try:
            render()
            validate_envoy()
            compose(
                "up",
                "-d",
                "--force-recreate",
                "--wait",
                "storage",
                "api-gw",
                timeout=240,
                quiet=quiet,
            )
        except Exception:  # noqa: BLE001, S110 - keep the original provisioning failure
            pass
        if not quiet:
            print(f"FAIL: {safe_error}", file=sys.stderr)
            print(
                f"The catalog retained the completed steps. Retry with scripts/projects.py create --id {project_id} --name {json.dumps(name)}.",
                file=sys.stderr,
            )
        return 1

    values = load_secret(project)
    prefix = config_prefix(project_id)
    api_port = load_env().get("API_GW_PORT", "18000")
    if not quiet:
        print(f"PASS: {project_id} is ready")
        print(f"API URL: http://{project['host']}:{api_port}")
        print(f"Studio URL: http://127.0.0.1:{project['studio_port']}")
        print(f"Public anon key: {values[f'{prefix}_ANON_KEY']}")
    return 0


def config_prefix(project_id: str) -> str:
    return "TENANT_" + project_id.replace("-", "_").upper()


def display_list() -> None:
    env = load_env() if (PROJECT_DIR / ".env.dev").is_file() else {}
    rows: list[tuple[str, str, str, str]] = []
    for item in STATIC_TENANTS:
        rows.append(
            (
                item["id"],
                item["name"],
                "ready",
                f"http://{item['host']}:{env.get('API_GW_PORT', '18000')}",
            )
        )
    for project in list_projects():
        rows.append(
            (
                project["id"],
                project["name"],
                project["state"],
                f"http://{project['host']}:{env.get('API_GW_PORT', '18000')}",
            )
        )
    print("ID\tNAME\tSTATE\tAPI URL")
    for row in rows:
        print("\t".join(row))


def display_status(project_id: str) -> int:
    static = next((item for item in STATIC_TENANTS if item["id"] == project_id), None)
    if static:
        env = load_env()
        print(f"ID: {project_id}")
        print(f"Name: {static['name']}")
        print("State: ready (existing base project)")
        print(f"Host: {static['host']}")
        print(f"API URL: http://{static['host']}:{env.get('API_GW_PORT', '18000')}")
        print(f"Studio URL: http://127.0.0.1:{env[static['studio_port_key']]}")
        print(
            "Dedicated services: postgres, auth, rest, postgres-meta, studio, edge runtime"
        )
        print("Shared services: supavisor, storage, realtime, envoy, imgproxy, rustfs")
        return 0

    project = get_project(project_id)
    if not project:
        print(f"Unknown project: {project_id}", file=sys.stderr)
        return 1
    env = load_env()
    print(f"ID: {project['id']}")
    print(f"Name: {project['name']}")
    print(f"State: {project['state']}")
    print(f"Host: {project['host']}")
    print(f"API URL: http://{project['host']}:{env.get('API_GW_PORT', '18000')}")
    print(f"Studio URL: http://127.0.0.1:{project['studio_port']}")
    print(
        "Resources: "
        + ", ".join(project["service_names"].values())
        + ", Supavisor, Storage, Realtime, Envoy"
    )
    print(f"Secret reference: {project['secret_ref']}")
    print("Completed steps: " + (", ".join(project["completed_steps"]) or "none"))
    if project["last_error"]:
        print(f"Last error: {project['last_error']}")
    return 0


def verify_existing(project_id: str) -> int:
    project = get_project(project_id)
    if not project:
        print(f"Unknown project: {project_id}", file=sys.stderr)
        return 1
    if project["state"] != "ready":
        print(
            f"Project {project_id} is {project['state']}. Use create to resume provisioning.",
            file=sys.stderr,
        )
        return 1
    with operator_lock():
        try:
            run_checked(
                "local stack startup",
                tuple(shell_script_command("./scripts/full-stack.sh", "up")),
                timeout=900,
            )
            verify_project(get_project(project_id) or project)
            print(f"PASS: {project_id} verification completed")
            return 0
        except Exception as error:  # noqa: BLE001 - report a safe CLI verification error
            message = redact(str(error))[:500]
            update_project(project_id, last_error=message)
            print(f"FAIL: {message}", file=sys.stderr)
            return 1


def export_command(project_id: str, out: str) -> int:
    from pathlib import Path

    import backup_export
    from backup import BackupError

    try:
        skipped = backup_export.export_project(
            project_id, Path(out).resolve(), backup_export.read_passphrase(os.environ)
        )
    except BackupError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    for table in skipped:
        print(f"SKIPPED (depends on Storage, phase 2): {table}")
    print(f"PASS: wrote encrypted Backup of {project_id} to {out}")
    return 0


def restore_command(project_id: str, source: str) -> int:
    from pathlib import Path

    import backup_export
    import backup_restore
    from backup import BackupError

    try:
        with operator_lock():
            activations = backup_restore.restore_project(
                project_id, Path(source).resolve(), backup_export.read_passphrase(os.environ)
            )
    except BackupError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print(f"PASS: restored {source} into {project_id}")
    for command in activations:
        print(f"Cron job restored inactive. To activate it, run: {command}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create_parser = commands.add_parser("create", help="create or resume a project")
    create_parser.add_argument("--id", required=True)
    create_parser.add_argument("--name", required=True)
    commands.add_parser("list", help="list projects known to this local stack")
    status_parser = commands.add_parser(
        "status", help="show one project's provisioning state"
    )
    status_parser.add_argument("--id", required=True)
    verify_parser = commands.add_parser(
        "verify", help="run functional checks for a ready project"
    )
    verify_parser.add_argument("--id", required=True)
    export_parser = commands.add_parser(
        "export", help="write an encrypted Backup of one project (passphrase from the environment)"
    )
    export_parser.add_argument("--id", required=True)
    export_parser.add_argument("--out", required=True, help="file under the Git-ignored .backups/ folder")
    restore_parser = commands.add_parser(
        "restore", help="load a Backup into a new, empty Catalog Project (passphrase from the environment)"
    )
    restore_parser.add_argument("--id", required=True, help="the target Catalog Project")
    restore_parser.add_argument("--from", dest="source", required=True, help="the Backup file")
    args = parser.parse_args()

    try:
        if args.command == "restore":
            return restore_command(args.id, args.source)
        if args.command == "export":
            return export_command(args.id, args.out)
        if args.command == "list":
            display_list()
            return 0
        if args.command == "status":
            return display_status(args.id)
        if args.command == "verify":
            return verify_existing(args.id)
        with operator_lock():
            operation = get_admin_operation(args.id)
            if operation:
                if operation["name"] != args.name.strip():
                    print(
                        f"FAIL: Project {args.id} has an Admin API request with a different name.",
                        file=sys.stderr,
                    )
                    return 1
                project = get_project(args.id)
                if operation["state"] in {"queued", "processing"}:
                    print(
                        f"PASS: Project {args.id} has an active Admin API provisioning operation."
                    )
                    return 0
                if (
                    operation["state"] == "complete"
                    and project
                    and project["state"] == "ready"
                ):
                    print(f"PASS: Project {args.id} is already ready.")
                    return 0
                if operation:
                    result = provision(args.id, args.name, creation_source="api")
                    project = get_project(args.id)
                    if result == 0 and project and project["state"] == "ready":
                        update_admin_operation(
                            args.id, state="complete", last_error=None
                        )
                    elif project and project["last_error"]:
                        update_admin_operation(
                            args.id,
                            state="failed",
                            last_error=project["last_error"],
                        )
                    return result
            return provision(args.id, args.name)
    except Exception as error:  # noqa: BLE001 - sanitize unexpected CLI boundary failures
        message = redact(str(error))
        print(f"FAIL: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
