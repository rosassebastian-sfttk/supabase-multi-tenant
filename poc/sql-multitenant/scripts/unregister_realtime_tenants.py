#!/usr/bin/env python3
"""
Remove Realtime tenant registrations for the local A/B projects.

This script is the counterpart to register_realtime_tenants.py. It can be used
when tearing down the stack or when re-provisioning Realtime from scratch.
"""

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
        help="tenant ids to unregister (default: poc-a poc-b)",
    )
    parser.add_argument(
        "--ignore-missing",
        action="store_true",
        help="do not fail if a tenant is not registered",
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
            deleted = client.unregister_tenant(tenant_id)
            if not deleted and not args.ignore_missing:
                raise RuntimeError(f"Realtime tenant {tenant_id} was not found")
            print(
                f"PASS: Realtime tenant {tenant_id} "
                f"{'unregistered' if deleted else 'was not registered'}"
            )
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
