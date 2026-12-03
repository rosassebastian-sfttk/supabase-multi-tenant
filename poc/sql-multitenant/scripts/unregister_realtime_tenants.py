#!/usr/bin/env python3
"""
Remove Realtime tenant registrations for the local A/B projects.

This script is the counterpart to register_realtime_tenants.py. It can be used
when tearing down the stack or when re-provisioning Realtime from scratch.

Use --cleanup to also drop Realtime replication slots, the publication, and the
realtime schema from the tenant database so the tenant can be re-registered
 cleanly.
"""

from __future__ import annotations

import argparse
import sys

from common import load_env
from realtime_admin import (
    RealtimeAdminClient,
    drop_tenant_publication,
    drop_tenant_realtime_schema,
    drop_tenant_replication_slots,
    slot_name_for,
)


DEFAULT_TENANTS = ("poc-a", "poc-b")

# Map the local A/B tenants to their PostgreSQL service and credentials so that
# replication slots can be cleaned up after unregistering.
TENANT_DB_CONFIG = {
    "poc-a": {
        "db_host": "postgres-a",
        "db_name_env": "TENANT_A_DB_NAME",
        "db_password_env": "TENANT_A_ADMIN_PASSWORD",
    },
    "poc-b": {
        "db_host": "postgres-b",
        "db_name_env": "TENANT_B_DB_NAME",
        "db_password_env": "TENANT_B_ADMIN_PASSWORD",
    },
}


def get_tenant_db_config(tenant_id: str, env: dict[str, str]) -> dict[str, str] | None:
    if tenant_id not in TENANT_DB_CONFIG:
        return None
    config = TENANT_DB_CONFIG[tenant_id]
    return {
        "db_host": config["db_host"],
        "db_name": env.get(config["db_name_env"], "postgres"),
        "db_password": env[config["db_password_env"]],
        "db_user": "supabase_admin",
    }


def cleanup_tenant_database(tenant_id: str, env: dict[str, str]) -> None:
    """Drop Realtime slots, publication and schema from the tenant database."""
    db_config = get_tenant_db_config(tenant_id, env)
    if db_config is None:
        return
    drop_tenant_replication_slots(
        tenant_id=tenant_id,
        db_host=db_config["db_host"],
        db_name=db_config["db_name"],
        db_user=db_config["db_user"],
        db_password=db_config["db_password"],
        slot_name=slot_name_for(tenant_id),
    )
    drop_tenant_publication(
        db_host=db_config["db_host"],
        db_name=db_config["db_name"],
        db_user=db_config["db_user"],
        db_password=db_config["db_password"],
    )
    drop_tenant_realtime_schema(
        db_host=db_config["db_host"],
        db_name=db_config["db_name"],
        db_user=db_config["db_user"],
        db_password=db_config["db_password"],
    )


def unregister_tenant(
    tenant_id: str,
    env: dict[str, str],
    *,
    cleanup: bool = False,
    client: RealtimeAdminClient | None = None,
) -> bool:
    """Remove a Realtime tenant and optionally clean up its database objects."""
    if client is None:
        client = RealtimeAdminClient(
            api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
            admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
        )
        client.wait_for_api()

    deleted = client.unregister_tenant(tenant_id)
    if cleanup:
        cleanup_tenant_database(tenant_id, env)
    return deleted


def list_tenant_ids() -> list[str]:
    return list(DEFAULT_TENANTS)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tenant_ids",
        nargs="*",
        help="tenant ids to unregister (default: poc-a poc-b)",
    )
    parser.add_argument(
        "--ignore-missing",
        action="store_true",
        help="do not fail if a tenant is not registered",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="also drop Realtime replication slots, publication, and schema from the tenant database",
    )
    parser.add_argument(
        "--cleanup-slots",
        action="store_true",
        dest="cleanup",
        help="deprecated alias for --cleanup",
    )
    args = parser.parse_args()

    tenant_ids = args.tenant_ids if args.tenant_ids else list(DEFAULT_TENANTS)

    try:
        env = load_env()
        client = RealtimeAdminClient(
            api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
            admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
        )
        client.wait_for_api()

        for tenant_id in tenant_ids:
            deleted = unregister_tenant(tenant_id, env, cleanup=args.cleanup, client=client)
            if not deleted and not args.ignore_missing:
                raise RuntimeError(f"Realtime tenant {tenant_id} was not found")
            print(
                f"PASS: Realtime tenant {tenant_id} "
                f"{'unregistered' if deleted else 'was not registered'}"
            )
            if args.cleanup:
                print(f"PASS: Realtime database objects cleaned up for {tenant_id}")
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
