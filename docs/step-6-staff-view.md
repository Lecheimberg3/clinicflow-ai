# Step 6 — Staff view: escalations and audit log

Status: approved (all three recommended options) and implemented on branch `step-6-staff-view`.

## Goal

A simple, password-protected staff page in the same app where clinic staff can:

1. see the conversations the AI handed to a human (escalations), with emergencies first;
2. open one to see the details (who to call back, and why) and mark it resolved;
3. browse the audit log (who did what, when).

This is the first screen that **shows PHI to a person**, so access control and
access logging are the core of this step, not extras.

## Why it needs login

Escalations contain PHI: names, callback numbers and symptom summaries. HIPAA's
Security Rule requires access control (45 CFR 164.312(a)), including **unique
user identification**, and audit controls (164.312(b)). Concretely:

- **Each staff member has their own account.** One shared password would make
  every action show up as "someone at the front desk". With individual accounts,
  the audit log says `staff:2 resolved escalation 7`. This also lets us use the
  `staff:N` actor that scheduling already supports.
- **Viewing PHI is itself logged.** Opening an escalation's details writes an
  `escalation.view` audit entry, so the clinic can answer "who looked at this
  patient's information?"

## Data model changes

| Change | Purpose |
|---|---|
| New table `StaffUser`: `id`, `clinic_id`, `username` (unique), `display_name`, `password_hash`, `is_active`, `created_at` | Individual staff accounts. Deactivate instead of delete, so old audit entries still point to someone. |
| `Escalation.resolved_at`, `Escalation.resolved_by_staff_id` | Who closed it and when. |
| `Escalation.resolution_note` (optional, PHI) | Short note, e.g. "Called back, booked emergency visit Thu 9am". Stored on the escalation, **never** in the audit log. |

Passwords are hashed with **scrypt from Python's standard library** (`hashlib.scrypt`)
with a random salt per user, and compared with `hmac.compare_digest`. No new
dependency. Plain-text passwords are never stored or logged.

Creating accounts: `python -m clinicflow.staff add-user <username>` asks for the
password with a hidden prompt (`getpass`), so it never appears in shell history.
The seed script creates no staff users, so the seed data contains no passwords.

There is no migrations tool yet, so the demo database must be recreated with
`python -m data.seed`, and the staff user added again afterwards.

## Login and sessions

- **Page:** `GET /staff` shows a login form when signed out, and the staff screen when signed in.
- **Login:** `POST /api/staff/login`. On success the server creates a random
  session ID (`secrets.token_urlsafe`) and sets it as a cookie with these flags:
  - `HttpOnly`: page scripts can't read it.
  - `SameSite=Strict`: other sites can't send it, the main defence against
    cross-site request forgery.
  - `Path=/`.
- **Session expiry:** after 15 minutes idle, and in any case after 8 hours.
  Sessions live in memory, like chat conversations, so restarting the server
  signs everyone out. That is acceptable for the MVP.
- **Logout:** `POST /api/staff/logout` ends the session at once.
- **Failed logins:** the reply is the same ("Wrong username or password")
  whether the user exists or not. After 5 failures, the username is locked for
  15 minutes. Each success and failure is audited (`staff.login`,
  `staff.login_failed`). A failure records the attempted username only if it
  exists, never the typed password.
- **Every** `/api/staff/...` route except login checks the session, and the
  staff member sees only their own clinic's data.
- **Production note:** add the `Secure` cookie flag and serve over HTTPS. Locally
  we stay on `127.0.0.1` over plain HTTP, as the chat page does.

## Screens

### Escalations (default tab)

- **The list shows no PHI:** ID, category, created time, status, and whether
  the person was a verified patient. Emergencies are highlighted and sorted
  first, then the oldest open ones.
- **Filter:** Open (default), Resolved, All.
- **Detail view** (one click, audited as `escalation.view`):
  - contact name or patient name, callback phone, category, summary;
  - a "Mark resolved" button with an optional note.
- Resolving writes `escalation.resolve` (actor `staff:N`) to the audit log, with
  the ID only and no note.
- The page refreshes the list every 30 seconds so new escalations appear.

### Audit log tab

- Read-only table, newest first, 50 rows per page ("Older" button), filter by action.
- Shows time (in clinic local time), actor, action, entity, and details. Details
  are already PHI-free by design.
- Opening it writes `audit.view`.
- Nothing on this screen can change or delete entries. The table is already
  append-only at the database level.

## API (all JSON; all `Cache-Control: no-store`)

| Method & path | What it does |
|---|---|
| `POST /api/staff/login` | Sign in. |
| `POST /api/staff/logout` | Sign out. |
| `GET /api/staff/me` | Who is signed in (used by the page on load). |
| `GET /api/staff/escalations?status=open\|resolved\|all` | List, no PHI. |
| `GET /api/staff/escalations/{id}` | Details with PHI. Audited. |
| `POST /api/staff/escalations/{id}/resolve` | Body `{note}`. Audited. |
| `GET /api/staff/audit?before_id=&action=` | One page of the audit log. Audited. |

Every POST must have `Content-Type: application/json`. Combined with
`SameSite=Strict`, this blocks cross-site form attacks: a plain HTML form on
another site can't send JSON.

## Files

- `clinicflow/staff.py`: password hashing, staff sessions, and the `add-user` command.
- `clinicflow/staff_api.py`: the staff routes. `clinicflow/main.py` plugs them into the existing app.
- `static/staff.html`, `static/staff.js`, `static/staff.css`: the page. It uses
  `textContent` only, like the chat page, and is covered by the same CSP.
- `tests/test_staff.py`, plus additions to `tests/test_models.py`.
- README: a "Staff view" section.

## Tests

- password hashing: correct and wrong passwords; the hash never equals the password; salts differ
- login success and failure; identical failure message for an unknown user; lockout after 5 failures
- an inactive user can't log in
- every staff route returns 401 without a session, after logout, and after expiry
- the cookie has the `HttpOnly` and `SameSite=Strict` flags
- the list contains no PHI; the detail view contains it and writes `escalation.view`
- resolving sets `resolved_at` and `resolved_by`, writes an audit entry without the note, and can't be done twice
- staff can't see another clinic's escalations (returns 404)
- audit log pagination and the action filter work
- the `staff:N` actor appears in the audit entries
- no PHI or password appears in log output
- the page uses `textContent` only

## Out of scope (for now)

- Roles and permissions (e.g. admin vs. front desk). Every staff user sees
  everything in their clinic.
- Password reset, two-factor authentication, and SSO. These would be needed
  before real use.
- Staff booking appointments from this screen. Staff use the clinic's normal
  process; the scheduling code already supports a `staff:N` actor for later.
- Live push notifications. The page refreshes every 30 seconds instead.
- **Audit log per clinic.** Audit entries have no `clinic_id`, so the audit log
  tab shows every entry in the database. That's fine for a single-clinic install
  (the MVP), and the details are PHI-free. Before hosting several clinics in one
  database, add `clinic_id` to `AuditLog` and filter on it.

## Decisions

| Question | Decision |
|---|---|
| Staff accounts | Individual accounts, one per person |
| Escalation list | No PHI in the list; details on click, audited as `escalation.view` |
| Resolution note | Optional note, stored on the escalation, never in the audit log |

## Implementation notes

- The staff routes live in `clinicflow/staff_api.py` rather than inside
  `main.py`, which keeps `main.py` short. `main.py` only wires them in.
- A POST that isn't JSON gets `415 Requests must be JSON.`
- The opening of the audit log is recorded only for the first page, so paging
  back through history doesn't flood the log with `audit.view` rows.
- `create_app(secure_cookies=True)` adds the `Secure` cookie flag for HTTPS deployments.
