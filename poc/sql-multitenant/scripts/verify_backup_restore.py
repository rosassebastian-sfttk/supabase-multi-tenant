#!/usr/bin/env python3
"""Prove export and restore end to end: Project A -> a new Catalog Project.

Creates a Catalog Project with a unique id each run and leaves it in place (no command removes a
Project). Set BACKUP_E2E_TARGET to an empty, ready Catalog Project to skip creation (each target can be
restored into once). Test data added to A is removed at the end. Needs the full stack running.
"""

from __future__ import annotations

import json
import os
import secrets
import shlex
import stat
import subprocess
import sys
import urllib.error
import urllib.request

os.environ["POC_STACK"] = "full"

import backup
import backup_export
from backup_export import Source, _psql, _run, resolve_source, write_private
from common import PROJECT_DIR, load_env
from prepare_test_fixtures import non_empty
from project_registry import get_project, load_secret

PASSPHRASE = secrets.token_urlsafe(24)
RUN = secrets.token_hex(3)
EXISTING_TARGET = os.environ.get("BACKUP_E2E_TARGET")  # an empty, ready Catalog Project; skips slow creation
TARGET_ID = EXISTING_TARGET or f"restore-{RUN}"
QUEUE = f"e2e_{RUN}"
CRON_NAME = f"e2e-{RUN}"
PASSWORD = f"{secrets.token_urlsafe(18)}Aa1!"
OUT = PROJECT_DIR / backup.BACKUP_DIR / f"e2e-{RUN}.backup"
LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"PASS: {message}")


def sql(source: Source, text: str) -> str:
    return _run("e2e sql", _psql(source), text).decode().strip()


def cli(*args: str, passphrase: str | None = PASSPHRASE) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if k not in (backup_export.PASSPHRASE_ENV, backup_export.PASSPHRASE_FILE_ENV)}
    if passphrase:
        env[backup_export.PASSPHRASE_ENV] = passphrase
    result = subprocess.run(
        [sys.executable, "scripts/projects.py", *args], cwd=PROJECT_DIR, env=env,
        capture_output=True, text=True, timeout=1500, check=False,
    )
    return result.returncode, result.stdout + result.stderr


def http(url: str, key: str, token: str | None = None, body: dict | None = None, method: str | None = None):
    headers = {"apikey": key, "Content-Type": "application/json", "Prefer": "return=representation"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None, headers=headers,
        method=method or ("POST" if body is not None else "GET"),
    )
    try:
        with LOCAL_HTTP.open(request, timeout=20) as response:
            return response.status, json.loads(response.read() or "null")
    except urllib.error.HTTPError as error:
        return error.code, None


def fingerprint(source: Source) -> str:
    return sql(source, """SELECT md5(concat_ws('|',
      (SELECT string_agg(id::text || encrypted_password || role, ',' ORDER BY id) FROM auth.users),
      (SELECT string_agg(t::text, ',' ORDER BY id) FROM public.tenant_owned_records t),
      (SELECT string_agg(jobname || schedule || active, ',' ORDER BY jobid) FROM cron.job),
      (SELECT string_agg(queue_name, ',' ORDER BY queue_name) FROM pgmq.meta)));""")


def sign_in(base: str, key: str, email: str) -> str:
    status, body = http(f"{base}/auth/v1/token?grant_type=password", key, body={"email": email, "password": PASSWORD})
    check(status == 200 and body and body.get("access_token"), f"{email} logged in with the original password")
    return body["access_token"]


def tampered(blob: bytes, offset: int) -> bytes:
    changed = bytearray(blob)
    changed[offset] ^= 1
    return bytes(changed)


def resealed(name: str, change) -> str:
    manifest, stream = backup.open_archive(PASSPHRASE, OUT.read_bytes())
    manifest, stream = change(manifest, stream)
    path = PROJECT_DIR / backup.BACKUP_DIR / f"e2e-{RUN}-{name}.backup"
    write_private(path, backup.seal(PASSPHRASE, manifest, stream))
    return str(path)


def expect_refusal(label: str, text: str, *args: str, passphrase: str | None = PASSPHRASE) -> None:
    code, output = cli(*args, passphrase=passphrase)
    check(code == 1 and text in output, f"refused: {label} (exit {code}: {output.strip()[:300]})" if (code, text in output) != (1, True) else f"refused: {label}")


def main() -> int:
    env = load_env()
    port = env.get("API_GW_PORT", "18000")
    a, b = resolve_source("poc-a"), resolve_source("poc-b")
    base_a, key_a = f"http://poc-a.localhost:{port}", env["TENANT_A_ANON_KEY"]
    editor_email, viewer_email = f"editor-{RUN}@example.test", f"viewer-{RUN}@example.test"
    user_ids: list[str] = []
    try:
        # -- Setup in A: two Users, a Cron job, pending and archived messages.
        for email in (editor_email, viewer_email):
            status, body = http(f"{base_a}/auth/v1/signup", key_a, body={"email": email, "password": PASSWORD})
            check(status == 200 and body, f"signed up {email} in Project A")
            user_ids.append((body.get("user") or body)["id"])
        editor_id = user_ids[0]
        sql(a, f"UPDATE auth.users SET role = 'editor' WHERE id = '{editor_id}';")
        sql(a, f"INSERT INTO public.tenant_owned_records (owner_id, project_id, payload) VALUES ('{editor_id}', 'poc-a', 'e2e-{RUN}');")
        sql(a, f"SELECT cron.schedule('{CRON_NAME}', '0 3 * * *', 'SELECT 1');")
        sql(a, f"SELECT pgmq.create('{QUEUE}'); SELECT pgmq.send('{QUEUE}', '{{\"n\":1}}'); SELECT pgmq.send('{QUEUE}', '{{\"n\":2}}');"
               f"SELECT pgmq.send('{QUEUE}', '{{\"n\":3}}'); SELECT pgmq.archive('{QUEUE}', 1);")
        source_pending = sql(a, f"SELECT string_agg(msg_id::text, ',' ORDER BY msg_id) FROM pgmq.\"q_{QUEUE}\";")
        source_archived = sql(a, f"SELECT string_agg(msg_id::text, ',' ORDER BY msg_id) FROM pgmq.\"a_{QUEUE}\";")
        source_token = sign_in(base_a, key_a, editor_email)
        before = (fingerprint(a), fingerprint(b))

        # -- Export refusals, then the real export.
        code, output = cli("export", "--id", "poc-a", "--out", "/tmp/e2e-not-ignored.backup")
        check(code == 1 and "not ignored by Git" in output, "export refused a path Git does not ignore")
        code, output = cli("export", "--id", "poc-a", "--out", str(OUT), passphrase=None)
        check(code == 1 and "never written in the clear" in output and not OUT.exists(), "export refused without a passphrase")
        code, output = cli("export", "--id", "poc-a", "--out", str(OUT))
        check(code == 0 and OUT.is_file(), "exported Project A")

        # -- The archive: encrypted, 0600, Git-ignored.
        raw = OUT.read_bytes()
        check(stat.S_IMODE(OUT.stat().st_mode) == 0o600, "archive mode is 0600")
        check(editor_email.encode() not in raw and b"tenant_owned_records" not in raw, "archive is encrypted")
        ignored = subprocess.run(["git", "check-ignore", "-q", "--", str(OUT)], cwd=PROJECT_DIR).returncode == 0
        check(ignored, "git check-ignore matches the archive")

        # -- A new Catalog Project starts empty.
        if EXISTING_TARGET:
            check(get_project(TARGET_ID) and get_project(TARGET_ID)["state"] == "ready", f"using existing Catalog Project {TARGET_ID}")
        else:
            code, output = cli("create", "--id", TARGET_ID, "--name", f"Restore check {RUN}")
            check(code == 0, f"created Catalog Project {TARGET_ID}")
        target_project = get_project(TARGET_ID)
        target = Source(TARGET_ID, target_project["service_names"]["postgres"], "postgres")
        check(not non_empty(target.service), f"{TARGET_ID} is empty before Restore")

        # -- Refusals through the command; each leaves the target empty.
        restore = ("restore", "--id", TARGET_ID, "--from")
        expect_refusal("wrong passphrase", "wrong passphrase", *restore, str(OUT), passphrase="not-the-passphrase")
        path = PROJECT_DIR / backup.BACKUP_DIR / f"e2e-{RUN}-changed.backup"
        write_private(path, tampered(raw, len(raw) // 2))
        expect_refusal("changed archive", "changed or truncated", *restore, str(path))
        path = PROJECT_DIR / backup.BACKUP_DIR / f"e2e-{RUN}-v9.backup"
        write_private(path, tampered(raw, 4))
        expect_refusal("unknown format version", "format version", *restore, str(path))
        expect_refusal("Base Project target", "Base Project", "restore", "--id", "poc-b", "--from", str(OUT))
        expect_refusal("version mismatch", "version mismatch", *restore,
                       resealed("version", lambda m, s: ({**m, "pg_cron": "0.0.1"}, s)))
        expect_refusal("missing role", "missing role", *restore,
                       resealed("role", lambda m, s: ({**m, "roles": [*m["roles"], "e2e_no_such_role"]}, s)))
        expect_refusal("source Project", "source Project", *restore,
                       resealed("source", lambda m, s: ({**m, "source_project": TARGET_ID}, s)))
        check(not non_empty(target.service), "every refusal left the target empty")

        # -- A references its own login role, which the target lacks: Restore names it, the operator creates it.
        code, output = cli(*restore, str(OUT))
        named = output.partition("missing role in the target: ")[2].strip().split(", ")
        check(code == 1 and named != [""], f"Restore named the missing roles: {', '.join(named)}")
        for role in named:
            check(role.replace("_", "").isalnum(), f"role name {role} is safe to create")
            sql(target, f'CREATE ROLE "{role}" NOLOGIN;')
        check(not non_empty(target.service), "creating the roles left the target empty")

        # -- Forced failure after the data loaded: rollback, then a retry succeeds.
        expect_refusal("load forced to fail halfway", "restore failed at load", *restore,
                       resealed("fail", lambda m, s: (m, s + b"\nSELECT 1/0;\n")))
        check(not non_empty(target.service), "the failed load left the target empty")
        code, output = cli(*restore, str(OUT))
        check(code == 0 and "PASS: restored" in output, "second Restore succeeded")
        activation = [line.split("run: ", 1)[1] for line in output.splitlines() if "To activate it, run: " in line]
        check(len(activation) >= 1, "activation command printed for each Cron job")
        check(bool(get_project(TARGET_ID)["restored_at"]), "the catalog records that the Project was restored")
        expect_refusal("non-empty target", "target is not empty", *restore, str(OUT))

        check(sql(target, "SELECT count(*) FROM auth.sessions;") == "0", "auth.sessions is empty")
        check(sql(target, "SELECT count(*) FROM auth.refresh_tokens;") == "0", "auth.refresh_tokens is empty")

        # -- Users, permissions, RLS.
        base_t = f"http://{target_project['host']}:{port}"
        key_t = load_secret(target_project)[f"TENANT_{TARGET_ID.replace('-', '_').upper()}_ANON_KEY"]
        editor, viewer = sign_in(base_t, key_t, editor_email), sign_in(base_t, key_t, viewer_email)
        records = f"{base_t}/rest/v1/tenant_owned_records"
        status, rows = http(records + "?select=payload", key_t, editor)
        check(status == 200 and [r["payload"] for r in rows] == [f"e2e-{RUN}"], "editor reads its own restored row")
        status, _ = http(records, key_t, editor, {"owner_id": editor_id, "project_id": TARGET_ID, "payload": "new"})
        check(status == 201, "editor writes")
        status, rows = http(records + "?select=payload", key_t, viewer)
        check(status == 200 and rows == [], "viewer reads, and RLS hides the editor's rows")
        status, _ = http(records, key_t, viewer, {"owner_id": user_ids[1], "project_id": TARGET_ID, "payload": "no"})
        check(status in (401, 403), "viewer cannot write")
        status, _ = http(records + "?select=payload", key_t, source_token)
        check(status in (401, 403), "a token from the source Project is rejected")

        job = sql(target, f"SELECT schedule || '|' || command || '|' || active FROM cron.job WHERE jobname = '{CRON_NAME}';")
        check(job == "0 3 * * *|SELECT 1|false", "Cron job restored with active = false")
        for command in activation:
            subprocess.run(shlex.split(command), cwd=PROJECT_DIR, capture_output=True, check=True, timeout=60)
        check(sql(target, f"SELECT active FROM cron.job WHERE jobname = '{CRON_NAME}';") == "t", "the printed command activates the job")

        check(sql(target, f"SELECT string_agg(msg_id::text, ',' ORDER BY msg_id) FROM pgmq.\"q_{QUEUE}\";") == source_pending, "pending messages keep their ids")
        check(sql(target, f"SELECT string_agg(msg_id::text, ',' ORDER BY msg_id) FROM pgmq.\"a_{QUEUE}\";") == source_archived, "archived messages keep their ids")
        new_id = int(sql(target, f"SELECT pgmq.send('{QUEUE}', '{{}}');"))
        check(new_id > max(int(i) for i in (source_pending + "," + source_archived).split(",")), "a new message gets a larger id")

        check((fingerprint(a), fingerprint(b)) == before, "fingerprints of A and B are unchanged")
    finally:
        cleanup = [f"SELECT cron.unschedule('{CRON_NAME}') WHERE EXISTS (SELECT 1 FROM cron.job WHERE jobname = '{CRON_NAME}');",
                   f"SELECT pgmq.drop_queue('{QUEUE}') WHERE EXISTS (SELECT 1 FROM pgmq.meta WHERE queue_name = '{QUEUE}');"]
        if user_ids:
            ids = ", ".join(f"'{i}'" for i in user_ids)
            cleanup += [f"DELETE FROM public.tenant_owned_records WHERE owner_id IN ({ids});", f"DELETE FROM auth.users WHERE id IN ({ids});"]
        try:
            sql(a, "\n".join(cleanup))
        except Exception as error:  # noqa: BLE001 - report, keep the original failure
            print(f"WARN: could not remove the test data from Project A: {error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        raise SystemExit(1)
