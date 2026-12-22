#!/usr/bin/env python3
"""Render private Compose and Envoy configuration from the local project catalog."""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

from common import compose_project_name
from function_catalog import base_functions_services, function_mounts
from function_config import write_env as write_function_config_env
import function_secrets
from project_registry import PROJECT_DIR, RUNTIME_DIR, ensure_layout, get_project, list_projects, load_secret, tenant_config


GENERATED_COMPOSE = PROJECT_DIR / ".projects" / "compose.generated.json"
GENERATED_ENVOY = PROJECT_DIR / ".projects" / "envoy.yaml"
BASE_ENVOY = PROJECT_DIR / "envoy" / "multitenant.yaml"
REPOSITORY_ROOT = PROJECT_DIR.parents[1]
DB_MOUNTS = (
    ("realtime.sql", "migrations/99-realtime.sql"),
    ("webhooks.sql", "init-scripts/98-webhooks.sql"),
    ("roles.sql", "init-scripts/99-roles.sql"),
    ("jwt.sql", "init-scripts/99-jwt.sql"),
    ("_supabase.sql", "migrations/97-_supabase.sql"),
    ("logs.sql", "migrations/99-logs.sql"),
    ("pooler.sql", "migrations/99-pooler.sql"),
)


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    return values


def write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(content)
    temporary.chmod(0o600)
    os.replace(temporary, path)


def write_env_file(path: Path, values: dict[str, str]) -> None:
    write_private(path, "".join(f"{key}={value}\n" for key, value in values.items()))


def volume(source: Path, target: str, *, read_only: bool = True) -> dict[str, Any]:
    return {
        "type": "bind",
        "source": str(source.resolve()),
        "target": target,
        "read_only": read_only,
    }


def service_env_files(project: dict[str, Any]) -> dict[str, Path]:
    config = tenant_config(project)
    values = load_secret(project)
    prefix = config["tenant_prefix"]
    runtime = RUNTIME_DIR / project["id"]
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime.chmod(0o700)
    admin_password = values[f"{prefix}_ADMIN_PASSWORD"]
    jwt_secret = values[f"{prefix}_JWT_SECRET"]
    anon_key = values[f"{prefix}_ANON_KEY"]
    service_key = values[f"{prefix}_SERVICE_ROLE_KEY"]

    files = {
        "postgres": {
            "POSTGRES_USER": "supabase_admin",
            "POSTGRES_PASSWORD": admin_password,
            "POSTGRES_DB": "postgres",
            "PGPORT": "5432",
            "POSTGRES_PORT": "5432",
            "PGDATABASE": "postgres",
            "JWT_EXP": "3600",
            "PROJECT_DB_USER": config["db_user"],
            "PROJECT_APP_PASSWORD": values[f"{prefix}_APP_PASSWORD"],
        },
        "auth": {
            "GOTRUE_JWT_SECRET": jwt_secret,
        },
        "rest": {
            "PGRST_DB_URI": f"postgres://authenticator:{admin_password}@{config['service_names']['postgres']}:5432/postgres",
            "PGRST_JWT_SECRET": jwt_secret,
        },
        "meta": {
            "PG_META_DB_PASSWORD": admin_password,
            "CRYPTO_KEY": values[f"{prefix}_META_CRYPTO_KEY"],
        },
        "functions": {
            "JWT_SECRET": jwt_secret,
            "SUPABASE_URL": f"http://{config['service_names']['rest']}:3000",
            "SUPABASE_PUBLIC_URL": f"http://{config['host']}:{parse_env(PROJECT_DIR / '.env.dev').get('API_GW_PORT', '18000')}",
            "SUPABASE_ANON_KEY": anon_key,
            "SUPABASE_SERVICE_ROLE_KEY": service_key,
            "SUPABASE_DB_URL": f"postgresql://postgres:{admin_password}@{config['service_names']['postgres']}:5432/postgres",
            "VERIFY_JWT": "true",
            "PROJECT_ID": config["id"],
        },
        "studio": {
            "POSTGRES_DB": "postgres",
            "POSTGRES_PASSWORD": admin_password,
            "PG_META_CRYPTO_KEY": values[f"{prefix}_META_CRYPTO_KEY"],
            "SUPABASE_PUBLIC_URL": f"http://{config['host']}:{parse_env(PROJECT_DIR / '.env.dev').get('API_GW_PORT', '18000')}",
            "SUPABASE_ANON_KEY": anon_key,
            "SUPABASE_SERVICE_KEY": service_key,
            "AUTH_JWT_SECRET": jwt_secret,
        },
    }
    rendered: dict[str, Path] = {}
    for component, content in files.items():
        path = runtime / f"{component}.env"
        write_env_file(path, content)
        rendered[component] = path
    return rendered


def secret_mount(project_id: str) -> list[dict[str, Any]]:
    path = function_secrets.path(project_id)
    return [volume(path, "/home/deno/function-secrets.json")] if path.is_file() else []


def tenant_services(project: dict[str, Any], shared_env: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    config = tenant_config(project)
    names = config["service_names"]
    env_files = service_env_files(project)
    id_key = config["id"].replace("-", "_")
    admin_password = load_secret(project)[f"{config['tenant_prefix']}_ADMIN_PASSWORD"]
    api_port = shared_env.get("API_GW_PORT", "18000")
    studio_port = config["studio_port"]
    services: dict[str, Any] = {}
    services[names["postgres"]] = {
        "image": shared_env["POSTGRES_IMAGE"],
        "restart": "unless-stopped",
        "env_file": [str(env_files["postgres"])],
        "volumes": [
            f"project-{id_key}-data:/var/lib/postgresql/data",
            volume(PROJECT_DIR / "init" / "00-bootstrap-supabase-roles.sh", "/docker-entrypoint-initdb.d/00-bootstrap-supabase-roles.sh"),
            volume(PROJECT_DIR / "init" / "project-bootstrap.sh", "/docker-entrypoint-initdb.d/10-project-bootstrap.sh"),
            *[
                volume(
                    REPOSITORY_ROOT / "docker" / "volumes" / "db" / filename,
                    f"/docker-entrypoint-initdb.d/{destination}",
                )
                for filename, destination in DB_MOUNTS
            ],
        ],
        "command": [
            "postgres",
            "-c",
            "config_file=/etc/postgresql/postgresql.conf",
            "-c",
            "log_min_messages=fatal",
            "-c",
            "wal_level=logical",
            "-c",
            "max_replication_slots=10",
            "-c",
            "max_wal_senders=10",
        ],
        "healthcheck": {
            "test": ["CMD-SHELL", "pg_isready -U supabase_admin -d postgres"],
            "interval": "5s",
            "timeout": "5s",
            "retries": 20,
            "start_period": "10s",
        },
        "networks": ["poc"],
    }
    services[names["auth"]] = {
        "image": shared_env["AUTH_IMAGE"],
        "restart": "unless-stopped",
        "depends_on": {names["postgres"]: {"condition": "service_healthy"}},
        "env_file": [str(env_files["auth"])],
        "environment": {
            "GOTRUE_API_HOST": "0.0.0.0",
            "GOTRUE_API_PORT": 9999,
            "API_EXTERNAL_URL": f"http://{config['host']}:{api_port}/auth/v1",
            "GOTRUE_DB_DRIVER": "postgres",
            "GOTRUE_DB_DATABASE_URL": f"postgres://supabase_auth_admin:{admin_password}@{names['postgres']}:5432/postgres",
            "GOTRUE_SITE_URL": f"http://{config['host']}:{api_port}",
            "GOTRUE_URI_ALLOW_LIST": f"http://{config['host']}:{api_port},http://localhost:{studio_port}",
            "GOTRUE_DISABLE_SIGNUP": "false",
            "GOTRUE_JWT_ADMIN_ROLES": "service_role",
            "GOTRUE_JWT_AUD": "authenticated",
            "GOTRUE_JWT_DEFAULT_GROUP_NAME": "viewer",
            "GOTRUE_JWT_EXP": "300",
            "GOTRUE_JWT_ISSUER": f"http://{config['host']}:{api_port}/auth/v1",
            "GOTRUE_EXTERNAL_EMAIL_ENABLED": "true",
            "GOTRUE_EXTERNAL_ANONYMOUS_USERS_ENABLED": "false",
            "GOTRUE_MAILER_AUTOCONFIRM": "true",
            "GOTRUE_SMTP_ADMIN_EMAIL": "admin@example.test",
            "GOTRUE_SMTP_HOST": "localhost",
            "GOTRUE_SMTP_PORT": "2500",
            "GOTRUE_SMTP_USER": "local-test",
            "GOTRUE_SMTP_PASS": "local-test",
            "GOTRUE_SMTP_SENDER_NAME": "Local Test",
            "GOTRUE_LOG_LEVEL": "info",
        },
        "healthcheck": {
            "test": ["CMD", "wget", "--no-verbose", "--tries=1", "--spider", "http://127.0.0.1:9999/health"],
            "interval": "5s",
            "timeout": "5s",
            "retries": 10,
        },
        "networks": ["poc"],
    }
    services[names["rest"]] = {
        "image": shared_env["REST_IMAGE"],
        "restart": "unless-stopped",
        "depends_on": {names["postgres"]: {"condition": "service_healthy"}},
        "env_file": [str(env_files["rest"])],
        "environment": {
            "PGRST_DB_SCHEMAS": "public,graphql_public,queues",
            "PGRST_DB_MAX_ROWS": "1000",
            "PGRST_DB_EXTRA_SEARCH_PATH": "public",
            "PGRST_DB_ANON_ROLE": "anon",
            "PGRST_ADMIN_SERVER_PORT": "3001",
            "PGRST_ADMIN_SERVER_HOST": "127.0.0.1",
            "PGRST_DB_USE_LEGACY_GUCS": "false",
            "PGRST_APP_SETTINGS_JWT_EXP": "3600",
        },
        "healthcheck": {"test": ["CMD", "postgrest", "--ready"], "interval": "5s", "timeout": "5s", "retries": 10},
        "networks": ["poc"],
    }
    services[names["meta"]] = {
        "image": shared_env["META_IMAGE"],
        "restart": "unless-stopped",
        "depends_on": {names["postgres"]: {"condition": "service_healthy"}},
        "env_file": [str(env_files["meta"])],
        "environment": {
            "PG_META_PORT": 8080,
            "PG_META_DB_HOST": names["postgres"],
            "PG_META_DB_PORT": 5432,
            "PG_META_DB_NAME": "postgres",
            "PG_META_DB_USER": "postgres",
        },
        "healthcheck": {
            "test": ["CMD-SHELL", "node -e \"fetch('http://localhost:8080/health').then(r=>{if(!r.ok)process.exit(1)})\""],
            "interval": "10s",
            "timeout": "5s",
            "retries": 10,
        },
        "networks": ["poc"],
    }
    services[names["functions"]] = {
        "image": shared_env["FUNCTIONS_IMAGE"],
        "restart": "unless-stopped",
        "command": ["start", "--user-worker-request-idle-timeout", "150000", "--main-service", "/home/deno/functions/main"],
        "volumes": [
            volume(REPOSITORY_ROOT / "docker" / "volumes" / "functions" / "main", "/home/deno/functions/main"),
            volume(PROJECT_DIR / "functions" / "tenant-probe", "/home/deno/functions/tenant-probe"),
            *[volume(source, target) for source, target in function_mounts().get(names["functions"], [])],
            *secret_mount(config["id"]),
            f"functions-cache-{id_key}:/root/.cache/deno",
        ],
        "depends_on": {names["rest"]: {"condition": "service_healthy"}},
        # Later files win in Compose, so the runtime file (reserved keys) must come last.
        "env_file": [str(write_function_config_env(config["id"])), str(env_files["functions"])],
        "healthcheck": {
            "test": ["CMD-SHELL", "timeout 1 bash -c '</dev/tcp/127.0.0.1/9000'"],
            "interval": "5s",
            "timeout": "5s",
            "retries": 10,
        },
        "networks": ["poc"],
    }
    services[names["studio"]] = {
        "image": shared_env["STUDIO_IMAGE"],
        "restart": "unless-stopped",
        "depends_on": {names["meta"]: {"condition": "service_healthy"}},
        "ports": [f"127.0.0.1:{studio_port}:3000"],
        "env_file": [str(env_files["studio"])],
        "environment": {
            "HOSTNAME": "0.0.0.0",
            "STUDIO_PG_META_URL": f"http://{names['meta']}:8080",
            "POSTGRES_PORT": 5432,
            "POSTGRES_HOST": names["postgres"],
            "POSTGRES_USER_READ_WRITE": "postgres",
            "PGRST_DB_SCHEMAS": "public,graphql_public,queues",
            "PGRST_DB_MAX_ROWS": "1000",
            "PGRST_DB_EXTRA_SEARCH_PATH": "public",
            "DEFAULT_ORGANIZATION_NAME": "Local projects",
            "DEFAULT_PROJECT_NAME": config["name"],
            "SUPABASE_URL": "http://api-gw:8000",
            "ENABLED_FEATURES_LOGS_ALL": "false",
            "SNIPPETS_MANAGEMENT_FOLDER": "/app/snippets",
            "EDGE_FUNCTIONS_MANAGEMENT_FOLDER": "/app/edge-functions",
        },
        "healthcheck": {
            "test": ["CMD-SHELL", "node -e \"fetch('http://localhost:3000/api/platform/profile').then(r=>{if(!r.ok)process.exit(1)})\""],
            "interval": "10s",
            "timeout": "10s",
            "retries": 10,
            "start_period": "20s",
        },
        "networks": ["poc"],
    }

    volumes = {
        f"project-{id_key}-data": {},
        f"functions-cache-{id_key}": {},
    }
    return services, volumes


def envoy_project_routes(project: dict[str, Any], api_port: str) -> str:
    config = tenant_config(project)
    suffix = config["id"].replace("-", "_")
    name = f"project_{suffix}"
    auth = f"auth_{suffix}"
    rest = f"rest_{suffix}"
    functions = f"functions_{suffix}"
    domain = json.dumps(f"{config['host']}:{api_port}")
    storage_prefix_header = '''
          request_headers_to_add:
            - header:
                key: x-forwarded-prefix
                value: /storage/v1
              append_action: OVERWRITE_IF_EXISTS_OR_ADD'''
    public_routes = "\n".join(
        f'''        - name: {name}
          match:
            prefix: {prefix}
            headers:
              - name: ':method'
                string_match:
                  {matcher}
          route:
            cluster: storage_api
            prefix_rewrite: {rewrite}
            timeout: 30s
          typed_per_filter_config:
            envoy.filters.http.jwt_authn:
              '@type': type.googleapis.com/envoy.extensions.filters.http.jwt_authn.v3.PerRouteConfig
              disabled: true{storage_prefix_header}'''
        for name, prefix, rewrite, matcher in (
            (
                f"{name}_storage_public",
                "/storage/v1/object/public/",
                "/object/public/",
                "safe_regex:\n                    regex: GET|HEAD",
            ),
            (
                f"{name}_storage_render_public",
                "/storage/v1/render/image/public/",
                "/render/image/public/",
                "safe_regex:\n                    regex: GET|HEAD",
            ),
            (
                f"{name}_storage_signed",
                "/storage/v1/object/sign/",
                "/object/sign/",
                "exact: GET",
            ),
        )
    )
    return f'''    - name: {name}
      domains:
        - {domain}
      cors: *cors
      request_headers_to_add: *trusted_tenant_headers
      typed_per_filter_config:
        envoy.filters.http.jwt_authn:
          '@type': type.googleapis.com/envoy.extensions.filters.http.jwt_authn.v3.PerRouteConfig
          requirement_name: tenant_{suffix}
      routes:
        - name: {name}_auth
          match:
            prefix: /auth/v1/
          route:
            cluster: {auth}
            prefix_rewrite: /
            timeout: 30s
        - name: {name}_graphql
          match:
            prefix: /graphql/v1
          route:
            cluster: {rest}
            prefix_rewrite: /rpc/graphql
            timeout: 30s
          request_headers_to_add:
            - header:
                key: content-profile
                value: graphql_public
              append_action: OVERWRITE_IF_EXISTS_OR_ADD
        - name: {name}_rest
          match:
            prefix: /rest/v1/
          route:
            cluster: {rest}
            prefix_rewrite: /
            timeout: 30s
{public_routes}
        - name: {name}_storage
          match:
            prefix: /storage/v1/
          route:
            cluster: storage_api
            prefix_rewrite: /
            timeout: 30s
          request_headers_to_add:
            - header:
                key: x-forwarded-prefix
                value: /storage/v1
              append_action: OVERWRITE_IF_EXISTS_OR_ADD
        - name: {name}_realtime_admin_block
          match:
            prefix: /realtime/v1/api/tenants
          direct_response:
            status: 404
          typed_per_filter_config:
            envoy.filters.http.jwt_authn:
              '@type': type.googleapis.com/envoy.extensions.filters.http.jwt_authn.v3.PerRouteConfig
              disabled: true
        - name: {name}_realtime
          match:
            prefix: /realtime/v1/
          route:
            cluster: realtime_api
            prefix_rewrite: /socket/
            timeout: 30s
        - name: {name}_functions
          match:
            prefix: /functions/v1/
          route:
            cluster: {functions}
            prefix_rewrite: /
            timeout: 410s
            idle_timeout: 160s
        - name: {name}_default_deny
          match:
            prefix: /
          direct_response:
            status: 404
          typed_per_filter_config:
            envoy.filters.http.jwt_authn:
              '@type': type.googleapis.com/envoy.extensions.filters.http.jwt_authn.v3.PerRouteConfig
              disabled: true'''


def envoy_cluster(name: str, host: str, port: int) -> str:
    return f'''    - name: {name}
      connect_timeout: 3s
      type: STRICT_DNS
      dns_lookup_family: V4_ONLY
      lb_policy: ROUND_ROBIN
      load_assignment:
        cluster_name: {name}
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    socket_address:
                      address: {host}
                      port_value: {port}'''


def render_envoy(projects: list[dict[str, Any]], api_port: str) -> str:
    source = BASE_ENVOY.read_text(encoding="utf-8")
    route_marker = "                    # GENERATED_PROJECT_VHOSTS"
    cluster_marker = "    # GENERATED_PROJECT_CLUSTERS"
    provider_marker = "                        # GENERATED_PROJECT_JWT_PROVIDERS"
    requirement_marker = "                        # GENERATED_PROJECT_JWT_REQUIREMENTS"
    if any(source.count(marker) != 1 for marker in (route_marker, cluster_marker, provider_marker, requirement_marker)):
        raise RuntimeError("Envoy template is missing a generated-project insertion point")
    active = [item for item in projects if item["state"] in {"verifying", "ready"}]
    routes = "\n".join(
        textwrap.indent(envoy_project_routes(item, api_port), " " * 16)
        for item in active
    )
    clusters: list[str] = []
    for project in active:
        names = project["service_names"]
        suffix = project["id"].replace("-", "_")
        clusters.extend(
            [
                envoy_cluster(f"auth_{suffix}", names["auth"], 9999),
                envoy_cluster(f"rest_{suffix}", names["rest"], 3000),
                envoy_cluster(f"functions_{suffix}", names["functions"], 9000),
            ]
        )
    shared_env = parse_env(PROJECT_DIR / ".env.dev")
    tenants: list[tuple[str, str]] = [
        ("a", shared_env["TENANT_A_JWT_SECRET"]),
        ("b", shared_env["TENANT_B_JWT_SECRET"]),
    ]
    for project in active:
        config = tenant_config(project)
        secrets = load_secret(project)
        tenants.append((config["id"].replace("-", "_"), secrets[f"{config['tenant_prefix']}_JWT_SECRET"]))
    providers: list[str] = []
    requirements: list[str] = []
    for suffix, secret in tenants:
        key = base64.urlsafe_b64encode(secret.encode("utf-8")).rstrip(b"=").decode("ascii")
        jwks = json.dumps({"keys": [{"kty": "oct", "alg": "HS256", "k": key}]}, separators=(",", ":"))
        providers.append(
            f'''                          tenant_{suffix}_apikey:
                            from_headers:
                              - name: apikey
                            from_params:
                              - apikey
                            forward: true
                            local_jwks:
                              inline_string: {json.dumps(jwks)}'''
        )
        requirements.append(
            f'''                          tenant_{suffix}:
                            provider_name: tenant_{suffix}_apikey'''
        )
    source = source.replace(route_marker, routes)
    source = source.replace(cluster_marker, "\n".join(clusters))
    source = source.replace(provider_marker, "\n".join(providers))
    return source.replace(requirement_marker, "\n".join(requirements))


def render() -> tuple[list[str], list[str]]:
    ensure_layout()
    env_file = PROJECT_DIR / ".env.dev"
    if not env_file.is_file():
        raise RuntimeError("Missing .env.dev; run scripts/full-stack.sh env first")
    shared_env = parse_env(env_file)
    projects = list_projects()
    services: dict[str, Any] = {}
    volumes: dict[str, Any] = {}
    for project in projects:
        tenant_services_config, tenant_volumes = tenant_services(project, shared_env)
        services.update(tenant_services_config)
        volumes.update(tenant_volumes)
    # Base projects (poc-a, poc-b) are defined in compose.full.yaml, not here, so their served function mounts are added here.
    # Base functions services also get their project's non-secret config. Their static `environment` (reserved keys) wins over env_file.
    base_functions = base_functions_services()
    for service, mounts in function_mounts().items():
        if service not in services:
            services[service] = {"volumes": [volume(source, target) for source, target in mounts]}
    for project_id, service in base_functions.items():
        services.setdefault(service, {})
        services[service]["env_file"] = [str(write_function_config_env(project_id))]
        mounts = secret_mount(project_id)
        if mounts:
            services[service].setdefault("volumes", []).extend(mounts)

    active = [item for item in projects if item["state"] in {"verifying", "ready"}]
    if active:
        gateway = services.setdefault("api-gw", {})
        gateway["depends_on"] = {
            name: {"condition": "service_healthy"}
            for project in active
            for name in (
                project["service_names"]["auth"],
                project["service_names"]["rest"],
                project["service_names"]["functions"],
            )
        }
    routed_ids = ["poc-a", "poc-b", *(item["id"] for item in active)]
    host_pattern = "^(" + "|".join(routed_ids) + r")\.localhost(?::[0-9]+)?$"
    services["storage"] = {"environment": {"REQUEST_X_FORWARDED_HOST_REGEXP": host_pattern}}
    services["api-gw"] = {
        **services.get("api-gw", {}),
        "volumes": [volume(GENERATED_ENVOY, "/etc/envoy/envoy.yaml")],
        "user": f"{os.getuid()}:{os.getgid()}",
    }

    compose_file = {
        "services": services,
        "volumes": volumes,
    }
    write_private(GENERATED_COMPOSE, json.dumps(compose_file, indent=2) + "\n")
    write_private(GENERATED_ENVOY, render_envoy(projects, shared_env.get("API_GW_PORT", "18000")))
    dynamic_services = [name for project in projects for name in project["service_names"].values()]
    return dynamic_services, routed_ids


def validate_envoy() -> None:
    prefix = [
        "docker",
        "compose",
        "--project-name",
        compose_project_name(),
        "--env-file",
        ".env.dev",
        "--file",
        "compose.yaml",
        "--file",
        "compose.full.yaml",
        "--file",
        str(GENERATED_COMPOSE),
    ]
    result = subprocess.run(
        [
            *prefix,
            "run",
            "--rm",
            "--no-deps",
            "api-gw",
            "-c",
            "/etc/envoy/envoy.yaml",
            "--mode",
            "validate",
        ],
        cwd=PROJECT_DIR,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("Envoy rejected the generated gateway configuration")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("render", "services", "validate", "project-ids", "studio-port"))
    parser.add_argument("project_id", nargs="?")
    args = parser.parse_args()
    try:
        services, _routed_ids = render()
        if args.command == "services":
            print(" ".join(services))
        elif args.command == "project-ids":
            print(" ".join(project["id"] for project in list_projects()))
        elif args.command == "studio-port":
            project = get_project(args.project_id or "")
            if not project:
                raise ValueError(f"Unknown project: {args.project_id}")
            print(project["studio_port"])
        elif args.command == "validate":
            validate_envoy()
            print("PASS: generated Envoy configuration is valid")
        return 0
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
