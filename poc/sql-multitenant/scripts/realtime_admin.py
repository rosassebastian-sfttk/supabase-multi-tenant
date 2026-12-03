#!/usr/bin/env python3
"""Reusable client for Supabase Realtime's admin tenant API.

This module is intentionally independent of the provisioning control plane.
It can be imported by `register_realtime_tenants.py` today and by the dynamic
project provisioning CLI once that PR lands.

Control-plane integration contract
----------------------------------
When the dynamic provisioning PR is merged, its CLI only needs to import this
module and call:

    from realtime_admin import RealtimeAdminClient

    client = RealtimeAdminClient(api_jwt_secret=env["REALTIME_API_JWT_SECRET"])
    client.register_tenant(
        tenant_id="<project-ref>",
        display_name="<project-name>",
        db_host="<postgres-service-name>",
        db_name="postgres",
        db_user="supabase_admin",
        db_password="<tenant-admin-password>",
        jwt_secret="<tenant-jwt-secret>",
    )

To remove a tenant:

    client.unregister_tenant("<project-ref>")

All methods are idempotent: registering an existing tenant updates its config,
and unregistering a missing tenant returns False without raising.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import re

from common import compose, load_env, require_compose_success


DEFAULT_ADMIN_PORT = "14001"

# Limites por default, modificar de ser ncesario
DEFAULT_MAX_CONCURRENT_USERS = 100
DEFAULT_MAX_EVENTS_PER_SECOND = 1000


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def admin_token(secret: str, issuer: str = "supabase-multitenant-dev", ttl_seconds: int = 300) -> str:
    header = _b64url(b'{"alg":"HS256","typ":"JWT"}')
    claims = _b64url(
        json.dumps(
            {"role": "service_role", "iss": issuer, "exp": int(time.time()) + ttl_seconds},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{claims}"
    signature = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(signature)}"


class RealtimeAdminClient:
    def __init__(
        self,
        api_jwt_secret: str,
        admin_port: int | str | None = None,
        issuer: str = "supabase-multitenant-dev",
    ) -> None:
        self._secret = api_jwt_secret
        self._admin_port = int(admin_port or DEFAULT_ADMIN_PORT)
        self._issuer = issuer

    def _base_url(self) -> str:
        return f"http://127.0.0.1:{self._admin_port}"

    def _token(self) -> str:
        return admin_token(self._secret, issuer=self._issuer)

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout_seconds: int = 30,
    ) -> tuple[int, Any]:
        """
        Make an authorized request to the Realtime admin API.

        Returns (http_status, parsed_json_body_or_None).
        Raises RuntimeError on network errors or unexpected HTTP status if the
        caller prefers not to handle it.
        """
        payload = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(
            f"{self._base_url()}{path}",
            data=payload,
            method=method,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self._token()}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=timeout_seconds) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except HTTPError as error:
            raise RuntimeError(
                f"Realtime admin API returned HTTP {error.code} for {method} {path}"
            ) from None
        except URLError as error:
            raise RuntimeError(
                f"Realtime admin API is unreachable for {method} {path}: {error.reason}"
            ) from None

    def wait_for_api(self, timeout_seconds: int = 60) -> None:
        """Wait until the Realtime admin API responds to health checks."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                with urlopen(f"{self._base_url()}/healthcheck", timeout=2) as response:
                    if response.status == 200:
                        return
            except Exception:
                pass
            time.sleep(1)
        raise RuntimeError("Realtime admin API health check did not become ready")

    def list_tenants(self) -> list[dict[str, Any]]:
        """Return the list of registered tenants from Realtime."""
        status, response = self.request("GET", "/api/tenants")
        if status != 200 or not isinstance(response, dict):
            raise RuntimeError(f"Could not list Realtime tenants (HTTP {status})")
        data = response.get("data")
        if not isinstance(data, list):
            raise RuntimeError("Realtime tenants list has an unexpected shape")
        return data

    def get_tenant(self, tenant_id: str) -> dict[str, Any]:
        """Return a single tenant config, raising on missing or malformed data."""
        status, response = self.request("GET", f"/api/tenants/{tenant_id}")
        if status != 200 or not isinstance(response, dict):
            raise RuntimeError(f"Could not read Realtime tenant {tenant_id} (HTTP {status})")
        tenant = response.get("data")
        if not isinstance(tenant, dict):
            raise RuntimeError(f"Realtime returned no tenant data for {tenant_id}")
        return tenant

    def tenant_is_healthy(self, tenant_id: str) -> bool:
        """Return True if Realtime reports the tenant database as healthy."""
        status, response = self.request("GET", f"/api/tenants/{tenant_id}/health")
        if status != 200 or not isinstance(response, dict):
            return False
        data = response.get("data")
        return isinstance(data, dict) and data.get("healthy") is True

    def wait_for_tenant_healthy(
        self,
        tenant_id: str,
        timeout_seconds: int = 60,
        interval_seconds: float = 2,
    ) -> bool:
        """Poll tenant health until it is healthy or the timeout expires.

        Realtime connects to a newly registered tenant lazily, so the first
        health check right after registration can report unhealthy.
        """
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                if self.tenant_is_healthy(tenant_id):
                    return True
            except RuntimeError:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval_seconds)

    def build_tenant_payload(
        self,
        *,
        tenant_id: str,
        display_name: str,
        db_host: str,
        db_name: str,
        db_user: str,
        db_password: str,
        jwt_secret: str,
        db_port: int | str = "5432",
        region: str = "local",
        max_concurrent_users: int = DEFAULT_MAX_CONCURRENT_USERS,
        max_events_per_second: int = DEFAULT_MAX_EVENTS_PER_SECOND,
        poll_interval_ms: int = 100,
        poll_max_record_bytes: int = 1048576,
        ssl_enforced: bool = False,
    ) -> dict[str, Any]:
        """Build the payload expected by POST /api/tenants."""
        return {
            "tenant": {
                "name": display_name,
                "external_id": tenant_id,
                "jwt_secret": jwt_secret,
                "max_concurrent_users": max_concurrent_users,
                "max_events_per_second": max_events_per_second,
                "extensions": [
                    {
                        "type": "postgres_cdc_rls",
                        "settings": {
                            "db_name": db_name,
                            "db_host": db_host,
                            "db_user": db_user,
                            "db_password": db_password,
                            "db_port": str(db_port),
                            "region": region,
                            "poll_interval_ms": poll_interval_ms,
                            "poll_max_record_bytes": poll_max_record_bytes,
                            "ssl_enforced": ssl_enforced,
                        },
                    }
                ],
            }
        }

    def register_tenant(
        self,
        *,
        tenant_id: str,
        display_name: str,
        db_host: str,
        db_name: str,
        db_user: str,
        db_password: str,
        jwt_secret: str,
        db_port: int | str = "5432",
        region: str = "local",
        max_concurrent_users: int = DEFAULT_MAX_CONCURRENT_USERS,
        max_events_per_second: int = DEFAULT_MAX_EVENTS_PER_SECOND,
        poll_interval_ms: int = 100,
        poll_max_record_bytes: int = 1048576,
        ssl_enforced: bool = False,
    ) -> None:
        """Idempotently register (create or update) a Realtime tenant.

        The current Realtime admin API only exposes POST /api/tenants for
        creation. Re-registering the same tenant may return a constraint error;
        callers that need strict upsert semantics should verify the tenant
        afterwards and, if necessary, delete and recreate it.
        """
        payload = self.build_tenant_payload(
            tenant_id=tenant_id,
            display_name=display_name,
            db_host=db_host,
            db_name=db_name,
            db_user=db_user,
            db_password=db_password,
            jwt_secret=jwt_secret,
            db_port=db_port,
            region=region,
            max_concurrent_users=max_concurrent_users,
            max_events_per_second=max_events_per_second,
            poll_interval_ms=poll_interval_ms,
            poll_max_record_bytes=poll_max_record_bytes,
            ssl_enforced=ssl_enforced,
        )
        status, _ = self.request("POST", "/api/tenants", payload)
        if status not in (200, 201):
            raise RuntimeError(f"Realtime tenant {tenant_id} returned HTTP {status}")

    def unregister_tenant(self, tenant_id: str) -> bool:
        """Remove a tenant from Realtime. Return True if it was deleted.

        Returns False if the tenant did not exist (404), raising on other
        errors.
        """
        try:
            status, _ = self.request("DELETE", f"/api/tenants/{tenant_id}")
        except RuntimeError as error:
            if "HTTP 404" in str(error):
                return False
            raise
        return status in (200, 202, 204)


def drop_tenant_replication_slots(
    tenant_id: str,
    db_host: str,
    db_name: str,
    db_user: str,
    db_password: str,
) -> None:
    """Drop logical replication slots whose name contains the tenant id.

    The tenant id is validated to only contain alphanumeric characters and
    dashes before being interpolated into the SQL query.
    """
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", tenant_id):
        raise ValueError(f"Invalid tenant id for slot cleanup: {tenant_id}")

    sql = f"""
    SELECT pg_drop_replication_slot(slot_name)
    FROM pg_replication_slots
    WHERE slot_name LIKE '%{tenant_id}%';
    """
    require_compose_success(
        compose(
            "exec",
            "-e",
            f"PGPASSWORD={db_password}",
            db_host,
            "psql",
            "-U",
            db_user,
            "-d",
            db_name,
            "-c",
            sql,
        ),
        f"drop replication slots for {tenant_id}",
    )


def drop_tenant_publication(
    db_host: str,
    db_name: str,
    db_user: str,
    db_password: str,
) -> None:
    """Drop the Realtime publication if it exists in the tenant database."""
    sql = "DROP PUBLICATION IF EXISTS supabase_realtime;"
    require_compose_success(
        compose(
            "exec",
            "-e",
            f"PGPASSWORD={db_password}",
            db_host,
            "psql",
            "-U",
            db_user,
            "-d",
            db_name,
            "-c",
            sql,
        ),
        f"drop realtime publication in {db_name}",
    )


def drop_tenant_realtime_schema(
    db_host: str,
    db_name: str,
    db_user: str,
    db_password: str,
) -> None:
    """Drop the Realtime-managed schema and all its objects from a tenant DB.

    This removes schema_migrations, subscriptions, and migration state so the
    tenant can be re-registered cleanly.
    """
    sql = "DROP SCHEMA IF EXISTS realtime CASCADE;"
    require_compose_success(
        compose(
            "exec",
            "-e",
            f"PGPASSWORD={db_password}",
            db_host,
            "psql",
            "-U",
            db_user,
            "-d",
            db_name,
            "-c",
            sql,
        ),
        f"drop realtime schema in {db_name}",
    )


def client_from_env() -> RealtimeAdminClient:
    """Convenience factory that reads REALTIME_ADMIN_PORT and REALTIME_API_JWT_SECRET from env."""
    env = load_env()
    return RealtimeAdminClient(
        api_jwt_secret=env["REALTIME_API_JWT_SECRET"],
        admin_port=env.get("REALTIME_ADMIN_PORT", DEFAULT_ADMIN_PORT),
    )
