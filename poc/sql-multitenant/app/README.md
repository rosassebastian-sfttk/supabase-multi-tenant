# Supabase Multi-tenant Local App

Browser client for exercising the existing local Supabase projects through `@supabase/supabase-js`. The project list is generated from the stack configuration. Project creation and administration stay in the local operator CLI.

## Start the local stack and app

From the repository root, initialize the private local environment once, then start the full stack and its fixtures:

```sh
cd poc/sql-multitenant
./scripts/full-stack.sh env
./scripts/full-stack.sh deps
./scripts/full-stack.sh up
```

The `env` command creates `.env.dev` without printing credentials or overwriting an existing file. On Windows, run the stack shell commands from Git Bash and make sure Python 3, Node.js, npm, Docker Desktop, and Git for Windows are available on `PATH`.

Each project hostname must resolve to loopback. Most systems resolve `*.localhost` automatically. On Windows, add the project hostnames to `C:\Windows\System32\drivers\etc\hosts` from an elevated editor:

```text
127.0.0.1 poc-a.localhost
127.0.0.1 poc-b.localhost
```

For projects created later, add their `<id>.localhost` hostname too. Then start the app:

```sh
cd poc/sql-multitenant/app
npm ci
npm run config
npm run dev
```

Open `http://localhost:5173`. Use Node.js 24 as pinned by the repository. Node.js 22 or newer is required by this app's SDK.

`npm run config` writes `public/projects.json` with the project ID, label, API URL, public anon or publishable key, and bucket for each ready project. The browser uses each project's URL and public key. Unknown fields and secret/service-role keys are rejected. Add a project through `scripts/projects.py create`, wait for `ready`, run `npm run config`, and reload the app.

## Run automated checks

```sh
cd poc/sql-multitenant/app
npm test
npm run build
npm run config
npm run verify
```

`npm run verify` creates fresh temporary accounts for every configured project, runs Auth, CRUD/RLS, Storage and cross-project checks with public SDK clients, and deletes the temporary accounts afterward. It creates and removes test records and files. A rejected operation passes only when the response identifies a permission denial or RLS returns zero affected rows. Transport errors and server failures are reported as failures.

## Repeat the browser checks

To create test accounts that remain available for a manual session, set a local password before running the script. The script prints account emails and roles only. It never writes credentials to a file. Each invocation creates new accounts and does not reset existing users.

macOS or Linux:

```sh
APP_TEST_PASSWORD='choose-a-local-test-password' npm run test-users
```

PowerShell:

```powershell
$env:APP_TEST_PASSWORD = 'choose-a-local-test-password'
npm run test-users
```

Use the listed editor, viewer, and bucket-admin accounts to repeat the role checks below. The same-email account is created in A and B with separate Auth user IDs and separate passwords. Its password is the chosen value plus `-poc-a` for project A and `-poc-b` for project B.

| Account      | Operation                                            | Expected result                                    |
| ------------ | ---------------------------------------------------- | -------------------------------------------------- |
| viewer       | Create a record, upload, replace, or delete a file   | Permission denied                                  |
| viewer       | List and download a permitted file                   | Succeeds                                           |
| editor       | Create, edit, and delete its record                  | Succeeds                                           |
| editor       | Upload, replace, download, and delete its own file   | Succeeds                                           |
| editor       | Delete or replace another user's file                | Permission denied; original file remains unchanged |
| bucket admin | Replace or delete another member's file              | Succeeds                                           |
| bucket admin | Change another member's bucket role, then restore it | Succeeds                                           |
| any          | Sign in to A and B, then sign out of A               | B remains signed in                                |
| same email   | Sign in to A and B with their respective passwords   | Separate users and sessions                        |
| any          | Use a project's token with another project's URL     | Rejected                                           |

Also use the app's **Test connection** action for each tab. Permission failures appear in the Errors panel with the project, operation, status, and error code when provided. Diagnostic messages redact tokens and API keys.

## Verify a project created by the local operator

From the repository root, create a project through the existing local CLI, then regenerate the browser configuration:

```sh
cd poc/sql-multitenant
python3 scripts/projects.py create --id poc-c --name "Project C"
python3 scripts/projects.py list
cd app
npm run config
npm run verify
```

The app code does not change when another ready project is added. Repeat the browser checks on the new project tab.

## Security and test data

- Browser requests use only project public keys and the signed-in user's session.
- `service_role` keys are read from ignored local stack files by the local test setup process. They are not sent through command output, saved to public files, included in the app bundle, or used by browser code.
- `public/projects.json`, app build output, generated stack credentials, and the local project catalog are ignored by Git.
- Accounts created by `npm run test-users` remain in the local Auth projects. The automated `npm run verify` accounts are temporary and removed when the run finishes.
- The local Envoy CORS configuration accepts browser origins while the stack is running. Keep this stack on the local machine and do not expose its gateway port.

## Troubleshooting

- If no project appears, run `npm run config` and confirm the project is `ready` with `python3 ../scripts/projects.py list`.
- If a tab is unreachable or the browser reports CORS errors, confirm the stack is running and the project's `.localhost` hostname resolves to `127.0.0.1`.
- If Storage is empty, sign in with a user that has a membership in that project's bucket. Bucket membership and the Auth project role are separate permissions.
- If test accounts are missing, run `npm run test-users` with `APP_TEST_PASSWORD` set. The script creates fresh accounts on each invocation.
