#!/usr/bin/env python3
"""Apply the pinned PoC extensions and Supabase shared schema grants to catalog projects."""

from __future__ import annotations

import subprocess
import sys

from common import PROJECT_DIR, compose_prefix, require_compose_success
from project_registry import list_projects


FEATURES_SQL = (PROJECT_DIR / "init" / "project-features.sql").read_text(encoding="utf-8")


def main() -> int:
    try:
        for project in list_projects():
            service = project["service_names"]["postgres"]
            command = [
                "docker",
                "compose",
                *compose_prefix(),
                "exec",
                "-T",
                service,
                "psql",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-X",
                "--set=ON_ERROR_STOP=1",
                "--file=-",
            ]
            result = subprocess.run(
                command,
                cwd=PROJECT_DIR,
                input=FEATURES_SQL,
                capture_output=True,
                text=True,
                timeout=90,
            )
            require_compose_success(result, f"applying baseline project extensions for {project['id']}")
            print(f"PASS: extensions and base GraphQL/Realtimes schemas are ready for {project['id']}")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
