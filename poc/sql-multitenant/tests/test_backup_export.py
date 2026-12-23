from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import backup_export as export
from backup import BackupError


def test_passphrase_from_env_or_file_never_empty(tmp_path):
    assert export.read_passphrase({"BACKUP_PASSPHRASE": "pw"}) == "pw"
    secret = tmp_path / "pw"
    secret.write_text("from file\n")
    assert export.read_passphrase({"BACKUP_PASSPHRASE_FILE": str(secret)}) == "from file"
    secret.write_text("\n")
    for env in ({}, {"BACKUP_PASSPHRASE": ""}, {"BACKUP_PASSPHRASE_FILE": str(secret)},
                {"BACKUP_PASSPHRASE_FILE": str(tmp_path / "missing")}):
        with pytest.raises(BackupError):
            export.read_passphrase(env)


def test_versions():
    assert export.postgres_version("170006") == "17.6"
    assert export.gotrue_version("ghcr.io/supabase/gotrue:v2.180.0") == "2.180.0"
    assert export.gotrue_version("localhost:5000/gotrue:2.1.0@sha256:ab") == "2.1.0"
    for bad in ("gotrue", "gotrue:latest"):
        with pytest.raises(BackupError):
            export.gotrue_version(bad)


def test_storage_dependent_tables_are_skipped_transitively():
    fks = [
        ["public.members", "storage", "buckets"],  # points into an omitted schema
        ["public.member_notes", "public", "members"],  # points at a skipped table
        ["public.records", "auth", "users"],  # auth is loaded first: kept
        ["public.items", "public", "records"],
    ]
    assert export.storage_dependent(fks, {"public"}) == ["public.member_notes", "public.members"]


def test_output_path_must_be_git_ignored(tmp_path):
    export.check_output_path(ROOT / ".backups" / "a.backup")
    with pytest.raises(BackupError, match="not ignored"):
        export.check_output_path(ROOT / "scripts" / "a.backup")
    with pytest.raises(BackupError):
        export.check_output_path(tmp_path / "outside-repo.backup")


def test_write_private_modes_and_no_overwrite(tmp_path):
    target = tmp_path / "new" / "a.backup"
    export.write_private(target, b"data")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    with pytest.raises(BackupError, match="overwrite"):
        export.write_private(target, b"other")
    assert target.read_bytes() == b"data"


def test_queue_names_are_validated():
    with pytest.raises(BackupError):
        export.queue_sql("x'; drop table y; --")
    with pytest.raises(BackupError):
        export.queue_sql("jobs\n")  # `$` would let a trailing newline through
    assert 'pgmq."q_Jobs"' in export.queue_sql("Jobs")


def test_unknown_project_is_refused():
    with pytest.raises(BackupError, match="unknown Project"):
        export.resolve_source("no-such-project-xyz")


def test_dump_fits_a_fresh_project_without_touching_data():
    dump = (b"-- x\nCREATE SCHEMA public;\nCREATE FUNCTION public.f() RETURNS int AS $$ select 1 $$;\n"
            b"COPY t FROM stdin;\nCREATE SCHEMA public;\nCREATE FUNCTION y\n\\.\n")
    out = export.fit_fresh_project(dump)
    assert b"CREATE SCHEMA IF NOT EXISTS public;\nCREATE OR REPLACE FUNCTION public.f()" in out
    assert out.endswith(b"COPY t FROM stdin;\nCREATE SCHEMA public;\nCREATE FUNCTION y\n\\.\n")
    assert export.fit_fresh_project(b"CREATE TABLE a ();\n") == b"CREATE TABLE a ();\n"
