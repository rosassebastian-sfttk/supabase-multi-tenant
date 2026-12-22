"""Pure logic for Project Backups: archive, manifest, version/role/schema checks.

No database access. See docs/adr/0010 and docs/designs/export-restore.md.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import subprocess

FORMAT_VERSION = 1
MAGIC = b"SBBK"
_HEADER = struct.Struct(">4sB16sIII8s")
_MAC_LEN = 32
_SCRYPT = (2**15, 8, 1)  # ponytail: fixed cost; stored in header so it can be raised later

BACKUP_DIR = ".backups"

EXCLUDED_SCHEMAS = frozenset(
    {
        "auth", "cron", "pgmq", "queues", "storage", "realtime", "_realtime",
        "supabase_functions", "vault", "extensions", "graphql", "graphql_public",
        "pgsodium", "pgsodium_masks", "net", "pgbouncer", "_analytics",
    }
)

_ROLE_ALLOWED = re.compile(
    r"^(postgres|authenticator|anon|authenticated|service_role|viewer|editor|supabase_.*)$"
)

MANIFEST_KEYS = (
    "format_version", "postgres", "gotrue", "pgmq", "pg_cron",
    "extensions", "roles", "queues", "source_project",
)


class BackupError(Exception):
    """Fixed-message failure. Never carries database output."""


def _derive(passphrase: str, salt: bytes, n: int, r: int, p: int) -> tuple[bytes, bytes]:
    if not passphrase:
        raise BackupError("passphrase is required")
    key = hashlib.scrypt(passphrase.encode(), salt=salt, n=n, r=r, p=p, dklen=64, maxmem=2**28)
    return key[:32], key[32:]  # encryption key, MAC key


def _ctr(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = subprocess.run(
        ["openssl", "enc", "-aes-256-ctr", "-pbkdf2", "-iter", "1", "-md", "sha256",
         "-S", nonce.hex(), "-pass", "env:BACKUP_KEY"],
        input=data, capture_output=True, check=False,
        env={**os.environ, "BACKUP_KEY": enc_key.hex()},
    )
    if out.returncode != 0:
        raise BackupError("encryption tool failed")
    return out.stdout


def seal(passphrase: str, manifest: dict, sql: bytes) -> bytes:
    """Encrypt manifest + SQL into one authenticated archive."""
    check_manifest(manifest)
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(8)
    enc_key, mac_key = _derive(passphrase, salt, *_SCRYPT)
    m = json.dumps(manifest, sort_keys=True).encode()
    body = _ctr(enc_key, nonce, struct.pack(">I", len(m)) + m + sql)
    head = _HEADER.pack(MAGIC, FORMAT_VERSION, salt, *_SCRYPT, nonce)
    return head + body + hmac.new(mac_key, head + body, "sha256").digest()


def open_archive(passphrase: str, blob: bytes) -> tuple[dict, bytes]:
    """Check format version and MAC, and only then decrypt. Returns (manifest, sql)."""
    if len(blob) < _HEADER.size + _MAC_LEN:
        raise BackupError("backup file is truncated or not a backup")
    magic, version, salt, n, r, p, nonce = _HEADER.unpack_from(blob)
    if magic != MAGIC:
        raise BackupError("not a backup file")
    if version != FORMAT_VERSION:
        raise BackupError(f"unsupported backup format version {version}")
    if not (n in (2**14, 2**15, 2**16, 2**17) and r == 8 and p == 1):
        raise BackupError("unsupported key-derivation parameters")  # before any scrypt work
    enc_key, mac_key = _derive(passphrase, salt, n, r, p)
    head_body, mac = blob[:-_MAC_LEN], blob[-_MAC_LEN:]
    if not hmac.compare_digest(hmac.new(mac_key, head_body, "sha256").digest(), mac):
        raise BackupError("wrong passphrase, or the backup was changed or truncated")
    plain = _ctr(enc_key, nonce, head_body[_HEADER.size:])
    (mlen,) = struct.unpack_from(">I", plain)
    manifest = json.loads(plain[4:4 + mlen])
    check_manifest(manifest)
    return manifest, plain[4 + mlen:]


def check_manifest(manifest: dict) -> None:
    missing = [k for k in MANIFEST_KEYS if k not in manifest]
    if missing:
        raise BackupError(f"manifest is missing: {', '.join(missing)}")
    if manifest["format_version"] != FORMAT_VERSION:
        raise BackupError(f"unsupported backup format version {manifest['format_version']}")


def _parts(version: str) -> tuple[int, ...]:
    m = re.match(r"\d+(\.\d+)*", version.strip())
    if not m:
        raise BackupError(f"unreadable version {version!r}")
    return tuple(int(x) for x in m.group().split("."))


def version_mismatches(backup: dict, target: dict) -> list[str]:
    """Postgres: same major. GoTrue, pgmq, pg_cron: same major.minor. Patch may differ."""
    bad = []
    for name, depth in (("postgres", 1), ("gotrue", 2), ("pgmq", 2), ("pg_cron", 2)):
        a, b = _parts(backup[name]), _parts(target[name])
        if a[:depth] != b[:depth]:
            bad.append(f"{name}: backup {backup[name]}, target {target[name]}")
    return bad


def unknown_roles(referenced: list[str], existing: set[str]) -> list[str]:
    """Roles the Backup references that are neither universal nor present in the target."""
    return sorted(r for r in set(referenced) if not _ROLE_ALLOWED.match(r) and r not in existing)


def select_schemas(all_schemas: list[str]) -> list[str]:
    return sorted(
        s for s in all_schemas
        if s not in EXCLUDED_SCHEMAS and not s.startswith("pg_") and s != "information_schema"
    )
