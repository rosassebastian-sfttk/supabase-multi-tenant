#!/usr/bin/env python3
"""Register catalog projects with Realtime and apply their database permissions."""

from __future__ import annotations

import argparse
import sys

from apply_realtime_permissions import apply_tenant
from common import load_env, tenant_configs, tenant_env
from realtime_admin import RealtimeAdminClient, slot_name_for


def register_tenant(tenant_id: str, env: dict[str, str], client: RealtimeAdminClient | None = None) -> None:
    tenant = next((item for item in tenant_configs() if item["id"] == tenant_id), None)
    if tenant is None:
        raise ValueError(f"Unknown project: {tenant_id}")
    values = tenant_env(tenant)
    prefix = tenant["tenant_prefix"]
    if client is None:
        client = RealtimeAdminClient(api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
                                     admin_port=env.get("REALTIME_ADMIN_PORT", "14001"))
        client.wait_for_api()
    apply_tenant(tenant)
    client.register_tenant(
        tenant_id=tenant_id, display_name=tenant["name"], db_host=tenant["db_host"],
        db_name=tenant["db_database"], db_user="supabase_admin",
        db_password=values[f"{prefix}_ADMIN_PASSWORD"], jwt_secret=values[f"{prefix}_JWT_SECRET"],
        slot_name=slot_name_for(tenant_id), publication="supabase_realtime",
    )
    verify_tenant(tenant_id, env, client)
    # Realtime creates its messages schema during tenant migration.
    apply_tenant(tenant)


def verify_tenant(tenant_id: str, env: dict[str, str], client: RealtimeAdminClient | None = None) -> None:
    if tenant_id not in list_tenant_ids():
        raise ValueError(f"Unknown project: {tenant_id}")
    if client is None:
        client = RealtimeAdminClient(api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
                                     admin_port=env.get("REALTIME_ADMIN_PORT", "14001"))
        client.wait_for_api()
    if client.get_tenant(tenant_id).get("external_id") != tenant_id or not client.wait_for_tenant_healthy(tenant_id):
        raise RuntimeError(f"Realtime tenant {tenant_id} is not healthy")


def list_tenant_ids() -> list[str]:
    return [tenant["id"] for tenant in tenant_configs()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", action="store_true")
    parser.add_argument("--tenant-id")
    args = parser.parse_args()
    try:
        env = load_env()
        ids = [args.tenant_id] if args.tenant_id else list_tenant_ids()
        for _ in range(2 if args.repeat else 1):
            for tenant_id in ids:
                register_tenant(tenant_id, env)
                print(f"PASS: Realtime tenant {tenant_id} registered and healthy")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
