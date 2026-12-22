"""Automated tests for the per-project Edge Functions CLI.

Run with:  python3 -m unittest discover -s scripts/tests -v

These tests use a temporary state directory and replace Docker Compose, the render step, and the
in-container probe with fakes. They never print or read real secret values.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
os.environ.setdefault("POC_STACK", "full")

import function_catalog as catalog  # noqa: E402
import function_config as config  # noqa: E402
import functions as cli  # noqa: E402
import project_registry as registry  # noqa: E402

_real_probe = cli.probe_function


class FakeStack:
    """Stands in for Compose, render, and the in-container probe."""

    def __init__(self) -> None:
        self.recreated: list[str] = []
        self.fail_probe_for: set[tuple[str, int]] = set()

    def compose(self, *args: str, timeout: int = 60):
        if args[:1] == ("up",):
            self.recreated.append(args[-1])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:1] == ("exec",):
            return SimpleNamespace(returncode=0, stdout="200", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")



class FunctionsCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._patches = [
            mock.patch.object(registry, "STATE_DIR", root / ".projects"),
            mock.patch.object(registry, "SECRET_DIR", root / ".projects" / "secrets"),
            mock.patch.object(registry, "RUNTIME_DIR", root / ".projects" / "runtime"),
            mock.patch.object(registry, "CATALOG", root / ".projects" / "catalog.sqlite3"),
            mock.patch.object(catalog, "FUNCTIONS_DIR", root / ".projects" / "functions"),
            mock.patch.object(config, "CONFIG_DIR", root / ".projects" / "function-config"),
        ]
        for patch in self._patches:
            patch.start()
        self.stack = FakeStack()
        self._stack_patches = [
            mock.patch.object(cli, "compose", side_effect=self.stack.compose),
            mock.patch.object(cli, "render", return_value=None),
            mock.patch.object(cli, "probe_function", side_effect=self._probe),
            mock.patch.object(cli, "operator_lock", _no_lock),
        ]
        for patch in self._stack_patches:
            patch.start()
        self.sources = root / "src"
        self.sources.mkdir()
        registry.ensure_layout()
        self._register_auto_project("poc-a")
        self._register_auto_project("poc-b")
        catalog.ensure_schema()

    def tearDown(self) -> None:
        for patch in self._stack_patches + self._patches:
            patch.stop()
        self._tmp.cleanup()

    def _source(self, label: str) -> Path:
        folder = self.sources / label
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.ts").write_text(
            f'Deno.serve(() => new Response("{label}"));\n', encoding="utf-8"
        )
        return folder

    def _probe(self, project_id: str, name: str) -> None:
        # Fail only the (name, version) pairs listed in fail_probe_for, for the active version of the project.
        item = catalog.active_version(project_id, name)
        if item and (name, item["version"]) in self.stack.fail_probe_for:
            raise RuntimeError(f"Function {name} did not answer 2xx in {project_id} (status: 503)")

    def _active_version(self, project_id: str, name: str) -> int | None:
        item = catalog.active_version(project_id, name)
        return item["version"] if item else None

    def _run(self, fn, *args) -> str:
        buffer = StringIO()
        with redirect_stdout(buffer):
            fn(*args)
        return buffer.getvalue()

    # Same function name in A and B with different answers.

    def test_same_name_in_a_and_b_keeps_separate_versions(self) -> None:
        cli.publish("poc-a", "hello", self._source("a-v1"))
        cli.publish("poc-b", "hello", self._source("b-v1"))
        self.assertEqual(self._active_version("poc-a", "hello"), 1)
        self.assertEqual(self._active_version("poc-b", "hello"), 1)
        self.assertNotEqual(
            catalog.digest(catalog.version_dir("poc-a", "hello", 1)),
            catalog.digest(catalog.version_dir("poc-b", "hello", 1)),
        )

    def test_updating_a_does_not_change_b(self) -> None:
        cli.publish("poc-a", "hello", self._source("a-v1"))
        cli.publish("poc-b", "hello", self._source("b-v1"))
        b_before = catalog.digest(catalog.active_dir("poc-b", "hello"))
        cli.update("poc-a", "hello", self._source("a-v2"))
        self.assertEqual(self._active_version("poc-a", "hello"), 2)
        self.assertEqual(self._active_version("poc-b", "hello"), 1)
        self.assertEqual(catalog.digest(catalog.active_dir("poc-b", "hello")), b_before)

    def test_rollback_a_restores_previous_and_leaves_b(self) -> None:
        cli.publish("poc-a", "hello", self._source("a-v1"))
        cli.publish("poc-b", "hello", self._source("b-v1"))
        cli.update("poc-a", "hello", self._source("a-v2"))
        cli.rollback("poc-a", "hello")
        self.assertEqual(self._active_version("poc-a", "hello"), 1)
        self.assertEqual(self._active_version("poc-b", "hello"), 1)

    # Failed update keeps the working version.

    def test_failed_update_keeps_previous_active_version(self) -> None:
        cli.publish("poc-a", "hello", self._source("a-v1"))
        self.stack.fail_probe_for.add(("hello", 2))
        with self.assertRaises(RuntimeError):
            cli.update("poc-a", "hello", self._source("a-broken"))
        self.assertEqual(self._active_version("poc-a", "hello"), 1)
        states = {item["version"]: item["state"] for item in catalog.list_versions("poc-a", "hello")}
        self.assertEqual(states[2], "failed")

    def test_update_requires_existing_function(self) -> None:
        with self.assertRaises(ValueError):
            cli.update("poc-a", "missing", self._source("x"))

    # Automatically created project.

    def test_auto_created_project_publish_update_rollback(self) -> None:
        self._register_auto_project("poc-new")
        cli.publish("poc-new", "hello", self._source("new-v1"))
        cli.update("poc-new", "hello", self._source("new-v2"))
        cli.rollback("poc-new", "hello")
        self.assertEqual(self._active_version("poc-new", "hello"), 1)
        self.assertEqual(self._active_version("poc-a", "hello"), None)

    def _register_auto_project(self, project_id: str) -> None:
        import json
        import time

        with registry.connect() as database:
            next_port = 54400 + database.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
            database.execute(
                "INSERT INTO projects (id, name, host, studio_port, service_names, secret_ref, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id,
                    project_id,
                    f"{project_id}.localtest.me",
                    next_port,
                    json.dumps({"functions": f"functions_{project_id.replace('-', '_')}"}),
                    "test",
                    "ready",
                    int(time.time()),
                    int(time.time()),
                ),
            )

    # Name and source validation.

    def test_reserved_and_invalid_names_are_rejected(self) -> None:
        for name in ("main", "active", "Bad_Name", ""):
            with self.subTest(name=name), self.assertRaises(ValueError):
                cli.publish("poc-a", name, self._source("x"))

    def test_source_without_entrypoint_is_rejected(self) -> None:
        empty = self.sources / "empty"
        empty.mkdir()
        with self.assertRaises(ValueError):
            cli.publish("poc-a", "hello", empty)

    def test_unknown_project_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            cli.publish("poc-nope", "hello", self._source("x"))

    # JWT probe tokens: valid, from another project, and expired.

    def test_probe_tokens_have_expected_signature_and_expiry(self) -> None:
        import base64
        import hashlib
        import hmac
        import json
        import time

        def claims_and_check(token: str, secret: str) -> tuple[dict, bool]:
            header, payload, signature = token.split(".")
            signing_input = f"{header}.{payload}".encode()
            expected = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
            padded = payload + "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded))
            encoded = base64.urlsafe_b64encode(expected).rstrip(b"=").decode()
            return claims, hmac.compare_digest(encoded, signature)

        tokens = cli.probe_tokens("secret-a", "secret-b")
        now = int(time.time())

        claims, signed_by_a = claims_and_check(tokens["valid"], "secret-a")
        self.assertTrue(signed_by_a)
        self.assertGreater(claims["exp"], now)

        _, signed_by_a = claims_and_check(tokens["other_project"], "secret-a")
        self.assertFalse(signed_by_a)
        _, signed_by_b = claims_and_check(tokens["other_project"], "secret-b")
        self.assertTrue(signed_by_b)

        claims, signed_by_a = claims_and_check(tokens["expired"], "secret-a")
        self.assertTrue(signed_by_a)
        self.assertLess(claims["exp"], now)

    def test_verify_tokens_prints_only_status_codes(self) -> None:
        secrets = {"poc-a": "SECRET-A-VALUE", "poc-b": "SECRET-B-VALUE"}
        statuses = iter([200, 401, 401])
        seen_tokens: list[str] = []

        def fake_status(project_id, name, token, apikey, profile) -> int:
            seen_tokens.append(token)
            return next(statuses)

        with mock.patch.object(cli, "project_anon_key", return_value="private-key"), mock.patch.object(cli, "project_jwt_secret", side_effect=lambda pid: secrets[pid]), mock.patch.object(
            cli, "http_status", side_effect=fake_status
        ), mock.patch.object(cli, "load_env", return_value={"API_GW_PORT": "18000"}):
            output = self._run(cli.verify_tokens, "poc-a", "hello", "poc-b")

        self.assertIn("valid: HTTP 200 (ok)", output)
        self.assertIn("other_project: HTTP 401 (ok)", output)
        self.assertIn("expired: HTTP 401 (ok)", output)
        for value in [*secrets.values(), *seen_tokens]:
            self.assertNotIn(value, output)

    # Output never contains secrets.

    def test_list_prints_only_metadata(self) -> None:
        cli.publish("poc-a", "hello", self._source("a-v1"))
        output = self._run(cli.list_functions, "poc-a")
        self.assertIn("hello", output)
        self.assertNotIn("JWT_SECRET", output)
        self.assertNotIn("ANON_KEY", output)


    # Per-project configuration is isolated, validated, and never printed with its values.

    def test_config_is_rendered_only_for_its_own_project(self) -> None:
        with mock.patch.object(cli, "base_project_ids", return_value=["poc-a", "poc-b"]):
            self._run(cli.config_set, "poc-a", "GREETING", "hola-a")
        # render() is faked in this harness, so write the project's env file the same way render() does.
        config.write_env("poc-a")
        env_a = config.env_path("poc-a").read_text(encoding="utf-8")
        self.assertIn("GREETING=hola-a", env_a)
        self.assertFalse(config.env_path("poc-b").exists())
        self.assertEqual(config.keys("poc-b"), [])
        self.assertEqual(self.stack.recreated, [cli.functions_service("poc-a")])

    def test_config_values_are_hidden_from_output(self) -> None:
        with mock.patch.object(cli, "base_project_ids", return_value=["poc-a"]):
            output = self._run(cli.config_set, "poc-a", "GREETING", "SENTINEL-VALUE-123")
        self.assertNotIn("SENTINEL-VALUE-123", output)
        listed = self._run(cli.config_list, "poc-a")
        self.assertIn("GREETING", listed)
        self.assertNotIn("SENTINEL-VALUE-123", listed)

    def test_reserved_and_unsafe_config_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            config.set_value("poc-a", "JWT_SECRET", "x" * 20)
        with self.assertRaises(ValueError):
            config.set_value("poc-a", "lower", "x")
        with self.assertRaises(ValueError):
            config.set_value("poc-a", "GREETING", 'bad"quote')

    def test_unset_removes_the_key(self) -> None:
        config.set_value("poc-a", "GREETING", "hola")
        with mock.patch.object(cli, "operator_lock", _no_lock):
            self._run(cli.config_unset, "poc-a", "GREETING")
        self.assertEqual(config.keys("poc-a"), [])

    def test_compose_error_with_secret_is_redacted_before_printing(self) -> None:
        import contextlib

        secret = "LEAKED-DB-PASSWORD-99"
        failing = SimpleNamespace(returncode=1, stdout="", stderr=f"postgres://postgres:{secret}@db")
        stderr = StringIO()
        with mock.patch.object(cli, "secret_values", return_value=[secret]), mock.patch.object(
            cli, "compose", return_value=failing
        ), mock.patch.object(cli, "base_project_ids", return_value=["poc-a"]), mock.patch.object(
            sys, "argv", ["functions.py", "config", "set", "--project", "poc-a", "--key", "GREETING"]
        ), mock.patch.object(sys, "stdin", StringIO("hola\n")), contextlib.redirect_stderr(stderr):
            code = cli.main()
        self.assertEqual(code, 1)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertIn("runtime recovery failed", stderr.getvalue())

    def test_partial_copy_can_be_retried(self):
        source = self._source("partial")
        def fail_copy(source, target, **kwargs):
            (target / "index.ts").write_text("partial")
            raise OSError("copy interrupted")
        with mock.patch.object(cli.shutil, "copytree", side_effect=fail_copy):
            with self.assertRaises(OSError):
                cli.publish("poc-a", "partial", source)
        self.assertFalse(catalog.version_dir("poc-a", "partial", 1).exists())
        self.assertEqual(cli.publish("poc-a", "partial", source), 1)

    def test_unregistered_version_is_recovered(self):
        target = catalog.version_dir("poc-a", "orphan", 1)
        target.mkdir(parents=True)
        (target / "index.ts").write_text("incomplete")
        self.assertEqual(cli.publish("poc-a", "orphan", self._source("fresh")), 1)

    def test_failed_config_restores_and_checks_all_functions(self):
        for name in ("alpha", "beta"):
            cli.publish("poc-a", name, self._source(name))
        cli.config_set("poc-a", "GREETING", "before")
        self.stack.fail_probe_for.add(("beta", 1))
        with self.assertRaisesRegex(RuntimeError, "runtime recovery failed"):
            cli.config_set("poc-a", "GREETING", "rejected")
        self.assertEqual(config.load("poc-a")["GREETING"], "before")
        self.stack.fail_probe_for.clear()
        seen = []
        def reject_new(pid, name):
            seen.append((name, config.load(pid)["GREETING"]))
            if name == "beta" and config.load(pid)["GREETING"] == "rejected":
                raise RuntimeError("bad setting")
        with mock.patch.object(cli, "probe_function", side_effect=reject_new):
            with self.assertRaisesRegex(RuntimeError, "bad setting"):
                cli.config_set("poc-a", "GREETING", "rejected")
        self.assertEqual(seen, [("alpha", "rejected"), ("beta", "rejected"),
                                ("alpha", "before"), ("beta", "before")])
        self.assertEqual(config.load("poc-a")["GREETING"], "before")

    def test_probe_profile_is_versioned_and_restored(self):
        profile = {"method": "POST", "auth": "authenticated", "body": '{"x":1}'}
        cli.publish("poc-a", "post-only", self._source("one"), profile)
        cli.update("poc-a", "post-only", self._source("two"), {"method": "GET", "auth": "anon", "body": ""})
        cli.rollback("poc-a", "post-only")
        self.assertEqual(catalog.load_probe("poc-a", "post-only"), profile)
        with self.assertRaises(ValueError):
            cli.validate_profile({"method": "BAD", "auth": "anon", "body": ""})

    def test_secrets_isolated_and_restored(self):
        import function_secrets as secrets
        with mock.patch.object(secrets, "SECRET_DIR", registry.STATE_DIR / "function-secrets"):
            cli.change_settings("poc-a", "API_TOKEN", "secret-a", secret=True)
            cli.change_settings("poc-b", "API_TOKEN", "secret-b", secret=True)
            self.assertEqual(secrets.load("poc-b")["API_TOKEN"], "secret-b")
            with self.assertRaises(ValueError):
                config.set_value("poc-a", "API_TOKEN", "public")
            for key in ("JWT_SECRET", "SUPABASE_URL", "DENO_DIR", "PATH"):
                with self.assertRaises(ValueError):
                    secrets.set_value("poc-a", key, "value")
            def reject(pid):
                if secrets.load(pid).get("API_TOKEN") == "bad":
                    raise RuntimeError("rejected")
            with mock.patch.object(cli, "apply_config", side_effect=reject):
                with self.assertRaisesRegex(RuntimeError, "rejected"):
                    cli.change_settings("poc-a", "API_TOKEN", "bad", secret=True)
            self.assertEqual(secrets.load("poc-a")["API_TOKEN"], "secret-a")
            self.assertEqual(secrets.path("poc-a").stat().st_mode & 0o777, 0o600)

    def test_probe_rejects_non_success_and_sends_configured_request(self):
        cli.publish("poc-a", "post", self._source("post"),
                    {"method": "POST", "auth": "authenticated", "body": '{"x":1}'})
        with mock.patch.object(cli, "project_jwt_secret", return_value="test-signing-secret"), mock.patch.object(
            cli.subprocess, "run"
        ) as run:
            for status in (b"405", b"503", b"302"):
                run.return_value = SimpleNamespace(returncode=0, stdout=status)
                with self.assertRaises(RuntimeError):
                    # The setup patches probe_function, so call the original through its saved patch.
                    _real_probe("poc-a", "post")
                request = run.call_args.kwargs["input"]
                self.assertTrue(request.startswith(b"POST /post HTTP/1.0"))
                self.assertTrue(request.endswith(b'{"x":1}'))
                self.assertNotIn(b"test-signing-secret", request)
            run.return_value = SimpleNamespace(returncode=0, stdout=b"200")
            _real_probe("poc-a", "post")

    def test_redact_removes_known_secret_values(self) -> None:
        with mock.patch.object(cli, "secret_values", return_value=["TOPSECRET-VALUE"]):
            self.assertEqual(cli.redact("boom TOPSECRET-VALUE end"), "boom [redacted] end")


def _no_lock():
    from contextlib import nullcontext

    return nullcontext()



if __name__ == "__main__":
    unittest.main()
