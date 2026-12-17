# Supabase Multi-tenant Local App

Browser application for manually validating the `poc/sql-multitenant` local stack through the Supabase JavaScript SDK. It uses **only publishable (anon) keys** in the browser.

## What it does

- Connects to one or more local projects configured in `public/projects.json`.
- Lets you register, sign in, and sign out per project (sessions are isolated by project).
- Performs CRUD on the `tenant_owned_records` table, which is scoped by RLS to the authenticated user.
- Uploads, lists, downloads, replaces, and deletes objects in the project's Storage bucket.
- Shows permission errors inline so you can verify that RLS and Storage policies reject unauthorized actions.
- Adding another project only requires regenerating `public/projects.json` from `.env.dev`.

## Prerequisites

1. The full local stack is running and test fixtures are up to date:```bash
   cd poc/sql-multitenant
   ./scripts/full-stack.sh up
   ./scripts/full-stack.sh verify
   ```
   If the stack was already running before this app was added, rerun the fixtures so the CRUD update/delete policies are installed:
   ```bash
   POC_STACK=full python3 scripts/prepare_test_fixtures.py
   ```
2. Storage users and bucket membership have been created:```bash
   python3 scripts/ensure_storage_access.py
   ```3. Node.js 20+ and npm are installed.

## Quick start```bash
cd poc/sql-multitenant/app
npm install
npm run config     # Generates public/projects.json from ../.env.dev
npm run dev        # Serves the app, usually on http://localhost:5173
```Open the printed URL in your browser.

## Build for static serving

```bash
npm run build
npm run preview
```

The `dist/` folder will contain the compiled app.

## How to use

1. Select a project tab (**Project A**, **Project B**, etc.).
2. Sign up a new user or sign in with an existing one.
3. Go to **CRUD Test Records** to create, edit, and delete records. Each user only manages their own rows thanks to RLS. Users with the `admin` Storage bucket role can also see and manage all records.
4. Go to **Storage** to upload, download, and delete files.
5. Switch to another project and repeat. Users and data are isolated.

## Pre-created Storage test users

`scripts/ensure_storage_access.py` creates these users and assigns bucket roles. Use them to verify permission errors:

| Project | Email | Role | Password env var |
| --- | --- | --- | --- |
| A | `owner-a@example.test` | editor | `TENANT_A_STORAGE_USER_PASSWORD` |
| A | `viewer-a@example.test` | viewer | `TENANT_A_VIEWER_PASSWORD` |
| A | `admin-a@example.test` | admin | `TENANT_A_ADMIN_STORAGE_PASSWORD` |
| B | `owner-b@example.test` | editor | `TENANT_B_STORAGE_USER_PASSWORD` |
| B | `viewer-b@example.test` | viewer | `TENANT_B_VIEWER_PASSWORD` |
| B | `admin-b@example.test` | admin | `TENANT_B_ADMIN_STORAGE_PASSWORD` |
| C | `owner-c@example.test` | editor | `TENANT_C_STORAGE_USER_PASSWORD` |
| C | `viewer-c@example.test` | viewer | `TENANT_C_VIEWER_PASSWORD` |
| C | `admin-c@example.test` | admin | `TENANT_C_ADMIN_STORAGE_PASSWORD` |

You can read the passwords from `../.env.dev`.

### Permission scenarios to try

- Sign in as a **viewer** and attempt to upload a file. The Storage RLS policy rejects the request.
- Sign in as an **editor**, upload a file, then sign in as a different editor and try to delete that file. Only the owner (or an admin) can delete it.
- Sign in as a **non-member** (any newly registered user) and try to list or download files from the bucket. You will get a permission error.
- Create a record in Project A and switch to Project B. The record is not visible because each project has its own database.

## Adding another project

To add a project, add it to the stack configuration:

1. Add a new tenant entry to `../tenants.json`.
2. Add the required environment variables to `../.env.dev` (or regenerate it).
3. Run:

```bash
cd poc/sql-multitenant
python3 scripts/render_envoy.py
npm run config     # in the app directory
```

4. Recreate the gateway so Envoy knows the new host:

```bash
docker compose -p supabase-multitenant-dev up -d --force-recreate envoy-config-init api-gw
```

5. Reload the app. The new project appears automatically as a tab.

## Security notes

- Only `anonKey` values are exposed to the browser. `service_role` keys and database credentials stay in server-side/local-only contexts.
- The generated `public/projects.json` contains only public keys and project metadata. It is ignored by Git.

## Troubleshooting

- **`Could not load /projects.json`**: run `npm run config` first.
- **`Failed to fetch` / CORS errors**: make sure the gateway (`poc-a.localhost:18000`, etc.) resolves to `127.0.0.1` and the stack is healthy.
- **Storage upload fails with permission error**: verify that `ensure_storage_access.py` has run and the signed-in user is a bucket member.
