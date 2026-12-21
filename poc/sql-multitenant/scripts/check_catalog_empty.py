#!/usr/bin/env python3
"""Assert every ready Catalog Project database holds no rows (a valid Restore target).

Run it after `projects.py create` or `full-stack.sh verify`, which remove their test data.
"""

from __future__ import annotations

import os
import sys

os.environ["POC_STACK"] = "full"

from prepare_test_fixtures import catalog_projects, non_empty


def main() -> int:
    failed = False
    for project in catalog_projects():
        rows = non_empty(project["service_names"]["postgres"])
        failed |= bool(rows)
        print(f"{'FAIL' if rows else 'PASS'}: {project['id']} " + (", ".join(rows) if rows else "is empty"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
