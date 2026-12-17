# Storage integration verification

## Isolated environments

- Full stack Compose project `storage-pr3-validation`, with its own `storage-pr3-validation-net`, ports `31000` through `31010`, generated credentials, SQLite project catalog, and project-scoped PostgreSQL, control, and RustFS volumes.
- SQL-only Supavisor project `storage-pr3-sql-validation`, with its own Compose network, ports `31100` through `31102`, generated credentials, and named volumes.
- Envoy configuration validation used the project's pinned image `envoyproxy/envoy:v1.39.6`.

No credentials or generated keys are included in this report.

## Commands completed successfully

```sh
POC_COMPOSE_PROJECT_NAME=storage-pr3-validation POC_STACK=full ./scripts/full-stack.sh config
POC_COMPOSE_PROJECT_NAME=storage-pr3-validation POC_STACK=full ./scripts/full-stack.sh up
POC_COMPOSE_PROJECT_NAME=storage-pr3-validation python3 scripts/projects.py create --id poc-c --name "Storage PR3 validation"
POC_COMPOSE_PROJECT_NAME=storage-pr3-validation POC_STACK=full ./scripts/full-stack.sh verify

COMPOSE_PROJECT_NAME=storage-pr3-sql-validation docker compose \
  --project-name storage-pr3-sql-validation --env-file .env --file compose.yaml up -d --wait
COMPOSE_PROJECT_NAME=storage-pr3-sql-validation python3 scripts/register_tenants.py --repeat
COMPOSE_PROJECT_NAME=storage-pr3-sql-validation python3 scripts/verify.py
```

The full-stack suite completed with `poc-a`, `poc-b`, and the automatically provisioned `poc-c` in `ready` state. The SQL-only PoC registered both tenants twice and passed its session and transaction routing checks.

## Coverage and results

- Compose rendered successfully and the exact pinned Envoy image accepted the generated configuration. Generated Envoy and credential paths are owner-only, with file mode `0600` and directory mode `0700`.
- Project provisioning used the SQLite catalog, stored secret references, and existing Compose and Envoy generators. `poc-c` received its dedicated PostgreSQL, Auth, REST, metadata, Edge Runtime, and Studio services, plus Storage tenant registration, membership policies, and Realtime registration without hand-editing generated files.
- Auth identities and signing keys remain project-specific. Viewer/editor role behavior, owner-scoped application-table RLS, REST, GraphQL, pgvector, Realtime, Edge Functions, Studio, postgres-meta, and crossed-project credentials passed for A, B, and C.
- Storage role and membership tests passed for A, B, and C. A project viewer remained read-only with an admin bucket membership. Editors needed an editor/admin membership to write and could replace or delete only their own objects. Bucket admins managed other objects and members while self-membership changes were rejected. Removing membership revoked access and deleting Auth users cascaded memberships.
- Public object and image `GET` and `HEAD` requests passed without an API key. Signed URLs were object-bound, rejected tampering and expired URLs, and worked without an API key. Tests rejected private objects, users without membership, expired JWTs, and cross-project keys and tokens with authorization responses.
- Repeated permission reconciliation preserved objects and memberships and retained exactly one policy set. RustFS uploads, image transformation, and project-specific Storage routing passed.
- The suite verified Auth users, application rows, bucket memberships, and object bytes after database restarts and after recreating PostgreSQL and RustFS containers for A, B, and C.
- The SQL-only PoC initialization scripts and mounts were restored. Its `10-project-a.sh` and `10-project-b.sh` fixtures ran against fresh project volumes, the Supabase PostgreSQL role bootstrap ran before image migrations, and `scripts/verify.py` passed SQL tenant identity and credential-isolation checks.

The first test attempts exposed missing project app-password forwarding, insufficient privilege for the Storage policy reconciler, a missing schema-usage grant for viewer/editor, and cleanup/test-fixture assumptions that conflicted with bucket membership and the public gateway. Those were corrected before the successful runs above.

The Storage-specific results above document an earlier integration run. The project-management API has since been integrated into `dev` and was exercised in the Cron and Queues integration run below.

## Cron and Queues integration verification

### Isolated environment

- Full-stack Compose project `cron-pr9-fe7c193f` and network `cron-pr9-fe7c193f-net`, with host ports `32000` through `32010`, generated credentials, its own SQLite catalog, and project-scoped volumes.
- PostgreSQL image `supabase/postgres:17.6.1.136`.
- The existing `supabase-multitenant-dev` stack was stopped with its volumes retained for the isolated run, then restored. Validation and test operations used the isolated Compose project and catalog.

No credentials or generated keys are included in this report.

### Commands completed successfully

```sh
POC_COMPOSE_PROJECT_NAME=cron-pr9-fe7c193f ./scripts/full-stack.sh check
POC_COMPOSE_PROJECT_NAME=cron-pr9-fe7c193f ./scripts/full-stack.sh config
POC_COMPOSE_PROJECT_NAME=cron-pr9-fe7c193f ./scripts/full-stack.sh up
POC_COMPOSE_PROJECT_NAME=cron-pr9-fe7c193f ./scripts/full-stack.sh verify
POC_COMPOSE_PROJECT_NAME=cron-pr9-fe7c193f python3 -m pytest -q tests/test_admin_api.py
POC_COMPOSE_PROJECT_NAME=cron-pr9-fe7c193f ADMIN_API_E2E_REQUIRE_NEW=1 \
  ADMIN_API_E2E_PROJECT_ID=cron-api-review-2026-12-17 \
  ADMIN_API_E2E_PROJECT_NAME='Cron API Review 2026-12-17' \
  .venv-admin/bin/python scripts/verify_admin_api_e2e.py
POC_COMPOSE_PROJECT_NAME=cron-pr9-fe7c193f ./scripts/check_upgrade_repeat.sh
```

The administrative API unit suite passed 13 tests. The HTTP end-to-end check created a new project through the administrative API and verified provisioning, restart recovery, authorization, and idempotent repeat creation. The full-stack verification passed for A, B, and both ready projects in the isolated catalog.

### Coverage and results

- The Compose configuration guard confirmed the configured project, network, and project-scoped volumes. A negative smoke test that forced Compose to report the default project name failed with the expected project mismatch.
- Cron jobs with matching names executed only in their own project databases. Queue names and messages were isolated between projects. Individual and batch send, read, archive, delete, and pop operations passed for `editor` and `service_role`.
- Database grants rejected `viewer`, `anon`, and `authenticated` for Queue operations. Cross-project tokens received authorization denials. Connection errors and timeouts were not counted as authorization results.
- Repeating project setup preserved Cron jobs, pending and archived Queue messages, and application data. PostgreSQL restarts preserved those records and Cron continued to execute.
- Existing Auth, Storage membership and persistence, Realtime including private deletes, Edge Function, project creation, and project service checks passed in the same isolated full-stack verification.
- Python and shell syntax checks, Node.js syntax checks, Prettier checks for supported changed file types, and `git diff --check` passed.

The Cron and Queues configuration is idempotent and applies to existing and new project databases. Cron management remains a database-administrator SQL operation. Queue users share queues within one project, and the current setup has no per-user queue ownership, cross-project messaging, automatic purge, or queue-management UI. Editors retain the `pgmq` management privileges needed by this local setup, including broader SQL management such as dropping or purging queues.
