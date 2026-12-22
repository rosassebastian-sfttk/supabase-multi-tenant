"""Per-project, non-secret configuration for Edge Functions.

Values live in .projects/function-config/<project>.json (private) and are rendered into an env file that only
the project's own functions container loads. Secrets stay in the project's private credential file and are never
stored here. Reserved runtime keys cannot be overridden, so a project cannot change its JWT or service wiring.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import project_registry as registry


CONFIG_DIR = registry.STATE_DIR / "function-config"
KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
VALUE_PATTERN = re.compile(r"^[^\n\r\"\\$#]{0,512}$")
RESERVED_KEYS = {
    "JWT_SECRET",
    "SUPABASE_URL",
    "SUPABASE_PUBLIC_URL",
    "SUPABASE_ANON_KEY",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SUPABASE_DB_URL",
    "VERIFY_JWT",
    "PROJECT_ID", "PATH", "HOME", "LD_PRELOAD", "LD_LIBRARY_PATH", "NODE_OPTIONS",
    "BASH_ENV", "ENV", "SHELL", "PORT", "HOST", "TZ", "LANG",
}


def _config_path(project_id: str) -> Path:
    return CONFIG_DIR / f"{project_id}.json"


def env_path(project_id: str) -> Path:
    return registry.RUNTIME_DIR / project_id / "functions-config.env"


def validate_key(key: str) -> str:
    if not KEY_PATTERN.fullmatch(key):
        raise ValueError("Config keys must be uppercase letters, digits, and underscores, starting with a letter")
    if key in RESERVED_KEYS or key.startswith(("SUPABASE_", "DENO_", "EDGE_", "JWT_", "LD_", "DYLD_")):
        raise ValueError(f"{key} is reserved for the functions runtime and cannot be configured")
    return key


def validate_value(value: str) -> str:
    if not VALUE_PATTERN.fullmatch(value):
        raise ValueError('Config values must be one line of at most 512 characters without quotes, backslashes, $ or #')
    return value


def load(project_id: str) -> dict[str, str]:
    path = _config_path(project_id)
    if not path.exists():
        return {}
    values = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(values, dict) or any(not isinstance(v, str) for v in values.values()):
        raise RuntimeError(f"Invalid function config file for {project_id}")
    return values


def save(project_id: str, values: dict[str, str]) -> None:
    registry.ensure_private_directory(CONFIG_DIR)
    path = _config_path(project_id)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(values, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def set_value(project_id: str, key: str, value: str) -> dict[str, str]:
    validate_key(key)
    validate_value(value)
    import function_secrets
    if key in function_secrets.load(project_id):
        raise ValueError("Key already exists in secrets")
    values = load(project_id)
    values[key] = value
    save(project_id, values)
    return values


def unset_value(project_id: str, key: str) -> dict[str, str]:
    validate_key(key)
    values = load(project_id)
    values.pop(key, None)
    save(project_id, values)
    return values


def write_env(project_id: str) -> Path:
    """Render the project's config as an env file. Only key names are ever reported by the CLI."""
    path = env_path(project_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    content = "".join(f"{key}={value}\n" for key, value in sorted(load(project_id).items()))
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    return path


def keys(project_id: str) -> list[str]:
    return sorted(load(project_id))


def describe(project_id: str) -> dict[str, Any]:
    return {"project": project_id, "keys": keys(project_id)}
