#!/usr/bin/env python3
"""Serialize normal full-stack Compose commands with project provisioning."""

from __future__ import annotations

import os
import subprocess
import sys

from common import PROJECT_DIR, shell_script_command
from project_registry import operator_lock


def main() -> int:
    if len(sys.argv) < 2:
        print("A full-stack command is required", file=sys.stderr)
        return 2
    environment = os.environ.copy()
    environment["POC_STACK"] = "full"
    environment["POC_PROJECT_LOCKED"] = "1"
    try:
        with operator_lock():
            result = subprocess.run(
                shell_script_command("./scripts/full-stack.sh", *sys.argv[1:]),
                cwd=PROJECT_DIR,
                env=environment,
                check=False,
            )
            return result.returncode
    except Exception as error:
        print(f"FAIL: could not run full-stack command: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
