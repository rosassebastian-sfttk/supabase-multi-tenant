#!/usr/bin/env python3
"""Render the per-project services from tenants.json into compose.tenants.yaml.

Each tenant gets its own Postgres, Auth, REST, meta, Functions, and Studio
services. compose.full.yaml keeps the shared services (Storage, Realtime,
Supavisor, RustFS, imgproxy, the Envoy gateway) and this file is loaded next to
it, so adding a project to tenants.json creates its services on the next render.
"""
from __future__ import annotations

import json
from pathlib import Path

from common import load_tenants, PROJECT_DIR

OUTPUT = PROJECT_DIR / "compose.tenants.yaml"
BASE_PORT_STUDIO = 18010
PORT_STEP = 10

SHARED_PG_MOUNTS = [
    "./init/00-bootstrap-supabase-roles.sh:/docker-entrypoint-initdb.d/00-bootstrap-supabase-roles.sh:ro",
    "../../docker/volumes/db/realtime.sql:/docker-entrypoint-initdb.d/migrations/99-realtime.sql:ro",
    "../../docker/volumes/db/webhooks.sql:/docker-entrypoint-initdb.d/init-scripts/98-webhooks.sql:ro",
    "../../docker/volumes/db/roles.sql:/docker-entrypoint-initdb.d/init-scripts/99-roles.sql:ro",
    "../../docker/volumes/db/jwt.sql:/docker-entrypoint-initdb.d/init-scripts/99-jwt.sql:ro",
    "../../docker/volumes/db/_supabase.sql:/docker-entrypoint-initdb.d/migrations/97-_supabase.sql:ro",
    "../../docker/volumes/db/logs.sql:/docker-entrypoint-initdb.d/migrations/99-logs.sql:ro",
    "../../docker/volumes/db/pooler.sql:/docker-entrypoint-initdb.d/migrations/99-pooler.sql:ro",
]


def env_key(suffix: str, name: str) -> str:
    return f"TENANT_{suffix}_{name}"


def block(lines: list[str], indent: int) -> list[str]:
    pad = " " * indent
    return [pad + line if line else "" for line in lines]


def probe_vector(index: int) -> str:
    # Each project gets a distinct unit vector so nearest-neighbour checks
    # can tell the projects apart. Dimension 3 matches vector_probe.
    values = [0, 0, 0]
    values[index % 3] = 1
    return "[" + ",".join(str(v) for v in values) + "]"


def render_tenant(tenant: dict, index: int) -> tuple[list[str], list[str]]:
    s = tenant["suffix"]
    low = s.lower()
    host = f"{tenant['id']}.localhost"
    db_name = f"${{{env_key(s, 'DB_NAME')}:-postgres}}"
    admin_pw = f"${{{env_key(s, 'ADMIN_PASSWORD')}}}"
    jwt = f"${{{env_key(s, 'JWT_SECRET')}}}"
    studio_port = f"${{STUDIO_{s}_PORT:-{BASE_PORT_STUDIO + PORT_STEP * index}}}"
    pg = f"postgres-{low}"

    services: list[str] = []
    services += [
        f"  {pg}:",
        f"    image: ${{POSTGRES_IMAGE:?Generate .env.dev first}}",
        "    environment:",
        f"      POSTGRES_PASSWORD: {admin_pw}",
        "      POSTGRES_USER: supabase_admin",
        f"      POSTGRES_DB: {db_name}",
        '      PGPORT: "5432"',
        '      POSTGRES_PORT: "5432"',
        f"      PGPASSWORD: {admin_pw}",
        f"      PGDATABASE: {db_name}",
        '      JWT_EXP: "3600"',
        f"      TENANT_APP_PASSWORD: ${{{env_key(s, 'APP_PASSWORD')}:?Generate .env.dev first}}",
        f"      TENANT_DB_USER: {tenant['db_user']}",
        f"      TENANT_SUFFIX: {s}",
        f"      TENANT_ID: {tenant['id']}",
        f"      TENANT_VECTOR: \"{probe_vector(index)}\"",
        "    volumes:",
        "      - ./init/00-bootstrap-supabase-roles.sh:/docker-entrypoint-initdb.d/00-bootstrap-supabase-roles.sh:ro",
        f"      - ./init/full-stack-tenant.sh:/docker-entrypoint-initdb.d/tenant-{low}.sh:ro",
    ]
    services += [f"      - {mount}" for mount in SHARED_PG_MOUNTS[1:]]
    services += [
        "    command:",
        "      - postgres",
        "      - -c",
        "      - config_file=/etc/postgresql/postgresql.conf",
        "      - -c",
        "      - log_min_messages=fatal",
        "      - -c",
        "      - wal_level=logical",
        "      - -c",
        "      - max_replication_slots=10",
        "      - -c",
        "      - max_wal_senders=10",
        "    healthcheck:",
        '      test: ["CMD-SHELL", "psql -U supabase_admin -d postgres -tAc \'SELECT 1\' >/dev/null"]',
        "      interval: 5s",
        "      timeout: 5s",
        "      retries: 20",
        "      start_period: 10s",
        "    networks: [poc]",
        "",
        f"  auth-{low}:",
        "    image: ${AUTH_IMAGE:?Generate .env.dev first}",
        "    restart: unless-stopped",
        "    depends_on:",
        f"      {pg}:",
        "        condition: service_healthy",
        "    environment:",
        "      GOTRUE_API_HOST: 0.0.0.0",
        "      GOTRUE_API_PORT: 9999",
        f"      API_EXTERNAL_URL: http://{host}:${{API_GW_PORT}}/auth/v1",
        "      GOTRUE_DB_DRIVER: postgres",
        f"      GOTRUE_DB_DATABASE_URL: postgres://supabase_auth_admin:{admin_pw}@{pg}:5432/{db_name}",
        f"      GOTRUE_SITE_URL: http://{host}:${{API_GW_PORT}}",
        f"      GOTRUE_URI_ALLOW_LIST: http://{host}:${{API_GW_PORT}}",
        '      GOTRUE_DISABLE_SIGNUP: "false"',
        "      GOTRUE_JWT_ADMIN_ROLES: service_role",
        "      GOTRUE_JWT_AUD: authenticated",
        "      GOTRUE_JWT_DEFAULT_GROUP_NAME: authenticated",
        '      GOTRUE_JWT_EXP: "3600"',
        f"      GOTRUE_JWT_SECRET: {jwt}",
        f"      GOTRUE_JWT_ISSUER: http://{host}:${{API_GW_PORT}}/auth/v1",
        '      GOTRUE_EXTERNAL_EMAIL_ENABLED: "true"',
        '      GOTRUE_EXTERNAL_ANONYMOUS_USERS_ENABLED: "false"',
        '      GOTRUE_MAILER_AUTOCONFIRM: "true"',
        "      GOTRUE_SMTP_ADMIN_EMAIL: admin@example.test",
        "      GOTRUE_SMTP_HOST: localhost",
        '      GOTRUE_SMTP_PORT: "2500"',
        "      GOTRUE_SMTP_USER: local-test",
        "      GOTRUE_SMTP_PASS: local-test",
        "      GOTRUE_SMTP_SENDER_NAME: Local Test",
        "      GOTRUE_LOG_LEVEL: info",
        "    healthcheck:",
        '      test: ["CMD", "wget", "--no-verbose", "--tries=1", "--spider", "http://127.0.0.1:9999/health"]',
        "      interval: 5s",
        "      timeout: 5s",
        "      retries: 10",
        "    networks: [poc]",
        "",
        f"  rest-{low}:",
        "    image: ${REST_IMAGE:?Generate .env.dev first}",
        "    restart: unless-stopped",
        "    depends_on:",
        f"      {pg}:",
        "        condition: service_healthy",
        "    environment:",
        f"      PGRST_DB_URI: postgres://authenticator:{admin_pw}@{pg}:5432/{db_name}",
        "      PGRST_DB_SCHEMAS: public,graphql_public",
        '      PGRST_DB_MAX_ROWS: "1000"',
        "      PGRST_DB_EXTRA_SEARCH_PATH: public",
        "      PGRST_DB_ANON_ROLE: anon",
        '      PGRST_ADMIN_SERVER_PORT: "3001"',
        "      PGRST_ADMIN_SERVER_HOST: 127.0.0.1",
        f"      PGRST_JWT_SECRET: {jwt}",
        '      PGRST_DB_USE_LEGACY_GUCS: "false"',
        '      PGRST_APP_SETTINGS_JWT_EXP: "3600"',
        "    healthcheck:",
        '      test: ["CMD", "postgrest", "--ready"]',
        "      interval: 5s",
        "      timeout: 5s",
        "      retries: 10",
        "    networks: [poc]",
        "",
        f"  meta-{low}:",
        "    image: ${META_IMAGE:?Generate .env.dev first}",
        "    restart: unless-stopped",
        "    depends_on:",
        f"      {pg}:",
        "        condition: service_healthy",
        "    environment:",
        "      PG_META_PORT: 8080",
        f"      PG_META_DB_HOST: {pg}",
        '      PG_META_DB_PORT: 5432',
        f"      PG_META_DB_NAME: {db_name}",
        "      PG_META_DB_USER: postgres",
        f"      PG_META_DB_PASSWORD: {admin_pw}",
        f"      CRYPTO_KEY: ${{{env_key(s, 'META_CRYPTO_KEY')}}}",
        "    healthcheck:",
        "      test: [\"CMD-SHELL\", \"node -e \\\"fetch('http://localhost:8080/health').then(r=>{if(!r.ok)process.exit(1)})\\\"\"]",
        "      interval: 10s",
        "      timeout: 5s",
        "      retries: 10",
        "    networks: [poc]",
        "",
        f"  functions-{low}:",
        "    image: ${FUNCTIONS_IMAGE:?Generate .env.dev first}",
        "    restart: unless-stopped",
        "    command:",
        "      - start",
        "      - --user-worker-request-idle-timeout",
        '      - "150000"',
        "      - --main-service",
        "      - /home/deno/functions/main",
        "    volumes:",
        "      - ../../docker/volumes/functions/main:/home/deno/functions/main:ro",
        "      - ./functions/tenant-probe:/home/deno/functions/tenant-probe:ro",
        f"      - functions-cache-{low}:/root/.cache/deno",
        "    depends_on:",
        f"      rest-{low}:",
        "        condition: service_healthy",
        "    environment:",
        f"      JWT_SECRET: {jwt}",
        f"      SUPABASE_URL: http://rest-{low}:3000",
        f"      SUPABASE_PUBLIC_URL: http://{host}:${{API_GW_PORT}}",
        f"      SUPABASE_ANON_KEY: ${{{env_key(s, 'ANON_KEY')}}}",
        f"      SUPABASE_SERVICE_ROLE_KEY: ${{{env_key(s, 'SERVICE_ROLE_KEY')}}}",
        f"      SUPABASE_DB_URL: postgresql://postgres:{admin_pw}@{pg}:5432/{db_name}",
        '      VERIFY_JWT: "true"',
        f"      PROJECT_ID: {tenant['id']}",
        "    healthcheck:",
        "      test: [\"CMD-SHELL\", \"timeout 1 bash -c '</dev/tcp/127.0.0.1/9000'\"]",
        "      interval: 5s",
        "      timeout: 5s",
        "      retries: 10",
        "    networks: [poc]",
        "",
        f"  studio-{low}:",
        "    image: ${STUDIO_IMAGE:?Generate .env.dev first}",
        "    restart: unless-stopped",
        "    depends_on:",
        f"      meta-{low}:",
        "        condition: service_healthy",
        "    ports:",
        f'      - "127.0.0.1:{studio_port}:3000"',
        "    environment:",
        "      HOSTNAME: 0.0.0.0",
        f"      STUDIO_PG_META_URL: http://meta-{low}:8080",
        "      POSTGRES_PORT: 5432",
        f"      POSTGRES_HOST: {pg}",
        f"      POSTGRES_DB: {db_name}",
        f"      POSTGRES_PASSWORD: {admin_pw}",
        "      POSTGRES_USER_READ_WRITE: postgres",
        f"      PG_META_CRYPTO_KEY: ${{{env_key(s, 'META_CRYPTO_KEY')}}}",
        "      PGRST_DB_SCHEMAS: public,graphql_public",
        '      PGRST_DB_MAX_ROWS: "1000"',
        "      PGRST_DB_EXTRA_SEARCH_PATH: public",
        "      DEFAULT_ORGANIZATION_NAME: Local projects",
        f"      DEFAULT_PROJECT_NAME: Project {s}",
        f"      SUPABASE_URL: http://{host}:8000",
        f"      SUPABASE_PUBLIC_URL: http://{host}:${{API_GW_PORT}}",
        f"      SUPABASE_ANON_KEY: ${{{env_key(s, 'ANON_KEY')}}}",
        f"      SUPABASE_SERVICE_KEY: ${{{env_key(s, 'SERVICE_ROLE_KEY')}}}",
        f"      AUTH_JWT_SECRET: {jwt}",
        '      ENABLED_FEATURES_LOGS_ALL: "false"',
        "      SNIPPETS_MANAGEMENT_FOLDER: /app/snippets",
        "      EDGE_FUNCTIONS_MANAGEMENT_FOLDER: /app/edge-functions",
        "    healthcheck:",
        "      test: [\"CMD-SHELL\", \"node -e \\\"fetch('http://localhost:3000/api/platform/profile').then(r=>{if(!r.ok)process.exit(1)})\\\"\"]",
        "      interval: 10s",
        "      timeout: 10s",
        "      retries: 10",
        "      start_period: 20s",
        "    networks: [poc]",
        "",
    ]

    volumes = [f"  functions-cache-{low}:"]
    return services, volumes


def render_shared(tenants: list[dict]) -> list[str]:
    """Overrides for shared services that must know about every tenant.

    compose.full.yaml keeps the base definitions of these services. Compose
    merges these entries on top of them: extra depends_on, the Storage host
    regex, the Envoy network aliases, and the per-tenant test-client secrets.
    """
    hosts = [f"{t['id']}.localhost" for t in tenants]
    host_regex = "^(" + "|".join(t["id"] for t in tenants) + r")\.localhost(?::[0-9]+)?$"

    services: list[str] = []
    services += ["  realtime:", "    depends_on:"]
    for t in tenants:
        services += [f"      postgres-{t['suffix'].lower()}:", "        condition: service_healthy"]

    services += [
        "  storage:",
        "    environment:",
        f"      REQUEST_X_FORWARDED_HOST_REGEXP: {host_regex}",
    ]

    services += ["  api-gw:", "    depends_on:"]
    for t in tenants:
        low = t["suffix"].lower()
        for prefix in ("auth", "rest", "functions"):
            services += [f"      {prefix}-{low}:", "        condition: service_healthy"]
    services += ["    networks:", "      poc:", f"        aliases: [{', '.join(hosts)}]", ""]

    services += ["  test-client:", "    environment:"]
    for t in tenants:
        s = t["suffix"]
        services.append(f"      {env_key(s, 'APP_PASSWORD')}: ${{{env_key(s, 'APP_PASSWORD')}:?Generate .env.dev first}}")
    services.append("")
    return services


def main() -> int:
    tenants = load_tenants()
    services: list[str] = []
    volumes: list[str] = []
    for index, tenant in enumerate(tenants):
        tenant_services, tenant_volumes = render_tenant(tenant, index)
        services += tenant_services
        volumes += tenant_volumes
    services += render_shared(tenants)

    header = [
        "# Generated by scripts/render_stack.py from tenants.json. Do not edit by hand.",
        "name: supabase-multitenant-dev",
        "",
        "services:",
    ]
    footer = ["", "volumes:"] + volumes + [""]
    OUTPUT.write_text("\n".join(header + services + footer), encoding="utf-8")
    print(f"PASS: rendered {OUTPUT.relative_to(PROJECT_DIR)} for {len(tenants)} tenant(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
