#!/usr/bin/env python3
"""Idempotently register A and B with Realtime's actual tenant API.

This script is now a thin wrapper around scripts/realtime_admin.py so that the
same tenant-management logic can be reused by the future dynamic provisioning
control plane.
"""

from __future__ import annotations

import argparse
import sys

from common import load_env
from realtime_admin import RealtimeAdminClient, slot_name_for


TENANTS = (
    {"id": "poc-a", "db": "project_a", "host": "postgres-a", "suffix": "A"},
    {"id": "poc-b", "db": "project_b", "host": "postgres-b", "suffix": "B"},
)


def get_tenant_config(tenant_id: str) -> dict[str, str]:
    for tenant in TENANTS:
        if tenant["id"] == tenant_id:
            return tenant
    raise ValueError(f"Unknown Realtime tenant: {tenant_id}")


def tenant_config(tenant_id: str, env: dict[str, str]) -> dict[str, str]:
    tenant = get_tenant_config(tenant_id)
    suffix = tenant["suffix"]
    return {
        "tenant_id": tenant["id"],
        "display_name": f"Project {suffix}",
        "db_host": tenant["host"],
        "db_name": env.get(f"TENANT_{suffix}_DB_NAME", tenant["db"]),
        "db_user": env.get(f"REALTIME_DB_USER_{suffix}", "supabase_admin"),
        "db_password": env[f"TENANT_{suffix}_ADMIN_PASSWORD"],
        "jwt_secret": env[f"TENANT_{suffix}_JWT_SECRET"],
    }


def register_tenant(tenant_id: str, env: dict[str, str], client: RealtimeAdminClient | None = None) -> None:
    """Register or update a single Realtime tenant."""
    config = tenant_config(tenant_id, env)
    if client is None:
        client = RealtimeAdminClient(
            api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
            admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
        )
        client.wait_for_api()

    client.register_tenant(
        tenant_id=config["tenant_id"],
        display_name=config["display_name"],
        db_host=config["db_host"],
        db_name=config["db_name"],
        db_user=config["db_user"],
        db_password=config["db_password"],
        jwt_secret=config["jwt_secret"],
        slot_name=slot_name_for(tenant_id),
    )

    stored = client.get_tenant(config["tenant_id"])
    if stored.get("external_id") != config["tenant_id"]:
        raise RuntimeError(
            f"Tenant {config['tenant_id']} has unexpected external_id: "
            f"got {stored.get('external_id')!r}"
        )

    if not client.wait_for_tenant_healthy(config["tenant_id"]):
        raise RuntimeError(f"Realtime tenant {config['tenant_id']} is not healthy")


def verify_tenant(tenant_id: str, env: dict[str, str], client: RealtimeAdminClient | None = None) -> None:
    """Verify a single Realtime tenant is healthy."""
    config = tenant_config(tenant_id, env)
    if client is None:
        client = RealtimeAdminClient(
            api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
            admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
        )
        client.wait_for_api()
    if not client.wait_for_tenant_healthy(config["tenant_id"]):
        raise RuntimeError(f"Realtime tenant {config['tenant_id']} is not healthy")


def list_tenant_ids() -> list[str]:
    return [tenant["id"] for tenant in TENANTS]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repeat",
        action="store_true",
        help="send the same tenant registrations twice and verify idempotency",
    )
    args = parser.parse_args()

    try:
        env = load_env()
        client = RealtimeAdminClient(
            api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
            admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
        )
        client.wait_for_api()

        rounds = 2 if args.repeat else 1
        for round_number in range(1, rounds + 1):
            for tenant_id in list_tenant_ids():
                register_tenant(tenant_id, env, client)
                print(
                    f"PASS: Realtime tenant {tenant_id} registered and healthy "
                    f"(round {round_number})"
                )
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
