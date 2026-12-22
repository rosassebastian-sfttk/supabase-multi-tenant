#!/usr/bin/env python3
"""Loopback-only HTTP control plane for local multitenant Supabase projects."""

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import project_registry as registry
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, Security
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.responses import JSONResponse

os.environ["POC_STACK"] = "full"
from common import load_env
from projects import STEPS, config_prefix, provision, redact

import admin_health_logs as health_logs
from starlette.concurrency import run_in_threadpool
from fastapi import Query

LOGGER = logging.getLogger("admin-api")
COOKIE_NAME = "admin_session"
COOKIE_PATH = "/admin/v1"
SESSION_TTL_SECONDS = 8 * 60 * 60
LOGIN_WINDOW_SECONDS = 60
MAX_LOGIN_ATTEMPTS = 5
ADMIN_USER_PATTERN = re.compile(r"^[^\x00-\x1f\x7f]{1,80}$")
DEFAULT_ORIGINS = ("http://127.0.0.1:5173",)
BASE_PROJECTS = (
    {
        "id": "poc-a",
        "name": "Project A",
        "host": "poc-a.localhost",
        "prefix": "TENANT_A",
    },
    {
        "id": "poc-b",
        "name": "Project B",
        "host": "poc-b.localhost",
        "prefix": "TENANT_B",
    },
)
ACTIVE_STATES = frozenset({"queued", "provisioning", "verifying"})
COOKIE_SCHEME = APIKeyCookie(
    name=COOKIE_NAME, scheme_name="AdminSession", auto_error=False
)


@dataclass(frozen=True)
class Settings:
    admin_file: Path = field(default_factory=lambda: registry.STATE_DIR / "admin.json")
    allowed_origins: tuple[str, ...] = DEFAULT_ORIGINS
    session_ttl_seconds: int = SESSION_TTL_SECONDS

    @classmethod
    def from_environment(cls) -> "Settings":
        raw_origins = os.environ.get("ADMIN_API_ALLOWED_ORIGINS")
        origins = (
            tuple(item.strip() for item in raw_origins.split(",") if item.strip())
            if raw_origins is not None
            else DEFAULT_ORIGINS
        )
        if not origins or any(not _valid_origin(origin) for origin in origins):
            raise ValueError(
                "ADMIN_API_ALLOWED_ORIGINS must contain explicit HTTP(S) origins"
            )
        return cls(
            admin_file=Path(
                os.environ.get(
                    "ADMIN_API_ADMIN_FILE", registry.STATE_DIR / "admin.json"
                )
            ),
            allowed_origins=origins,
        )


def _valid_origin(origin: str) -> bool:
    try:
        parsed = urlsplit(origin)
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.netloc)
            and parsed.path == ""
            and not parsed.query
            and not parsed.fragment
            and origin != "*"
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        return False


def _utc_timestamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _admin_data(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("Administrator configuration is unavailable")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise RuntimeError("Administrator configuration permissions must be 0600")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RuntimeError("Administrator configuration is invalid") from None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("username"), str)
        or not isinstance(data.get("password_hash"), str)
        or not ADMIN_USER_PATTERN.fullmatch(data["username"])
        or not data["password_hash"].startswith("$argon2id$")
    ):
        raise RuntimeError("Administrator configuration is invalid")
    return {"username": data["username"], "password_hash": data["password_hash"]}


def write_admin_config(
    path: Path, username: str, password: str, *, force: bool = False
) -> None:
    normalized_user = username.strip()
    if not ADMIN_USER_PATTERN.fullmatch(normalized_user):
        raise ValueError("Administrator name must contain 1 to 80 printable characters")
    if len(password) < 12 or len(password) > 1024:
        raise ValueError("Administrator password must contain 12 to 1024 characters")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if stat.S_IMODE(path.parent.stat().st_mode) & 0o077:
        raise ValueError(
            "Administrator configuration directory permissions must be 0700"
        )
    payload = (
        json.dumps(
            {
                "username": normalized_user,
                "password_hash": PasswordHasher().hash(password),
            },
            sort_keys=True,
        )
        + "\n"
    )
    if path.exists() and not force:
        raise FileExistsError(
            "Administrator configuration already exists; use --force to replace it"
        )
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        temporary.chmod(0o600)
        if force:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
            temporary.unlink()
        path.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class AdminSession:
    username: str
    csrf_token: str
    expires_at: float


class SessionStore:
    """In-memory revocable sessions. Session cookies never contain project JWTs."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._sessions: dict[str, AdminSession] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _fingerprint(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create(self, username: str, ttl_seconds: int) -> tuple[str, AdminSession]:
        token = secrets.token_urlsafe(32)
        session = AdminSession(
            username=username,
            csrf_token=secrets.token_urlsafe(32),
            expires_at=self._clock() + ttl_seconds,
        )
        with self._lock:
            self._sessions[self._fingerprint(token)] = session
        return token, session

    def get(self, token: str | None) -> AdminSession | None:
        if not token:
            return None
        fingerprint = self._fingerprint(token)
        with self._lock:
            session = self._sessions.get(fingerprint)
            if session and session.expires_at <= self._clock():
                self._sessions.pop(fingerprint, None)
                return None
            return session

    def revoke(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._sessions.pop(self._fingerprint(token), None)


class LoginRateLimiter:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        attempts: int = MAX_LOGIN_ATTEMPTS,
        window_seconds: int = LOGIN_WINDOW_SECONDS,
    ):
        self._clock = clock
        self._attempts = attempts
        self._window_seconds = window_seconds
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allowed(self, key: str) -> bool:
        now = self._clock()
        with self._lock:
            events = self._events.setdefault(key, deque())
            while events and now - events[0] >= self._window_seconds:
                events.popleft()
            return len(events) < self._attempts

    def record(self, key: str) -> None:
        with self._lock:
            self._events.setdefault(key, deque()).append(self._clock())

    def clear(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)


class ProvisioningWorker:
    def __init__(
        self,
        provisioner: Callable[[str, str], int] = lambda project_id, name: provision(
            project_id, name, quiet=True, creation_source="api"
        ),
    ):
        self._provisioner = provisioner
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        registry.recover_admin_operations()
        self._stop.clear()
        self._wake.set()
        self._thread = threading.Thread(
            target=self._run,
            name="admin-api-project-provisioner",
            daemon=True,
        )
        self._thread.start()

    def notify(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join()
        self._thread = None

    def _next_job(self) -> dict | None:
        return next(
            (
                operation
                for operation in registry.list_admin_operations()
                if operation["state"] == "queued"
            ),
            None,
        )

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=2)
            self._wake.clear()
            if self._stop.is_set():
                break
            job = self._next_job()
            if not job:
                continue
            try:
                with registry.operator_lock():
                    current = registry.get_admin_operation(job["project_id"])
                    if not current or current["state"] != "queued":
                        continue
                    registry.update_admin_operation(
                        current["project_id"], state="processing", last_error=None
                    )
                    project = registry.get_project(current["project_id"])
                    if project and project["name"] != current["name"]:
                        registry.update_admin_operation(
                            current["project_id"],
                            state="failed",
                            last_error="This project ID already uses a different name.",
                        )
                        continue
                    if project and project["state"] == "ready":
                        registry.update_admin_operation(
                            current["project_id"], state="complete", last_error=None
                        )
                        continue
                    if not project:
                        registry.create_project(
                            current["project_id"],
                            current["name"],
                            initial_state="provisioning",
                            creation_source="api",
                        )
                    result = self._provisioner(current["project_id"], current["name"])
                    latest = registry.get_project(current["project_id"])
                    if result == 0 and latest and latest["state"] == "ready":
                        registry.update_admin_operation(
                            current["project_id"], state="complete", last_error=None
                        )
                    else:
                        safe_error = (
                            latest.get("last_error")
                            if latest and latest.get("last_error")
                            else "Project provisioning failed. Retry the request to resume it."
                        )
                        registry.update_admin_operation(
                            current["project_id"],
                            state="failed",
                            last_error=redact(str(safe_error))[:500],
                        )
            except Exception:  # noqa: BLE001 - persist a safe failure for any worker error
                latest = registry.get_project(job["project_id"])
                if latest and latest["state"] in ACTIVE_STATES:
                    registry.update_project(
                        job["project_id"],
                        state="failed",
                        last_error="Project provisioning could not finish. Check local services and retry.",
                    )
                registry.update_admin_operation(
                    job["project_id"],
                    state="failed",
                    last_error="Project provisioning could not finish. Check local services and retry.",
                )
                LOGGER.error("Project provisioning failed for %s", job["project_id"])


class LoginInput(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{"username": "admin", "password": "configured-local-password"}]
        },
    )
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=1024)


class CreateProjectInput(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"id": "poc-e", "name": "Project E"}]},
    )
    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=48)
    name: str = Field(min_length=1, max_length=80)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Project name is required")
        return normalized


class ProjectProgress(BaseModel):
    completed_steps: list[str]
    total_steps: int


class ProjectView(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": "poc-e",
                    "name": "Project E",
                    "state": "provisioning",
                    "progress": {
                        "completed_steps": ["dedicated-services", "project-features"],
                        "total_steps": len(STEPS),
                    },
                    "api_url": None,
                    "anon_key": None,
                    "error": None,
                }
            ]
        }
    )
    id: str
    name: str
    state: Literal["queued", "provisioning", "verifying", "ready", "failed"]
    progress: ProjectProgress
    api_url: str | None
    anon_key: str | None
    error: str | None


class ProjectList(BaseModel):
    projects: list[ProjectView]


class AdminIdentity(BaseModel):
    username: str


class SessionView(BaseModel):
    admin: AdminIdentity
    expires_at: str
    csrf_token: str


class ApiError(BaseModel):
    code: str
    message: str


class ErrorEnvelope(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "error": {
                        "code": "unauthorized",
                        "message": "An administrator session is required.",
                    }
                }
            ]
        }
    )
    error: ApiError


class ServiceHealth(BaseModel):
    name: str
    component: str
    shared: bool
    state: str
    healthy: bool
    responds: bool
    status: str


class ProjectHealth(BaseModel):
    project_id: str
    healthy: bool
    services: list[ServiceHealth]


class ProjectLogLine(BaseModel):
    line: str


class ProjectLogs(BaseModel):
    project_id: str
    service: str
    shared: bool
    lines: list[str]


def _project_view(
    project: dict,
    *,
    base: bool = False,
    state_override: str | None = None,
    error_override: str | None = None,
) -> dict:
    env = load_env()
    project_id = project["id"]
    if base:
        host = project["host"]
        prefix = project["prefix"]
        completed_steps: list[str] = list(STEPS)
        state = "ready"
        error = None
    else:
        host = project["host"]
        prefix = config_prefix(project_id)
        completed_steps = list(project["completed_steps"])
        state = state_override or project["state"]
        error = (
            error_override
            if state_override is not None
            else redact(project["last_error"])[:500]
            if project["last_error"]
            else None
        )

    ready = state == "ready"
    return {
        "id": project_id,
        "name": project["name"],
        "state": state,
        "progress": {"completed_steps": completed_steps, "total_steps": len(STEPS)},
        "api_url": f"http://{host}:{env.get('API_GW_PORT', '18000')}"
        if ready
        else None,
        "anon_key": env.get(f"{prefix}_ANON_KEY")
        if base and ready
        else (
            registry.load_secret(project).get(f"{prefix}_ANON_KEY") if ready else None
        ),
        "error": error,
    }


def _operation_view(operation: dict) -> dict:
    state = {
        "queued": "queued",
        "processing": "provisioning",
        "failed": "failed",
        "complete": "failed",
    }[operation["state"]]
    return {
        "id": operation["project_id"],
        "name": operation["name"],
        "state": state,
        "progress": {"completed_steps": [], "total_steps": len(STEPS)},
        "api_url": None,
        "anon_key": None,
        "error": redact(operation["last_error"])[:500]
        if operation["last_error"]
        else (
            "Project state is unavailable. Retry the request."
            if operation["state"] == "complete"
            else None
        ),
    }


class ApiFailure(HTTPException):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(
            status_code=status_code,
            detail={"code": code, "message": message},
            headers=headers,
        )


def create_app(
    settings: Settings | None = None,
    *,
    sessions: SessionStore | None = None,
    worker: ProvisioningWorker | None = None,
) -> FastAPI:
    configured = settings or Settings.from_environment()
    session_store = sessions or SessionStore()
    job_worker = worker or ProvisioningWorker()
    limiter = LoginRateLimiter()
    hasher = PasswordHasher()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        registry.ensure_layout()
        _app.state.admin_config = _admin_data(configured.admin_file)
        job_worker.start()
        try:
            yield
        finally:
            job_worker.stop()

    app = FastAPI(
        title="Multitenant Supabase Admin API",
        description=(
            "Loopback-only API for local administrator sessions and Supabase project provisioning. "
            "Project creation operations persist in the local catalog. Administrator sessions "
            "are held in memory and are revoked when the API restarts."
        ),
        version="1.0.0",
        openapi_url="/openapi.json",
        docs_url="/docs",
        lifespan=lifespan,
    )
    app.state.sessions = session_store
    app.state.worker = job_worker
    app.state.settings = configured
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(configured.allowed_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-Admin-CSRF", "X-Admin-Login"],
        max_age=600,
    )

    @app.exception_handler(HTTPException)
    async def http_error_handler(_request: Request, error: HTTPException):
        detail = error.detail if isinstance(error.detail, dict) else {}
        return JSONResponse(
            status_code=error.status_code,
            content={
                "error": {
                    "code": detail.get("code", "request_failed"),
                    "message": detail.get(
                        "message", "The request could not be completed."
                    ),
                }
            },
            headers=error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _request: Request, _error: RequestValidationError
    ):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "Request validation failed.",
                }
            },
        )

    @app.exception_handler(sqlite3.Error)
    async def catalog_error_handler(_request: Request, _error: sqlite3.Error):
        LOGGER.error("The local project catalog is unavailable")
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "catalog_unavailable",
                    "message": "The project catalog is unavailable.",
                }
            },
        )

    @app.exception_handler(Exception)
    async def internal_error_handler(_request: Request, _error: Exception):
        LOGGER.error("The administrator request failed unexpectedly")
        return JSONResponse(
            status_code=500,
            content={
                "error": {"code": "internal_error", "message": "Internal server error."}
            },
        )

    def verify_origin(request: Request) -> None:
        if request.headers.get("origin") not in configured.allowed_origins:
            raise ApiFailure(403, "origin_forbidden", "This origin is not allowed.")

    def authenticated(
        token: Annotated[str | None, Security(COOKIE_SCHEME)],
    ) -> AdminSession:
        session = session_store.get(token)
        if session is None:
            raise ApiFailure(
                401, "unauthorized", "An administrator session is required."
            )
        return session

    def verify_csrf(
        request: Request, session: AdminSession, csrf_token: str | None
    ) -> None:
        verify_origin(request)
        if not csrf_token or not hmac.compare_digest(csrf_token, session.csrf_token):
            raise ApiFailure(
                403, "csrf_failed", "The CSRF token is missing or invalid."
            )

    def auth_payload(session: AdminSession) -> dict[str, object]:
        return {
            "admin": {"username": session.username},
            "expires_at": _utc_timestamp(session.expires_at),
            "csrf_token": session.csrf_token,
        }

    @app.post(
        "/admin/v1/auth/login",
        response_model=SessionView,
        summary="Create a local administrator session",
        responses={
            401: {"model": ErrorEnvelope},
            403: {"model": ErrorEnvelope},
            422: {"model": ErrorEnvelope},
            429: {"model": ErrorEnvelope},
            500: {"model": ErrorEnvelope},
        },
    )
    async def login(
        body: LoginInput,
        request: Request,
        response: Response,
        login_protection: Annotated[str, Header(alias="X-Admin-Login")],
    ):
        verify_origin(request)
        if login_protection != "1":
            raise ApiFailure(
                403, "csrf_failed", "A browser login protection header is required."
            )
        source = request.client.host if request.client else "unknown"
        if not limiter.allowed(source):
            raise ApiFailure(
                429,
                "rate_limited",
                "Too many login attempts. Wait before trying again.",
                headers={"Retry-After": str(LOGIN_WINDOW_SECONDS)},
            )
        limiter.record(source)
        account = request.app.state.admin_config
        try:
            password_matches = hasher.verify(account["password_hash"], body.password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            password_matches = False
        if not password_matches or not hmac.compare_digest(
            body.username, account["username"]
        ):
            raise ApiFailure(
                401, "invalid_credentials", "Username or password is incorrect."
            )
        limiter.clear(source)
        token, session = session_store.create(
            account["username"], configured.session_ttl_seconds
        )
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=configured.session_ttl_seconds,
            httponly=True,
            secure=False,
            samesite="strict",
            path=COOKIE_PATH,
        )
        return auth_payload(session)

    @app.post(
        "/admin/v1/auth/logout",
        status_code=204,
        summary="Revoke the current administrator session",
        responses={
            401: {"model": ErrorEnvelope},
            403: {"model": ErrorEnvelope},
            422: {"model": ErrorEnvelope},
            500: {"model": ErrorEnvelope},
        },
    )
    async def logout(
        request: Request,
        session: Annotated[AdminSession, Depends(authenticated)],
        csrf_token: Annotated[str, Header(alias="X-Admin-CSRF")],
    ):
        verify_csrf(request, session, csrf_token)
        session_store.revoke(request.cookies.get(COOKIE_NAME))
        response = Response(status_code=204)
        response.delete_cookie(
            COOKIE_NAME,
            path=COOKIE_PATH,
            httponly=True,
            samesite="strict",
            secure=False,
        )
        return response

    @app.get(
        "/admin/v1/auth/me",
        response_model=SessionView,
        summary="Read the current administrator session",
        responses={
            401: {"model": ErrorEnvelope},
            422: {"model": ErrorEnvelope},
            500: {"model": ErrorEnvelope},
        },
    )
    async def me(session: Annotated[AdminSession, Depends(authenticated)]):
        return auth_payload(session)

    @app.get(
        "/admin/v1/projects",
        response_model=ProjectList,
        summary="List existing and provisioned projects",
        responses={
            401: {"model": ErrorEnvelope},
            422: {"model": ErrorEnvelope},
            500: {"model": ErrorEnvelope},
        },
    )
    async def list_project_views(
        _session: Annotated[AdminSession, Depends(authenticated)],
    ):
        operations = {
            operation["project_id"]: operation
            for operation in registry.list_admin_operations()
        }
        projects = [_project_view(project, base=True) for project in BASE_PROJECTS]
        catalog_projects = registry.list_projects()
        catalog_ids = {project["id"] for project in catalog_projects}
        for project in catalog_projects:
            operation = operations.get(project["id"])
            retry_queued = (
                operation
                and operation["state"] == "queued"
                and project["state"] == "failed"
            )
            projects.append(
                _project_view(
                    project,
                    state_override="queued" if retry_queued else None,
                    error_override=None,
                )
            )
        projects.extend(
            _operation_view(operation)
            for operation in operations.values()
            if operation["project_id"] not in catalog_ids
            and operation["state"] != "complete"
        )
        return {"projects": projects}

    @app.post(
        "/admin/v1/projects",
        response_model=ProjectView,
        status_code=202,
        summary="Queue a project for asynchronous provisioning",
        responses={
            200: {
                "model": ProjectView,
                "description": "The matching project is already ready.",
            },
            401: {"model": ErrorEnvelope},
            403: {"model": ErrorEnvelope},
            409: {"model": ErrorEnvelope},
            422: {"model": ErrorEnvelope},
            500: {"model": ErrorEnvelope},
            503: {"model": ErrorEnvelope},
        },
    )
    async def create_project(
        body: CreateProjectInput,
        request: Request,
        session: Annotated[AdminSession, Depends(authenticated)],
        response: Response,
        csrf_token: Annotated[str, Header(alias="X-Admin-CSRF")],
    ):
        verify_csrf(request, session, csrf_token)
        existing = registry.get_project(body.id)
        if existing and existing["name"] != body.name:
            raise ApiFailure(
                409,
                "project_name_conflict",
                "This project ID already uses a different name.",
            )
        if existing and existing["state"] == "ready":
            response.status_code = 200
            response.headers["Location"] = f"/admin/v1/projects/{body.id}"
            return _project_view(existing)
        if (
            existing
            and existing["state"] in ACTIVE_STATES
            and existing["creation_source"] == "cli"
        ):
            response.headers["Location"] = f"/admin/v1/projects/{body.id}"
            return _project_view(existing)

        try:
            operation, project = registry.queue_admin_operation(body.id, body.name)
        except ValueError as error:
            if (existing and existing["name"] != body.name) or "different name" in str(
                error
            ):
                raise ApiFailure(
                    409,
                    "project_name_conflict",
                    "This project ID already uses a different name.",
                )
            raise ApiFailure(422, "invalid_project", str(error)[:200])
        except (OSError, sqlite3.Error):
            raise ApiFailure(
                503, "catalog_unavailable", "The project catalog is unavailable."
            ) from None

        response.headers["Location"] = f"/admin/v1/projects/{body.id}"
        if project and project["state"] == "ready":
            response.status_code = 200
            return _project_view(project)
        if project and project["state"] in ACTIVE_STATES:
            if operation:
                job_worker.notify()
            return _project_view(project)
        if not operation:
            raise ApiFailure(
                503, "catalog_unavailable", "The project request could not be queued."
            )
        job_worker.notify()
        if project:
            return _project_view(
                project,
                state_override="queued",
                error_override=None,
            )
        return _operation_view(operation)

    @app.get(
        "/admin/v1/projects/{id}",
        response_model=ProjectView,
        summary="Read project provisioning status and public connection details",
        responses={
            401: {"model": ErrorEnvelope},
            404: {"model": ErrorEnvelope},
            422: {"model": ErrorEnvelope},
            500: {"model": ErrorEnvelope},
        },
    )
    async def get_project_view(
        id: str,
        _session: Annotated[AdminSession, Depends(authenticated)],
    ):
        base = next((project for project in BASE_PROJECTS if project["id"] == id), None)
        if base:
            return _project_view(base, base=True)
        project = registry.get_project(id)
        operation = registry.get_admin_operation(id)
        if not project and not operation:
            raise ApiFailure(404, "project_not_found", "Project not found.")
        if not project:
            return _operation_view(operation)
        if (
            operation
            and operation["state"] == "queued"
            and project["state"] == "failed"
        ):
            return _project_view(
                project,
                state_override="queued",
                error_override=None,
            )
        return _project_view(project)

    @app.get(
        "/admin/v1/projects/{id}/health",
        response_model=ProjectHealth,
        summary="Inspect the health of every service for a project",
        responses={
            401: {"model": ErrorEnvelope},
            404: {"model": ErrorEnvelope},
            422: {"model": ErrorEnvelope},
            500: {"model": ErrorEnvelope},
        },
    )
    async def get_project_health(
        id: str,
        _session: Annotated[AdminSession, Depends(authenticated)],
    ):
        base = next((project for project in BASE_PROJECTS if project["id"] == id), None)
        if base:
            return await run_in_threadpool(health_logs.project_health, id, is_base=True)
        project = registry.get_project(id)
        if not project:
            raise ApiFailure(404, "project_not_found", "Project not found.")
        return await run_in_threadpool(health_logs.project_health, id, is_base=False)

    @app.get(
        "/admin/v1/projects/{id}/logs",
        response_model=ProjectLogs,
        summary="Read recent logs for a project service",
        responses={
            400: {"model": ErrorEnvelope},
            401: {"model": ErrorEnvelope},
            404: {"model": ErrorEnvelope},
            422: {"model": ErrorEnvelope},
            500: {"model": ErrorEnvelope},
        },
    )
    async def get_project_logs(
        id: str,
        service: str,
        _session: Annotated[AdminSession, Depends(authenticated)],
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        timeout: Annotated[int, Query(ge=1, le=120)] = 30,
    ):
        base = next((project for project in BASE_PROJECTS if project["id"] == id), None)
        project = registry.get_project(id)
        if not base and not project:
            raise ApiFailure(404, "project_not_found", "Project not found.")

        if limit < 1 or limit > 1000:
            raise ApiFailure(
                422,
                "invalid_limit",
                "The log limit must be between 1 and 1000.",
            )
        if timeout < 1 or timeout > 120:
            raise ApiFailure(
                422,
                "invalid_timeout",
                "The log timeout must be between 1 and 120 seconds.",
            )

        valid_services = {
            item["name"] for item in health_logs.project_services(id, is_base=base is not None)
        }
        if service not in valid_services:
            raise ApiFailure(
                404,
                "service_not_found",
                f"Service {service} is not part of project {id}.",
            )

        try:
            result = await run_in_threadpool(health_logs.service_logs,
                service,
                project_id=id,
                limit=limit,
                timeout=timeout,
            )
        except Exception as error:  # noqa: BLE001 - surface safe diagnostics
            LOGGER.error("Could not read logs for %s/%s", id, service)
            raise ApiFailure(
                500,
                "logs_unavailable",
                "Could not read service logs.",
            ) from None

        return {
            "project_id": id,
            "service": result["service"],
            "shared": result["shared"],
            "lines": result["lines"],
        }

    return app


def _cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    configure = commands.add_parser(
        "configure-admin", help="create the private local admin password hash"
    )
    configure.add_argument("--username", default="admin")
    configure.add_argument(
        "--force", action="store_true", help="replace an existing admin account"
    )
    commands.add_parser("serve", help="serve the API on loopback port 18040")
    openapi = commands.add_parser(
        "openapi", help="write the versioned OpenAPI contract"
    )
    openapi.add_argument(
        "--output", type=Path, default=Path("docs/admin-api.openapi.json")
    )
    args = parser.parse_args()
    settings = Settings.from_environment()

    if args.command == "configure-admin":
        import getpass

        password = getpass.getpass("Administrator password (12 to 1024 characters): ")
        confirmation = getpass.getpass("Confirm password: ")
        if not hmac.compare_digest(password, confirmation):
            print("FAIL: administrator passwords do not match", file=sys.stderr)
            return 2
        try:
            write_admin_config(
                settings.admin_file, args.username, password, force=args.force
            )
        except (OSError, ValueError) as error:
            print(f"FAIL: {error}", file=sys.stderr)
            return 2
        print(f"PASS: private administrator credentials saved to {settings.admin_file}")
        return 0
    if args.command == "openapi":
        target = args.output
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(create_app(settings).openapi(), indent=2) + "\n",
            encoding="utf-8",
        )
        return 0

    import uvicorn

    if not (registry.PROJECT_DIR / ".env.dev").is_file():
        print(
            "FAIL: missing .env.dev; run scripts/full-stack.sh env first",
            file=sys.stderr,
        )
        return 2
    uvicorn.run(
        create_app(settings),
        host="127.0.0.1",
        port=int(os.environ.get("ADMIN_API_PORT", "18040")),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
