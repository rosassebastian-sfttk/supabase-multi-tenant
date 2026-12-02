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
from realtime_admin import RealtimeAdminClient


TENANTS = (
    {"id": "poc-a", "db": "project_a", "host": "postgres-a", "suffix": "A"},
    {"id": "poc-b", "db": "project_b", "host": "postgres-b", "suffix": "B"},
)


def tenant_config(tenant: dict[str, str], env: dict[str, str]) -> dict[str, str]:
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


def register_and_verify(
    client: RealtimeAdminClient,
    config: dict[str, str],
) -> None:
    client.register_tenant(
        tenant_id=config["tenant_id"],
        display_name=config["display_name"],
        db_host=config["db_host"],
        db_name=config["db_name"],
        db_user=config["db_user"],
        db_password=config["db_password"],
        jwt_secret=config["jwt_secret"],
    )

    stored = client.get_tenant(config["tenant_id"])
    if stored.get("external_id") != config["tenant_id"]:
        raise RuntimeError(
            f"Tenant {config['tenant_id']} has unexpected external_id: "
            f"got {stored.get('external_id')!r}"
        )

    if not client.wait_for_tenant_healthy(config["tenant_id"]):
        raise RuntimeError(f"Realtime tenant {config['tenant_id']} is not healthy")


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
            for tenant in TENANTS:
                config = tenant_config(tenant, env)
                register_and_verify(client, config)
                print(
                    f"PASS: Realtime tenant {config['tenant_id']} registered and healthy "
                    f"(round {round_number})"
                )
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
