#!/usr/bin/env python3
"""Create a private .env.dev for the full local two-project stack."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "scripts"))
from common import load_tenants  # noqa: E402

TEMPLATE = PROJECT_DIR / ".env.full.example"
OUTPUT = PROJECT_DIR / ".env.dev"
BASE_PORT_STUDIO = 18010
PORT_STEP = 10

GLOBAL_SECRET_LENGTHS = {
    "SUPAVISOR_META_DB_PASSWORD": 32,
    "SUPAVISOR_API_JWT_SECRET": 32,
    "SUPAVISOR_METRICS_JWT_SECRET": 32,
    "SUPAVISOR_SECRET_KEY_BASE": 32,
    "SUPAVISOR_VAULT_ENC_KEY": 16,
    "CONTROL_DB_PASSWORD": 32,
    "REALTIME_API_JWT_SECRET": 32,
    "REALTIME_SECRET_KEY_BASE": 32,
    "REALTIME_METRICS_JWT_SECRET": 32,
    "REALTIME_DB_ENC_KEY": 8,
    "STORAGE_ADMIN_API_KEY": 32,
    "RUSTFS_ACCESS_KEY": 16,
    "RUSTFS_SECRET_KEY": 32,
    "DASHBOARD_PASSWORD": 24,
}

# Per-tenant secret lengths, keyed by the field name after TENANT_<SUFFIX>_.
TENANT_SECRET_LENGTHS = {
    "ADMIN_PASSWORD": 32,
    "APP_PASSWORD": 32,
    "JWT_SECRET": 32,
    "META_CRYPTO_KEY": 24,
    "STORAGE_USER_PASSWORD": 24,
    "VIEWER_PASSWORD": 24,
    "ADMIN_STORAGE_PASSWORD": 24,
}


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def api_key(secret: str, role: str) -> str:
    header = b64url(b'{"alg":"HS256","typ":"JWT"}')
    now = int(time.time())
    claims = b64url(
        (
            '{"iss":"supabase","role":"'
            + role
            + '","iat":'
            + str(now)
            + ',"exp":'
            + str(now + 315360000)
            + "}"
        ).encode("utf-8")
    )
    signing_input = f"{header}.{claims}"
    signature = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64url(signature)}"


def main() -> int:
    if OUTPUT.exists():
        raise SystemExit(".env.dev already exists; it was left unchanged")

    values: dict[str, str] = {
        name: secrets.token_hex(length) for name, length in GLOBAL_SECRET_LENGTHS.items()
    }
    # Tenants come from tenants.json, so adding a project needs no edit here.
    for index, tenant in enumerate(load_tenants()):
        suffix = tenant["suffix"]
        # Same port rule as render_stack.py: 18010 + 10 per project index.
        values[f"STUDIO_{suffix}_PORT"] = str(BASE_PORT_STUDIO + PORT_STEP * index)
        for field, length in TENANT_SECRET_LENGTHS.items():
            values[f"TENANT_{suffix}_{field}"] = secrets.token_hex(length)
        jwt_secret = values[f"TENANT_{suffix}_JWT_SECRET"]
        values[f"TENANT_{suffix}_ANON_KEY"] = api_key(jwt_secret, "anon")
        values[f"TENANT_{suffix}_SERVICE_ROLE_KEY"] = api_key(jwt_secret, "service_role")
        values[f"TENANT_{suffix}_DB_NAME"] = tenant["db"]

    # The template keeps one TENANT_<SUFFIX>_* line; expand it for every tenant.
    rendered: list[str] = []
    found: set[str] = set()
    for line in TEMPLATE.read_text(encoding="utf-8").splitlines():
        if line.startswith("TENANT_<SUFFIX>_"):
            for tenant in load_tenants():
                for key in sorted(k for k in values if k.startswith(f"TENANT_{tenant['suffix']}_")):
                    rendered.append(f"{key}={values[key]}")
                    found.add(key)
            continue
        if line.startswith("STUDIO_<SUFFIX>_"):
            for tenant in load_tenants():
                key = f"STUDIO_{tenant['suffix']}_PORT"
                rendered.append(f"{key}={values[key]}")
                found.add(key)
            continue
        key, separator, _value = line.partition("=")
        if separator and key in values:
            line = f"{key}={values[key]}"
            found.add(key)
        rendered.append(line)

    missing = set(values) - found
    if missing:
        raise SystemExit(f"Template is missing generated values: {', '.join(sorted(missing))}")

    descriptor = os.open(OUTPUT, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as env_file:
        env_file.write("\n".join(rendered) + "\n")
    print("Created ignored .env.dev with unique project keys and local secrets.")
    print("Secret values were not printed. Keep this file on this machine only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
