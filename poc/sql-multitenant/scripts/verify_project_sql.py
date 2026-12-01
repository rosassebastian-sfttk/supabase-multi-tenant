#!/usr/bin/env python3
"""Check a catalog project's Supavisor SQL route and reject crossed credentials."""

from __future__ import annotations

import argparse
import sys

from common import psql, tenant_configs, tenant_env


BASE_TENANTS = (
    {
        "external_id": "poc-a",
        "id": "poc-a",
        "name": "Project A",
        "db_host": "postgres-a",
        "db_port": 5432,
        "db_database": "postgres",
        "db_database_env": "TENANT_A_DB_NAME",
        "db_user": "project_a_user",
        "password_key": "TENANT_A_APP_PASSWORD",
    },
    {
        "external_id": "poc-b",
        "id": "poc-b",
        "name": "Project B",
        "db_host": "postgres-b",
        "db_port": 5432,
        "db_database": "postgres",
        "db_database_env": "TENANT_B_DB_NAME",
        "db_user": "project_b_user",
        "password_key": "TENANT_B_APP_PASSWORD",
    },
)


def sql_query(config: dict[str, str], env: dict[str, str], port: int, username: str | None = None, password: str | None = None):
    target_name = username or f"{config['db_user']}.{config['external_id']}"
    target_password = password or env[config["password_key"]]
    return psql(
        port=port,
        username=target_name,
        database=env.get(config.get("db_database_env", ""), config.get("db_database", "postgres")),
        sql="SELECT current_database() || '|' || current_user",
        password_literal=target_password,
        timeout=12,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--id", required=True)
    args = parser.parse_args()
    try:
        configs = tenant_configs(BASE_TENANTS)
        target = next((config for config in configs if config["id"] == args.id), None)
        if target is None:
            raise ValueError(f"Unknown project: {args.id}")
        target_env = tenant_env(target)

        for port, mode in ((5432, "session"), (6543, "transaction")):
            result = sql_query(target, target_env, port)
            expected = f"postgres|{target['db_user']}"
            if result.returncode != 0 or result.stdout.strip() != expected:
                raise RuntimeError(f"{target['id']} SQL {mode} connection did not reach its dedicated database and role")
        print(f"PASS: {target['id']} SQL session and transaction endpoints use its dedicated role and database")

        for other in configs:
            if other["id"] == target["id"]:
                continue
            other_env = tenant_env(other)
            crossed = sql_query(
                other,
                other_env,
                5432,
                username=f"{target['db_user']}.{other['external_id']}",
                password=target_env[target["password_key"]],
            )
            if crossed.returncode == 0:
                raise RuntimeError(f"{target['id']} SQL credentials connected through {other['id']}")

            reverse = sql_query(
                target,
                target_env,
                5432,
                username=f"{other['db_user']}.{target['external_id']}",
                password=other_env[other["password_key"]],
            )
            if reverse.returncode == 0:
                raise RuntimeError(f"{other['id']} SQL credentials connected through {target['id']}")
        print(f"PASS: SQL credentials for {target['id']} are rejected by every other catalog project")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
