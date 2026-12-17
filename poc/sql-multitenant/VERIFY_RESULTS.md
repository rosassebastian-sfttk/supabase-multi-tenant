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

The separate project-management API from another pull request is not part of the integrated `dev` base, so it was not included in this verification.
