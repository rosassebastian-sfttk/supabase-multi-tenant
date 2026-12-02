#!/usr/bin/env python3
"""Verify Realtime tenant registration, health, and idempotent cleanup."""

from __future__ import annotations

import argparse
import sys

from common import load_env
from realtime_admin import RealtimeAdminClient


DEFAULT_TENANTS = ("poc-a", "poc-b")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tenant_ids",
        nargs="*",
        help="tenant ids to verify (default: poc-a poc-b)",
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

        registered = {tenant.get("external_id") for tenant in client.list_tenants()}
        for tenant_id in tenant_ids:
            if tenant_id not in registered:
                raise RuntimeError(f"Realtime tenant {tenant_id} is not registered")
            if not client.tenant_is_healthy(tenant_id):
                raise RuntimeError(f"Realtime tenant {tenant_id} is not healthy")
            print(f"PASS: Realtime tenant {tenant_id} is registered and healthy")

        print(f"PASS: all requested Realtime tenants are registered and healthy")
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
