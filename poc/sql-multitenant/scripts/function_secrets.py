"""Private per-project function secrets, mounted only into that project's runtime."""
import json
import os
import tempfile
from pathlib import Path

import function_config as config
import project_registry as registry

SECRET_DIR = registry.STATE_DIR / "function-secrets"


def path(project_id: str) -> Path:
    return SECRET_DIR / f"{project_id}.json"


def load(project_id: str) -> dict[str, str]:
    file = path(project_id)
    if not file.exists():
        return {}
    values = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(values, dict) or any(not isinstance(v, str) for v in values.values()):
        raise RuntimeError("Invalid function secrets file")
    for key in values:
        config.validate_key(key)
    return values


def save(project_id: str, values: dict[str, str]) -> None:
    registry.ensure_private_directory(SECRET_DIR)
    fd, temp = tempfile.mkstemp(dir=SECRET_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(values, handle)
        os.replace(temp, path(project_id))
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def set_value(project_id: str, key: str, value: str) -> None:
    config.validate_key(key)
    if not value or "\x00" in value or len(value.encode()) > 32768:
        raise ValueError("Secret must be nonempty and at most 32768 bytes")
    if key in config.load(project_id):
        raise ValueError("Key already exists in configuration")
    values = load(project_id)
    values[key] = value
    save(project_id, values)


def unset_value(project_id: str, key: str) -> None:
    config.validate_key(key)
    values = load(project_id)
    values.pop(key, None)
    save(project_id, values)
