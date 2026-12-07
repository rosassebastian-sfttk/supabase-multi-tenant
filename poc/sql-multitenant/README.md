# Local two-project Supabase development stack

This directory contains a reproducible Docker Compose environment for exercising two isolated Supabase projects behind one local HTTP gateway and one SQL pooler. It is a development proof of concept, not a production deployment or a complete implementation of the project's final service inventory.

## Current implementation

Project A and project B each have a dedicated Supabase PostgreSQL container, GoTrue Auth, PostgREST, postgres-meta, Studio, and Edge Runtime. Envoy, Supavisor, Realtime, Storage API, imgproxy, and RustFS are shared. Storage metadata and Realtime tenant configuration use separate internal control databases; project files live in RustFS under Storage-managed tenant paths. The SQL database in each dedicated project container is named `postgres`.

Each Project has its own login on its own host (see "Project login" below). A central login also still works. A shared **Identity Service** (one more GoTrue instance, data in the `auth` schema of the control database) holds Member credentials, and the **Token Exchange** (`exchange/`, a small Node service) turns a Member's login session into a short-lived token for one Project. Memberships (Member, Project, Role) live in `identity.memberships` in the control database. The Role is `viewer` or `editor`, and each Project's database enforces it with its own `viewer` and `editor` Postgres roles. See `docs/adr/0001-central-identity-with-per-project-tokens.md` and `docs/adr/0002-role-enforced-by-database-grants.md` at the repository root.

| Component           | Image pinned in `.env.full.example`      | Local exposure                                                                                                                                              |
| ------------------- | ---------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| PostgreSQL          | `supabase/postgres:17.6.1.136`           | Internal to the Compose network                                                                                                                             |
| Supavisor           | `supabase/supavisor:2.9.13`              | Session `127.0.0.1:25432`, transaction `127.0.0.1:26543`, admin API `127.0.0.1:24000`                                                                       |
| GoTrue              | `supabase/gotrue:v2.197.0`               | One per Project (signup disabled; admin APIs `127.0.0.1:18031`, `127.0.0.1:18032`) plus the Identity Service (admin API `127.0.0.1:18030`); routed by Envoy |
| Token Exchange      | `node:24-alpine` running `exchange/`     | Routed by Envoy on the identity host                                                                                                                        |
| PostgREST           | `postgrest/postgrest:v14.18`             | Routed by Envoy                                                                                                                                             |
| Realtime            | `supabase/realtime:v2.148.3`             | Routed by Envoy; local admin API `127.0.0.1:14001`                                                                                                          |
| Storage API         | `supabase/storage-api:v1.89.12`          | Routed by Envoy; local admin API `127.0.0.1:18001`                                                                                                          |
| imgproxy            | `darthsim/imgproxy:v4.0.21`              | Internal to the Compose network                                                                                                                             |
| postgres-meta       | `supabase/postgres-meta:v0.100.0`        | Internal to the Compose network, one per project                                                                                                            |
| Edge Runtime        | `supabase/edge-runtime:v1.77.9`          | Routed by Envoy, one per project                                                                                                                            |
| Studio              | `supabase/studio:2026.11.02-sha-a05e7ec` | `127.0.0.1:18010` (A), `127.0.0.1:18020` (B)                                                                                                                |
| Envoy               | `envoyproxy/envoy:v1.39.6`               | `127.0.0.1:18000`                                                                                                                                           |
| RustFS              | `rustfs/rustfs:1.0.4`                    | S3 API `127.0.0.1:29000`                                                                                                                                    |
| Internal PostgreSQL | `postgres:17.6-alpine`                   | No host ports                                                                                                                                               |

Tags are explicitly pinned for repeatable local development. Review compatibility and release notes before changing them together. `.env.dev` contains generated credentials and stays outside Git.

## Local contracts

The gateway selects a project from the exact request hostname:

| Host        | API base URL                      | Studio                   |
| ----------- | --------------------------------- | ------------------------ |
| Identity    | `http://identity.localhost:18000` | none                     |
| A (`poc-a`) | `http://poc-a.localhost:18000`    | `http://127.0.0.1:18010` |
| B (`poc-b`) | `http://poc-b.localhost:18000`    | `http://127.0.0.1:18020` |

The Project API paths are `/rest/v1`, `/graphql/v1`, `/storage/v1`, `/realtime/v1`, and `/functions/v1`. On the Project hosts, only `/auth/v1/token`, `/auth/v1/user` and `/auth/v1/logout` are routed; other `/auth/v1` paths, including signup and admin, return 404. Realtime WebSocket upgrades use the same project-specific host. The identity host serves only `/auth/v1/{token,signup,user,logout,settings,health}` (to the Identity Service) and `/exchange/v1/token` (to the Token Exchange). Unknown hosts, unconfigured paths, and public paths to service administration endpoints fail closed. Envoy overwrites the forwarded-host value from the validated authority; the storage test includes a client-supplied forwarded-host attempt.

### Project login

Create a User with the Project's admin API, which listens on loopback only (`127.0.0.1:18031` for A, `127.0.0.1:18032` for B): `POST /admin/users` with the Project's `service_role` key as bearer and `{ "email", "password", "role": "viewer" | "editor", "email_confirm": true }`. Without `role` the User is a `viewer`. The User then signs in on the Project host with `supabase.auth.signInWithPassword`. Access tokens last 5 minutes.

### Login and Token Exchange

A Member logs in once at the identity host, then asks for a token for each Project they use:

1. `POST http://identity.localhost:18000/auth/v1/token?grant_type=password` with `{ "email", "password" }` returns a central session `access_token`. Identity signup is closed.
2. `POST http://identity.localhost:18000/exchange/v1/token` with `Authorization: Bearer <session token>` and `{ "project": "poc-a" }` returns `{ access_token, token_type, expires_in }`. The token lasts 5 minutes (`expires_in` is 300), is signed with that Project's JWT secret, and carries the Member's central ID as `sub` and the Role (`viewer` or `editor`) as `role`.
3. The client sends that token to the Project through the gateway. The other Project rejects it.

Refusals: 401 for a missing, invalid or expired session, or a deleted Member; 400 for a Project name other than `poc-a` or `poc-b`; 403 for a banned Member or one without a Membership in that Project. Membership, ban and deletion are checked on every exchange, so a change applies at the next exchange. A token already issued stays valid until it expires.

Use one supabase-js client per Project, with the exchanged token and that Project's generated anon/publishable key, and exchange again before the token expires:

```ts
import { createClient } from '@supabase/supabase-js'

const tokens = { 'poc-a': '<token from the exchange>', 'poc-b': '<token from the exchange>' }

const supabaseA = createClient('http://poc-a.localhost:18000', '<TENANT_A_ANON_KEY>', {
  accessToken: async () => tokens['poc-a'],
})
const supabaseB = createClient('http://poc-b.localhost:18000', '<TENANT_B_ANON_KEY>', {
  accessToken: async () => tokens['poc-b'],
})
```

Local seeding creates one Member, `member@example.test` (password `SEED_MEMBER_PASSWORD` in `.env.dev`), who is a `viewer` in `poc-a` and an `editor` in `poc-b`. `scripts/seed_identity.py` runs during `up` and `verify` and leaves existing Memberships alone on later runs. Other Members and Memberships are managed with the Identity admin API and SQL on the control database; there is no admin UI.

### Viewer and editor in a Project

`init/roles-viewer-editor.sql` is idempotent and `scripts/prepare_test_fixtures.py` applies it to each Project database. It creates `viewer` and `editor` as `NOINHERIT` roles that are not members of `authenticated`, grants them to the PostgREST authenticator role, and gives both read access to tables (REST and GraphQL) while only `editor` can write. Default privileges apply the same table rule to tables created later. `viewer` can execute GraphQL functions, but functions in `public` (including later ones) are executable by `editor` only, so a `viewer` needs an explicit `EXECUTE` grant for each read function, as the fixtures give for `nearest_vector_probe`. Postgres, not the gateway, refuses a `viewer` write. Row-level security policies must name `viewer` and `editor` (the fixtures do) and compare the token's `sub` to the owner column. Application tables must not have foreign keys to the Project's `auth.users`, because a Member has no row there.

The Token Exchange holds both Project JWT secrets. That is an accepted risk in this proof of concept, not a mitigated one.

The local SQL application identities are `project_a_user.poc-a` and `project_b_user.poc-b`. Both connect to database `postgres` through Supavisor using the project-specific password in `.env.dev`. The session and transaction endpoints share the same tenant registry. Direct project PostgreSQL ports are not published.

Supavisor registration, Storage tenant registration, and Realtime tenant registration are currently performed by local Python scripts using their service admin APIs. Their admin ports are bound to loopback and must not be published or exposed through Envoy. Studio is also loopback-only in this local stack; this proof of concept does not implement the final internal-admin identity provider or a project control plane. Keep `service_role`, database admin, and service admin credentials in server-side/local-only contexts. They must never be put in a browser client or committed.

## Start and verify

Requirements: Docker Engine/Desktop with Compose v2, Python 3.10+, Node.js 20+, npm, and working loopback resolution for `*.localhost`. From this directory:

```sh
./scripts/full-stack.sh check
./scripts/full-stack.sh env
./scripts/full-stack.sh deps
./scripts/full-stack.sh config
./scripts/full-stack.sh up
./scripts/full-stack.sh verify
```

`env` creates `.env.dev` once, with unique A/B JWT keys and other random credentials, using mode `0600`; it refuses to overwrite an existing file and never prints secret values. The file is ignored by the directory's `.gitignore`. Keep the existing `.env` for the SQL-only PoC separate. The full-stack script always uses the fixed Compose project `supabase-multitenant-dev`, its own network, and its own named volumes.

Useful operations:

```sh
./scripts/full-stack.sh ps
./scripts/full-stack.sh logs api-gw
./scripts/full-stack.sh stop
./scripts/full-stack.sh down
```

`stop` stops this stack. `down` removes only this stack's containers and network and retains named volumes. Neither command targets the original Supabase Compose project or the SQL-only PoC. There is intentionally no volume-deletion command in this script; inspect the Compose project and backups before manually deleting any data.

## What `verify` exercises

A successful run checks:

- The Identity Service: the seeded Member logs in at the identity host, identity signup is refused, unconfigured identity paths return 404, and a Membership with a Role other than `viewer` or `editor` is rejected by the database.
- Project login: signup is disabled and signup and admin paths return 404 on the Project hosts; a User signs in, reads their own account and signs out; the token carries the Role (default `viewer`), lasts 5 minutes and cannot be changed by the User; the same email is a separate User in each Project; and setup turns `authenticated` users into `viewer`.
- The Token Exchange, through the gateway: one login gives a `viewer` token for A and an `editor` token for B; the token lifetime is at most 5 minutes and `sub` is the central Member ID; a `viewer` reads in A and cannot write; an `editor` reads and writes in B with owner-scoped rows; a token for A is rejected at B; an expired token is rejected; and an unknown Project name, an invalid or expired session, and a Member without a Membership are refused.
- Exchange hardening: a new, changed or revoked Membership applies at the next exchange; a stored Role other than `viewer` or `editor` never gets a token; a banned or deleted Member is refused; the exchange's database role can only read Memberships and Member status; and the exchange process holds only the two Project JWT secrets and the Identity verification secret.
- `viewer` and `editor` in each Project: a `viewer` reads through REST, GraphQL and a read RPC, and its REST, GraphQL and RPC writes are refused, with the check telling a missing GRANT from a row-level security failure; an `editor` writes and a forged owner is refused by RLS; the roles do not inherit from `authenticated`; running the setup script again changes nothing and removes a stale `viewer` write grant; and a table or function created after setup follows the same rules.
- Ownership: an `editor` manages only their own records and objects, a `viewer` only reads their own, and nobody can create or move one into another User's name.
- Repeatable Supavisor tenant registration for A and B; session/transaction SQL routing; effective database, role, and project marker; rejection of invalid passwords, crossed credentials, changed usernames/database targets, and unknown tenants; per-tenant client limits; and recovery after Supavisor restart.
- Separate A/B REST and GraphQL results; pgvector nearest-neighbor RPC; and owner-scoped RLS.
- Realtime Broadcast, Presence, and a published Postgres Changes table; A received its unique CDC probe and B did not. The JS verifier waits for the server to confirm the Postgres Changes subscription before sending the probe. This follows the [Realtime Postgres Changes guidance](https://supabase.com/docs/guides/realtime/postgres-changes); the fixture's row access is still governed by its database RLS policies.
- Shared Storage tenant registration; uploads and reads for same-named private objects in A/B; rejection of a cross-project credential; RustFS persistence; image transformation through imgproxy; and server-derived host routing despite a spoofed forwarded-host header.
- Project-specific Edge Function invocation, each querying its assigned REST/Postgres project; cross-project JWT rejection; Studio health; and denial of internal Realtime, Storage, and postgres-meta routes through the public gateway.
- A/B project marker, Auth health, and Storage object availability after restarting both project PostgreSQL containers.

The check scripts exit non-zero on a failed assertion. `verify` seeds the Member, then runs the Identity checks (`scripts/verify_identity.py`), the SQL PoC verification, the service checks, and database restart/persistence checks. It is a local functional suite, not load testing or security certification.

## Scope still open

Passing these tests validates this A/B local base and only the behaviors listed above. It does not complete the final all-services acceptance criteria. Member tokens and Roles are not yet implemented for Realtime or Edge Functions. Storage follows the same split as the database (ADR 0003): a `viewer` token reads objects and its writes are refused by a table GRANT, an `editor` token reads and uploads, and a token for one Project does not work in the other. Inside a Project, objects and the fixture records are private to their owner, with no per-bucket or per-prefix rules: an `editor` manages their own and a `viewer` only reads their own. To give an object to a `viewer`, an administrator uploads it with the `service_role` key and sets `storage.objects.owner_id` by SQL. No check exercises Realtime or Edge Functions with a Member token. The `service_role` and anon keys keep working as before. In particular, the repository still needs a versioned inventory and acceptance matrix for Cron, Queues, logging/observability, and any other capabilities enabled by the selected fork; full Storage signed URL, replacement, deletion, and policy cases; private Realtime channel authorization and reconnection; Auth email/recovery/provider flows; managed Edge Function upload, per-project secret lifecycle, and update flow; admin authorization and project lifecycle; broad Studio authorization; and a clean-install export/restore proof including users, roles, extensions, functions, and Storage objects.

The current `tenant-probe` Edge Function is a test fixture. The two tenants are provisioned by scripts rather than a dynamic management service. The RLS tables are fixtures, not a claim that every future application table will automatically have safe policies. The stack has not been tested in Minikube or deployed to an external cluster. No cluster-specific configuration or credentials belong in this directory.

## Directory map

- `compose.yaml` and `.env.example`: SQL-only Supavisor PoC; keep its environment and volumes separate.
- `compose.full.yaml`, `.env.full.example`, and `scripts/full-stack.sh`: full local A/B candidate stack and commands.
- `init/`: database bootstrap and project-specific test fixtures; `identity.sql` (Memberships and the Token Exchange's database role) and `roles-viewer-editor.sql` (per-Project `viewer` and `editor` setup).
- `envoy/multitenant.yaml`: exact-host HTTP/WebSocket routes (Project hosts and the identity host) and default-deny behavior.
- `exchange/`: the Token Exchange service.
- `functions/tenant-probe/`: project-specific Edge Function fixture.
- `scripts/register_*.py`: idempotent local Supavisor, Storage, and Realtime tenant registration.
- `scripts/seed_identity.py`: idempotent seed of the local Member and Memberships.
- `scripts/verify_identity.py`, `scripts/verify.py` and `scripts/verify_services.mjs`: Identity, SQL and service-level integration checks.
