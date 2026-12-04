#!/usr/bin/env python3
"""
Dynamic control plane for the local A/B multitenant Supabase stack.

This script orchestrates tenant lifecycle across the shared services
(Supavisor, Storage, Realtime) using the admin APIs of each service.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from common import load_env
from realtime_admin import RealtimeAdminClient

import register_realtime_tenants
import register_storage_tenants
import register_tenants
import unregister_realtime_tenants
from tenant_catalog import tenant_ids


def known_tenant_ids(selected: list[str] | None) -> list[str]:
    known = tenant_ids()
    if selected:
        unknown = set(selected) - set(known)
        if unknown:
            raise ValueError(f"Unknown tenant ids: {sorted(unknown)}")
        return list(selected)
    return known


def register(tenant_ids: list[str] | None, env: dict[str, str], *, repeat: bool = False) -> None:
    ids = known_tenant_ids(tenant_ids)
    rounds = 2 if repeat else 1

    realtime_client = RealtimeAdminClient(
        api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
        admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
    )
    realtime_client.wait_for_api()

    for round_number in range(1, rounds + 1):
        for tenant_id in ids:
            register_tenants.register_tenant(tenant_id, env)
            print(f"PASS: Supavisor tenant {tenant_id} registered (round {round_number})")

        for tenant_id in ids:
            register_storage_tenants.register_tenant(tenant_id, env)
            print(f"PASS: Storage tenant {tenant_id} registered (round {round_number})")

        for tenant_id in ids:
            register_realtime_tenants.register_tenant(tenant_id, env, realtime_client)
            print(f"PASS: Realtime tenant {tenant_id} registered (round {round_number})")


def unregister(
    tenant_ids: list[str] | None,
    env: dict[str, str],
    *,
    cleanup: bool = False,
) -> None:
    ids = known_tenant_ids(tenant_ids)

    realtime_client = RealtimeAdminClient(
        api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
        admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
    )
    realtime_client.wait_for_api()
    for tenant_id in ids:
        deleted = unregister_realtime_tenants.unregister_tenant(
            tenant_id, env, cleanup=cleanup, client=realtime_client
        )
        print(
            f"PASS: Realtime tenant {tenant_id} "
            f"{'unregistered' if deleted else 'was not registered'}"
        )
        if cleanup:
            print(f"PASS: Realtime database objects cleaned up for {tenant_id}")

    for tenant_id in ids:
        try:
            deleted = register_storage_tenants.unregister_tenant(tenant_id, env)
            print(
                f"PASS: Storage tenant {tenant_id} "
                f"{'unregistered' if deleted else 'was not registered'}"
            )
        except RuntimeError as error:
            print(
                f"WARN: Storage tenant {tenant_id} could not be unregistered: {error}",
                file=sys.stderr,
            )

    for tenant_id in ids:
        try:
            deleted = register_tenants.unregister_tenant(tenant_id, env)
            if deleted:
                print(f"PASS: Supavisor tenant {tenant_id} unregistered")
            else:
                print(
                    f"PASS: Supavisor tenant {tenant_id} deletion returned 404 "
                    f"(tenant may require manual removal or API does not support DELETE)",
                    file=sys.stderr,
                )
        except RuntimeError as error:
            print(
                f"WARN: Supavisor tenant {tenant_id} could not be unregistered: {error}",
                file=sys.stderr,
            )


def verify(tenant_ids: list[str] | None, env: dict[str, str]) -> None:
    ids = known_tenant_ids(tenant_ids)

    realtime_client = RealtimeAdminClient(
        api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
        admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
    )
    realtime_client.wait_for_api()

    for tenant_id in ids:
        register_tenants.verify_tenant(tenant_id, env)
        print(f"PASS: Supavisor tenant {tenant_id} is healthy")

    for tenant_id in ids:
        register_storage_tenants.verify_tenant_by_id(tenant_id, env)
        print(f"PASS: Storage tenant {tenant_id} is healthy")

    for tenant_id in ids:
        register_realtime_tenants.verify_tenant(tenant_id, env, realtime_client)
        print(f"PASS: Realtime tenant {tenant_id} is healthy")


def list_tenants(env: dict[str, str]) -> None:
    realtime_client = RealtimeAdminClient(
        api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
        admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
    )
    realtime_client.wait_for_api()
    realtime_registered = {
        t.get("external_id") for t in realtime_client.list_tenants()
    }

    print("tenant_id | realtime | supavisor | storage")
    print("----------|----------|-----------|--------")
    for tenant_id in tenant_ids():
        realtime_status = "yes" if tenant_id in realtime_registered else "no"
        supavisor_status = "unknown"
        storage_status = "unknown"
        try:
            register_tenants.verify_tenant(tenant_id, env)
            supavisor_status = "yes"
        except RuntimeError:
            supavisor_status = "no"
        try:
            register_storage_tenants.verify_tenant_by_id(tenant_id, env)
            storage_status = "yes"
        except RuntimeError:
            storage_status = "no"
        print(f"{tenant_id:9} | {realtime_status:8} | {supavisor_status:9} | {storage_status}")


def default_catalog_path(env: dict[str, str]) -> str:
    """Return a stable path for the tenant catalog snapshot."""
    project_dir = Path(__file__).resolve().parents[1]
    return env.get("CONTROL_PLANE_CATALOG", str(project_dir / ".realtime-tenant-catalog.json"))


def snapshot(tenant_ids: list[str] | None, env: dict[str, str], path: str) -> None:
    """Persist the list of tenants that should be registered."""
    ids = known_tenant_ids(tenant_ids)
    catalog = {"tenants": ids}  # snapshot of ids that should be registered
    Path(path).write_text(json.dumps(catalog, indent=2), encoding="utf-8")
    print(f"PASS: catalog snapshot written to {path}")


def restore(tenant_ids: list[str] | None, env: dict[str, str], path: str) -> None:
    """Re-register any tenants from the catalog that are missing."""
    ids = known_tenant_ids(tenant_ids)
    catalog_path = Path(path)
    if not catalog_path.is_file():
        print(f"PASS: no catalog snapshot found at {path}; nothing to restore")
        return

    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog_ids = [tid for tid in catalog.get("tenants", []) if tid in ids]

    realtime_client = RealtimeAdminClient(
        api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
        admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
    )
    realtime_client.wait_for_api()
    realtime_registered = {
        t.get("external_id") for t in realtime_client.list_tenants()
    }

    missing = [tid for tid in catalog_ids if tid not in realtime_registered]
    if not missing:
        print("PASS: all catalog tenants are already registered")
        return

    for tenant_id in missing:
        register_tenants.register_tenant(tenant_id, env)
        register_storage_tenants.register_tenant(tenant_id, env)
        register_realtime_tenants.register_tenant(tenant_id, env, realtime_client)
        print(f"PASS: restored {tenant_id} from catalog")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    register_parser = subparsers.add_parser("register", help="register tenants in all shared services")
    register_parser.add_argument("tenant_ids", nargs="*", help="tenant ids (default: all known)")
    register_parser.add_argument(
        "--repeat",
        action="store_true",
        help="register twice to verify idempotency",
    )

    unregister_parser = subparsers.add_parser("unregister", help="unregister tenants from all shared services")
    unregister_parser.add_argument("tenant_ids", nargs="*", help="tenant ids (default: all known)")
    unregister_parser.add_argument(
        "--cleanup",
        action="store_true",
        help="also drop Realtime slots, publication and schema from tenant databases",
    )

    verify_parser = subparsers.add_parser("verify", help="verify tenant health in all shared services")
    verify_parser.add_argument("tenant_ids", nargs="*", help="tenant ids (default: all known)")

    list_parser = subparsers.add_parser("list", help="list known tenants and their registration status")

    snapshot_parser = subparsers.add_parser("snapshot", help="persist the current tenant catalog")
    snapshot_parser.add_argument("tenant_ids", nargs="*", help="tenant ids (default: all known)")
    snapshot_parser.add_argument("--catalog", help="path to the catalog file")

    restore_parser = subparsers.add_parser("restore", help="re-register tenants from the persisted catalog")
    restore_parser.add_argument("tenant_ids", nargs="*", help="tenant ids (default: all known)")
    restore_parser.add_argument("--catalog", help="path to the catalog file")

    args = parser.parse_args()

    try:
        env = load_env()
        if args.command == "register":
            register(args.tenant_ids, env, repeat=args.repeat)
        elif args.command == "unregister":
            unregister(args.tenant_ids, env, cleanup=args.cleanup)
        elif args.command == "verify":
            verify(args.tenant_ids, env)
        elif args.command == "list":
            list_tenants(env)
        elif args.command == "snapshot":
            snapshot(args.tenant_ids, env, args.catalog or default_catalog_path(env))
        elif args.command == "restore":
            restore(args.tenant_ids, env, args.catalog or default_catalog_path(env))
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
