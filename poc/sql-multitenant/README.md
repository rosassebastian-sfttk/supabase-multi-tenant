# Local two-project Supabase development stack

This directory contains a reproducible Docker Compose environment for exercising isolated Supabase projects behind one local HTTP gateway and one SQL pooler. Projects A and B are the fixed base; additional projects can be provisioned locally from the CLI. This is a development proof of concept, not a production deployment or a complete implementation of the project's final service inventory.

## Current implementation

Project A and project B each have a dedicated Supabase PostgreSQL container, GoTrue Auth, PostgREST, postgres-meta, Studio, and Edge Runtime. Envoy, Supavisor, Realtime, Storage API, imgproxy, and RustFS are shared. Storage metadata and Realtime tenant configuration use separate internal control databases; project files live in RustFS under Storage-managed tenant paths. Realtime tenant registration reads the same project catalog used for provisioning, and connects to each project's own PostgreSQL service. Newly provisioned catalog projects receive Realtime configuration automatically. The SQL database in each dedicated project container is named `postgres`.

Application authentication is independent for each Project. Each Project's GoTrue holds its own Users, passwords and signing keys, so Projects share no credentials and B refuses tokens issued by A. The local Admin API has a separate administrator identity that cannot be authenticated by a Project JWT. A User's Role is `viewer` or `editor`: GoTrue stores it on the User and puts it in the token's `role` claim, and each Project's database enforces it with its own `viewer` and `editor` Postgres roles.

Storage API and RustFS are shared services, while every database has its own Storage tenant registration and bucket metadata. Private object reads require bucket membership. A project `viewer` remains read-only even with an `admin` bucket membership. A project `editor` needs an `editor` or `admin` membership to write, and can replace or delete only objects they own. A bucket admin can manage objects and other members, but cannot change or remove their own membership. An operator assigns each bucket's first admin. Public object and image `GET`/`HEAD` routes and signed-object `GET` routes work without an API key. Envoy access logs omit request paths and query strings so signed tokens are not logged.

| Component           | Image pinned in `.env.full.example`      | Local exposure                                                                                                        |
| ------------------- | ---------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| PostgreSQL          | `supabase/postgres:17.6.1.136`           | Internal to the Compose network                                                                                       |
| Supavisor           | `supabase/supavisor:2.9.13`              | Session `127.0.0.1:25432`, transaction `127.0.0.1:26543`, admin API `127.0.0.1:24000`                                 |
| GoTrue              | `supabase/gotrue:v2.197.0`               | One per Project; signup and login routed by Envoy; admin listeners on `127.0.0.1:18031` (A) and `127.0.0.1:18032` (B) |
| PostgREST           | `postgrest/postgrest:v14.18`             | Routed by Envoy                                                                                                       |
| Realtime            | `supabase/realtime:v2.148.3`             | Routed by Envoy; local admin API `127.0.0.1:14001`                                                                    |
| Storage API         | `supabase/storage-api:v1.89.12`          | Routed by Envoy; local admin API `127.0.0.1:18001`                                                                    |
| imgproxy            | `darthsim/imgproxy:v4.0.21`              | Internal to the Compose network                                                                                       |
| postgres-meta       | `supabase/postgres-meta:v0.100.0`        | Internal to the Compose network, one per project                                                                      |
| Edge Runtime        | `supabase/edge-runtime:v1.77.9`          | Routed by Envoy, one per project                                                                                      |
| Studio              | `supabase/studio:2026.11.02-sha-a05e7ec` | `127.0.0.1:18010` (A), `127.0.0.1:18020` (B)                                                                          |
| Envoy               | `envoyproxy/envoy:v1.39.6`               | `127.0.0.1:18000`                                                                                                     |
| RustFS              | `rustfs/rustfs:1.0.4`                    | S3 API `127.0.0.1:29000`                                                                                              |
| Internal PostgreSQL | `postgres:17.6-alpine`                   | No host ports                                                                                                         |

Tags are explicitly pinned for repeatable local development. Review compatibility and release notes before changing them together. `.env.dev` contains generated credentials and stays outside Git.

## Local contracts

The gateway selects a project from the exact request hostname:

| Host        | API base URL                   | Studio                   |
| ----------- | ------------------------------ | ------------------------ |
| A (`poc-a`) | `http://poc-a.localhost:18000` | `http://127.0.0.1:18010` |
| B (`poc-b`) | `http://poc-b.localhost:18000` | `http://127.0.0.1:18020` |

The Project API paths are `/rest/v1`, `/graphql/v1`, `/storage/v1`, `/realtime/v1`, and `/functions/v1`. Envoy validates each Project's JWT before forwarding authenticated requests. Public object and image `GET`/`HEAD`, signed-object `GET`, and CORS preflight requests have narrow route-specific exceptions. The access log records authority, method, and status without the path or query string. On A and B, Envoy routes `/auth/v1/signup`, `/token`, `/user`, `/logout`, `/admin/users`, and `/admin/users/:id` to that Project's GoTrue. The admin user-management endpoints require that Project's `service_role` key. The CLI-generated Project route forwards `/auth/v1/` to that Project's GoTrue. Unsupported Auth paths on A and B, unknown hosts, and direct internal service-administration paths fail closed. Realtime WebSocket upgrades use the same project-specific host. Envoy overwrites the forwarded-host value from the validated authority; the storage test includes a client-supplied forwarded-host attempt.

### Realtime permissions and project registration

Project registration reads the same catalog used by `scripts/projects.py`. Each project has its own PostgreSQL publication and replication slot. Creating a project applies the Realtime permissions and registers its database automatically.

Run `POC_STACK=full python3 scripts/apply_realtime_permissions.py` to reconcile permissions on existing databases. The script preserves rows and existing publication tables. The `supabase_realtime` publication streams INSERT, UPDATE, and TRUNCATE. A trigger sends DELETE notifications to the owner's private Broadcast topic. Private topic policies allow viewer and editor sessions to read their own topic and prevent clients from publishing to owner topics.

`./scripts/full-stack.sh verify` checks actual delivery, cross-project isolation, owner-scoped changes, private channel authorization, and recovery after database restarts.

## Project login

Users can register independently on each Project host with `supabase.auth.signUp`. A new account receives the `viewer` role, even if the signup request includes a different role. To create or promote an `editor`, use that Project's Auth admin API with its `service_role` key. The loopback admin listeners are `127.0.0.1:18031` for A and `127.0.0.1:18032` for B. The gateway also routes `POST /auth/v1/admin/users` and `PUT` or `DELETE /auth/v1/admin/users/:id`; these requests still require the Project's `service_role` key. Access tokens last 5 minutes.

Manage Users through the same Project's Auth admin API. `PUT /admin/users/:id` changes the Role or bans a User, and `DELETE /admin/users/:id` removes one. Studio's Users page lists Users, but its create, delete, ban, MFA, invite, magic link, recover and OTP actions are not covered by this PoC. Use the admin API for user creation and role changes.

To sign in with supabase-js, use one client per Project with that Project's generated anon key:

```ts
import { createClient } from '@supabase/supabase-js'

const supabaseA = createClient('http://poc-a.localhost:18000', '<TENANT_A_ANON_KEY>')
const { data: signup, error: signupError } = await supabaseA.auth.signUp({ email, password })
const { data, error } = await supabaseA.auth.signInWithPassword({ email, password })
```

A Role change or a ban applies at the next token refresh; a token already issued stays valid until it expires. The same email in A and B is two unrelated Users, and a token or refresh token from one Project is refused by the other.

### Create an additional local project

After initializing `.env.dev`, create a project without editing the Compose or Envoy files by hand:

```sh
python3 scripts/projects.py create --id poc-c --name "Project C"
python3 scripts/projects.py list
python3 scripts/projects.py status --id poc-c
python3 scripts/projects.py verify --id poc-c
```

Project IDs use lowercase letters and numbers separated by single hyphens, up to 48 characters. The existing `poc-a` and `poc-b` IDs are reserved. A repeated `create` with the same ID and name resumes incomplete provisioning or re-verifies a ready project; a different name is rejected. The catalog records completed steps and the last error so a failed attempt can be retried. Projects in a failed state are not published by Envoy.

The CLI creates project-specific PostgreSQL, Auth, REST, postgres-meta, Edge Runtime, and Studio services. It installs the same `viewer` and `editor` roles, owner-scoped record policies, Storage bucket-membership table and policies, and registers the project's Storage tenant. Supavisor, Storage, Realtime, Envoy, imgproxy, and RustFS remain shared, matching the current PoC architecture. Local `.projects/catalog.sqlite3`, credential files, generated service environment files, Compose configuration, and Envoy configuration are kept out of Git. The catalog and credential files use owner-only permissions; service environment files are also owner-only. `.env.dev` continues to hold shared and A/B settings and is not rewritten when adding a project. The CLI prints the public anon key and API/Studio URLs after success; service-role keys, JWT secrets, and database passwords remain in private local files.

`./scripts/full-stack.sh up`, `ps`, and `verify` include catalog projects. `verify` checks each dynamic project's SQL credentials, Auth/REST boundaries, GraphQL, pgvector, same-topic Realtime isolation, Storage, Edge Function, Studio/meta routing, and database/Auth/Storage availability after a PostgreSQL restart. `down` removes this Compose stack's containers and network but retains its named volumes, catalog, and project credentials. Project deletion, suspension, and credential rotation are not implemented.

### Local administrator HTTP API

The Admin API offers a local HTTP interface over the same SQLite project catalog, credential files, Compose/Envoy generators, and file lock used by `scripts/projects.py`. It listens on `127.0.0.1:18040` and is not published through Compose or Envoy. Configure the local administrator only after creating `.env.dev`:

```sh
./scripts/full-stack.sh env
python3 -m venv .venv-admin
.venv-admin/bin/python -m pip install -r requirements-admin.lock
./scripts/admin-api.sh configure-admin
ADMIN_API_ALLOWED_ORIGINS=http://127.0.0.1:5173 ./scripts/admin-api.sh serve
```

The setup command asks for a username and password without echoing the password. It stores an Argon2id hash in `.projects/admin.json`, with file mode `0600` and a private parent directory. The API refuses to start when the account file is missing or readable by other local users. To replace the account, run `./scripts/admin-api.sh configure-admin --force`. The default browser origin is explicitly `http://127.0.0.1:5173`. Set `ADMIN_API_ALLOWED_ORIGINS` to a comma-separated list of exact origins for a different UI address. Wildcard origins are rejected. `ADMIN_API_PORT` can select a different local port; the bind address remains loopback.

With the full stack running, run the real HTTP integration check with `.venv-admin/bin/python scripts/verify_admin_api_e2e.py`. It starts a temporary API server, tests real A/B Auth user tokens, browser protections, concurrent HTTP and CLI requests, and recovery after an API restart. The HTTP-created project remains in the shared catalog because project deletion is outside this API. Set `ADMIN_API_E2E_PROJECT_ID`, `ADMIN_API_E2E_PROJECT_NAME`, and `ADMIN_API_E2E_REQUIRE_NEW=1` to require a new project for a full provisioning run. The test removes its temporary administrator and A/B test users.

The API contract is committed at [`docs/admin-api.openapi.json`](docs/admin-api.openapi.json). Regenerate it after contract changes with `./scripts/admin-api.sh openapi --output docs/admin-api.openapi.json`. All responses use JSON. Error responses have the shape `{"error":{"code":"...","message":"..."}}`.

| Method and path                    | Purpose                                                                                       |
| ---------------------------------- | --------------------------------------------------------------------------------------------- |
| `POST /admin/v1/auth/login`        | Validate the local account, set the HttpOnly session cookie, and return a CSRF token.         |
| `POST /admin/v1/auth/logout`       | Revoke the current session.                                                                   |
| `GET /admin/v1/auth/me`            | Restore the administrator identity and current CSRF token after a page reload.                |
| `GET /admin/v1/projects`           | List base and catalog projects.                                                               |
| `POST /admin/v1/projects`          | Queue or resume project provisioning. The body accepts only `id` and `name`.                  |
| `GET /admin/v1/projects/{id}`      | Read state, completed provisioning steps, safe errors, and public project connection details. |
| `GET /admin/v1/projects/{id}/health` | Inspect the running state and real responsiveness of every dedicated and shared service.     |
| `GET /admin/v1/projects/{id}/logs`   | Read recent logs for a project service, with limits, timeouts, and secret redaction.         |

The health endpoint checks dedicated and shared services using bounded probes. A running container alone does not establish readiness. The logs endpoint accepts a catalog service name, `limit` from 1 to 1000 and `timeout` from 1 to 120 seconds. It returns at most 256 KiB of captured output. Shared services currently have no trusted per-project log attribution, so their project log results are empty. Dedicated logs are redacted before returning them. Both endpoints require the administrator session cookie.

Start the API with `./scripts/admin-api.sh serve` after configuring the administrator with `./scripts/admin-api.sh configure-admin`. Sign in through `POST /admin/v1/auth/login` with the allowed Origin and `X-Admin-Login: 1` headers. Use the resulting cookie for `GET /admin/v1/projects/{id}/health` and `GET /admin/v1/projects/{id}/logs?service=auth-a&limit=20`. Run `python -m pytest tests/test_admin_health_logs.py` for the regression tests. The existing administrator HTTP verifier also exercises these endpoints and provisioning.

Project states are `queued`, `provisioning`, `verifying`, `ready`, and `failed`. The progress object reports completed steps out of eight. Those steps cover dedicated services, project features, Supavisor registration, Storage registration and permissions, Realtime registration, gateway publication, and functional verification. A matching repeated request returns `202` while work remains and `200` after it is ready. A repeated ID with a different name returns `409`. A failed project can be resumed by repeating the same request. The API automatically queues incomplete API-created projects when it starts. It leaves failed projects for an explicit retry. Project reservations, credentials, completed steps, and creation operations are kept in SQLite and private files. A pending or interrupted operation is resumed when the API starts. A CLI request for an active API operation shares that reservation. Once the API operation is complete, the CLI returns the ready project without provisioning it again. Administrator sessions are held in memory, so restarting the API invalidates every session. Completed projects expose their API URL and public anon key. Administrative passwords, database credentials, service-role keys, signing secrets, and shared-service credentials are never returned.

Use the browser Fetch API with `credentials: 'include'` so the browser sends the HttpOnly cookie. The page must send `X-Admin-Login: 1` on login and use the CSRF token from login or `/auth/me` in `X-Admin-CSRF` for logout and project creation. The browser sets `Origin` automatically; the API accepts only configured origins.

Login accepts `{"username":"admin","password":"configured-local-password"}` and returns the session data below. The session cookie is sent separately as `Set-Cookie` and is inaccessible to JavaScript.

```json
{
  "admin": { "username": "admin" },
  "expires_at": "2026-12-16T20:00:00+00:00",
  "csrf_token": "opaque-csrf-token"
}
```

A project request accepts only `{"id":"poc-e","name":"Project E"}`. A `202 Accepted` response looks like this while provisioning continues.

```json
{
  "id": "poc-e",
  "name": "Project E",
  "state": "provisioning",
  "progress": {
    "completed_steps": ["dedicated-services", "project-features"],
    "total_steps": 8
  },
  "api_url": null,
  "anon_key": null,
  "error": null
}
```

Once ready, the same representation contains `"state":"ready"`, the project's API URL, and its public anon key. A safe error response is `{"error":{"code":"project_name_conflict","message":"This project ID already uses a different name."}}`.

```ts
const api = 'http://127.0.0.1:18040'
const login = await fetch(`${api}/admin/v1/auth/login`, {
  method: 'POST',
  credentials: 'include',
  headers: { 'Content-Type': 'application/json', 'X-Admin-Login': '1' },
  body: JSON.stringify({ username, password }),
})
if (!login.ok) throw new Error('Administrator login failed')
let { csrf_token: csrfToken } = await login.json()

const session = await fetch(`${api}/admin/v1/auth/me`, { credentials: 'include' })
if (session.ok) ({ csrf_token: csrfToken } = await session.json())

const created = await fetch(`${api}/admin/v1/projects`, {
  method: 'POST',
  credentials: 'include',
  headers: { 'Content-Type': 'application/json', 'X-Admin-CSRF': csrfToken },
  body: JSON.stringify({ id: 'poc-e', name: 'Project E' }),
})
if (created.status !== 202 && created.status !== 200) {
  throw new Error('Project request failed')
}
let project = await created.json()
while (project.state !== 'ready' && project.state !== 'failed') {
  await new Promise((resolve) => setTimeout(resolve, 2000))
  const status = await fetch(`${api}/admin/v1/projects/poc-e`, {
    credentials: 'include',
  })
  if (!status.ok) throw new Error('Project status request failed')
  project = await status.json()
}
if (project.state === 'failed') throw new Error(project.error ?? 'Provisioning failed')

const logout = await fetch(`${api}/admin/v1/auth/logout`, {
  method: 'POST',
  credentials: 'include',
  headers: { 'X-Admin-CSRF': csrfToken },
})
if (logout.status !== 204) throw new Error('Administrator logout failed')
```

Poll `GET /admin/v1/projects/poc-e` with `credentials: 'include'` until `state` is `ready` or `failed`. While the state is `queued`, `provisioning`, or `verifying`, the project is still being created. A failed project includes a safe error and can be retried with the same ID and name. A `401` means there is no valid session. A `403` means the browser origin or CSRF check failed. Other documented errors include `404` for an unknown project, `409` for an incompatible name, `422` for invalid project input or a required header, `429` for repeated login attempts, `500` for an unexpected server error, and `503` when the local catalog is unavailable. The API accepts only exact origins listed in `ADMIN_API_ALLOWED_ORIGINS`. Browser writes require `X-Admin-CSRF`; login requires `X-Admin-Login: 1`. Send `credentials: 'include'` on each browser request so the browser can attach the HttpOnly session cookie.

To revoke a browser session, send `POST /admin/v1/auth/logout` with `credentials: 'include'`, the configured `Origin`, and the current `X-Admin-CSRF` token. A later request to `/admin/v1/auth/me` returns `401`. After a page reload, call `/auth/me` to obtain the current CSRF token. JavaScript cannot read the session cookie.

This is a local PoC control plane. It uses one local administrator, stores revocable sessions in memory, and invalidates sessions after an API restart. Project creation operations and catalog state persist across API restarts. The listener remains bound to loopback. Use HTTPS, SSO, and a production session store before exposing a control plane beyond the local machine. Project-user login, role assignment, suspension, deletion, export, SSO, and cluster deployment are outside this API.

### Storage bucket membership

The idempotent `init/storage-access.sql` reconciliation is applied to projects A and B and to every catalog project. It removes legacy Storage policies on the managed Storage and membership tables before creating the role-aware policies, so old permissive policies cannot bypass the current model. `viewer` and `editor` can read and list objects only when they have a membership in that bucket. Project role and bucket role are evaluated separately. `viewer` cannot write regardless of bucket role; `editor` needs bucket role `editor` or `admin` to write. Editor writes are limited to objects they own. A bucket `admin` can manage objects and other members, but cannot modify or delete their own membership. Deleting an Auth user removes that user's memberships.

The trusted operator is responsible for assigning the first bucket admin. The test fixtures create memberships through the service-role API. The role matrix verifies read, upload, list, replacement, deletion, member management, public and signed URLs, expiry, cross-project credentials, repeated permission reconciliation, and membership effects without changing the project's Auth role.

### Cron and Queues

Every project database, including A, B, and catalog projects, has `pg_cron` and `pgmq` configured by `init/project-cron-queues.sql`. `./scripts/full-stack.sh up` applies this idempotent setup to existing volumes and preserves application data, Cron jobs, queued messages, and archived messages. Keep `TENANT_A_DB_NAME` and `TENANT_B_DB_NAME` set to `postgres` because `pg_cron` is installed in that database.

Cron is administered through SQL by the database administrator. For example, `select cron.schedule('name', '*/5 * * * *', 'select ...');` creates a scheduled job. Application roles cannot manage Cron jobs.

Queues are created through SQL by `postgres`, for example `select pgmq.create('jobs');`. Queue operations are available through the project's REST API in the `queues` schema. The `editor` and `service_role` can use `send`, `send_batch`, `read`, `archive`, `delete`, and `pop`. The queues are shared among users in the same project and remain isolated from queues with the same name in other projects. `viewer`, `anon`, and `authenticated` cannot call these operations. Tokens issued for another project are rejected.

When creating a queue in Studio, turn RLS off. With RLS enabled, editor reads return no rows, while `archive` and `delete` return `false`. Studio's Queues exposure control manages `pgmq_public`, which this setup does not use. The `queues` schema is exposed through PostgREST. Dropping it causes PostgREST to return 503 until `./scripts/full-stack.sh up` recreates it.

The current implementation has no per-user queue ownership, cross-project messaging, automatic message purging, or queue-management UI. Editors have the queue permissions required for the documented operations and can also perform broader `pgmq` SQL management, including dropping or purging queues. Cron schedules are managed by a database administrator and are not exposed through the application API.

### Export and restore a Project

```bash
export BACKUP_PASSPHRASE='...'            # or BACKUP_PASSPHRASE_FILE=/path/to/file
python3 scripts/projects.py export  --id poc-a --out .backups/a.backup
python3 scripts/projects.py create  --id new-c --name "Restored copy"
python3 scripts/projects.py restore --id new-c --from .backups/a.backup
```

- **Passphrase.** Read only from `BACKUP_PASSPHRASE` or the file named by `BACKUP_PASSPHRASE_FILE`, never from an argument. Without one, `export` refuses: a Backup is never written in the clear. Keep the passphrase apart from the file; losing it loses the Backup.
- **What it holds.** App schemas, SQL functions, GRANTs and RLS policies, Users and identities (password hashes included), Roles, Cron jobs, and pending and archived Queue messages. It never holds API keys, JWT secrets, database passwords, sessions or refresh tokens, so the target keeps its own and tokens from the source stop working. Secrets the app keeps in its own data (for example in a Cron command) do travel; the encryption is the protection. See ADR 0010.
- **Where it goes.** `export` writes only under the Git-ignored `.backups/` folder (mode `0700`, file `0600`) and refuses any other path or an existing file. It reads one consistent snapshot and does not stop or change the source. Base Projects and Catalog Projects can both be exported.
- **Restore target.** A new, empty, ready Catalog Project. `restore` refuses a Base Project, the source Project, a non-empty target, a changed archive or wrong passphrase, an unknown format version, a different Postgres major or GoTrue, `pgmq` or `pg_cron` major or minor, and a Role the target lacks (it names each one; create it in the target and retry, as a Base Project's own login role such as `project_a_user` needs). It never deletes. Everything loads in one transaction, so a failed Restore leaves the target empty and it can be retried. Errors print a fixed message, never database output.
- **The catalog remembers.** A successful Restore sets `restored_at` on the Project. Project verification installs test fixtures only into Catalog Projects that were never restored, because a restored Project holds real data.
- **Cron comes back off.** Each restored job is inactive; `restore` prints one command per job to activate it after you have reviewed it.
- **Phase 2 limits.** Storage files and objects, and Edge Functions, are not in a Backup. Tables that depend on Storage are skipped, and `export` lists them.
- **Check it.** `.venv-admin/bin/python scripts/verify_backup_restore.py` exports A, restores into a new Catalog Project and checks every criterion above. Each run leaves a new Catalog Project in place, because no command removes a Project. To skip the slow creation, set `BACKUP_E2E_TARGET` to an empty, ready Catalog Project; each target can be restored into only once.

### Viewer and editor in a Project

`init/roles-viewer-editor.sql` is idempotent and `scripts/prepare_test_fixtures.py` applies it to each Project database. It creates `viewer` and `editor` as `NOINHERIT` roles that are not members of `authenticated`, grants them to the PostgREST authenticator role, and gives both read access to tables (REST and GraphQL) while only `editor` can write. Default privileges apply the same table rule to tables created later. `viewer` can execute GraphQL functions, but functions in `public` (including later ones) are executable by `editor` only, so a `viewer` needs an explicit `EXECUTE` grant for each read function, as the fixtures give for `nearest_vector_probe`. Postgres, not the gateway, refuses a `viewer` write. Row-level security policies must name `viewer` and `editor` (the fixtures do) and compare `auth.uid()` to the owner column.

Catalog Projects start empty: `up` gives them only the `viewer`/`editor` Roles and Cron/Queues permissions, no test data. Project verification (`projects.py create`/`verify` and `full-stack.sh verify`) installs the test tables it reads and removes them when it ends, also on failure. Base Projects A and B keep their fixtures. `scripts/check_catalog_empty.py` asserts every Catalog Project holds no rows.

The local SQL application identities are `project_a_user.poc-a` and `project_b_user.poc-b`. Both connect to database `postgres` through Supavisor using the project-specific password in `.env.dev`. The session and transaction endpoints share the same tenant registry. Direct project PostgreSQL ports are not published.

Supavisor registration, Storage tenant registration, and Realtime tenant registration are performed by local Python scripts using their service admin APIs. Their admin ports are bound to loopback and must not be published or exposed through Envoy. Studio is also loopback-only in this local stack. The Admin API uses a local administrator account and does not implement the final internal identity provider. Keep `service_role`, database admin, and service admin credentials in server-side/local-only contexts. They must never be put in a browser client or committed.

### Edge Functions per project

With the full stack running, use `scripts/functions.py` from this directory to publish, update, and roll back a function for one project. Built-in and provisioned projects use the same commands.

```sh
python3 scripts/functions.py publish --project poc-a --name hello --source ./my-hello
python3 scripts/functions.py update --project poc-a --name hello --source ./my-hello-v2
python3 scripts/functions.py rollback --project poc-a --name hello
python3 scripts/functions.py list --project poc-a
python3 scripts/functions.py verify-tokens --project poc-a --name hello --other-project poc-b
```

The source directory must contain `index.ts`. Each version is stored separately under `.projects/functions/<project>/<name>/`. A failed activation restores the previous version and recreates only the selected project's Functions container. A failed copy can be retried safely. If restoration itself fails, the command reports the failure and the operator must check the selected container before retrying.

The default probe sends GET with an anon JWT to the actual runtime and requires a 2xx response. Configure a different request when publishing or updating. Probe settings are saved with the version and restored on rollback.

```sh
python3 scripts/functions.py publish --project poc-a --name submit --source ./submit \
  --probe-method POST --probe-auth authenticated --probe-body-file ./probe.json
```

Supported identities are `anon`, `authenticated`, and `service_role`. The authenticated probe uses a signed test identity with a fixed subject. Functions requiring a specific real user or additional claims need a compatible test endpoint. The optional body is stored in the catalog and must contain no secrets. Use an idempotent probe request because publication and configuration changes invoke it repeatedly. `verify-tokens` sends the destination project's API key with valid, foreign, and expired JWTs and reports status codes only.

Use `config` for non-secret settings and `secrets` for sensitive values. Both are scoped to one project.

```sh
python3 scripts/functions.py config set --project poc-a --key GREETING_LANG < ./greeting-lang.txt
python3 scripts/functions.py config list --project poc-a
python3 scripts/functions.py config unset --project poc-a --key GREETING_LANG
python3 scripts/functions.py secrets set --project poc-a --key EXTERNAL_API_TOKEN < /secure/path/token
python3 scripts/functions.py secrets list --project poc-a
python3 scripts/functions.py secrets unset --project poc-a --key EXTERNAL_API_TOKEN
```

Values are read from stdin. Avoid shell arguments, history, and files in the repository for secret values. The secret store is a private mode-600 file under `.projects/function-secrets/`, mounted read-only only in the selected runtime. Functions read values with `Deno.env.get('EXTERNAL_API_TOKEN')`. Lists show names only. Protect the local state directory and Docker access. Function code has access to its project's secrets and must never return or log them.

Keys must be uppercase identifiers up to 64 characters. Runtime keys and the `SUPABASE_`, `DENO_`, `EDGE_`, and `JWT_` prefixes are reserved. A key cannot be both a secret and a configuration value. Non-secret values are one line up to 512 characters without quotes, backslashes, dollar signs, or hash signs. Secret values may contain multiple lines and are limited to 32768 bytes.

Settings changes recreate the selected Functions container and probe every active function. If a probe fails, the previous settings are restored and the container is recreated again. A recovery failure is reported explicitly.

Run the regression tests with `python3 -m unittest discover -s scripts/tests -v`. These tests use a temporary catalog and mocked Docker. For deployment acceptance, also exercise the CLI against a running stack with separate projects, including a provisioned project, and verify responses through the gateway. Check the selected runtime logs for secret leakage without printing secret values.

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

`env` creates `.env.dev` once, with unique A/B JWT keys and other random credentials, using mode `0600`; it refuses to overwrite an existing file and never prints secret values. The file is ignored by the directory's `.gitignore`. Keep the existing `.env` for the SQL-only PoC separate. The default Compose project is `supabase-multitenant-dev`, the default network is `supabase-multitenant-dev-net`, and named volumes are scoped to the Compose project. To run an isolated second stack, set distinct Compose and network names and choose unused host ports in its private `.env.dev`:

```sh
export POC_COMPOSE_PROJECT_NAME=supabase-multitenant-review
export POC_NETWORK_NAME=supabase-multitenant-review-net
```

Useful operations:

```sh
./scripts/full-stack.sh ps
./scripts/full-stack.sh logs api-gw
./scripts/full-stack.sh stop
./scripts/full-stack.sh down
```

`stop` stops this stack. `down` removes only this stack's containers and network and retains named volumes. If you upgrade a stack that still has the retired Identity Service and Token Exchange containers, run `down` before `up` to remove them; their data stays unused in the control database. Neither command targets the original Supabase Compose project or the SQL-only PoC. There is intentionally no volume-deletion command in this script; inspect the Compose project and backups before manually deleting any data.

## What `verify` exercises

A successful run checks:

- Project login: signup creates a `viewer` even if the request tries to choose `editor`; a User signs in, reads their own account and signs out; the token carries the Role, lasts 5 minutes and cannot be changed by the User; the same email is a separate User in each Project; Auth admin routes require the Project's `service_role` key; and setup turns legacy `authenticated` users into `viewer`.
- `viewer` and `editor` in each Project: a `viewer` reads through REST, GraphQL and a read RPC, and its REST, GraphQL and RPC writes are refused, with the check telling a missing GRANT from a row-level security failure; an `editor` writes and a forged owner is refused by RLS; the roles do not inherit from `authenticated`; running the setup script again changes nothing and removes a stale `viewer` write grant; and a table or function created after setup follows the same rules.
- Ownership: an `editor` manages only their own records and objects, a `viewer` only reads their own, and nobody can create or move one into another User's name.
- Repeatable Supavisor tenant registration for A and B; session/transaction SQL routing; effective database, role, and project marker; rejection of invalid passwords, crossed credentials, changed usernames/database targets, and unknown tenants; per-tenant client limits; and recovery after Supavisor restart.
- Separate A/B REST and GraphQL results; pgvector nearest-neighbor RPC; and owner-scoped RLS.
- Cron jobs with the same name run against their own project database. Queues with the same name keep independent messages. The checks exercise individual and batch send, read, archive, delete, and pop, along with denied roles and cross-project tokens.
- Realtime Broadcast, Presence, and a published Postgres Changes table; A received its unique CDC probe and B did not. The JS verifier waits for the server to confirm the Postgres Changes subscription before sending the probe. This follows the [Realtime Postgres Changes guidance](https://supabase.com/docs/guides/realtime/postgres-changes); the fixture's row access is still governed by its database RLS policies. Within each project, the verifier checks owner-scoped INSERT and UPDATE delivery using viewer and editor sessions. DELETE is excluded from Postgres Changes and delivered through a private Broadcast to the owner’s `user:<id>` channel. Other users, expired JWTs, and tokens from another project must receive an authorization denial. Reapplying permissions twice preserves a seeded row and leaves one Realtime policy, trigger, function, publication, and publication member. Realtime delivery is checked again after PostgreSQL restarts.
- Storage tenant registration; the `viewer`/`editor` by bucket-membership matrix in A/B and dynamic projects; private reads and writes, listing, replacement and deletion; public object and transformed-image `GET`/`HEAD` without an API key; signed URL object binding and expiry; cross-project and expired credentials; repeated idempotent policy reconciliation; RustFS persistence; image transformation through imgproxy; and server-derived host routing despite a spoofed forwarded-host header.
- Project-specific Edge Function invocation, each querying its assigned REST/Postgres project; cross-project JWT rejection; Studio health; and denial of internal Realtime, Storage, and postgres-meta routes through the public gateway.
- A/B project marker, Auth health, and Storage object availability after restarting both project PostgreSQL containers. The persistence suite also checks user identities, application rows, bucket memberships, and file bytes after restarting and recreating the A, B, and catalog-project PostgreSQL containers and RustFS.

The full-stack suite verifies every catalog project with A and B. Coverage includes project-local signup, `viewer`/`editor` permissions, owner-scoped records, bucket membership policies, crossed-project Auth and REST rejection, SQL routing, REST/GraphQL/pgvector, Cron execution, Queue operations and isolation, same-topic Realtime Broadcast isolation, private-channel authorization, Edge Function routing, Studio/meta health, and persistence after a PostgreSQL restart and container recreation. Repeating project creation retains the same public-key fingerprint.

The check scripts exit non-zero on a failed assertion. `verify` runs the SQL PoC verification, service checks, database restart and persistence checks, and verification for every catalog project. Run `./scripts/check_upgrade_repeat.sh` to verify that repeating setup preserves Cron jobs, queued and archived messages, and application data, including after PostgreSQL restarts. `full-stack.sh config` also checks that the generated Compose project, network, and volumes use the configured isolation names. This is a local functional suite, not load testing or security certification.

## Scope still open

Passing these tests validates the local A/B base and catalog projects for the behaviors listed above. It does not complete the final all-services acceptance criteria. Realtime verifies cross-project token rejection and owner-scoped Postgres Changes for INSERT and UPDATE. DELETE events are delivered to the owner through private Broadcast. Edge Function checks cover project-token affinity, not `viewer`/`editor` authorization. Each new bucket still needs a trusted operator to assign its first admin. Application tables and buckets need their own RLS policies beyond the supplied fixtures. Cron and Queues are validated for the documented project isolation, authorization, operations, repeat-setup preservation, and restart behavior. The repository still needs a versioned inventory and acceptance matrix for logging/observability and other capabilities enabled by the selected fork; additional Realtime reconnection scenarios; Auth email, recovery, and provider flows; managed Edge Function upload, per-project secret lifecycle, and update flow; broader Studio authorization; and a clean-install export/restore proof including users, roles, extensions, functions, and Storage objects. The local administrator API remains a single-operator proof of concept and does not provide a production identity provider, SSO, or cluster deployment.

The current `tenant-probe` Edge Function is a test fixture. Additional local tenants are provisioned by a trusted operator CLI, not a network-accessible management service with administrator authentication. The RLS tables and Storage policy are test fixtures, not a claim that every future application table or bucket will automatically have safe policies. The stack has not been tested in Minikube or deployed to an external cluster. No cluster-specific configuration or credentials belong in this directory.

## Directory map

- `compose.yaml` and `.env.example`: SQL-only Supavisor PoC; keep its environment and volumes separate.
- `compose.full.yaml`, `.env.full.example`, and `scripts/full-stack.sh`: full local A/B candidate stack and commands.
- `init/`: database bootstrap and project-specific test fixtures; `roles-viewer-editor.sql` (per-Project `viewer` and `editor` setup).
- `envoy/multitenant.yaml`: exact-host HTTP/WebSocket routes (one host per Project) and default-deny behavior.
- `functions/tenant-probe/`: project-specific Edge Function fixture.
- `scripts/projects.py`, `scripts/project_registry.py`, and `scripts/project_compose.py`: local project catalog, credential references, and generated per-project Compose/Envoy configuration.
- `scripts/register_*.py`: idempotent local Supavisor, Storage, and Realtime tenant registration.
- `scripts/verify.py`, `scripts/verify_services.mjs`, and `scripts/verify_project*`: SQL and service-level integration checks for the base and catalog projects.
