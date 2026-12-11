# ExpenseHQ development

## Run locally

From the repository root, with the old server stopped:

```sh
python3 -m venv venv
venv/bin/python -m pip install -r requirements-test.txt
export SECRET_KEY="$(venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
venv/bin/python -m flask --app app init-db
export VERIFICATION_OUTBOX="$PWD/instance/verification-outbox"
venv/bin/python app.py
```

Open http://127.0.0.1:5001 and register an account. The landing, sign-in, and
signup pages preview the dashboard with sample data. After signing in, `/` and
`/dashboard` show your expenses. On supported phones, **Take receipt photo** on
the Add and Edit Expense forms requests the rear camera.

### Email confirmation

Signup and the first sign-in for existing users require a six-digit confirmation
code. Run `init-db` once after upgrading to create the verification table while
preserving existing accounts and expenses. Codes expire after five minutes and
allow five guesses. After one minute, the user can request a new code.

For local development, open the newest `.eml` file in
`instance/verification-outbox/` to get the code. For delivery to a real inbox,
unset `VERIFICATION_OUTBOX` and set `SMTP_HOST`, `SMTP_PORT` (defaults to 587),
`SMTP_USERNAME`, `SMTP_PASSWORD`, and `VERIFICATION_EMAIL_FROM`. The SMTP server
must support STARTTLS. Keep SMTP credentials outside version control.

`SECRET_KEY` is required (at least 32 characters). Generate a random value as
above; keep the same value across restarts if sessions should survive. Store it
outside version control and export it in each terminal that runs the server.
The app does not automatically load `.env`. Changing the key invalidates cookies.
The development server uses HTTP, so secure-only cookies are off by default.
For HTTPS deployments set `SESSION_COOKIE_SECURE=1` and disable debug mode.

### Set up a sending domain in Resend

Email delivery was tested with `onboarding@resend.dev`, which can send only to
the email address associated with the Resend account. To send signup codes to
other recipients:

1. Register a domain and add it under **Domains** in Resend. Add the DNS records
   Resend provides at your DNS host, then wait for Resend to verify the domain.
2. Set `SMTP_HOST=smtp.resend.com`, `SMTP_PORT=587`, and `SMTP_USERNAME=resend`.
   Set `SMTP_PASSWORD` to the Resend API key and `VERIFICATION_EMAIL_FROM` to an
   address on the verified domain, such as `no-reply@example.com`.
3. Unset `VERIFICATION_OUTBOX`, restart ExpenseHQ, and verify delivery by
   registering a fresh test account.

[Resend domain setup](https://resend.com/docs/dashboard/domains/introduction) ·
[Resend SMTP settings](https://resend.com/docs/send-with-smtp)

### One-time reset for the old development schema

If `init-db` reports **Legacy expense database detected**, it has made no changes.
Old expenses have no owner; initialization deliberately refuses to assign them
to a new account or delete them. With the server stopped, run this once:

```sh
venv/bin/python - <<'PY'
from pathlib import Path
import shutil
import sqlite3
import tempfile

source = Path('expense_tracker.db')
if not source.is_file():
    raise SystemExit('No existing database to back up; run init-db.')
# A private, unique folder avoids overwriting an earlier backup.
backup = Path(tempfile.mkdtemp(prefix='expensehq-legacy-', dir=Path.home()))
with sqlite3.connect(source) as old, sqlite3.connect(backup / source.name) as saved:
    old.backup(saved)
receipts = Path('instance/receipts')
if receipts.exists():
    shutil.copytree(receipts, backup / 'receipts')
# Only remove the working copy after the database and receipts are backed up.
source.unlink()
print(f'Legacy database and receipts backed up to {backup}')
PY
venv/bin/python -m flask --app app init-db
venv/bin/python app.py
```

This creates an empty database. Register new accounts and add new test expenses.
The original receipt directory is retained; old files are not reachable through
new accounts because no new expense refers to them. Keep the backup until you
are satisfied with browser testing. No migration or reset runs automatically.

## Authentication and ownership

- `users` stores ID, full name, normalized unique email, Werkzeug password hash,
  and creation time. Email is trimmed and casefolded before storage and lookup.
- Passwords require 8–1024 characters and use Werkzeug's default scrypt hashing
  and password verification. Passwords and hashes are never added to sessions,
  rendered in templates, or intentionally logged. Unknown users take a dummy
  password verification path; failed login messages are generic.
- Flask signs its session cookie. It stores the user ID and a random CSRF token;
  authentication clears the previous session and rotates the CSRF token. Cookies
  are HttpOnly and SameSite=Lax, with a 12-hour sliding lifetime. Logout validates
  CSRF and clears the cookie. As with standard Flask cookie sessions, logout
  cannot revoke a previously stolen cookie on the server; key rotation invalidates
  all sessions.
- Every nonpublic endpoint requires an email-verified user loaded from SQLite. New endpoints
  are protected by default. Login destinations accept only local absolute paths.
- Every expense helper requires an explicit `user_id`. All selects, updates, and
  deletes include ownership in SQL; receipt operations first fetch the owned
  expense. Exports consume the same scoped filtered query as expense history.
- `expenses.user_id` is a required foreign key. An index on user, date, and ID
  supports history and recent expenses. Foreign-key checks are enabled on every
  connection. No ownership field is accepted from an expense form.
- Authenticated responses and authentication pages use `private, no-store`.

This is a development app. Before public deployment, add login/registration rate
limiting and password recovery, and configure HTTPS and a
production server. The existing `/profile` placeholder remains protected.

## Verification

```sh
venv/bin/python -m pytest
node --test tests/*.test.js
venv/bin/python -m compileall -q app.py database expense_report.py expense_records.py tests
node --check static/js/main.js
node --check static/js/receipt_pdf.mjs
venv/bin/python - <<'PY'
from app import app
for name in app.jinja_env.list_templates():
    app.jinja_env.get_template(name)
print('All Jinja templates compiled')
PY
git diff --check
```

Tests create isolated temporary databases and receipt folders. Existing expense
regressions use an authenticated fixture; authentication tests also exercise
anonymous clients and two independent users, including receipts and PDF/ZIP
exports. They do not reset or modify your development database.
