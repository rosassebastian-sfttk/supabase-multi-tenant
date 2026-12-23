#!/usr/bin/env python3
"""Runs the REAL Admin API (scripts/admin_api.py) for the panel's contract tests.

Everything is real except the provisioner: instead of starting Docker services it walks a
project through the eight provisioning steps in the real SQLite catalog, so the tests exercise
the actual HTTP contract (cookies, CSRF, CORS, status codes, idempotency, retry) quickly.

  - ids starting with "fail-once" fail at step 4 the first time and succeed when retried.
  - state lives in a temporary directory unless --state-dir is given (used to test API restarts).
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
sys.path.insert(0, str(SCRIPTS))

ADMIN_USER = "admin"
ADMIN_PASSWORD = "contract-test-password"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--origin", default="http://127.0.0.1:5173")
    parser.add_argument("--ttl", type=int, default=8 * 60 * 60)
    parser.add_argument("--step-delay", type=float, default=0.15)
    parser.add_argument("--state-dir", default=None)
    args = parser.parse_args()

    root = Path(args.state_dir) if args.state_dir else Path(tempfile.mkdtemp(prefix="admin-panel-contract-"))
    root.mkdir(parents=True, exist_ok=True)
    state = root / ".projects"

    import common
    import project_registry as registry

    registry.PROJECT_DIR = root
    registry.STATE_DIR = state
    registry.SECRET_DIR = state / "secrets"
    registry.RUNTIME_DIR = state / "runtime"
    registry.CATALOG = state / "catalog.sqlite3"
    registry.LOCK_FILE = state / "operator.lock"
    registry.CATALOG_LOCK_FILE = state / "catalog.lock"
    common.PROJECT_DIR = root
    common.ENV_FILE = root / ".env.dev"

    env_file = root / ".env.dev"
    if not env_file.exists():
        # Secret-looking values the API must never return (the tests look for them in every response).
        env_file.write_text(
            "API_GW_PORT=18000\n"
            "TENANT_A_ANON_KEY=public-anon-key-a\n"
            "TENANT_B_ANON_KEY=public-anon-key-b\n"
            "SUPAVISOR_API_JWT_SECRET=private-shared-secret-value\n"
            "TENANT_A_ADMIN_PASSWORD=project-a-database-password\n"
            "TENANT_B_SERVICE_ROLE_KEY=project-b-service-role-secret\n",
            encoding="utf-8",
        )
    registry.ensure_layout()

    import admin_api
    from projects import STEPS

    admin_file = state / "admin.json"
    if not admin_file.exists():
        admin_api.write_admin_config(admin_file, ADMIN_USER, ADMIN_PASSWORD)

    attempts: dict[str, int] = {}

    def simulated_provisioner(project_id: str, name: str) -> int:
        attempts[project_id] = attempts.get(project_id, 0) + 1
        fail_now = project_id.startswith("fail-once") and attempts[project_id] == 1
        steps = list(STEPS)
        registry.update_project(project_id, state="provisioning", last_error=None)
        for index, step in enumerate(steps):
            time.sleep(args.step_delay)
            if fail_now and index == 3:
                registry.update_project(
                    project_id,
                    state="failed",
                    last_error="Storage registration failed (simulated).",
                )
                return 1
            is_last = index == len(steps) - 1
            registry.update_project(
                project_id,
                state="verifying" if is_last else "provisioning",
                completed_steps=steps[: index + 1],
            )
        time.sleep(args.step_delay)
        registry.update_project(project_id, state="ready", completed_steps=steps, last_error=None)
        return 0

    settings = admin_api.Settings(
        admin_file=admin_file,
        allowed_origins=(args.origin,),
        session_ttl_seconds=args.ttl,
    )
    app = admin_api.create_app(
        settings, worker=admin_api.ProvisioningWorker(provisioner=simulated_provisioner)
    )

    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
