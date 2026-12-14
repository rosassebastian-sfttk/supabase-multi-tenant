#!/usr/bin/env python3
"""Render the Envoy gateway config from tenants.json and .env.dev.

Every project in tenants.json gets its own virtual host, JWT provider, route
requirement, CORS block and upstream clusters. Adding a project to tenants.json
(and its TENANT_<SUFFIX>_JWT_SECRET to .env.dev) regenerates the gateway without
editing this file.

The output holds the JWT secrets, so it is written to envoy/rendered/ (git-ignored)
with a 0700 folder and a 0600 file. JSON is valid YAML, so the output is written as
JSON-style YAML to keep the generator free of YAML dependencies.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
TENANTS_FILE = PROJECT_DIR / "tenants.json"
OUTPUT = PROJECT_DIR / "envoy" / "rendered" / "multitenant.yaml"
ENV_FILE = PROJECT_DIR / ".env.dev"

ALLOW_HEADERS = [
    "authorization", "apikey", "content-type", "x-client-info", "x-supabase-api-version",
    "x-upsert", "tus-resumable", "upload-length", "upload-metadata", "upload-offset",
    "upload-concat", "upload-defer-length", "cache-control", "x-signature", "x-source",
]
EXPOSE_HEADERS = [
    "content-range", "location", "range", "server-timing", "tus-resumable",
    "upload-offset", "upload-length", "upload-metadata",
]
ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]

JWT_TYPE = "type.googleapis.com/envoy.extensions.filters.http.jwt_authn.v3.PerRouteConfig"


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def jwks_for(secret: str) -> dict:
    key = base64.urlsafe_b64encode(secret.encode("utf-8")).rstrip(b"=").decode("ascii")
    return {"keys": [{"kty": "oct", "alg": "HS256", "k": key}]}


def cors_for() -> dict:
    """Origin-independent CORS settings shared by every project."""
    return {
        "allow_origin_string_match": [{"safe_regex": {"regex": ".*"}}],
        "allow_methods": ",".join(ALLOW_METHODS),
        "allow_headers": ",".join(ALLOW_HEADERS),
        "expose_headers": ",".join(EXPOSE_HEADERS),
        "max_age": "3600",
    }


def trusted_headers() -> list[dict]:
    return [
        {"header": {"key": "x-forwarded-host", "value": "%REQ(:AUTHORITY)%"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
        {"header": {"key": "x-forwarded-port", "value": "%DOWNSTREAM_LOCAL_PORT%"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
    ]


def prefix_header(value: str) -> list[dict]:
    return [{"header": {"key": "x-forwarded-prefix", "value": value}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"}]


def jwt_off() -> dict:
    return {"envoy.filters.http.jwt_authn": {"@type": JWT_TYPE, "disabled": True}}


def read_methods() -> dict:
    """Header matcher for read-only methods (GET and HEAD) on public routes."""
    return {"name": ":method", "string_match": {"safe_regex": {"regex": "GET|HEAD"}}}


def get_method() -> dict:
    """Header matcher for GET only (signed URLs)."""
    return {"name": ":method", "string_match": {"exact": "GET"}}


def routes_for(suffix: str) -> list[dict]:
    """Route table for one project. Public Storage GETs skip JWT; everything else requires apikey."""
    s = suffix
    storage_prefix = prefix_header("/storage/v1")
    return [
        {"name": f"project_{s}_auth", "match": {"prefix": "/auth/v1/"},
         "route": {"cluster": f"auth_{s}", "prefix_rewrite": "/", "timeout": "30s"}},
        {"name": f"project_{s}_graphql", "match": {"prefix": "/graphql/v1"},
         "route": {"cluster": f"rest_{s}", "prefix_rewrite": "/rpc/graphql", "timeout": "30s"},
         "request_headers_to_add": [{"header": {"key": "content-profile", "value": "graphql_public"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"}]},
        {"name": f"project_{s}_rest", "match": {"prefix": "/rest/v1/"},
         "route": {"cluster": f"rest_{s}", "prefix_rewrite": "/", "timeout": "30s"}},
        # Public objects and image renders are readable by link: no apikey, GET only.
        {"name": f"project_{s}_storage_public", "match": {"prefix": "/storage/v1/object/public/", "headers": [read_methods()]},
         "route": {"cluster": "storage_api", "prefix_rewrite": "/object/public/", "timeout": "30s"},
         "typed_per_filter_config": jwt_off(), "request_headers_to_add": storage_prefix},
        {"name": f"project_{s}_storage_render_public", "match": {"prefix": "/storage/v1/render/image/public/", "headers": [read_methods()]},
         "route": {"cluster": "storage_api", "prefix_rewrite": "/render/image/public/", "timeout": "30s"},
         "typed_per_filter_config": jwt_off(), "request_headers_to_add": storage_prefix},
        {"name": f"project_{s}_storage_signed", "match": {"prefix": "/storage/v1/object/sign/", "headers": [get_method()]},
         "route": {"cluster": "storage_api", "prefix_rewrite": "/object/sign/", "timeout": "30s"},
         "typed_per_filter_config": jwt_off(), "request_headers_to_add": storage_prefix},
        {"name": f"project_{s}_storage", "match": {"prefix": "/storage/v1/"},
         "route": {"cluster": "storage_api", "prefix_rewrite": "/", "timeout": "30s"},
         "request_headers_to_add": storage_prefix},
        {"name": f"project_{s}_realtime_admin_block", "match": {"prefix": "/realtime/v1/api/tenants"},
         "direct_response": {"status": 404}},
        {"name": f"project_{s}_realtime", "match": {"prefix": "/realtime/v1/"},
         "route": {"cluster": "realtime_api", "prefix_rewrite": "/socket/", "timeout": "30s"}},
        {"name": f"project_{s}_functions", "match": {"prefix": "/functions/v1/"},
         "route": {"cluster": f"functions_{s}", "prefix_rewrite": "/", "timeout": "410s", "idle_timeout": "160s"}},
        {"name": f"project_{s}_default_deny", "match": {"prefix": "/"},
         "direct_response": {"status": 404}},
    ]


def virtual_host_for(tenant: dict) -> dict:
    s = tenant["suffix"].lower()
    host = tenant["id"]
    return {
        "name": f"project_{s}",
        "domains": [f"{host}.localhost:18000", f"{host}.localhost:8000"],
        "cors": cors_for(),
        "typed_per_filter_config": {
            "envoy.filters.http.jwt_authn": {"@type": JWT_TYPE, "requirement_name": f"tenant_{s}"},
        },
        "request_headers_to_add": trusted_headers(),
        "routes": routes_for(s),
    }


def upstream(name: str, address: str, port: int) -> dict:
    return {
        "name": name,
        "connect_timeout": "3s",
        "type": "STRICT_DNS",
        "dns_lookup_family": "V4_ONLY",
        "lb_policy": "ROUND_ROBIN",
        "load_assignment": {
            "cluster_name": name,
            "endpoints": [{"lb_endpoints": [{"endpoint": {"address": {"socket_address": {"address": address, "port_value": port}}}}]}],
        },
    }


def clusters_for(tenants: list[dict]) -> list[dict]:
    clusters: list[dict] = []
    for tenant in tenants:
        s = tenant["suffix"].lower()
        clusters.append(upstream(f"auth_{s}", f"auth-{s}", 9999))
        clusters.append(upstream(f"rest_{s}", f"rest-{s}", 3000))
    for tenant in tenants:
        s = tenant["suffix"].lower()
        clusters.append(upstream(f"functions_{s}", f"functions-{s}", 9000))
    clusters.append(upstream("storage_api", "storage", 5000))
    clusters.append(upstream("realtime_api", "realtime", 4000))
    return clusters


def jwt_providers(tenants: list[dict], secrets: dict[str, str]) -> tuple[dict, dict]:
    providers: dict = {}
    requirements: dict = {}
    for tenant in tenants:
        s = tenant["suffix"].lower()
        providers[f"tenant_{s}_apikey"] = {
            "from_headers": [{"name": "apikey"}],
            "from_params": ["apikey"],
            "forward": True,
            "local_jwks": {"inline_string": json.dumps(jwks_for(secrets[tenant["suffix"]]), separators=(",", ":"))},
        }
        requirements[f"tenant_{s}"] = {"provider_name": f"tenant_{s}_apikey"}
    return providers, requirements


def build_config(tenants: list[dict], secrets: dict[str, str]) -> dict:
    providers, requirements = jwt_providers(tenants, secrets)
    return {
        "static_resources": {
            "listeners": [{
                "name": "public_api",
                "address": {"socket_address": {"address": "0.0.0.0", "port_value": 8000}},
                "filter_chains": [{"filters": [{
                    "name": "envoy.filters.network.http_connection_manager",
                    "typed_config": {
                        "@type": "type.googleapis.com/envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager",
                        "stat_prefix": "multitenant_ingress",
                        "normalize_path": True,
                        "merge_slashes": True,
                        "path_with_escaped_slashes_action": "REJECT_REQUEST",
                        "use_remote_address": True,
                        "upgrade_configs": [{"upgrade_type": "websocket"}],
                        "access_log": [{
                            "name": "envoy.access_loggers.stdout",
                            "typed_config": {
                                "@type": "type.googleapis.com/envoy.extensions.access_loggers.stream.v3.StdoutAccessLog",
                                "log_format": {"text_format_source": {"inline_string": "%REQ(:AUTHORITY)% %REQ(:METHOD)% %REQ_WITHOUT_QUERY(:PATH)% %RESPONSE_CODE%\n"}},
                            },
                        }],
                        "route_config": {
                            "name": "project_host_routes",
                            "virtual_hosts": [virtual_host_for(t) for t in tenants],
                        },
                        "http_filters": [
                            {"name": "envoy.filters.http.cors",
                             "typed_config": {"@type": "type.googleapis.com/envoy.extensions.filters.http.cors.v3.Cors"}},
                            {"name": "envoy.filters.http.jwt_authn",
                             "typed_config": {
                                 "@type": "type.googleapis.com/envoy.extensions.filters.http.jwt_authn.v3.JwtAuthentication",
                                 "providers": providers,
                                 "requirement_map": requirements,
                             }},
                            {"name": "envoy.filters.http.router",
                             "typed_config": {"@type": "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router"}},
                        ],
                        "request_id_extension": {"typed_config": {"@type": "type.googleapis.com/envoy.extensions.request_id.uuid.v3.UuidRequestIdConfig"}},
                        "common_http_protocol_options": {"headers_with_underscores_action": "REJECT_REQUEST"},
                    },
                }]}],
            }],
            "clusters": clusters_for(tenants),
        },
        "admin": {"address": {"socket_address": {"address": "127.0.0.1", "port_value": 9901}}},
    }


def _restrict_path(path: Path, mode: int) -> None:
    """Restrict a file or directory to the current user.

    On POSIX this sets the Unix mode. On Windows it uses icacls to remove
    inherited permissions and deny access to Everyone / BUILTIN\\Users,
    because os.chmod on Windows only flips the read-only bit and leaves the
    ACL wide open. The function is best-effort: it warns instead of failing
    if the host cannot be restricted.
    """
    try:
        os.chmod(path, mode)
    except Exception:
        pass

    if sys.platform != "win32":
        return

    user = os.environ.get("USERNAME") or os.environ.get("USER")
    if not user:
        print(f"WARNING: could not determine current user; {path} may still be world-accessible")
        return

    commands = [
        ["icacls", str(path), "/inheritance:r"],
        ["icacls", str(path), "/grant:r", f"{user}:F"],
        ["icacls", str(path), "/remove", "Everyone"],
        ["icacls", str(path), "/remove", "BUILTIN\\Users"],
    ]
    for command in commands:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
            if result.returncode != 0 and "No mapping" not in (result.stderr or ""):
                print(f"WARNING: {' '.join(command)} returned {result.returncode}")
        except FileNotFoundError:
            print(f"WARNING: icacls is not available; {path} may still be world-accessible")
            return
        except Exception as error:
            print(f"WARNING: could not restrict {path}: {error}")


def main() -> None:
    tenants = json.loads(TENANTS_FILE.read_text(encoding="utf-8"))["tenants"]
    env = read_env(ENV_FILE)
    secrets: dict[str, str] = {}
    for tenant in tenants:
        key = f"TENANT_{tenant['suffix']}_JWT_SECRET"
        if not env.get(key):
            raise SystemExit(f"{key} is missing in .env.dev (required by tenants.json)")
        secrets[tenant["suffix"]] = env[key]

    config = build_config(tenants, secrets)
    text = "# Generated by scripts/render_envoy.py from tenants.json. Do not edit by hand.\n"
    text += json.dumps(config, indent=2) + "\n"

    # The output holds the JWT secrets: restrict the folder and the file to the current user.
    OUTPUT.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _restrict_path(OUTPUT.parent, 0o700)
    descriptor = os.open(OUTPUT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    _restrict_path(OUTPUT, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    tenant_ids = ", ".join(t["suffix"] for t in tenants)
    print(f"PASS: rendered {OUTPUT.relative_to(PROJECT_DIR)} for projects: {tenant_ids}")


if __name__ == "__main__":
    main()
