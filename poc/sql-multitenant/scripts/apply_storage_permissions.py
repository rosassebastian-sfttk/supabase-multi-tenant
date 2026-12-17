#!/usr/bin/env python3
"""Reconcile Storage bucket-membership policies in every catalog project."""

from __future__ import annotations

import argparse
import subprocess
import sys

from common import PROJECT_DIR, compose_prefix, require_compose_success, tenant_configs


SQL_FILE = PROJECT_DIR / "init" / "storage-access.sql"


def apply(tenant: dict[str, object]) -> None:
    service = str(tenant["db_host"])
    database = str(tenant["db_database"])
    command = [
        "docker",
        "compose",
        *compose_prefix(),
        "exec",
        "-T",
        service,
        "psql",
        "-U",
        "supabase_admin",
        "-d",
        database,
        "-X",
        "--set=ON_ERROR_STOP=1",
        "--file=-",
    ]
    result = subprocess.run(
        command,
        cwd=PROJECT_DIR,
        input=SQL_FILE.read_text(encoding="utf-8"),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    require_compose_success(result, f"applying Storage membership policies in {tenant['id']}")
    print(f"PASS: Storage membership policies reconciled for {tenant['id']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", help="reconcile only this catalog project")
    args = parser.parse_args()
    try:
        tenants = tenant_configs()
        if args.tenant_id:
            tenants = [tenant for tenant in tenants if tenant["id"] == args.tenant_id]
            if not tenants:
                raise ValueError(f"Unknown project: {args.tenant_id}")
        for tenant in tenants:
            apply(tenant)
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
