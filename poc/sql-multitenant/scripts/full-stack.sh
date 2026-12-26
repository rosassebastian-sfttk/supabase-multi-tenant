#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
cd "$PROJECT_DIR"

case "${1:-help}" in
  env|check|deps|help|--help|-h)
    ;;
  *)
    if [ "${POC_PROJECT_LOCKED:-}" != "1" ]; then
      exec python3 scripts/with_project_lock.py "$@"
    fi
    ;;
esac

PROJECT_NAME=${POC_COMPOSE_PROJECT_NAME:-supabase-multitenant-dev}
ENV_FILE="$PROJECT_DIR/.env.dev"

compose() {
  POC_STACK=full python3 scripts/project_compose.py render
  docker compose \
    --project-name "$PROJECT_NAME" \
    --env-file "$ENV_FILE" \
    --file compose.yaml \
    --file compose.full.yaml \
    --file .projects/compose.generated.json \
    "$@"
}

project_services() {
  POC_STACK=full python3 scripts/project_compose.py services
}

project_ids() {
  PYTHONPATH="$PROJECT_DIR/scripts" POC_STACK=full python3 -c 'from project_registry import list_projects; print(" ".join(project["id"] for project in list_projects()))'
}

project_postgres_services() {
  PYTHONPATH="$PROJECT_DIR/scripts" POC_STACK=full python3 -c 'from project_registry import list_projects; print(" ".join(project["service_names"]["postgres"] for project in list_projects()))'
}

# PostgREST answers 503 for every route when an exposed schema is missing, so `queues`
# must exist before `rest` starts. Its contents come later from project-cron-queues.sql.
create_queues_schema() {
  for service in "$@"; do
    attempt=0
    # TCP only: the temporary server of a first-time init listens on the socket alone.
    until compose exec -T "$service" sh -c \
      'psql -h 127.0.0.1 -U postgres -d "$POSTGRES_DB" -qX -v ON_ERROR_STOP=1 -c "CREATE SCHEMA IF NOT EXISTS queues"' </dev/null; do
      attempt=$((attempt + 1))
      [ "$attempt" -lt 30 ] || { echo "Could not create the queues schema on $service" >&2; exit 1; }
      sleep 2
    done
  done
}

require_env() {
  if [ ! -f "$ENV_FILE" ]; then
    echo "Missing .env.dev. Run: python3 scripts/init_full_env.py" >&2
    exit 1
  fi
}

check_prerequisites() {
  command -v docker >/dev/null 2>&1 || { echo "Docker is required." >&2; exit 1; }
  command -v python3 >/dev/null 2>&1 || { echo "Python 3 is required." >&2; exit 1; }
  command -v node >/dev/null 2>&1 || { echo "Node.js is required for the service tests." >&2; exit 1; }
  command -v npm >/dev/null 2>&1 || { echo "npm is required for the service tests." >&2; exit 1; }
  docker compose version >/dev/null
  docker info >/dev/null 2>&1 || { echo "The Docker daemon is not reachable." >&2; exit 1; }
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || {
    echo "Python 3.10 or newer is required." >&2
    exit 1
  }
  node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 20 ? 0 : 1)' || {
    echo "Node.js 20 or newer is required." >&2
    exit 1
  }
  PYTHONPATH="$PROJECT_DIR/scripts" python3 - <<'PY'
import socket
from project_registry import list_projects

hostnames = ["poc-a.localhost", "poc-b.localhost"]
hostnames.extend(f"{project['id']}.localhost" for project in list_projects())
for hostname in hostnames:
    addresses = {item[4][0] for item in socket.getaddrinfo(hostname, None)}
    if not addresses or any(not address.startswith(("127.", "::1")) for address in addresses):
        raise SystemExit(f"{hostname} must resolve only to loopback addresses; got {addresses}")
print("PASS: Docker, Compose, Python, Node.js, npm, and local hostnames are available")
PY
}

case "${1:-help}" in
  env)
    python3 scripts/init_full_env.py
    ;;
  check)
    check_prerequisites
    ;;
  deps)
    command -v npm >/dev/null 2>&1 || { echo "npm is required." >&2; exit 1; }
    npm ci
    ;;
  config)
    require_env
    compose config --quiet
    compose config --format json | POC_STACK=full python3 scripts/verify_compose_target.py
    POC_STACK=full python3 scripts/project_compose.py validate
    echo "PASS: full stack Compose configuration is valid"
    ;;
  up)
    require_env
    check_prerequisites
    compose config --quiet
    dynamic_services=$(project_services)
    dynamic_postgres=$(project_postgres_services)
    compose up -d --wait metadata-db control-db postgres-a postgres-b $dynamic_postgres supavisor realtime rustfs imgproxy
    create_queues_schema postgres-a postgres-b $dynamic_postgres
    POC_STACK=full python3 scripts/ensure_bucket.py
    compose up -d --wait auth-a auth-b rest-a rest-b storage meta-a meta-b functions-a functions-b studio-a studio-b test-client $dynamic_services
    POC_STACK=full python3 scripts/prepare_projects.py
    POC_STACK=full python3 scripts/register_tenants.py --repeat
    POC_STACK=full python3 scripts/register_storage_tenants.py --repeat
    POC_STACK=full python3 scripts/prepare_test_fixtures.py
    POC_STACK=full python3 scripts/apply_storage_permissions.py
    POC_STACK=full python3 scripts/register_realtime_tenants.py --repeat
    POC_STACK=full python3 scripts/project_compose.py validate
    compose up -d --wait --no-deps --force-recreate api-gw
    api_port=$(sed -n 's/^API_GW_PORT=//p' "$ENV_FILE")
    studio_a_port=$(sed -n 's/^STUDIO_A_PORT=//p' "$ENV_FILE")
    studio_b_port=$(sed -n 's/^STUDIO_B_PORT=//p' "$ENV_FILE")
    echo "PASS: Project A and B services are running"
    echo "Project A API: http://poc-a.localhost:${api_port:-18000}"
    echo "Project B API: http://poc-b.localhost:${api_port:-18000}"
    echo "Studio A:      http://127.0.0.1:${studio_a_port:-18010}"
    echo "Studio B:      http://127.0.0.1:${studio_b_port:-18020}"
    ;;
  verify)
    require_env
    check_prerequisites
    compose config --quiet
    POC_STACK=full python3 scripts/register_tenants.py --repeat
    POC_STACK=full python3 scripts/register_storage_tenants.py --repeat
    POC_STACK=full python3 scripts/prepare_test_fixtures.py
    trap 'POC_STACK=full node scripts/verify_storage_persistence.mjs cleanup || echo "FAIL: could not remove leftover persistence rows" >&2; POC_STACK=full python3 scripts/prepare_test_fixtures.py catalog-fixtures remove || echo "FAIL: could not remove Catalog Project test fixtures" >&2' EXIT
    POC_STACK=full python3 scripts/prepare_test_fixtures.py catalog-fixtures install
    POC_STACK=full python3 scripts/apply_storage_permissions.py
    POC_STACK=full python3 scripts/register_realtime_tenants.py --repeat
    POC_STACK=full python3 scripts/project_compose.py render
    POC_STACK=full python3 scripts/project_compose.py validate
    POC_STACK=full python3 scripts/verify_realtime.py --database-only
    POC_STACK=full python3 scripts/prepare_projects.py
    POC_STACK=full python3 scripts/verify.py
    node scripts/verify_services.mjs --phase all
    POC_STACK=full node scripts/verify_storage_access.mjs --project-ids poc-a,poc-b
    for project_id in poc-a poc-b; do
      node scripts/verify_project.mjs --id "$project_id" --phase realtime
    done
    dynamic_project_ids=$(project_ids)
    for project_id in $dynamic_project_ids; do
      POC_STACK=full python3 scripts/verify_project_sql.py --id "$project_id"
      studio_port=$(POC_STACK=full python3 scripts/project_compose.py studio-port "$project_id")
      PROJECT_STUDIO_PORT="$studio_port" node scripts/verify_project.mjs --id "$project_id" --phase all
      POC_STACK=full node scripts/verify_storage_access.mjs --project-ids "$project_id"
    done
    POC_STACK=full node scripts/verify_storage_persistence.mjs prepare
    dynamic_postgres=$(project_postgres_services)
    compose restart --timeout 30 postgres-a postgres-b $dynamic_postgres
    compose up -d --wait postgres-a postgres-b $dynamic_postgres
    POC_STACK=full python3 scripts/verify_realtime.py --wait-for-recovery --database-only
    node scripts/verify_services.mjs --phase persistence
    for project_id in poc-a poc-b; do
      node scripts/verify_project.mjs --id "$project_id" --phase realtime
    done
    for project_id in $dynamic_project_ids; do
      studio_port=$(POC_STACK=full python3 scripts/project_compose.py studio-port "$project_id")
      PROJECT_STUDIO_PORT="$studio_port" node scripts/verify_project.mjs --id "$project_id" --phase persistence
      PROJECT_STUDIO_PORT="$studio_port" node scripts/verify_project.mjs --id "$project_id" --phase realtime
    done
    compose up -d --wait --force-recreate postgres-a postgres-b $dynamic_postgres rustfs
    POC_STACK=full python3 scripts/register_storage_tenants.py --repeat
    POC_STACK=full python3 scripts/apply_storage_permissions.py
    POC_STACK=full node scripts/verify_storage_persistence.mjs verify
    echo "PASS: SQL, Auth, REST/RLS, GraphQL, pgvector, Storage/RustFS, Realtime, Edge Functions, and persistence checks passed"
    ;;
  verify-quiet)
    require_env
    check_prerequisites
    umask 077
    if [ -L .projects ]; then
      echo "Refusing symlinked state directory" >&2
      exit 1
    fi
    mkdir -p .projects
    LOG_FILE=$(mktemp "$PROJECT_DIR/.projects/verify.XXXXXX")
    echo "Running quiet verification; full output saved to $LOG_FILE"
    if "$0" verify > "$LOG_FILE" 2>&1; then
      status=0
      echo "PASS: verification completed"
    else
      status=$?
      echo "FAIL: verification failed with status $status" >&2
    fi
    exit "$status"
    ;;
  ps)
    require_env
    compose ps
    ;;
  logs)
    require_env
    shift
    compose logs --tail=120 "$@"
    ;;
  stop)
    require_env
    compose stop
    ;;
  down)
    require_env
    compose down
    echo "Stopped and removed only the $PROJECT_NAME containers and network; named volumes were retained."
    ;;
  help|--help|-h)
    cat <<'HELP'
Usage: scripts/full-stack.sh <command>

  env      Generate a private .env.dev without overwriting an existing file
  check    Check Docker, Python, Node.js, npm, and local hostnames
  deps     Install the pinned JavaScript verification dependency
  config   Validate the Compose configuration
  up       Start the isolated stack and register its Supavisor, Storage, and Realtime tenants
  verify   Run real A/B service, isolation, SQL, restart, and persistence checks
  verify-quiet  Same as verify, but only show PASS/FAIL lines and save full output to a private .projects/verify.* file
  ps       Show only this stack's containers
  logs     Show logs, optionally filtered by service name
  stop     Stop this stack while keeping its containers and volumes
  down     Remove this stack's containers and network, retaining all named volumes

The SQL-only PoC continues to use `docker compose up` and its separate `.env` file.
HELP
    ;;
  *)
    echo "Unknown command: $1" >&2
    exit 2
    ;;
esac
