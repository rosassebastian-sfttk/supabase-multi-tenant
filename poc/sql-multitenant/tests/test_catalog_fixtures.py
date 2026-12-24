from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import prepare_test_fixtures as fixtures

CATALOG = [{"id": "poc-c", "state": "ready", "service_names": {"postgres": "postgres-poc-c"}}]


@pytest.fixture
def applied(monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(fixtures, "apply_sql", lambda service, db, sql, **kw: calls.append((service, sql)))
    monkeypatch.setattr(fixtures, "load_env", lambda: {})
    monkeypatch.setattr(fixtures, "catalog_projects", lambda: CATALOG)
    monkeypatch.setenv("POC_STACK", "full")
    import project_registry

    monkeypatch.setattr(project_registry, "list_projects", lambda: CATALOG)
    return calls


def test_setup_gives_catalog_projects_no_test_data(applied):
    assert fixtures.main() == 0
    sql = " ".join(sql for service, sql in applied if service == "postgres-poc-c")
    assert "viewer" in sql and "queues" in sql  # Roles and permissions only
    assert not any(word in sql for word in ("tenant_probe", "vector_probe", "tenant_owned_records", "INSERT INTO"))
    # Base Projects keep their fixtures.
    assert any("tenant_owned_records" in sql for service, sql in applied if service == "postgres-a")


def test_fixtures_are_removed_when_the_checks_fail(applied, monkeypatch):
    monkeypatch.setattr(fixtures, "install_catalog_fixtures", lambda: None)
    with pytest.raises(RuntimeError):
        with fixtures.catalog_fixtures():
            raise RuntimeError("a check failed")
    assert [service for service, _ in applied] == ["postgres-poc-c"]
    assert "DROP TABLE" in applied[0][1] and "tenant_owned_records" in applied[0][1]


def test_removal_failure_does_not_hide_the_check_failure(applied, monkeypatch):
    monkeypatch.setattr(fixtures, "install_catalog_fixtures", lambda: None)
    monkeypatch.setattr(fixtures, "remove_catalog_fixtures", lambda: (_ for _ in ()).throw(RuntimeError("drop failed")))
    with pytest.raises(RuntimeError, match="a check failed"):
        with fixtures.catalog_fixtures():
            raise RuntimeError("a check failed")


def test_install_refuses_a_project_whose_table_holds_rows(applied, monkeypatch):
    monkeypatch.setattr(fixtures, "tenant_configs", lambda: [{"id": "poc-c"}])
    monkeypatch.setattr(fixtures, "install_fixtures", lambda *a, **k: applied.append(("installed", "")))
    import apply_realtime_permissions

    monkeypatch.setattr(apply_realtime_permissions, "apply_tenant", lambda config: None)
    monkeypatch.setattr(fixtures, "wait_for_rest_table", lambda project, config: None)
    fixtures.install_catalog_fixtures()
    guard = [sql for service, sql in applied if "refusing" in sql]
    assert guard and applied.index(("postgres-poc-c", guard[0])) < applied.index(("installed", ""))


def test_a_project_being_verified_gets_the_fixtures(monkeypatch):
    import project_registry

    states = ["ready", "provisioning", "verifying", "failed", "queued"]
    monkeypatch.setattr(project_registry, "list_projects", lambda: [{"id": s, "state": s} for s in states])
    assert [p["id"] for p in fixtures.catalog_projects()] == ["ready", "provisioning", "verifying"]


def test_a_restored_project_never_gets_fixtures(monkeypatch):
    import project_registry

    monkeypatch.setattr(project_registry, "list_projects", lambda: [
        {"id": "plain", "state": "ready", "restored_at": None},
        {"id": "restored", "state": "ready", "restored_at": 1798000000},
    ])
    assert [p["id"] for p in fixtures.catalog_projects()] == ["plain"]
