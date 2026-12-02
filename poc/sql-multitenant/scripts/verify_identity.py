#!/usr/bin/env python3
"""Check the Identity Service: login, closed signup, Role constraint, default-deny gateway."""

from __future__ import annotations

import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from common import compose, load_env
from seed_identity import EMAIL

GW = "http://identity.localhost:{port}"


def call(base: str, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    request = Request(
        f"{base}{path}",
        data=None if payload is None else json.dumps(payload).encode(),
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, {}


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(f"FAIL: {message}")
    print(f"PASS: {message}")


def main() -> int:
    env = load_env()
    base = GW.format(port=env.get("API_GW_PORT", "18000"))

    status, body = call(base, "POST", "/auth/v1/token?grant_type=password", {
        "email": EMAIL,
        "password": env["SEED_MEMBER_PASSWORD"],
    })
    check(status == 200 and bool(body.get("access_token")), "seeded Member logs in at the identity host")

    status, _ = call(base, "POST", "/auth/v1/signup", {"email": "new@example.test", "password": "Passw0rd!long"})
    check(status in (400, 403, 422), f"identity signup is refused (HTTP {status})")

    for path in ("/", "/rest/v1/", "/auth/v1/admin/users", "/auth/v1/invite"):
        status, _ = call(base, "GET", path)
        check(status == 404, f"unconfigured identity path {path} is denied")

    result = compose(
        "exec", "-T", "control-db", "psql", "-X", "-U", "postgres", "-c",
        "INSERT INTO identity.memberships VALUES (gen_random_uuid(), 'poc-a', 'admin')",
    )
    check(result.returncode != 0 and "check constraint" in result.stderr, "Membership with Role 'admin' is rejected")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
