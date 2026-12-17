#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
cd "$PROJECT_DIR"

PYTHON=python3
if [ -x "$PROJECT_DIR/.venv-admin/bin/python" ]; then
  PYTHON="$PROJECT_DIR/.venv-admin/bin/python"
fi

exec "$PYTHON" scripts/admin_api.py "$@"
