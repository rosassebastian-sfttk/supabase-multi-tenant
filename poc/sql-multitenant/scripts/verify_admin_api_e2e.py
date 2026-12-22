#!/usr/bin/env python3
"""Exercise the local admin API against the running A/B Supabase stack."""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

os.environ["POC_STACK"] = "full"
import project_registry as registry
from admin_api import write_admin_config
from common import PROJECT_DIR, load_env
from project_registry import get_admin_operation, get_project, list_projects

PROJECT_ID = os.environ.get("ADMIN_API_E2E_PROJECT_ID", "admin-api-e2e")
PROJECT_NAME = os.environ.get("ADMIN_API_E2E_PROJECT_NAME", "Admin API end-to-end")
REQUIRE_NEW_PROJECT = os.environ.get("ADMIN_API_E2E_REQUIRE_NEW") == "1"
ORIGIN = "http://127.0.0.1:5173"
LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def pass_check(message: str) -> None:
    print(f"PASS: {message}")


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def auth_request(
    url: str, method: str, headers: dict[str, str], body: dict | None = None
) -> dict:
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=payload, headers=headers, method=method)
    try:
        with LOCAL_HTTP.open(request, timeout=15) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Project Auth returned HTTP {error.code}") from None
    except urllib.error.URLError:
        raise RuntimeError("Project Auth is unavailable") from None


def create_project_user(
    project_id: str, env: dict[str, str], api_port: str
) -> tuple[str, str, str]:
    suffix = "A" if project_id == "poc-a" else "B"
    base = f"http://{project_id}.localhost:{api_port}"
    anon_key = env[f"TENANT_{suffix}_ANON_KEY"]
    service_key = env[f"TENANT_{suffix}_SERVICE_ROLE_KEY"]
    email = f"admin-api-{secrets.token_hex(5)}@example.test"
    password = f"{secrets.token_urlsafe(24)}Aa1!"
    signup = auth_request(
        f"{base}/auth/v1/signup",
        "POST",
        {"apikey": anon_key, "Content-Type": "application/json"},
        {"email": email, "password": password},
    )
    token = signup.get("access_token")
    if not token:
        signed_in = auth_request(
            f"{base}/auth/v1/token?grant_type=password",
            "POST",
            {"apikey": anon_key, "Content-Type": "application/json"},
            {"email": email, "password": password},
        )
        token = signed_in.get("access_token")
    user = signup.get("user") or signup
    user_id = user.get("id") if isinstance(user, dict) else None
    if not token or not user_id:
        if user_id:
            delete_project_user(project_id, env, api_port, user_id, service_key)
        raise RuntimeError(f"Could not obtain a test user token for {project_id}")
    return token, user_id, service_key


def delete_project_user(
    project_id: str, env: dict[str, str], api_port: str, user_id: str, service_key: str
) -> None:
    suffix = "A" if project_id == "poc-a" else "B"
    base = f"http://{project_id}.localhost:{api_port}"
    request = urllib.request.Request(
        f"{base}/auth/v1/admin/users/{user_id}",
        method="DELETE",
        headers={
            "apikey": env[f"TENANT_{suffix}_ANON_KEY"],
            "Authorization": f"Bearer {service_key}",
        },
    )
    try:
        with LOCAL_HTTP.open(request, timeout=15):
            pass
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise RuntimeError(
                f"Could not remove a temporary {project_id} test user"
            ) from None
    except urllib.error.URLError:
        raise RuntimeError(
            f"Could not reach {project_id} Auth to remove its test user"
        ) from None


def wait_for_api(client: httpx.Client, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("The local Admin API exited during startup")
        try:
            response = client.get("/openapi.json", timeout=2)
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError("The local Admin API did not start within 30 seconds")


def start_api(process_env: dict[str, str], log_output) -> subprocess.Popen:
    process = subprocess.Popen(
        [str(PROJECT_DIR / "scripts" / "admin-api.sh"), "serve"],
        cwd=PROJECT_DIR,
        env=process_env,
        stdout=log_output,
        stderr=subprocess.STDOUT,
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{process_env['ADMIN_API_PORT']}",
            trust_env=False,
            timeout=30,
        ) as client:
            wait_for_api(client, process)
    except Exception:
        process.kill()
        process.wait(timeout=10)
        raise
    return process


def stop_api(process: subprocess.Popen, *, timeout: float = 10) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def assert_no_private_values(
    value: str, env: dict[str, str], additional_private_values: list[str] | None = None
) -> None:
    projects = list_projects()
    private_values = [
        secret
        for key, secret in env.items()
        if len(secret) >= 12 and not key.endswith("_ANON_KEY")
    ]
    private_values.extend(additional_private_values or [])
    for project in projects:
        record = get_project(project["id"])
        if record:
            private_values.extend(
                secret
                for key, secret in json.loads(
                    Path(record["secret_path"]).read_text()
                ).items()
                if len(secret) >= 12 and not key.endswith("_ANON_KEY")
            )
    for secret in set(private_values):
        if secret in value:
            raise RuntimeError(
                "A private credential appeared in an API response or server log"
            )


def main() -> int:
    env = load_env()
    existing = get_project(PROJECT_ID)
    if REQUIRE_NEW_PROJECT and existing:
        raise RuntimeError(
            f"ADMIN_API_E2E_REQUIRE_NEW is set but {PROJECT_ID} already exists"
        )
    if existing and existing["name"] != PROJECT_NAME:
        raise RuntimeError(f"Project ID {PROJECT_ID} already exists with another name")

    admin_file = PROJECT_DIR / ".projects" / "admin-api-e2e-admin.json"
    log_file = PROJECT_DIR / ".projects" / "admin-api-e2e.log"
    password = secrets.token_urlsafe(32)
    write_admin_config(admin_file, "e2e-admin", password)
    admin_config = json.loads(admin_file.read_text(encoding="utf-8"))
    admin_private_values = [password, admin_config["password_hash"]]
    port = free_loopback_port()
    process_env = os.environ.copy()
    process_env.update(
        {
            "ADMIN_API_ADMIN_FILE": str(admin_file),
            "ADMIN_API_ALLOWED_ORIGINS": ORIGIN,
            "ADMIN_API_PORT": str(port),
        }
    )
    process = None
    log_output = None
    responses: list[str] = []
    test_users: list[tuple[str, str, str]] = []
    cli_process = None
    try:
        log_output = log_file.open("w", encoding="utf-8")
        process = start_api(process_env, log_output)
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base, trust_env=False, timeout=30) as client:
            wait_for_api(client, process)
            schema = client.get("/openapi.json")
            expected_paths = {
                "/admin/v1/auth/login",
                "/admin/v1/auth/logout",
                "/admin/v1/auth/me",
                "/admin/v1/projects",
                "/admin/v1/projects/{id}",
                "/admin/v1/projects/{id}/health",
                "/admin/v1/projects/{id}/logs",
            }
            if set(schema.json()["paths"]) != expected_paths:
                raise RuntimeError("The running server OpenAPI contract is incomplete")

            unauthorized = client.get("/admin/v1/projects")
            responses.append(unauthorized.text)
            if unauthorized.status_code != 401:
                raise RuntimeError("Unauthenticated project listing was accepted")

            bad_login = client.post(
                "/admin/v1/auth/login",
                json={"username": "e2e-admin", "password": "incorrect-password"},
                headers={"Origin": ORIGIN, "X-Admin-Login": "1"},
            )
            responses.append(bad_login.text)
            if bad_login.status_code != 401:
                raise RuntimeError("Invalid administrator credentials were accepted")

            login = client.post(
                "/admin/v1/auth/login",
                json={"username": "e2e-admin", "password": password},
                headers={"Origin": ORIGIN, "X-Admin-Login": "1"},
            )
            responses.append(login.text)
            if login.status_code != 200:
                raise RuntimeError("The local administrator could not sign in")
            cookie_header = login.headers.get("set-cookie", "").lower()
            if not all(
                fragment in cookie_header
                for fragment in ("httponly", "samesite=strict", "path=/admin/v1")
            ):
                raise RuntimeError(
                    "The administrator session cookie has unsafe attributes"
                )
            csrf_token = login.json()["csrf_token"]
            session_cookie = client.cookies.get("admin_session")
            if not session_cookie:
                raise RuntimeError("The administrator session cookie is missing")
            admin_private_values.append(session_cookie)
            pass_check(
                "administrator login issues an HttpOnly, same-site cookie and CSRF token"
            )

            me = client.get("/admin/v1/auth/me")
            responses.append(me.text)
            if me.status_code != 200 or me.json()["admin"]["username"] != "e2e-admin":
                raise RuntimeError("The authenticated session could not be read")
            pass_check("administrator session lookup works over HTTP")

            preflight = client.options(
                "/admin/v1/projects",
                headers={
                    "Origin": ORIGIN,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "content-type,x-admin-csrf",
                },
            )
            if (
                preflight.status_code != 200
                or preflight.headers.get("access-control-allow-origin") != ORIGIN
            ):
                raise RuntimeError(
                    "The configured browser origin was not accepted by CORS"
                )

            csrf_failure = client.post(
                "/admin/v1/projects",
                json={"id": PROJECT_ID, "name": PROJECT_NAME},
                headers={"Origin": ORIGIN, "X-Admin-CSRF": "invalid"},
            )
            responses.append(csrf_failure.text)
            if csrf_failure.status_code != 403:
                raise RuntimeError("The create endpoint accepted a bad CSRF token")

            other_origin = client.post(
                "/admin/v1/projects",
                json={"id": PROJECT_ID, "name": PROJECT_NAME},
                headers={
                    "Origin": "http://attacker.invalid",
                    "X-Admin-CSRF": csrf_token,
                },
            )
            responses.append(other_origin.text)
            if other_origin.status_code != 403:
                raise RuntimeError(
                    "The create endpoint accepted an unconfigured origin"
                )
            pass_check(
                "CSRF and origin protections reject browser requests from unauthorized contexts"
            )

            anonymous = httpx.Client(base_url=base, trust_env=False, timeout=30)
            try:
                for project_id in ("poc-a", "poc-b"):
                    token, user_id, service_key = create_project_user(
                        project_id, env, env.get("API_GW_PORT", "18000")
                    )
                    test_users.append((project_id, user_id, service_key))
                    denied = anonymous.get(
                        "/admin/v1/projects",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    responses.append(denied.text)
                    if denied.status_code != 401:
                        raise RuntimeError(
                            f"A {project_id} user token authorized the admin API"
                        )
                pass_check("real A and B Auth user tokens are refused by the admin API")
            finally:
                anonymous.close()

            create_headers = {"Origin": ORIGIN, "X-Admin-CSRF": csrf_token}
            request_body = {"id": PROJECT_ID, "name": PROJECT_NAME}
            for invalid_id in ("invalid.project", "poc-a"):
                invalid = client.post(
                    "/admin/v1/projects",
                    json={"id": invalid_id, "name": "Invalid Project"},
                    headers=create_headers,
                )
                responses.append(invalid.text)
                if invalid.status_code != 422:
                    raise RuntimeError(
                        f"The project endpoint accepted invalid or reserved ID {invalid_id}"
                    )

            with registry.operator_lock():

                def create_concurrently() -> httpx.Response:
                    with httpx.Client(
                        base_url=base,
                        trust_env=False,
                        timeout=30,
                        cookies={"admin_session": session_cookie},
                    ) as concurrent_client:
                        return concurrent_client.post(
                            "/admin/v1/projects",
                            json=request_body,
                            headers=create_headers,
                        )

                with ThreadPoolExecutor(max_workers=6) as executor:
                    concurrent_responses = list(
                        executor.map(lambda _index: create_concurrently(), range(6))
                    )
                responses.extend(response.text for response in concurrent_responses)
                if any(
                    response.status_code != 202 for response in concurrent_responses
                ):
                    raise RuntimeError(
                        "Concurrent HTTP creation did not return queued responses"
                    )
                if {response.json()["id"] for response in concurrent_responses} != {
                    PROJECT_ID
                }:
                    raise RuntimeError(
                        "Concurrent HTTP requests returned different projects"
                    )
                operation = get_admin_operation(PROJECT_ID)
                if not operation or operation["state"] != "queued":
                    raise RuntimeError(
                        "Concurrent HTTP creation did not persist one queued operation"
                    )
                original_created_at = operation["created_at"]
                if get_project(PROJECT_ID) is not None:
                    raise RuntimeError(
                        "The HTTP project was provisioned while the operator lock was held"
                    )

                cli_process = subprocess.Popen(
                    [
                        sys.executable,
                        str(PROJECT_DIR / "scripts" / "projects.py"),
                        "create",
                        "--id",
                        PROJECT_ID,
                        "--name",
                        PROJECT_NAME,
                    ],
                    cwd=PROJECT_DIR,
                    env=process_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                time.sleep(0.25)
                if cli_process.poll() is not None:
                    raise RuntimeError(
                        "The CLI did not wait for the shared operator lock"
                    )

                stop_api(process, timeout=1)
                process = None
                process = start_api(process_env, log_output)
                stale_session = client.get("/admin/v1/auth/me")
                responses.append(stale_session.text)
                if stale_session.status_code != 401:
                    raise RuntimeError(
                        "An administrator cookie survived an API process restart"
                    )
                pass_check(
                    "queued project operations survive an API restart while in-memory sessions are revoked"
                )

                restarted_login = client.post(
                    "/admin/v1/auth/login",
                    json={"username": "e2e-admin", "password": password},
                    headers={"Origin": ORIGIN, "X-Admin-Login": "1"},
                )
                responses.append(restarted_login.text)
                if restarted_login.status_code != 200:
                    raise RuntimeError(
                        "The administrator could not sign in after restart"
                    )
                csrf_token = restarted_login.json()["csrf_token"]
                restarted_cookie = client.cookies.get("admin_session")
                if not restarted_cookie or restarted_cookie == session_cookie:
                    raise RuntimeError("The API restart did not issue a fresh session")
                admin_private_values.append(restarted_cookie)
                create_headers = {
                    "Origin": ORIGIN,
                    "X-Admin-CSRF": csrf_token,
                }

            cli_output, _ = cli_process.communicate(timeout=900)
            if cli_process.returncode != 0:
                raise RuntimeError("The concurrent CLI create request failed")
            if (
                "active Admin API provisioning operation" not in cli_output
                and "already ready" not in cli_output
            ):
                raise RuntimeError(
                    "The CLI did not reuse the HTTP project's active or completed operation"
                )
            assert_no_private_values(cli_output, env, admin_private_values)
            repeated_operation = get_admin_operation(PROJECT_ID)
            if (
                not repeated_operation
                or repeated_operation["created_at"] != original_created_at
            ):
                raise RuntimeError(
                    "Concurrent requests duplicated the durable project operation"
                )
            created = concurrent_responses[0]
            pass_check(
                "concurrent HTTP requests and CLI share one project reservation and operation"
            )

            conflict = client.post(
                "/admin/v1/projects",
                json={"id": PROJECT_ID, "name": "Another project name"},
                headers=create_headers,
            )
            responses.append(conflict.text)
            if conflict.status_code != 409:
                raise RuntimeError(
                    "An incompatible project name did not return a conflict"
                )

            deadline = time.monotonic() + 900
            current = created.json()
            while (
                current["state"] not in {"ready", "failed"}
                and time.monotonic() < deadline
            ):
                time.sleep(2)
                detail = client.get(f"/admin/v1/projects/{PROJECT_ID}")
                responses.append(detail.text)
                if detail.status_code != 200:
                    raise RuntimeError(
                        "The project status endpoint failed while provisioning"
                    )
                current = detail.json()
            while (
                current["state"] == "ready"
                and time.monotonic() < deadline
                and (operation := get_admin_operation(PROJECT_ID))
                and operation["state"] != "complete"
            ):
                time.sleep(0.2)
            if current["state"] != "ready":
                raise RuntimeError("The real Docker project did not reach ready state")
            completed_operation = get_admin_operation(PROJECT_ID)
            if not completed_operation or completed_operation["state"] != "complete":
                raise RuntimeError(
                    "The HTTP-created project's durable operation did not complete"
                )
            project_record = get_project(PROJECT_ID)
            if not project_record:
                raise RuntimeError(
                    "The HTTP-created project is missing from the shared catalog"
                )
            if project_record["creation_source"] != "api":
                raise RuntimeError(
                    "The HTTP-created project was claimed by the CLI instead of the API"
                )
            secret_path = Path(project_record["secret_path"])
            original_credentials = secret_path.read_bytes()
            if not current["api_url"] or not current["anon_key"]:
                raise RuntimeError(
                    "A ready project omitted its public connection details"
                )
            if (
                len(current["progress"]["completed_steps"])
                != current["progress"]["total_steps"]
            ):
                raise RuntimeError("The ready project has incomplete progress details")
            pass_check(
                "the HTTP-created project reached ready with full provisioning progress"
            )

            detail_again = client.post(
                "/admin/v1/projects", json=request_body, headers=create_headers
            )
            responses.append(detail_again.text)
            if detail_again.status_code != 200:
                raise RuntimeError(
                    "A repeated request after completion did not return HTTP 200"
                )
            if get_project(PROJECT_ID) is None:
                raise RuntimeError("The CLI and API did not share the project catalog")
            if secret_path.read_bytes() != original_credentials:
                raise RuntimeError(
                    "Repeating completed project creation replaced its credentials"
                )
            pass_check(
                "repeated creation returns the shared catalog project without replacing its credentials"
            )

            listing = client.get("/admin/v1/projects")
            responses.append(listing.text)
            if listing.status_code != 200 or PROJECT_ID not in {
                project["id"] for project in listing.json()["projects"]
            }:
                raise RuntimeError("The project list omitted the new project")

            with httpx.Client(base_url=base, trust_env=False, timeout=30) as anonymous_client:
                anonymous_health = anonymous_client.get(
                    f"/admin/v1/projects/{PROJECT_ID}/health"
                )
                responses.append(anonymous_health.text)
                if anonymous_health.status_code != 401:
                    raise RuntimeError(
                        "Unauthenticated health inspection was accepted"
                    )

            health = client.get(f"/admin/v1/projects/{PROJECT_ID}/health")
            responses.append(health.text)
            if health.status_code != 200:
                raise RuntimeError("The project health endpoint failed")
            health_body = health.json()
            service_names = {service["name"] for service in health_body["services"]}
            if f"postgres-{PROJECT_ID}" not in service_names:
                raise RuntimeError("Project health omitted a dedicated service")
            if "storage" not in service_names:
                raise RuntimeError("Project health omitted a shared service")
            shared_services = [
                service for service in health_body["services"] if service["shared"]
            ]
            dedicated_services = [
                service
                for service in health_body["services"]
                if not service["shared"]
            ]
            if not shared_services or not dedicated_services:
                raise RuntimeError(
                    "Project health did not separate shared and dedicated services"
                )
            pass_check(
                "project health lists dedicated and shared services separately"
            )

            with httpx.Client(base_url=base, trust_env=False, timeout=30) as anonymous_client:
                anonymous_logs = anonymous_client.get(
                    f"/admin/v1/projects/{PROJECT_ID}/logs?service=postgres-{PROJECT_ID}&limit=10"
                )
                responses.append(anonymous_logs.text)
                if anonymous_logs.status_code != 401:
                    raise RuntimeError("Unauthenticated log access was accepted")

            invalid_service = client.get(
                f"/admin/v1/projects/{PROJECT_ID}/logs?service=does-not-exist&limit=10"
            )
            responses.append(invalid_service.text)
            if invalid_service.status_code != 404:
                raise RuntimeError("Log endpoint accepted an unknown service")

            logs = client.get(
                f"/admin/v1/projects/{PROJECT_ID}/logs?service=postgres-{PROJECT_ID}&limit=20"
            )
            responses.append(logs.text)
            if logs.status_code != 200:
                raise RuntimeError("The project log endpoint failed")
            logs_body = logs.json()
            if logs_body["service"] != f"postgres-{PROJECT_ID}" or logs_body["shared"]:
                raise RuntimeError(
                    "Dedicated service logs were reported as shared or misnamed"
                )
            if len(logs_body["lines"]) > 20:
                raise RuntimeError("Log endpoint ignored the requested limit")

            shared_logs = client.get(
                f"/admin/v1/projects/{PROJECT_ID}/logs?service=storage&limit=20"
            )
            responses.append(shared_logs.text)
            if shared_logs.status_code != 200:
                raise RuntimeError("The shared service log endpoint failed")
            shared_logs_body = shared_logs.json()
            if not shared_logs_body["shared"]:
                raise RuntimeError(
                    "Shared service logs were not flagged as shared"
                )
            pass_check(
                "dedicated and shared service logs are reported with correct ownership"
            )

            other_project_logs = client.get(
                "/admin/v1/projects/poc-a/logs?service=postgres-a&limit=5"
            )
            responses.append(other_project_logs.text)
            if other_project_logs.status_code != 200:
                raise RuntimeError(
                    "The log endpoint failed for another existing project"
                )
            if PROJECT_ID in other_project_logs.text:
                raise RuntimeError(
                    "Another project's logs contained the new project's data"
                )
            pass_check("logs do not mix data from another project")

            for response_body in responses:
                assert_no_private_values(response_body, env, admin_private_values)

            logout = client.post(
                "/admin/v1/auth/logout",
                headers={"Origin": ORIGIN, "X-Admin-CSRF": csrf_token},
            )
            if logout.status_code != 204:
                raise RuntimeError("The administrator session could not be revoked")
            if client.get("/admin/v1/auth/me").status_code != 401:
                raise RuntimeError("The logged-out session remained valid")
            pass_check("logout revokes the administrator session")
    finally:
        for project_id, user_id, service_key in test_users:
            try:
                delete_project_user(
                    project_id,
                    env,
                    env.get("API_GW_PORT", "18000"),
                    user_id,
                    service_key,
                )
            except Exception:  # noqa: BLE001 - cleanup warning must not hide test failures
                print(
                    f"WARN: a temporary {project_id} test user may need local cleanup"
                )
        if cli_process and cli_process.poll() is None:
            try:
                cli_process.communicate(timeout=950)
            except subprocess.TimeoutExpired:
                cli_process.kill()
                cli_process.wait(timeout=10)
        if process:
            stop_api(process)
        if log_output:
            log_output.close()
        server_log = (
            log_file.read_text(encoding="utf-8", errors="replace")
            if log_file.exists()
            else ""
        )
        try:
            assert_no_private_values(server_log, env, admin_private_values)
        finally:
            admin_file.unlink(missing_ok=True)
            log_file.unlink(missing_ok=True)

    pass_check(
        "responses and server logs contain no private environment or project credentials"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # noqa: BLE001 - only the exception class is safe to log
        # Only diagnostics intentionally written by the test are shown.
        print(
            f"FAIL: Admin API end-to-end verification did not complete ({type(error).__name__})",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
