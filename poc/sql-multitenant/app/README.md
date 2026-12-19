# Supabase Multi-tenant Local App

Browser app for checking, with the Supabase JavaScript SDK, that the projects of the local
`poc/sql-multitenant` stack work. It only **shows and tests** the projects that already exist in
the stack; creating or administering projects is not done here (that belongs to the internal admin
panel). The browser only ever receives **public (anon) keys**.

## Which projects appear

`npm run config` writes `public/projects.json` from the stack itself, through
`../scripts/export_public_projects.py`:

- the base projects A and B (from `../.env.dev`), and
- every project of the local catalog (`../.projects/`) whose state is `ready`, for example one created with
  `python3 scripts/projects.py create`.

The file holds, per project, only: id, name, API URL, anon key, and bucket. Nothing is typed by hand.
To show a new project, create it in the stack, then run `npm run config` and reload the page.

The bucket is `tenant-<id>-files`. `../tenants.json` can override it per project id (A and B use
`tenant-a-files` and `tenant-b-files`).

## Prerequisites

1. The stack is running with the fixtures installed:

   ```bash
   cd poc/sql-multitenant
   ./scripts/full-stack.sh up
   ./scripts/full-stack.sh verify
   ```

2. Every project host resolves to `127.0.0.1`. Most systems resolve `*.localhost` by themselves. On Windows add
   one line per project to `C:\Windows\System32\drivers\etc\hosts` (Notepad as Administrator), for example:

   ```
   127.0.0.1 poc-a.localhost
   127.0.0.1 poc-b.localhost
   ```

3. Node.js 20+, npm, and Python 3 (the config scripts call the stack's Python helper; set `PYTHON` to choose the
   executable).

## Quick start

```bash
cd poc/sql-multitenant/app
npm install
npm run config       # public/projects.json: the projects that exist in the stack
npm run test-users   # creates the test users, their bucket memberships, and the buckets
npm run dev          # http://localhost:5173
```

`npm run test-users` uses each project's service key **on this machine only**; the keys are kept in memory and
are never written to a file or sent to the browser. It creates, per project:

| User | Project role | Bucket role |
| --- | --- | --- |
| `editor-<id>@example.test` | editor | editor |
| `viewer-<id>@example.test` | viewer | viewer |
| `admin-<id>@example.test` | editor | admin |

The password is `Password123!` unless `APP_TEST_PASSWORD` is set. Accounts created with **Sign up** in the app are
viewers without bucket membership.

## What the app does

- **Project tabs**: one tab per project, with its state (`signed in`, `anonymous`, `unreachable`). Each project has
  its own client and its own stored session (`sb-session-<id>`), so signing in or out in one never touches another.
- **Authentication**: sign up, sign in, sign out, and the pre-created test users. A signed-in user sees the role of
  its token and when it expires; **Refresh session** gets a new token (a role change only applies after a refresh).
- **Connection diagnostics**: real browser requests that prove Auth, REST, and Storage answer and that CORS allows
  the headers the SDK sends (including `x-upsert`), and that a public link is not blocked by an API-key check.
- **CRUD**: create, edit, and delete test records (`tenant_owned_records`). Each user sees only their own records.
  The **Test by ID** panel sends an update or delete for a record id you paste, to prove another user's record is
  refused (other users' records are invisible, so there is no row to click).
- **Storage**: upload a new file, replace (overwrite) an existing one, list with folders, download, create a signed
  URL, and delete. The panel shows your bucket role and the bucket members; a bucket admin can change another
  member's role.
- **Errors**: every failed operation is listed with the project, the operation, the HTTP status, and the database or
  Storage code. Permission failures are marked **PERMISSION DENIED**. Row Level Security often hides a row instead
  of failing (an update or delete that matches nothing returns success with zero rows), so the app treats "zero rows
  changed" as a denial and says so.

## Verify that everything works

### Automatic

```bash
npm run config && npm run test-users
npm run verify
```

`npm run verify` runs the permission matrix below against every project in `public/projects.json`, with the same
public keys and users as the browser, prints `PASS`/`FAIL` lines, and exits with code 1 if any check fails. Paste its
output in the PR.

### By hand in the browser

Repeat for each project tab (A, B, and any other).

| As | Do | Expected |
| --- | --- | --- |
| viewer | Create a record | **PERMISSION DENIED** in Errors |
| viewer | List and download files | works |
| viewer | Upload, replace, or delete a file | **PERMISSION DENIED** |
| editor | Create, edit, and delete its record | works |
| editor | Upload, replace its file, create a signed URL | works; the signed URL opens in a new tab |
| editor | Delete a file uploaded by the admin | **PERMISSION DENIED** (0 objects removed) |
| editor | Test by ID with a record id from another user | **PERMISSION DENIED** (0 rows) |
| admin | Replace or delete a file uploaded by the editor | works |
| admin | Change the viewer's bucket role, then change it back | works |
| admin | Change its own bucket role | **PERMISSION DENIED** |
| new sign-up | List, download, upload | empty list, then denied |
| any | Sign in on tab A, open tab B | B stays `anonymous`; reload keeps both separate |
| any | Sign out on A | B stays signed in |

Also click **Test connection** on each tab: every line must be green.

## Troubleshooting

- **`unreachable` tab**: the stack is down, or the project host does not resolve (see the hosts file above).
- **No project appears**: run `npm run config` again; the project must be `ready` in the stack
  (`python3 scripts/projects.py list`).
- **"Failed to fetch" / CORS error in Errors**: open the diagnostics; check that the gateway is up on the port in
  `.env.dev` and that the project host is in the `hosts` file.
- **Empty Storage list for a test user**: run `npm run test-users`; a user without bucket membership always sees
  an empty bucket.
- **Test users missing after a new project was created**: run `npm run config && npm run test-users`.

## Files

- `scripts/generate-config.mjs`: writes `public/projects.json` (public data only).
- `scripts/stack-projects.mjs`: reads the stack's projects through `../scripts/export_public_projects.py`.
- `scripts/ensure-test-users.mjs`: test users, bucket memberships, and buckets (service keys, local only).
- `scripts/verify-app.mjs`: the automatic permission matrix.
- `src/`: the app (`supabase.ts` clients and sessions, `crud.ts`, `storage.ts`, `errors.ts`, `diagnostics.ts`, `ui.ts`).
- `public/projects.json`, `public/test-users.json`, and `dist/` are generated and git-ignored.

## Notes

- The test password is public to anyone who can open this local app; it exists only for local test accounts.
- The local gateway allows any browser origin, so while the stack runs any page open in your browser can call it
  with the public anon keys. Do not expose the stack beyond this machine.
