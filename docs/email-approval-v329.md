# Secure Email-Based Transaction Approval — Flask v329 / React v267

Date: 2026-12-11. Branches: backend `v329` (off `v328`), frontend `v267` (off `v266`).
Migration: `e7c3a9f1d2b4` (additive; chains off head `d4a9f2c6b8e1`).

## 1. Source assessment (what already existed, and what was reused)

| # | Area | Found in | Reused as-is? |
|---|---|---|---|
| 1 | Login / authentication | `app/modules/api/auth.py` (JWT bearer, 12 h access token, httpOnly refresh cookie, password-change and deactivation re-checked on every request); `app/modules/auth/service.py` (lockout) | Yes — the email page signs in through the normal FMS login |
| 2 | User / approver models | `app/modules/user_management/models.py` (`User`, `Role`, `UserOrgScope`) | Yes |
| 3 | User → email | `User.email` (required column) | Yes |
| 4 | Password / session | `hash_password`/verify, `PasswordPolicyService`; React keeps the access token in memory only | Yes. No session-fixation surface: there is no pre-login session id; a new JWT is minted at every sign-in |
| 5 | Approval matrix / assignment | `ApprovalMatrixService.resolve`, `ApprovalEngine._check_eligible` (role or named user + org scope), `ApprovalTask` per level | Yes — links are only minted for users the engine itself says are eligible |
| 6 | Approval APIs / services | Per-module `Service.approve/reject/return_document` (all over `BaseTransactionService` → `ApprovalEngine`); generic registry `app/modules/api/approvals.py` | Yes — the email path calls the same module service methods |
| 7 | Email notification | `NotificationEngine` → `EmailOutbox` row → `flask email send-pending` → `_send_notification_email_impl` renders at send time | Yes — the approval email is rendered at that same point |
| 8 | Transaction models / document types | 9 approval-enabled modules: MO, PR, INV (Service Invoice), TT, ATD, VM, VR, TIR, BAT | All 9 covered |
| 9 | Approval history / audit | `approval_actions` (+ `get_approval_chain`), `audit_logs` via SQLAlchemy listener | Yes, plus explicit `email_approvals` audit rows |
| 10 | Permissions | Module `*.view` permission + engine eligibility (same as `/approvals/<table>/<id>/<action>`) | Yes |

Gaps found and closed along the way:
* `tire_transactions`, `battery_transactions`, `maintenance_invoices` were approval-enabled but missing from the generic approval registry — so they were also not actionable from the mobile Approval Details screen. Registered (fixes mobile too).
* The engine had no concurrency control: two simultaneous decisions on the same level could both be recorded. `approve/reject/return_document` now re-read the instance with `SELECT … FOR UPDATE` before checking status (benefits every channel).
* React sign-in always landed on the dashboard, dropping deep links. It now returns to the requested page (path, query and hash; same-app paths only).

## 2. How it works

1. A document reaches a level (`submitted`, `approved_level`, `resubmitted`, `rerouted`). The existing rule (CURRENT_APPROVER, BOTH) queues an outbox email per approver.
2. At send time, if email approval is on and the recipient is an **eligible approver of the current level**, three tokens are minted (Approve / Disapprove / Return), each `secrets.token_urlsafe(32)` (256 bits). Only `SHA-256(token)` is stored in `email_action_tokens`, bound to instance, task (step), level, document type, reference, user, action and expiry. Anyone else (submitter, prior approvers, out-of-scope role members) gets the existing template unchanged.
3. Links are `APP_PUBLIC_URL/email-action#t=<token>`. The token is in the **URL fragment**, which browsers never send to a server — not in access logs, proxies or Referer headers. The page sends it in the `X-FMS-Action-Token` header (reads) or JSON body (decision).
4. The page checks the link without sign-in (`GET /email-actions/status`: only usable/expired/used/revoked — nothing about the document), then sends the user to the FMS login, which returns them to the page.
5. `GET /email-actions/preview` (signed in) validates everything and shows the document. It never decides and never spends the token — mail scanners pre-opening links cannot act.
6. `POST /email-actions/execute` with `confirm: true` (and a comment for Disapprove/Return) locks the task, token and instance rows, re-runs every check, marks the token USED and revokes all other links for that step (all approvers), then calls the module's own service method inside `approval_source("EMAIL")`. The engine's commit commits the decision **and** the spent token together.
7. Existing rules then route to the next level (which gets its own email) or notify the initiator.

Checks on every preview and execute (§5.5): token exists and hash matches; not used/revoked/expired; signed-in user is the token's user (checked first, so another user learns nothing); account active; step's task still PENDING; instance PENDING at the token's level, same document type and reference; module permission; engine eligibility (role/user + org scope, so reassignment kills the link); comment rules. The action always comes from the token row — request fields naming another action, user, document or status are ignored.

## 3. Configuration (System Administration → System Parameters, group NOTIFICATIONS)

| Code | Default | Meaning |
|---|---|---|
| `APP_PUBLIC_URL` | (blank) | **Required.** Public base URL of the React app, no trailing slash. Blank → the standard notification email is sent instead. |
| `EMAIL_APPROVAL_ENABLED` | `true` | Off → approvers get the standard notification email (admin-editable template). |
| `EMAIL_APPROVAL_TOKEN_HOURS` | `24` | Link validity, clamped 1–720. |

SMTP comes from the existing Email Configuration screen. Delivery stays out-of-band through `flask email send-pending` (cron/scheduler), with the existing retry (5 attempts).

Note: when email approval applies, the approval-request email for an eligible approver uses the FMS approval layout (subject `[FMS] Approval needed: <document no.>`) instead of the admin-editable `submitted`/`approved_level`/`resubmitted` template. All other recipients and events keep their templates.

## 4. Resending / revoking

* Approver self-service: an expired or replaced link page (signed in as that approver) offers **Send me a new approval email** (`POST /email-actions/resend`), only while they are still the eligible approver of a pending step.
* Administrator: `flask email resend-approval <reference_table> <reference_id>` (e.g. `purchase_requests 8`) queues a fresh email to every eligible approver of the current level.
* A new email revokes that approver's previous links for the step (`SUPERSEDED`), so each approver has at most one live set. Links in an email that failed to send are revoked (`SEND_FAILED`) and the retry mints new ones.
* Deciding the step by any means (email or FMS screens) makes all remaining links for it unusable.

## 5. Audit

* `approval_actions.source = 'EMAIL'` on decisions made by email (NULL = FMS screens); the approval chain/history is unchanged.
* `email_action_tokens` is the link lifecycle (issued, `used_at`, `revoked_at`, `revoke_reason`, `approval_action_id`). It is excluded from the generic CRUD audit listener so `token_hash` never lands in `audit_logs`.
* `audit_logs` rows with `table_name='email_approvals'`: `APPROVE`/`REJECT`/`RETURN` on success (document number, step, comment, source EMAIL, approval_action_id, IP) and `DENIED` on refusals (reason code, stage). No raw token, hash, password or session value is logged anywhere (asserted by test EA-026).

## 6. Tests

`tests/unit/test_email_approval.py` — 38 tests covering EA-001…EA-026 plus configuration, resend, inactive account, TTL, and two defence-in-depth tests; security-critical branches mutation-checked (all 13 mutants killed).
React: `src/__tests__/email_action_page.test.tsx` (21) and `src/__tests__/login_return_to.test.tsx` (4); 4 mutants killed.
Live demo (SQLite + local SMTP sink): PR submitted → email delivered → Approve link opened signed-out → login → confirmation → approved by email → Level 2 email → Disapprove on a 390 px phone viewport (reason enforced) → initiator notified; reused link refused; token absent from every request URL.

## 7. Deployment

1. Back up the database.
2. Pull Flask v329 and React v267 (bundles or branches).
3. `flask db upgrade` (the web container does this on start) — adds `email_action_tokens` and `approval_actions.source`.
4. `flask seed all` (idempotent) or add the two parameters manually; the code also defaults them if absent.
5. Set `APP_PUBLIC_URL` to the React app's real URL (e.g. `https://fms.devsol.tech`).
6. Make sure the reverse proxy serves `/email-action` as the SPA (same as every other React route) and that `X-FMS-Action-Token` is not stripped. If the API is on a different origin, CORS already allows the header.
7. Confirm the `flask email send-pending` schedule is running.
8. UAT: submit a document with a configured approval path; check the approver's inbox.

## 8. Rollback

* Fast: set `EMAIL_APPROVAL_ENABLED=false` — approvers immediately get the old emails; links already sent stop at "not valid/processed" only if the step moved on, otherwise they still work until expiry. To kill them all at once: `UPDATE email_action_tokens SET status='REVOKED', revoke_reason='DISABLED', revoked_at=UTC_TIMESTAMP() WHERE status='ACTIVE';`
* Full: deploy v328 / v266 and `flask db downgrade d4a9f2c6b8e1` (drops the token table and the `source` column; approval history itself is untouched).
