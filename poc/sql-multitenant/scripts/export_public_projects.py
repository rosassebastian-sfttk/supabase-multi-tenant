#!/usr/bin/env python3
"""List the projects that exist in this stack, for the local browser test app.

Sources, the same ones `scripts/projects.py list` uses:
  * the base projects A and B (from .env.dev), and
  * the projects of the local catalog (.projects/catalog.sqlite3) that are `ready`.

By default the output contains public data only: id, name, API URL, anon key, and bucket.
`--with-service-keys` adds each project's service_role key. Use it only from server-side
local scripts (app/scripts/ensure-test-users.mjs); never write that output to a file that
the browser can load.

The bucket is the one listed for that project id in tenants.json when there is one;
otherwise it is `tenant-<id>-files`.
"""
from __future__ import annotations

import json
import os
import sys

# common.py picks .env.dev when POC_STACK=full, so set it before importing.
os.environ.setdefault("POC_STACK", "full")

from common import PROJECT_DIR, load_env, tenant_configs, tenant_env  # noqa: E402


def bucket_overrides() -> dict[str, str]:
    path = PROJECT_DIR / "tenants.json"
    if not path.is_file():
        return {}
    tenants = json.loads(path.read_text(encoding="utf-8")).get("tenants", [])
    return {item["id"]: item["bucket"] for item in tenants if "id" in item and "bucket" in item}


def list_projects(with_service_keys: bool) -> list[dict[str, str]]:
    env = load_env()
    port = env.get("API_GW_PORT", "18000")
    buckets = bucket_overrides()
    projects: list[dict[str, str]] = []
    for config in tenant_configs():
        if config.get("state", "ready") != "ready":
            continue
        values = tenant_env(config)
        prefix = config["tenant_prefix"]
        anon_key = values.get(f"{prefix}_ANON_KEY")
        if not anon_key:
            raise SystemExit(f"Missing {prefix}_ANON_KEY for project {config['id']}")
        item = {
            "id": config["id"],
            "name": config["name"],
            # The gateway selects a project by the exact host name <id>.localhost.
            "url": f"http://{config['id']}.localhost:{port}",
            "anonKey": anon_key,
            "bucket": buckets.get(config["id"], f"tenant-{config['id']}-files"),
        }
        if with_service_keys:
            service_key = values.get(f"{prefix}_SERVICE_ROLE_KEY")
            if not service_key:
                raise SystemExit(f"Missing {prefix}_SERVICE_ROLE_KEY for project {config['id']}")
            item["serviceKey"] = service_key
        projects.append(item)
    return projects


def main(argv: list[str]) -> int:
    with_service_keys = "--with-service-keys" in argv
    try:
        print(json.dumps(list_projects(with_service_keys), indent=2))
    except (RuntimeError, OSError) as error:
        print(f"Could not list projects: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
