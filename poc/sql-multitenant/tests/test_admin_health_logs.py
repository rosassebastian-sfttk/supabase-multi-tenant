"""Regression tests for project health and log isolation."""
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import admin_health_logs as h


def test_dedicated_and_shared_failures_are_scoped():
    def services(pid, **kwargs):
        return [{"name": "auth-" + pid, "component": "auth", "shared": False},
                {"name": "storage", "component": "storage", "shared": True}]
    statuses = {name: {"state": "running", "health": "", "status": "Up"}
                for name in ("auth-a", "auth-b", "storage")}
    with patch.object(h, "project_services", side_effect=services), patch.object(
        h, "container_status", return_value=statuses
    ), patch.object(h, "service_responds", side_effect=lambda name, component: name != "auth-a"):
        assert not h.project_health("a")["healthy"]
        assert h.project_health("b")["healthy"]
        statuses["storage"]["state"] = "exited"
        for pid in ("a", "b"):
            result = h.project_health(pid)
            assert not result["healthy"]
            assert result["services"][1]["shared"]


def test_probe_timeout_and_unknown_component_fail_closed():
    with patch.object(h, "_run_compose", side_effect=subprocess.TimeoutExpired("docker", 5)):
        assert not h.service_responds("auth-poc-c", "auth")
        assert not h.service_responds("unknown", "unknown")


def test_catalog_names_and_shared_logs():
    with patch.object(h, "list_projects", return_value=[]), patch.object(
        h, "_bounded_logs", return_value="other project"
    ) as read:
        result = h.service_logs("storage", project_id="poc-a")
        assert result["lines"] == []
        read.assert_not_called()
        try:
            h.service_logs("auth-b", project_id="poc-a")
        except ValueError:
            pass
        else:
            raise AssertionError("Cross-project service accepted")


def test_redacts_credentials_and_function_secrets():
    with patch.object(h, "all_secret_values", return_value=["known-value"]), patch.object(
        h, "base_tenant_configs", return_value=[{"id": "poc-a"}]
    ), patch.object(h, "list_projects", return_value=[]), patch.object(
        h.function_secrets, "load", return_value={"CUSTOM": "function-value"}
    ):
        output = h._redact_patterns('known-value\nfunction-value\n{"password":"fake"}\nCookie: a=one; b=two')
        for value in ("known-value", "function-value", "fake", "one", "two"):
            assert value not in output


def test_verify_quiet_preserves_status_and_private_output(tmp_path):
    script = (Path(__file__).resolve().parents[1] / "scripts/full-stack.sh").read_text()
    block = script.split("  verify-quiet)\n", 1)[1].split("    ;;", 1)[0]
    for code in (0, 7):
        root = tmp_path / str(code)
        root.mkdir()
        child = root / "child"
        child.write_text(f"#!/bin/sh\necho synthetic-private-output\nexit {code}\n")
        child.chmod(0o700)
        wrapper = 'set -eu\nPROJECT_DIR="$PWD"\nrequire_env() { :; }\ncheck_prerequisites() { :; }\n' + block
        result = subprocess.run(["sh", "-c", wrapper, str(child)], cwd=root, capture_output=True, text=True)
        assert result.returncode == code
        files = list((root / ".projects").glob("verify.*"))
        assert len(files) == 1
        assert files[0].stat().st_mode & 0o777 == 0o600
        assert "synthetic-private-output" in files[0].read_text()
        assert "synthetic-private-output" not in result.stdout + result.stderr


def test_isolated_probe_process_failure(tmp_path, monkeypatch):
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\ncase "$*" in *"$FAIL_SERVICE"*) exit 1;; *) exit 0;; esac\n'
    )
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("FAIL_SERVICE", "auth-a")
    assert not h.service_responds("auth-a", "auth")
    assert h.service_responds("auth-b", "auth")
    monkeypatch.setenv("FAIL_SERVICE", "storage")
    assert not h.service_responds("storage", "storage")
    assert h.service_responds("auth-a", "auth")
    assert h.service_responds("auth-b", "auth")
