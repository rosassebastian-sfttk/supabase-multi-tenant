#!/usr/bin/env python3
"""Single source of truth for which tenants exist and where they live.

The catalog (poc/sql-multitenant/tenants.json) holds topology only: tenant id,
database host, default database name and the env suffix used to find its
secrets. Secrets never go in the catalog; they stay in the env file under
TENANT_{env_suffix}_* keys.

Adding a tenant is a data change: add an entry to the catalog, add its
TENANT_{env_suffix}_* secrets to the env file, then run the control plane.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

CATALOG_PATH = Path(__file__).resolve().parents[1] / "tenants.json"


@dataclass(frozen=True)
class Tenant:
    id: str
    db_host: str
    db_name: str
    env_suffix: str

    def env_key(self, name: str) -> str:
        return f"TENANT_{self.env_suffix}_{name}"

    @property
    def app_user(self) -> str:
        """Database role the application connects as, e.g. project_a_user."""
        return f"{self.db_name}_user"

    @property
    def project_id(self) -> str:
        """Identity written into sql_poc_identity by the fixtures, e.g. A."""
        return self.env_suffix

    @property
    def marker(self) -> str:
        """Row marker that must only be visible to this tenant."""
        return f"SQL_POC_{self.env_suffix}_ONLY"

    def resolve_db_name(self, env: dict[str, str]) -> str:
        return env.get(self.env_key("DB_NAME"), self.db_name)


def load_tenants(path: Path = CATALOG_PATH) -> tuple[Tenant, ...]:
    data = json.loads(path.read_text(encoding="utf-8"))
    tenants: list[Tenant] = []
    seen_ids: set[str] = set()
    seen_suffixes: set[str] = set()
    for entry in data["tenants"]:
        tenant = Tenant(
            id=entry["id"],
            db_host=entry["db_host"],
            db_name=entry["db_name"],
            env_suffix=entry["env_suffix"].upper(),
        )
        if tenant.id in seen_ids:
            raise ValueError(f"Duplicate tenant id in catalog: {tenant.id}")
        if tenant.env_suffix in seen_suffixes:
            raise ValueError(f"Duplicate env suffix in catalog: {tenant.env_suffix}")
        seen_ids.add(tenant.id)
        seen_suffixes.add(tenant.env_suffix)
        tenants.append(tenant)
    return tuple(tenants)


def tenant_ids() -> list[str]:
    return [tenant.id for tenant in load_tenants()]


def find_tenant(tenant_id: str) -> Tenant | None:
    for tenant in load_tenants():
        if tenant.id == tenant_id:
            return tenant
    return None


def get_tenant(tenant_id: str) -> Tenant:
    tenant = find_tenant(tenant_id)
    if tenant is None:
        raise ValueError(f"Unknown tenant: {tenant_id}")
    return tenant
