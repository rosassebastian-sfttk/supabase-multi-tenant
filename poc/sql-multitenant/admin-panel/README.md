# Admin Panel

Web panel for the local Admin API (`scripts/admin_api.py`). An administrator signs in, sees the projects of the
stack and their state, creates a project, follows its creation until it is ready, retries a failed creation, and
copies the project's public URL and anon key. The panel only uses the API contract in
[`../docs/admin-api.openapi.json`](../docs/admin-api.openapi.json); it never sees a password, a service-role key, or a
database credential.

## Run it

You need Node.js 20+ and the stack's `.env.dev` (`./scripts/full-stack.sh env`).

1. **Start the Admin API** (once, from `poc/sql-multitenant`):

   ```bash
   python3 -m venv .venv-admin
   .venv-admin/bin/python -m pip install -r requirements-admin.lock
   ./scripts/admin-api.sh configure-admin     # asks for the administrator password (12+ characters)
   ./scripts/admin-api.sh serve               # http://127.0.0.1:18040
   ```

   The API accepts the panel's address by default (`http://127.0.0.1:5173`). For another address, set
   `ADMIN_API_ALLOWED_ORIGINS` (exact origins, comma-separated) before `serve`.

2. **Start the panel**:

   ```bash
   cd admin-panel
   npm install
   npm run dev
   ```

3. **Open <http://127.0.0.1:5173>** — exactly that address, **not `localhost`**. The API's session cookie is
   `SameSite=Strict` and its CORS check accepts one exact origin, so the cookie and the requests only work from the
   same host (`127.0.0.1`). If you open the panel at another address it shows a warning explaining this.

   If port 5173 is taken (the test app's dev server also uses it), stop that one or start it elsewhere:
   `cd app && npm run dev -- --port 5174`. The panel does not move to another port on purpose, because the API only
   accepts `http://127.0.0.1:5173`.

For a static build: `npm run build && npm run preview` (served at the same address, with a Content-Security-Policy).

### Settings

| Variable (build/dev time) | Default | Meaning |
| --- | --- | --- |
| `VITE_ADMIN_API_URL` | `http://127.0.0.1:18040` | Where the Admin API listens (`ADMIN_API_PORT` changes the port). |
| `VITE_POLL_INTERVAL_MS` | `2000` | How often the list refreshes while a project is being created. |

## Using the panel

- **Sign in** with the administrator created by `configure-admin`. Users of the projects (Supabase Auth accounts) are
  not administrators and cannot sign in; the API rejects their credentials and their JWTs.
- **Session**: the header shows the time left. The session lasts 8 hours and the API cannot extend it. Five minutes
  before it ends the panel warns you; when it ends (or the API restarts, which ends every session) the panel returns to
  the sign-in screen and says which of the two happened. Reloading the page keeps you signed in while the session is valid.
- **Projects**: Every project in the catalog, with its state: Queued, Creating, Verifying,
  Ready, or Failed. While something is being created the list refreshes by itself, shows "n of 8 steps" with the step
  in progress, and stops refreshing when everything has settled.
- **Create a project**: enter a name; the identifier is suggested from it (editable). The ID uses lowercase letters,
  numbers, and single hyphens (up to 48 characters); the name up to 80. Creating can take a few minutes. The request
  is idempotent: sending the same ID and name again never creates a second project (it returns the existing one, or "already
  ready"). The same ID with another name is refused.
- **Failed creation**: the project shows the API's safe error message and a **Retry creation** button. Retrying sends
  the same request again, which resumes from the last completed step.
- **Ready**: the card shows the API URL and the public (anon) key, each with a **Copy** button, a **Check project API**
  button, and the steps to use it from the test app.

### Use a new project from the test app

```bash
cd app
npm run config && npm run test-users   # adds the ready project and its test users
npm run dev -- --port 5174             # if the panel is running on 5173
```

Reload the test app: the project appears as a tab. On Windows, add `127.0.0.1 <id>.localhost` to the `hosts` file
if the name does not resolve.

## Cookies, CSRF, and CORS

| Concern | What the panel does |
| --- | --- |
| Session cookie | `admin_session` is `HttpOnly`, so the page never reads it. Every request uses `credentials: 'include'` so the browser attaches it. |
| Login | Sends `X-Admin-Login: 1`. The password is used for that request, then removed from the field; it is never stored. |
| CSRF | The token comes from login or `GET /auth/me` (so it survives a reload) and is sent as `X-Admin-CSRF` on logout and project creation. It lives only in memory: not in `localStorage`, `sessionStorage`, cookies, or the URL. If the API reports a stale token (another tab signed in), the panel reads it again and repeats the request once; creation is idempotent, so this is safe. |
| CORS / Origin | The browser sets `Origin`; the API accepts only the exact origins in `ADMIN_API_ALLOWED_ORIGINS`. A blocked request shows "Cannot reach the Admin API … ADMIN_API_ALLOWED_ORIGINS". |
| Secrets | Passwords, JWT secrets, database credentials, and service-role keys never reach the browser. Only the project's public URL and anon key are shown. |
| Rendering | All API text is shown as text, never as HTML. The built page has a Content-Security-Policy that allows scripts and styles from itself only and connections to the API and `*.localhost`. |

## Tests

```bash
cd admin-panel
npm test                # 72 unit tests, no services needed
npm run test:contract   # 26 tests against the REAL Admin API (needs the Python dependencies above)
npm run test:all        # both
```

- **Unit tests** cover the API client (credentials, headers, CSRF refresh, error mapping, no secrets in storage), the
  session timers and messages, form validation, polling and back-off, and the screens (sign-in, expiry, creation with
  progress, retry, copy, error messages, text-only rendering) against an in-memory API. One test checks the client
  against `docs/admin-api.openapi.json`: every operation is called, with every required header and only allowed fields.
- **Contract tests** start the real `scripts/admin_api.py` and check the HTTP behaviour: cookie flags, CSRF and Origin
  refusals, CORS preflight, project-user credentials and JWTs refused, project creation with step-by-step progress,
  repeated and concurrent requests creating a single project, conflicts, a failed creation resumed by a retry, session
  expiry, sessions ending when the API restarts, sign-in rate limiting, and the whole panel UI against the API. Only the
  provisioning is simulated (it walks the eight steps in the real catalog without Docker), so they run in seconds.
  They look for the Python with the API dependencies in `../.venv-admin`, `python3`, or `ADMIN_PANEL_PYTHON`, and are
  skipped, with a message, when it is missing.
- Provisioning of real services is covered by `scripts/verify_admin_api_e2e.py` (see the main README).

### Check it by hand (Done when…)

1. Sign in as the administrator and create a project: it appears as Queued/Creating with its steps.
2. Watch it reach Ready; copy its URL and key; use it from the test app (see above).
3. Click **Create project** again with the same ID and name: still a single project.
4. Sign in as a project user (for example `editor-poc-a@example.test`): refused.
5. Restart the Admin API: the panel says the session was ended by a restart. Wait for expiry or sign out: it says so.

## Troubleshooting

| Message | Cause and fix |
| --- | --- |
| "Cannot reach the Admin API at …" | The API is not running, or this page's address is not in `ADMIN_API_ALLOWED_ORIGINS`. Start `./scripts/admin-api.sh serve` and open the panel at `http://127.0.0.1:5173`. |
| Warning "This page is open at …" | The panel host differs from the API host, so the cookie is not sent. Use `http://127.0.0.1:5173`. |
| "Too many sign-in attempts" | 5 failed attempts per minute. Wait about a minute. |
| "The project catalog is unavailable" | The API cannot use `.projects/catalog.sqlite3`. Check its logs. |
| "The Admin API no longer recognizes your session" | The API restarted, or you signed in from another tab. Sign in again. |
| Port 5173 in use | Another dev server has it; stop it or move that one (`npm run dev -- --port 5174`). |

Outside this panel: deleting projects, managing project users, and changing roles are not part of the Admin API.
