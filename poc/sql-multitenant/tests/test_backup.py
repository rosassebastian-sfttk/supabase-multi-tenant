from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import backup
from backup import BackupError

MANIFEST = {
    "format_version": 1, "postgres": "17.6", "gotrue": "2.180.0", "pgmq": "1.5.1",
    "pg_cron": "1.6.4", "extensions": {"pgcrypto": "1.3"}, "roles": ["viewer"],
    "queues": ["jobs"], "source_project": "a",
}
SQL = b"create table t(x int);\ninsert into t values (1);\n" * 1000


def sealed():
    return backup.seal("correct horse", MANIFEST, SQL)


def test_roundtrip():
    manifest, sql = backup.open_archive("correct horse", sealed())
    assert manifest == MANIFEST and sql == SQL


def test_each_seal_differs():
    assert sealed() != sealed()


def test_wrong_passphrase_rejected():
    with pytest.raises(BackupError):
        backup.open_archive("wrong", sealed())


def test_empty_passphrase_refused():
    with pytest.raises(BackupError):
        backup.seal("", MANIFEST, SQL)


@pytest.mark.parametrize("pos", [0, 10, 21, 24, 28, 32, 40, 60, -40, -1])
def test_changed_byte_rejected(pos):
    blob = bytearray(sealed())
    blob[pos] ^= 1
    with pytest.raises(BackupError):
        backup.open_archive("correct horse", bytes(blob))


@pytest.mark.parametrize("cut", [1, 32, 500])
def test_truncated_rejected(cut):
    with pytest.raises(BackupError):
        backup.open_archive("correct horse", sealed()[:-cut])


def test_rejected_before_decrypting(monkeypatch):
    blob = bytearray(sealed())
    blob[-1] ^= 1
    monkeypatch.setattr(backup, "_ctr", lambda *a: pytest.fail("decrypted before MAC check"))
    with pytest.raises(BackupError):
        backup.open_archive("correct horse", bytes(blob))


def test_format_version_written_and_unknown_refused():
    blob = sealed()
    assert blob[4] == 1
    with pytest.raises(BackupError, match="version 2"):
        backup.open_archive("correct horse", blob[:4] + b"\x02" + blob[5:])
    with pytest.raises(BackupError):
        backup.seal("x", {**MANIFEST, "format_version": 2}, b"")


def test_manifest_requires_all_fields():
    with pytest.raises(BackupError, match="pgmq"):
        backup.seal("x", {k: v for k, v in MANIFEST.items() if k != "pgmq"}, b"")


def test_version_comparison():
    t = MANIFEST
    assert backup.version_mismatches(t, {**t, "postgres": "17.9", "gotrue": "2.180.7"}) == []
    assert len(backup.version_mismatches(t, {**t, "postgres": "18.0"})) == 1
    for name, other in (("gotrue", "2.181.0"), ("gotrue", "3.180.0"),
                        ("pgmq", "1.6.0"), ("pg_cron", "1.7.0")):
        assert backup.version_mismatches(t, {**t, name: other})[0].startswith(name)


def test_role_allow_list():
    refs = ["postgres", "supabase_admin", "authenticator", "anon", "authenticated",
            "service_role", "viewer", "editor", "reporting", "etl"]
    assert backup.unknown_roles(refs, set()) == ["etl", "reporting"]
    assert backup.unknown_roles(refs, {"etl"}) == ["reporting"]


def test_schema_selection():
    fake = ["public", "shop", "auth", "cron", "pgmq", "queues", "storage", "realtime",
            "_realtime", "supabase_functions", "vault", "extensions", "graphql",
            "graphql_public", "pgsodium", "net", "pgbouncer", "_analytics",
            "pg_catalog", "pg_toast", "information_schema"]
    assert backup.select_schemas(fake) == ["public", "shop"]


def test_backup_folder_is_git_ignored():
    git_root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT,
                              capture_output=True, text=True, check=True).stdout.strip()
    path = ROOT / backup.BACKUP_DIR / "project-a.backup"
    # no --no-index: must match a rule that really applies, and the dir name must be the rule
    r = subprocess.run(["git", "check-ignore", "-v", str(path)], cwd=git_root,
                       capture_output=True, text=True)
    assert r.returncode == 0 and ".backups" in r.stdout
