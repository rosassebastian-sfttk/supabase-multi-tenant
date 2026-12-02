#!/usr/bin/env python3
"""Idempotently seed one Member (viewer in poc-a, editor in poc-b) in the Identity Service."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from common import _b64url, compose, load_env, require_compose_success

EMAIL = "member@example.test"
MEMBERSHIPS = (("poc-a", "viewer"), ("poc-b", "editor"))


def admin_jwt(secret: str) -> str:
    def enc(obj: dict) -> str:
        return _b64url(json.dumps(obj, separators=(",", ":")).encode())

    signing_input = f"{enc({'alg': 'HS256', 'typ': 'JWT'})}.{enc({'role': 'service_role', 'aud': 'authenticated', 'exp': int(time.time()) + 300})}"
    sig = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(sig)}"


def admin(base: str, token: str, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    request = Request(
        f"{base}{path}",
        data=None if payload is None else json.dumps(payload).encode(),
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as error:  # never echo the body: it can contain credentials
        return error.code, {}


def main() -> int:
    env = load_env()
    base = f"http://127.0.0.1:{env.get('IDENTITY_ADMIN_PORT', '18030')}"
    token = admin_jwt(env["IDENTITY_JWT_SECRET"])

    status, body = admin(base, token, "POST", "/admin/users", {
        "email": EMAIL,
        "password": env["SEED_MEMBER_PASSWORD"],
        "email_confirm": True,
    })
    if status == 422:
        # Already seeded: leave Memberships alone so a later change or revocation survives.
        print(f"PASS: {EMAIL} already seeded; Memberships left unchanged")
        return 0
    if status != 200:
        raise RuntimeError(f"Identity admin API returned HTTP {status} creating {EMAIL}")
    member_id = body["id"]
    uuid.UUID(member_id)  # validated before it is interpolated into SQL

    values = ", ".join(f"('{member_id}', '{p}', '{r}')" for p, r in MEMBERSHIPS)
    result = compose(
        "exec", "-T", "control-db", "psql", "-X", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-c",
        f"INSERT INTO identity.memberships (member_id, project, role) VALUES {values} "
        "ON CONFLICT (member_id, project) DO NOTHING",
    )
    require_compose_success(result, "Seeding memberships")
    print(f"PASS: seeded {EMAIL} with memberships {dict(MEMBERSHIPS)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
