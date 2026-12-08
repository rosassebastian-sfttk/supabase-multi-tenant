#!/usr/bin/env python3


from __future__ import annotations

import argparse
import sys

from apply_realtime_permissions import apply_tenant as apply_tenant_permissions
from common import load_env
from realtime_admin import RealtimeAdminClient, slot_name_for
from tenant_catalog import get_tenant, tenant_ids


PUBLICATION_NAME = "supabase_realtime"


def tenant_config(tenant_id: str, env: dict[str, str]) -> dict[str, str]:
    tenant = get_tenant(tenant_id)
    suffix = tenant.env_suffix
    return {
        "tenant_id": tenant.id,
        "display_name": f"Project {suffix}",
        "db_host": tenant.db_host,
        "db_name": tenant.resolve_db_name(env),
        # Realtime runs its tenant migrations as this role. They SET
        # log_min_messages, which only a superuser may change, so the default
        # must be supabase_admin, not supabase_realtime_admin.
        "db_user": env.get(f"REALTIME_DB_USER_{suffix}", "supabase_admin"),
        "db_password": env[tenant.env_key("ADMIN_PASSWORD")],
        "jwt_secret": env[tenant.env_key("JWT_SECRET")],
        # Publication created by init/full-stack-control.sql. Without it Realtime
        # falls back to its messages-only publication and Postgres Changes never fires.
        "publication": PUBLICATION_NAME,
    }


def register_tenant(tenant_id: str, env: dict[str, str], client: RealtimeAdminClient | None = None) -> None:
    """Register or update a single Realtime tenant.

    Database permissions and the DELETE broadcast are applied first, so a tenant
    created at deploy time gets them without running full-stack up or verify.
    """
    config = tenant_config(tenant_id, env)
    apply_tenant_permissions(get_tenant(tenant_id), env)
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
        publication=config["publication"],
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
    return tenant_ids()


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
