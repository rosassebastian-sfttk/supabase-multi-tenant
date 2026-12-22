#!/usr/bin/env python3
"""Reject a Compose configuration that ignores its configured isolation names."""

from __future__ import annotations

import json
import sys

from common import compose_project_name, load_env


try:
    config = json.load(sys.stdin)
    expected_project = compose_project_name()
    expected_network = load_env().get("POC_NETWORK_NAME", "supabase-multitenant-dev-net")
    if config.get("name") != expected_project:
        raise ValueError(
            f"Compose project mismatch: expected {expected_project}, got {config.get('name')}"
        )
    actual_network = config.get("networks", {}).get("poc", {}).get("name")
    if actual_network != expected_network:
        raise ValueError(
            f"Compose network mismatch: expected {expected_network}, got {actual_network}"
        )
    wrong_volumes = [
        volume
        for volume, definition in config.get("volumes", {}).items()
        if definition.get("name") and not definition["name"].startswith(expected_project + "_")
    ]
    if wrong_volumes:
        raise ValueError(f"Compose volumes are outside {expected_project}: {wrong_volumes}")
except Exception as error:
    print(f"FAIL: {error}", file=sys.stderr)
    raise SystemExit(1)

print(
    f"PASS: Compose uses project {expected_project}, network {expected_network}, "
    "and project-scoped volumes"
)
