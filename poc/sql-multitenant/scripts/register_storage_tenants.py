#!/usr/bin/env python3
"""Idempotently register A and B with Storage's actual multitenant admin API."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from common import load_env


TENANTS = (
    {"id": "poc-a", "db": "project_a", "host": "postgres-a", "suffix": "A"},
    {"id": "poc-b", "db": "project_b", "host": "postgres-b", "suffix": "B"},
)


def api_request(method: str, path: str, env: dict[str, str], body: dict[str, Any] | None = None) -> tuple[int, Any]:
    payload = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(
        f"http://127.0.0.1:{env.get('STORAGE_ADMIN_PORT', '18001')}{path}",
        data=payload,
        method=method,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "apikey": env["STORAGE_ADMIN_API_KEY"],
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except HTTPError as error:
        raise RuntimeError(f"Storage admin API returned HTTP {error.code} for {method} {path}") from None
    except URLError as error:
        raise RuntimeError(f"Storage admin API is unreachable: {error.reason}") from None


def payload(tenant: dict[str, str], env: dict[str, str]) -> dict[str, Any]:
    suffix = tenant["suffix"]
    return {
        "anonKey": env[f"TENANT_{suffix}_ANON_KEY"],
        "databaseUrl": (
            f"postgres://supabase_storage_admin:{env[f'TENANT_{suffix}_ADMIN_PASSWORD']}"
            f"@{tenant['host']}:5432/{env.get(f'TENANT_{suffix}_DB_NAME', tenant['db'])}"
        ),
        "jwtSecret": env[f"TENANT_{suffix}_JWT_SECRET"],
        "serviceKey": env[f"TENANT_{suffix}_SERVICE_ROLE_KEY"],
        "fileSizeLimit": 52428800,
        "features": {"imageTransformation": {"enabled": True}},
    }


def verify_tenant(tenant: dict[str, str], env: dict[str, str]) -> None:
    status, config = api_request("GET", f"/tenants/{tenant['id']}", env)
    if status != 200 or not isinstance(config, dict):
        raise RuntimeError(f"Storage has no tenant config for {tenant['id']}")
    if config.get("migrationStatus") not in ("COMPLETED", "completed"):
        raise RuntimeError(f"Storage migrations are not complete for {tenant['id']}")
    health_status, health = api_request("GET", f"/tenants/{tenant['id']}/health", env)
    if health_status != 200 or not isinstance(health, dict) or health.get("healthy") is not True:
        raise RuntimeError(f"Storage tenant health check failed for {tenant['id']}")


def get_tenant_config(tenant_id: str) -> dict[str, str]:
    for tenant in TENANTS:
        if tenant["id"] == tenant_id:
            return tenant
    raise ValueError(f"Unknown Storage tenant: {tenant_id}")


def register_tenant(tenant_id: str, env: dict[str, str]) -> None:
    """Register or update a single Storage tenant."""
    tenant = get_tenant_config(tenant_id)
    status, _ = api_request("PUT", f"/tenants/{tenant_id}", env, payload(tenant, env))
    if status not in (200, 201, 204):
        raise RuntimeError(f"Storage tenant {tenant_id} returned HTTP {status}")
    verify_tenant(tenant, env)


def verify_tenant_by_id(tenant_id: str, env: dict[str, str]) -> None:
    """Verify a single Storage tenant."""
    tenant = get_tenant_config(tenant_id)
    verify_tenant(tenant, env)


def unregister_tenant(tenant_id: str, env: dict[str, str]) -> bool:
    """Remove a Storage tenant. Return True if it existed."""
    try:
        status, _ = api_request("DELETE", f"/tenants/{tenant_id}", env)
    except RuntimeError as error:
        if "HTTP 404" in str(error):
            return False
        raise
    return status in (200, 202, 204)


def list_tenant_ids() -> list[str]:
    return [tenant["id"] for tenant in TENANTS]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", action="store_true", help="upsert both tenant configs twice")
    args = parser.parse_args()
    try:
        env = load_env()
        rounds = 2 if args.repeat else 1
        for round_number in range(1, rounds + 1):
            for tenant_id in list_tenant_ids():
                register_tenant(tenant_id, env)
                print(f"PASS: Storage tenant {tenant_id} registered and healthy (round {round_number})")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
