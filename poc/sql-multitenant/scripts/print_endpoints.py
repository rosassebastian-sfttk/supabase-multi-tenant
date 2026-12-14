#!/usr/bin/env python3
"""Print the API and Studio URL of every tenant in tenants.json.

Ports follow render_stack.py: Studio starts at 18010 and steps by 10 per tenant.
"""
from __future__ import annotations

from common import load_tenants

BASE_PORT_STUDIO = 18010
PORT_STEP = 10


def main() -> int:
    for index, tenant in enumerate(load_tenants()):
        studio_port = BASE_PORT_STUDIO + PORT_STEP * index
        print(f"Project {tenant['suffix']} API: http://{tenant['id']}.localhost:18000")
        print(f"Studio {tenant['suffix']}:      http://127.0.0.1:{studio_port}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
