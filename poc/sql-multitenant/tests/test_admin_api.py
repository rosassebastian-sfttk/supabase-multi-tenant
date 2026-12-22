from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import admin_api
import common
import project_registry as registry
import projects

ORIGIN = "http://127.0.0.1:5173"


def test_admin_password_hash_is_private_and_argon2id(tmp_path):
    config_dir = tmp_path / ".projects"
    admin_file = config_dir / "admin.json"
    password = "local administrator secret"

    admin_api.write_admin_config(admin_file, "local-admin", password)

    stored = admin_file.read_text(encoding="utf-8")
    assert admin_file.stat().st_mode & 0o777 == 0o600
    assert config_dir.stat().st_mode & 0o777 == 0o700
    assert password not in stored
    assert "$argon2id$" in stored
    assert admin_api._admin_data(admin_file)["username"] == "local-admin"


class IdleWorker:
    def start(self):
        pass

    def stop(self):
        pass

    def notify(self):
        pass


@pytest.fixture
def api_environment(tmp_path, monkeypatch):
    state_dir = tmp_path / ".projects"
    monkeypatch.setattr(registry, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(registry, "STATE_DIR", state_dir)
    monkeypatch.setattr(registry, "SECRET_DIR", state_dir / "secrets")
    monkeypatch.setattr(registry, "RUNTIME_DIR", state_dir / "runtime")
    monkeypatch.setattr(registry, "CATALOG", state_dir / "catalog.sqlite3")
    monkeypatch.setattr(registry, "LOCK_FILE", state_dir / "operator.lock")
    monkeypatch.setattr(registry, "CATALOG_LOCK_FILE", state_dir / "catalog.lock")
    monkeypatch.setattr(common, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(common, "ENV_FILE", tmp_path / ".env.dev")
    (tmp_path / ".env.dev").write_text(
        "API_GW_PORT=18000\n"
        "TENANT_A_ANON_KEY=public-anon-key-a\n"
        "TENANT_B_ANON_KEY=public-anon-key-b\n"
        "SUPAVISOR_API_JWT_SECRET=private-shared-secret-value\n"
        "TENANT_A_ADMIN_PASSWORD=project-a-database-password\n"
        "TENANT_B_SERVICE_ROLE_KEY=project-b-service-role-secret\n",
        encoding="utf-8",
    )
    registry.ensure_layout()
    admin_file = state_dir / "admin.json"
    admin_api.write_admin_config(
        admin_file, "local-admin", "a sufficiently long test password"
    )
    settings = admin_api.Settings(admin_file=admin_file, allowed_origins=(ORIGIN,))
    return {
        "path": tmp_path,
        "admin_file": admin_file,
        "settings": settings,
        "app": lambda worker=None, sessions=None: admin_api.create_app(
            settings,
            sessions=sessions,
            worker=worker or IdleWorker(),
        ),
    }


async def authenticated_client(app):
    context = app.router.lifespan_context(app)
    await context.__aenter__()
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:18040",
    )
    login = await client.post(
        "/admin/v1/auth/login",
        json={
            "username": "local-admin",
            "password": "a sufficiently long test password",
        },
        headers={"Origin": ORIGIN, "X-Admin-Login": "1"},
    )
    assert login.status_code == 200
    return context, client, login.json()


def test_login_me_logout_and_project_jwt_rejection(api_environment):
    app = api_environment["app"]()

    async def run():
        context, client, login = await authenticated_client(app)
        try:
            cookie = client.cookies.get(admin_api.COOKIE_NAME)
            assert cookie
            set_cookie = client.cookies.jar
            cookie_item = next(
                item for item in set_cookie if item.name == admin_api.COOKIE_NAME
            )
            assert cookie_item.has_nonstandard_attr("HttpOnly")
            assert cookie_item.get_nonstandard_attr("SameSite") == "strict"
            assert cookie_item.path == "/admin/v1"
            assert login["admin"]["username"] == "local-admin"
            assert len(login["csrf_token"]) >= 40

            me = await client.get("/admin/v1/auth/me")
            assert me.status_code == 200
            assert me.json()["expires_at"] == login["expires_at"]

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18040",
            ) as anonymous:
                without_cookie = await anonymous.get(
                    "/admin/v1/projects",
                    headers={
                        "Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.project-user-token"
                    },
                )
                assert without_cookie.status_code == 401
                without_cookie_create = await anonymous.post(
                    "/admin/v1/projects",
                    json={"id": "unauthorized-project", "name": "No Session"},
                    headers={"Origin": ORIGIN, "X-Admin-CSRF": login["csrf_token"]},
                )
                assert without_cookie_create.status_code == 401

            bad_csrf = await client.post(
                "/admin/v1/auth/logout",
                headers={"Origin": ORIGIN, "X-Admin-CSRF": "wrong"},
            )
            assert bad_csrf.status_code == 403

            logout = await client.post(
                "/admin/v1/auth/logout",
                headers={"Origin": ORIGIN, "X-Admin-CSRF": login["csrf_token"]},
            )
            assert logout.status_code == 204
            assert (await client.get("/admin/v1/auth/me")).status_code == 401
        finally:
            await client.aclose()
            await context.__aexit__(None, None, None)

    asyncio.run(run())


def test_login_requires_allowed_origin_and_login_csrf_header(api_environment):
    app = api_environment["app"]()

    async def run():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18040",
            ) as client,
        ):
            payload = {
                "username": "local-admin",
                "password": "a sufficiently long test password",
            }
            wrong_origin = await client.post(
                "/admin/v1/auth/login",
                json=payload,
                headers={"Origin": "http://attacker.invalid", "X-Admin-Login": "1"},
            )
            no_csrf = await client.post(
                "/admin/v1/auth/login", json=payload, headers={"Origin": ORIGIN}
            )
            assert wrong_origin.status_code == 403
            assert no_csrf.status_code == 422

    asyncio.run(run())


def test_project_creation_is_durable_idempotent_and_secret_safe(api_environment):
    app = api_environment["app"]()

    async def run():
        context, client, login = await authenticated_client(app)
        try:
            create_headers = {
                "Origin": ORIGIN,
                "X-Admin-CSRF": login["csrf_token"],
            }
            body = {"id": "http-created", "name": "HTTP Created Project"}
            csrf_denied = await client.post(
                "/admin/v1/projects",
                json=body,
                headers={"Origin": ORIGIN, "X-Admin-CSRF": "wrong"},
            )
            assert csrf_denied.status_code == 403
            csrf_missing = await client.post(
                "/admin/v1/projects",
                json=body,
                headers={"Origin": ORIGIN},
            )
            assert csrf_missing.status_code == 422
            with registry.operator_lock():
                first, second = await asyncio.gather(
                    client.post(
                        "/admin/v1/projects", json=body, headers=create_headers
                    ),
                    client.post(
                        "/admin/v1/projects", json=body, headers=create_headers
                    ),
                )
            assert first.status_code == 202
            assert second.status_code == 202
            assert first.json()["id"] == second.json()["id"] == body["id"]
            operation = registry.get_admin_operation(body["id"])
            assert operation and operation["state"] == "queued"
            assert registry.get_project(body["id"]) is None
            original_created_at = operation["created_at"]
            assert (
                first.headers.get("location") == f"/admin/v1/projects/{body['id']}"
                or second.headers.get("location") == f"/admin/v1/projects/{body['id']}"
            )

            detail_queued = await client.get(f"/admin/v1/projects/{body['id']}")
            assert detail_queued.status_code == 200
            assert detail_queued.json()["state"] == "queued"
            assert detail_queued.json()["api_url"] is None
            assert detail_queued.json()["anon_key"] is None

            # The CLI and API continue to reserve projects in the shared catalog.
            record, created = registry.create_project(
                body["id"], body["name"], creation_source="api"
            )
            assert created and record["creation_source"] == "api"
            record = registry.get_project(body["id"])
            assert record and record["creation_source"] == "api"
            secret_path = Path(record["secret_path"])
            original_secrets = json.loads(secret_path.read_text(encoding="utf-8"))
            repeated = await client.post(
                "/admin/v1/projects", json=body, headers=create_headers
            )
            assert repeated.status_code == 202
            assert (
                registry.get_admin_operation(body["id"])["created_at"]
                == original_created_at
            )
            assert (
                json.loads(secret_path.read_text(encoding="utf-8")) == original_secrets
            )

            conflict = await client.post(
                "/admin/v1/projects",
                json={"id": body["id"], "name": "Different name"},
                headers=create_headers,
            )
            assert conflict.status_code == 409

            rejected_extra = await client.post(
                "/admin/v1/projects",
                json={**body, "service_role_key": "must-not-be-accepted"},
                headers=create_headers,
            )
            assert rejected_extra.status_code == 422

            create_json = first.text + second.text
            for key, value in original_secrets.items():
                if key.endswith("_ANON_KEY"):
                    continue
                assert value not in create_json
            assert "private-shared-secret-value" not in create_json
            assert "project-a-database-password" not in create_json

            detail = await client.get(f"/admin/v1/projects/{body['id']}")
            assert detail.status_code == 200
            assert detail.json()["state"] in {
                "queued",
                "provisioning",
                "verifying",
                "ready",
            }
            assert detail.json()["progress"]["total_steps"] == len(admin_api.STEPS)
            assert "anon_key" not in detail.json() or detail.json()["anon_key"] is None

            projects_cli = __import__("projects")
            assert (
                projects_cli.get_project(body["id"])["secret_ref"]
                == record["secret_ref"]
            )

            listing = await client.get("/admin/v1/projects")
            assert listing.status_code == 200
            listed = {item["id"]: item for item in listing.json()["projects"]}
            assert {"poc-a", "poc-b", body["id"]} <= listed.keys()
            assert listed["poc-a"]["anon_key"] == "public-anon-key-a"
            assert listed["poc-b"]["anon_key"] == "public-anon-key-b"
            assert "project-b-service-role-secret" not in listing.text
            assert "private-shared-secret-value" not in listing.text
            assert "project-a-database-password" not in listing.text
        finally:
            await client.aclose()
            await context.__aexit__(None, None, None)

    asyncio.run(run())


def test_queued_http_project_is_provisioned_by_worker(api_environment):
    finished = threading.Event()

    def provision(project_id: str, name: str) -> int:
        assert project_id == "worker-project"
        assert name == "Worker Project"
        project = registry.get_project(project_id)
        assert project and project["creation_source"] == "api"
        registry.update_project(
            project_id,
            state="ready",
            completed_steps=list(admin_api.STEPS),
            last_error=None,
        )
        finished.set()
        return 0

    worker = admin_api.ProvisioningWorker(provision)
    app = api_environment["app"](worker=worker)

    async def run():
        context, client, login = await authenticated_client(app)
        try:
            # Keep the shared provisioning lock busy while the API accepts work.
            with registry.operator_lock():
                response = await client.post(
                    "/admin/v1/projects",
                    json={"id": "worker-project", "name": "Worker Project"},
                    headers={"Origin": ORIGIN, "X-Admin-CSRF": login["csrf_token"]},
                )
                assert response.status_code == 202
                assert response.json()["state"] == "queued"
                assert registry.get_project("worker-project") is None

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not finished.is_set():
                await asyncio.sleep(0.02)
            assert finished.is_set()
            result = await client.get("/admin/v1/projects/worker-project")
            assert result.status_code == 200
            assert result.json()["state"] == "ready"
            assert result.json()["progress"]["completed_steps"] == list(admin_api.STEPS)
            assert registry.get_admin_operation("worker-project")["state"] == "complete"
        finally:
            await client.aclose()
            await context.__aexit__(None, None, None)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("operation_state", "project_state"),
    [("queued", "queued"), ("complete", "ready")],
)
def test_cli_reuses_an_active_or_completed_admin_operation(
    api_environment, monkeypatch, capsys, operation_state, project_state
):
    project_id = "shared-admin-project"
    operation = {
        "project_id": project_id,
        "name": "Shared Admin Project",
        "state": operation_state,
    }
    project = {"id": project_id, "name": operation["name"], "state": project_state}
    monkeypatch.setattr(projects, "get_admin_operation", lambda _id: operation)
    monkeypatch.setattr(projects, "get_project", lambda _id: project)
    monkeypatch.setattr(projects, "operator_lock", nullcontext)
    monkeypatch.setattr(
        projects,
        "provision",
        lambda *_args, **_kwargs: pytest.fail("CLI started a duplicate provision"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "projects.py",
            "create",
            "--id",
            project_id,
            "--name",
            operation["name"],
        ],
    )

    assert projects.main() == 0
    output = capsys.readouterr().out
    if operation_state == "complete":
        assert "already ready" in output
    else:
        assert "active Admin API provisioning operation" in output


def test_cli_retry_completes_a_failed_admin_operation(api_environment, monkeypatch):
    project_id = "failed-admin-project"
    operation = {
        "project_id": project_id,
        "name": "Failed Admin Project",
        "state": "failed",
    }
    project = {
        "id": project_id,
        "name": operation["name"],
        "state": "failed",
        "last_error": None,
    }
    updates = []
    monkeypatch.setattr(projects, "get_admin_operation", lambda _id: operation)
    monkeypatch.setattr(projects, "get_project", lambda _id: project)
    monkeypatch.setattr(projects, "operator_lock", nullcontext)

    def provision(_project_id, _name, *, creation_source):
        assert creation_source == "api"
        project.update(state="ready", last_error=None)
        return 0

    monkeypatch.setattr(projects, "provision", provision)
    monkeypatch.setattr(
        projects,
        "update_admin_operation",
        lambda _project_id, **changes: updates.append(changes),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "projects.py",
            "create",
            "--id",
            project_id,
            "--name",
            operation["name"],
        ],
    )

    assert projects.main() == 0
    assert updates == [{"state": "complete", "last_error": None}]


def test_login_failures_are_generic_and_rate_limited(api_environment, caplog):
    app = api_environment["app"]()

    async def run():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18040",
            ) as client,
        ):
            headers = {"Origin": ORIGIN, "X-Admin-Login": "1"}
            statuses = []
            for _ in range(admin_api.MAX_LOGIN_ATTEMPTS):
                response = await client.post(
                    "/admin/v1/auth/login",
                    json={
                        "username": "local-admin",
                        "password": "wrong-secret-that-is-private",
                    },
                    headers=headers,
                )
                statuses.append(response.status_code)
                assert "wrong-secret-that-is-private" not in response.text
            limited = await client.post(
                "/admin/v1/auth/login",
                json={
                    "username": "local-admin",
                    "password": "a sufficiently long test password",
                },
                headers=headers,
            )
            assert statuses == [401] * admin_api.MAX_LOGIN_ATTEMPTS
            assert limited.status_code == 429
            assert "Retry-After" in limited.headers
            assert "wrong-secret-that-is-private" not in caplog.text

    asyncio.run(run())


def test_catalog_errors_return_safe_service_unavailable(api_environment, monkeypatch):
    app = api_environment["app"]()

    def unavailable():
        raise sqlite3.OperationalError("private catalog path")

    monkeypatch.setattr(registry, "list_admin_operations", unavailable)

    async def run():
        context, client, _login = await authenticated_client(app)
        try:
            response = await client.get("/admin/v1/projects")
            assert response.status_code == 503
            assert response.json() == {
                "error": {
                    "code": "catalog_unavailable",
                    "message": "The project catalog is unavailable.",
                }
            }
            assert "private catalog path" not in response.text
        finally:
            await client.aclose()
            await context.__aexit__(None, None, None)

    asyncio.run(run())


def test_restart_recovers_durable_incomplete_project(api_environment):
    app = api_environment["app"]()
    project_id = "restart-project"

    async def enqueue():
        context, client, login = await authenticated_client(app)
        try:
            response = await client.post(
                "/admin/v1/projects",
                json={"id": project_id, "name": "Restart Project"},
                headers={"Origin": ORIGIN, "X-Admin-CSRF": login["csrf_token"]},
            )
            assert response.status_code == 202
            return client.cookies.get(admin_api.COOKIE_NAME)
        finally:
            await client.aclose()
            await context.__aexit__(None, None, None)

    old_session = asyncio.run(enqueue())

    # Represents a process exit after the request was materialized and checkpointed.
    registry.create_project(
        project_id,
        "Restart Project",
        initial_state="provisioning",
        creation_source="api",
    )
    registry.update_project(
        project_id, state="provisioning", completed_steps=["dedicated-services"]
    )
    registry.update_admin_operation(project_id, state="processing")
    finished = threading.Event()

    def complete(project: str, name: str) -> int:
        assert project == project_id
        assert name == "Restart Project"
        latest = registry.get_project(project)
        assert latest and "dedicated-services" in latest["completed_steps"]
        registry.update_project(
            project,
            state="ready",
            completed_steps=list(admin_api.STEPS),
            last_error=None,
        )
        finished.set()
        return 0

    recovered_app = api_environment["app"](
        worker=admin_api.ProvisioningWorker(complete)
    )

    async def restart():
        async with recovered_app.router.lifespan_context(recovered_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=recovered_app),
                base_url="http://127.0.0.1:18040",
                cookies={admin_api.COOKIE_NAME: old_session},
            ) as stale_client:
                stale = await stale_client.get("/admin/v1/auth/me")
                assert stale.status_code == 401
            await asyncio.sleep(0.05)
        context, client, _login = await authenticated_client(recovered_app)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not finished.is_set():
                await asyncio.sleep(0.02)
            assert finished.is_set()
            result = await client.get(f"/admin/v1/projects/{project_id}")
            assert result.status_code == 200
            assert result.json()["state"] == "ready"
            assert result.json()["api_url"].endswith(":18000")
            assert result.json()["anon_key"]
        finally:
            await client.aclose()
            await context.__aexit__(None, None, None)

    asyncio.run(restart())


def test_expired_sessions_and_project_jwts_are_rejected(api_environment):
    now = [1000.0]
    sessions = admin_api.SessionStore(clock=lambda: now[0])
    settings = admin_api.Settings(
        admin_file=api_environment["admin_file"],
        allowed_origins=(ORIGIN,),
        session_ttl_seconds=5,
    )
    app = admin_api.create_app(settings, sessions=sessions, worker=IdleWorker())

    async def run():
        context, client, _login = await authenticated_client(app)
        try:
            assert (await client.get("/admin/v1/auth/me")).status_code == 200
            now[0] = 1006
            assert (await client.get("/admin/v1/auth/me")).status_code == 401
            client.cookies.clear()
            project_token = await client.get(
                "/admin/v1/auth/me",
                headers={
                    "Cookie": "admin_session=eyJhbGciOiJIUzI1NiJ9.project-a-token"
                },
            )
            assert project_token.status_code == 401
        finally:
            await client.aclose()
            await context.__aexit__(None, None, None)

    asyncio.run(run())


def test_versioned_openapi_matches_http_contract(api_environment):
    expected = json.loads(
        (SCRIPTS.parent / "docs" / "admin-api.openapi.json").read_text(encoding="utf-8")
    )
    actual = api_environment["app"]().openapi()
    assert expected == actual
    assert set(actual["paths"]) == {
        "/admin/v1/auth/login",
        "/admin/v1/auth/logout",
        "/admin/v1/auth/me",
        "/admin/v1/projects",
        "/admin/v1/projects/{id}",
        "/admin/v1/projects/{id}/health",
        "/admin/v1/projects/{id}/logs",
    }
    assert actual["paths"]["/admin/v1/projects"]["post"]["responses"]["202"]
    assert actual["components"]["securitySchemes"]["AdminSession"]["in"] == "cookie"
