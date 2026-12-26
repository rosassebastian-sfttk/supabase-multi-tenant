from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import backup
import backup_restore as restore
from backup import BackupError

MANIFEST = {
    "format_version": 1, "postgres": "17.6", "gotrue": "2.180.0", "pgmq": "1.5.1",
    "pg_cron": "1.6.4", "extensions": {}, "roles": ["viewer", "editor", "custom_role"],
    "queues": [], "source_project": "poc-a",
}
TARGET = {"postgres": "17.6", "gotrue": "2.180.0", "pgmq": "1.5.1", "pg_cron": "1.6.4"}


@pytest.fixture
def backup_file(tmp_path):
    path = tmp_path / "a.backup"
    path.write_bytes(backup.seal("pw", MANIFEST, b"select 1;\n"))
    return path


@pytest.fixture
def target(monkeypatch):
    """A ready Catalog Project `new-c` whose database reports the given facts."""
    state = {"project": {"id": "new-c", "state": "ready", "service_names": {"postgres": "postgres-new-c"}},
             "facts": {**TARGET, "roles": ["viewer", "editor", "custom_role"]}, "empty": [], "ran": [], "marked": []}
    monkeypatch.setattr(restore, "get_project", lambda pid: state["project"] if pid == "new-c" else None)
    monkeypatch.setattr(restore, "target_facts", lambda source: state["facts"])
    monkeypatch.setattr(restore, "non_empty", lambda service: state["empty"])
    monkeypatch.setattr(restore, "load", lambda source, sql: state["ran"].append(sql))
    monkeypatch.setattr(restore, "cron_jobs", lambda source: [])
    monkeypatch.setattr(restore, "update_project", lambda pid, **changes: state["marked"].append((pid, changes)))
    return state


def test_restore_loads_guard_first_then_stream_then_schema_reload(backup_file, target):
    restore.restore_project("new-c", backup_file, "pw")
    (sql,) = target["ran"]
    assert sql.index("target is not empty") < sql.index("select 1;") < sql.index("NOTIFY pgrst")


def test_changed_archive_or_wrong_passphrase_refused_before_anything(backup_file, target, monkeypatch):
    monkeypatch.setattr(restore, "get_project", lambda pid: pytest.fail("touched the target"))
    with pytest.raises(BackupError, match="wrong passphrase"):
        restore.restore_project("new-c", backup_file, "other")
    blob = bytearray(backup_file.read_bytes())
    blob[-5] ^= 1
    backup_file.write_bytes(bytes(blob))
    with pytest.raises(BackupError, match="changed or truncated"):
        restore.restore_project("new-c", backup_file, "pw")


def test_unknown_format_version_refused(tmp_path, target):
    blob = bytearray(backup.seal("pw", MANIFEST, b"x"))
    blob[4] = 9
    path = tmp_path / "v9.backup"
    path.write_bytes(bytes(blob))
    with pytest.raises(BackupError, match="format version 9"):
        restore.restore_project("new-c", path, "pw")
    assert not target["ran"]


@pytest.mark.parametrize("target_id, message", [
    ("poc-a", "Base Project"),
    ("poc-b", "Base Project"),
    ("no-such", "unknown Project"),
])
def test_target_must_be_a_catalog_project(backup_file, target, target_id, message):
    with pytest.raises(BackupError, match=message):
        restore.restore_project(target_id, backup_file, "pw")
    assert not target["ran"]


def test_target_must_be_ready(backup_file, target):
    target["project"]["state"] = "provisioning"
    with pytest.raises(BackupError, match="not ready"):
        restore.restore_project("new-c", backup_file, "pw")


def test_source_project_refused(tmp_path, target):
    path = tmp_path / "s.backup"
    path.write_bytes(backup.seal("pw", {**MANIFEST, "source_project": "new-c"}, b"x"))
    with pytest.raises(BackupError, match="source Project"):
        restore.restore_project("new-c", path, "pw")


@pytest.mark.parametrize("name, value", [("postgres", "16.4"), ("gotrue", "2.181.0"), ("pgmq", "1.6.0"), ("pg_cron", "1.5.0")])
def test_version_mismatch_refused_naming_component(backup_file, target, name, value):
    target["facts"][name] = value
    with pytest.raises(BackupError, match=f"version mismatch.*{name}"):
        restore.restore_project("new-c", backup_file, "pw")
    assert not target["ran"]


def test_missing_role_is_named(backup_file, target):
    target["facts"]["roles"] = ["viewer", "editor"]
    with pytest.raises(BackupError, match="missing role.*custom_role"):
        restore.restore_project("new-c", backup_file, "pw")
    assert not target["ran"]


def test_non_empty_target_refused_and_nothing_loaded(backup_file, target):
    target["empty"] = ["public.items|3", "auth.users|1"]
    with pytest.raises(BackupError, match="not empty.*public.items.*auth.users") as error:
        restore.restore_project("new-c", backup_file, "pw")
    assert "|3" not in str(error.value)  # names, never counts or data
    assert not target["ran"]


def test_activation_commands_printed_for_each_job(backup_file, target, monkeypatch):
    monkeypatch.setattr(restore, "cron_jobs", lambda source: [(4, "nightly"), (5, None)])
    commands = restore.restore_project("new-c", backup_file, "pw")
    assert len(commands) == 2
    assert "cron.alter_job(4, active := true)" in commands[0] and "postgres-new-c" in commands[0]
    assert "cron.alter_job(5, active := true)" in commands[1]


def test_load_failure_prints_fixed_message_without_database_output(monkeypatch):
    class Done:
        returncode, stdout, stderr = 3, b"", b"password hash $2a$10$secret"

    monkeypatch.setattr(restore.subprocess, "run", lambda *a, **k: Done())
    with pytest.raises(BackupError) as error:
        restore.load(restore.Source("new-c", "postgres-new-c", "postgres"), "select 1;")
    assert str(error.value) == "restore failed at load (exit code 3); the target is unchanged"


def test_missing_backup_file_is_a_fixed_refusal(tmp_path, target):
    with pytest.raises(BackupError, match="cannot read the backup file"):
        restore.restore_project("new-c", tmp_path / "nope.backup", "pw")


def test_successful_restore_marks_the_project_restored(backup_file, target):
    restore.restore_project("new-c", backup_file, "pw")
    ((pid, changes),) = target["marked"]
    assert pid == "new-c" and changes["restored_at"] > 0


def test_failed_restore_does_not_mark_the_project(backup_file, target, monkeypatch):
    def fail(source, sql):
        raise BackupError("restore failed at load")

    monkeypatch.setattr(restore, "load", fail)
    with pytest.raises(BackupError):
        restore.restore_project("new-c", backup_file, "pw")
    assert not target["marked"]
