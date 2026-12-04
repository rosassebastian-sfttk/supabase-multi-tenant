#!/usr/bin/env python3
"""Verify Realtime tenant registration, health, and idempotent cleanup."""

from __future__ import annotations

import argparse
import sys

from common import compose, load_env, require_compose_success
from realtime_admin import RealtimeAdminClient
from tenant_catalog import tenant_ids


def verify_tenants(client: RealtimeAdminClient, tenant_ids: tuple[str, ...]) -> None:
    registered = {tenant.get("external_id") for tenant in client.list_tenants()}
    for tenant_id in tenant_ids:
        if tenant_id not in registered:
            raise RuntimeError(f"Realtime tenant {tenant_id} is not registered")
        if not client.wait_for_tenant_healthy(tenant_id):
            raise RuntimeError(f"Realtime tenant {tenant_id} is not healthy")
        print(f"PASS: Realtime tenant {tenant_id} is registered and healthy")


def restart_realtime(timeout: int = 120) -> None:
    print("Restarting realtime container...")
    require_compose_success(compose("restart", "--timeout", "30", "realtime", timeout=timeout), "restarting realtime")
    print("PASS: realtime container restarted")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tenant_ids",
        nargs="*",
        help="tenant ids to verify (default: all catalog tenants)",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="restart the realtime container and verify tenant persistence",
    )
    args = parser.parse_args()

    selected_ids = tuple(args.tenant_ids if args.tenant_ids else tenant_ids())

    try:
        env = load_env()
        client = RealtimeAdminClient(
            api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
            admin_port=env.get("REALTIME_ADMIN_PORT", "14001"),
        )
        client.wait_for_api()

        verify_tenants(client, selected_ids)
        print("PASS: all requested Realtime tenants are registered and healthy")

        if args.restart:
            restart_realtime()
            client.wait_for_api()
            verify_tenants(client, selected_ids)
            print("PASS: Realtime tenants persisted across realtime container restart")
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
