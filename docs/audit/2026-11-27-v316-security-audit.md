# FMS Security Audit — Backend v316 / Frontend v255

**Date:** 2026-11-27  **Baseline:** Backend `v315` (956ab6f), Frontend `v254` (443b80d)
**Scope:** Flask API (531 routes across 41 modules), authentication/JWT, RBAC, object-level authorization, file upload/serving, template rendering, configuration/secrets, Docker/nginx, React SPA, npm dependencies.
**Method:** Source review of the actual implementation (every API route enumerated by script for its auth/permission decorator, then hand-review of every route with no permission or no object check), followed by a failing test per finding, the fix, a mutation check (tests re-run against the unfixed code — 21 of the 33 new backend tests fail there, the rest are positive/control cases), and regression.
**Not done:** dynamic penetration testing against the live VPS, and a full review of the legacy Jinja (server-rendered) routes — those are unreachable through nginx (only `/api/` is proxied) but **are** reachable on host port 8000 (see R-03).

---

## 1. Summary

| ID | Finding | Severity | OWASP | Status |
|---|---|---|---|---|
| SEC-01 | MySQL user **and password** committed in `docker-compose.yml` of a **public** GitHub repository | **Critical** | A05 / A07 | **Fixed in code — manual rotation required** |
| SEC-02 | Stored XSS: master-data values (driver name, vehicle model, …) inserted unescaped into the VAM Oath HTML, rendered with `dangerouslySetInnerHTML`; preview sanitizer bypassable | **High** | A03 | **Fixed** (backend + frontend) |
| SEC-03 | Broken object-level authorization: transaction detail/action routes (Trip Ticket, PR, VR, VM, Tire/Battery txn, Fuel, Invoices, most MO routes) not org-scoped — any id readable/actionable across companies | **High** | API1 / A01 | **Fixed** (central guard) |
| SEC-03b | Server-side template injection → remote code execution: admin-editable email templates rendered with unsandboxed `jinja2.Template` | **High** | A03 | **Fixed** |
| SEC-04 | Privilege escalation: holders of `user.update` / `role.update` could assign the system-admin role, add any permission to a role, or reset a full administrator's password | **High** | A01 | **Fixed** |
| SEC-05 | `SECRET_KEY` silently defaults to `dev-secret-key` (public); it signs every JWT — unset key ⇒ forgeable admin tokens | **High** | A02 / A05 | **Fixed** (production fails fast) |
| SEC-06 | Comment threads: module permission only, no record visibility (read/post on other companies' documents) | Medium | API1 | **Fixed** |
| SEC-07 | Approval summary endpoint: module permission only, no record visibility | Medium | API1 | **Fixed** |
| SEC-08 | Access/refresh tokens stay valid after a password reset (12 h / 14 days) | Medium | A07 | **Fixed** (no migration) |
| SEC-09 | No security headers (CSP, X-Frame-Options, nosniff, Referrer-Policy) on API or SPA | Medium | A05 | **Fixed** (Flask + nginx) |
| SEC-10 | No rate limiting on `/api/v1/auth/token` anywhere (code comment deferred it to the proxy, which had none) | Medium | A07 | **Fixed** (nginx) |
| SEC-11 | Uploaded logo / lookup / login pictures served inline with the uploader-supplied MIME type (SVG/HTML ⇒ active content on the app origin) | Medium | A03 / A05 | **Fixed** |
| SEC-12 | Passwords set via User Maintenance API bypass the password policy (min length etc.) | Low | A07 | **Fixed** |
| SEC-13 | Org-scope DELETE removed scope `sid` regardless of the user in the URL | Low | A01 | **Fixed** |
| SEC-14 | `react-router-dom` 7.9.1 — 3 high npm advisories (open redirect et al.) | Medium | A06 | **Fixed** (7.18.7) |
| SEC-15 | `xlsx` 0.18.5 — prototype pollution / ReDoS, no npm fix | Low–Medium | A06 | **Open — manual** (see R-01) |

No SQL injection was found: all queries go through the SQLAlchemy ORM or bound parameters; the only f-string SQL (`app/cli.py`) interpolates hard-coded table names in operator CLI commands. The custom report builder only accepts whitelisted field keys. Passwords use Argon2; login lockout is enforced in one place (`AuthService`); CORS is an exact-match allow-list with credentials only on the auth routes; the access token is held in memory and the refresh token in an httpOnly cookie scoped to `/api/v1/auth`. Those designs are sound and were left as they are.

---

## 2. Findings in detail

### SEC-01 — Database credentials in a public repository (Critical)
**Affected:** `docker-compose.yml` (web + scheduler `DATABASE_URL: mysql+pymysql://fms_app:<password>@host.docker.internal:3307/Fleet`). `github.com/mrmlvelasco-hue/fleet-management-system` is **public**.
**Impact:** anyone can read the application DB account and password; with any network path to MySQL (published port 3307 on the host) that is full read/write of all fleet data.
**Fix:** both services now read `DATABASE_URL` from `.env` only (`${DATABASE_URL:?…}` — compose refuses to start without it); scheduler's `SECRET_KEY` made mandatory the same way; `.env.docker.example` documents the variable.
**Manual action (required — code cannot undo a published secret):** see R-02 — rotate the `fms_app` password, put the new URL in `.env`, and make the repository private (the old password stays in git history forever).

### SEC-02 — Stored XSS through the VAM Oath of Undertaking (High)
**Affected:** `app/modules/system_admin/services/print_template_service.py` (`render()`), `src/components/maintenance/MoPrintLayouts.tsx`, `src/lib/printTemplate.ts`.
**Root cause:** tokens such as `{ASSIGNEE_NAME}`, `{VEHICLE_MODEL}`, `{BRANCH}` were substituted into the template HTML **raw**, and the React print page injected the result with `dangerouslySetInnerHTML` and no sanitising. Anyone able to edit a driver or vehicle could store `<img src=x onerror=…>` and run script in the browser of every approver who printed the VAM; on the same origin that script can call `/api/v1/auth/refresh` and act as the victim. The editor preview's regex sanitizer missed `<img/onerror=…>` (slash instead of space), SVG `xlink:href`, CSS `url()`.
**Fix:** (1) server HTML-escapes every substituted value (template body remains admin HTML); (2) new DOM-based allow-list sanitizer `sanitizeTemplateHtml()` used by the preview **and** the live print page.
**Tests:** `test_print_template_escapes_substituted_values`; `v255_template_sanitizer.test.ts` (12 bypass payloads + formatting-preservation cases).

### SEC-03 — Broken object-level authorization on transaction documents (High)
**Affected:** routes under `/api/v1/{maintenance-orders, purchase-requests, trip-tickets, vehicle-registrations, vehicle-movements, atd, tire-transactions, battery-transactions, invoices, fuel}/<id>/…` — about 100 routes. Only ATD, checklists, handovers and five MO routes checked visibility; list endpoints were scoped, details were not.
**Impact:** a user restricted to Company/Branch A could read, edit, submit, cancel or print Company B's documents by changing the id.
**Fix:** `app/modules/api/object_scope.py`, invoked inside `api_auth_required` after the permission check, for any route whose URL is `/api/v1/<guarded-resource>/<int:…>/…` — so routes added later are covered automatically. Visibility reuses `BaseTransactionService.visible_by_id()` (the same `_visible_query()` the lists use) and `fuel_scope_ids()` for fuel — no new rule invented. **Workflow preserved:** users with no org-scope rows (or GLOBAL/COMPANY) are unaffected (no extra query); requesters and comment participants keep access (existing list rule); **approvers keep access** to documents with an approval task assigned to them/their role or that they acted on. Not visible ⇒ 404 (ids not enumerable).
**Tests:** 6 tests (`test_scoped_user_cannot_open_another_branchs_order`, `…covers_action_routes_too`, `…unscoped_user_still_sees_every_order`, `…assigned_approver_keeps_access…`, …) plus the existing approval/transaction suites.

### SEC-03b — Email template SSTI / remote code execution (High)
**Affected:** `app/modules/system_admin/tasks.py`, `services/email_template_service.py`, `routes.py` (send-test).
**Root cause:** DB-stored, admin-editable templates rendered with plain `jinja2.Template`, which allows `{{ cycler.__init__.__globals__.os.popen('id').read() }}` — command execution in the web/scheduler container from the `emailtemplate.update` permission.
**Fix:** `app/core/security/template_sandbox.py` — Jinja `SandboxedEnvironment`, autoescape unchanged (off), so existing templates render byte-for-byte the same.
**Tests:** `test_email_template_cannot_reach_python_internals`, `test_email_template_still_renders_normal_markup`, existing email/notification suites.

### SEC-04 — Privilege escalation via user/role administration (High)
**Affected:** `app/modules/api/admin_rbac.py` (create/update/deactivate user, create/update role).
**Fix:** standard delegation rule — you may grant only permissions you hold, may not assign a system role or edit a system role unless you hold one, and may not modify an account holding permissions you lack. Holders of a system role (the real administrators) are unaffected.
**Tests:** 6 tests (self-grant of admin role, role with extra permissions, admin password reset, adding permissions to a role, positive case, system-admin unrestricted).

### SEC-05 — Forgeable tokens if `SECRET_KEY` is unset (High)
**Affected:** `app/config.py`, `app/__init__.py`.
**Fix:** `check_secret_key()` — in `production` the app refuses to start when the key is empty or a placeholder published in this repo (`dev-secret-key`, `change-me-to-a-long-random-string`, …); elsewhere it logs a warning; keys under 32 characters are warned about. **Check `.env` before deploying — see the apply guide.**

### SEC-06 / SEC-07 — Comments and approval summary ignore record scope (Medium)
**Affected:** `app/modules/api/comments.py`, `app/modules/api/approvals.py`. **Fix:** both now require the record to be visible under the SEC-03 rule (approvers included). Unknown comment tables fail closed (as before).

### SEC-08 — Tokens survive a password reset (Medium)
**Affected:** `app/modules/api/auth.py`. **Fix:** tokens whose `iat` predates `User.password_changed_at` (already stamped by `PasswordPolicyService`) are refused, for both access and refresh tokens; 1-second tolerance for MySQL `DATETIME(0)` rounding. No schema change.

### SEC-09 — Security headers (Medium)
**Flask** (`app/core/security/headers.py`): all `/api/` responses get `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'; sandbox`, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy`, `Cache-Control: no-store` (unless the route set its own). **nginx** (`nginx-security-headers.conf`): SPA CSP (`script-src 'self'`, everything self-hosted), `X-Frame-Options: SAMEORIGIN`, `nosniff`, `Referrer-Policy`, `Permissions-Policy`, `server_tokens off`. Verified in headless Chrome on ten screens: zero CSP violations.

### SEC-10 — Login brute force (Medium)
nginx `limit_req` 30/min per client IP, burst 30, on `/api/v1/auth/token`; `set_real_ip_from` private ranges so a host TLS proxy does not merge all users into one bucket. Verified: 31 rapid attempts answered, the rest 429. Per-account lockout (Flask) unchanged.

### SEC-11 — Inline-served uploads (Medium)
`/company/logo`, `/lookups/<id>/picture`, `/branding/login-picture` now serve inline only for raster image types (png/jpeg/gif/webp/bmp); anything else is sent as a download, always with `nosniff`. The API CSP `sandbox` (SEC-09) neutralises any active file even if one slipped through.

### SEC-12 / SEC-13 — Password policy; scope ownership (Low)
Admin-set passwords now validated against the System Parameter policy at the API layer (seeding/fixtures unaffected). `DELETE /admin/users/<uid>/org-scopes/<sid>` verifies the scope belongs to `<uid>`.

### SEC-14 / SEC-15 — Frontend dependencies
`react-router-dom` upgraded 7.9.1 → 7.18.7 (same major). `xlsx` 0.18.5 remains (fix only on cdn.sheetjs.com, unreachable from the build environment) — it parses only the file the user themself selects on the import screens, and is now lazy-loaded only there.

---

## 3. Remaining risks and required manual actions

| # | Item | Action |
|---|---|---|
| R-01 | `xlsx` 0.18.5 advisories | On your machine: `npm install --save-exact https://cdn.sheetjs.com/xlsx-0.20.3/xlsx-0.20.3.tgz`, then `npm run build && npm run build:mobile`. API is compatible. |
| R-02 | **Leaked DB password (SEC-01)** | Rotate `fms_app`'s password in MySQL; set `DATABASE_URL` in `.env` on every server; make `fleet-management-system` private on GitHub (or purge history). Treat any other value ever committed to that repo as exposed. |
| R-03 | Flask published on host port 8000 (`WEB_PORT`) — bypasses nginx (no login throttle, legacy Jinja UI reachable with the **legacy** user-admin screens that still lack the SEC-04 delegation guard) | If the APK no longer needs to reach Flask directly, bind it to localhost (`"127.0.0.1:${WEB_PORT:-8000}:8000"`) or firewall it; otherwise restrict it to the office/VPN range. Not changed in code because the compose comment says the APK talks to Flask directly. |
| R-04 | Public `/api/v1/mobile/install` (unauthenticated APK download for QR first install) | Business decision kept as-is. Consider a short-lived signed install link if the APK must not circulate. |
| R-05 | Stateless refresh tokens are not revoked on **logout** (only on password change / deactivation now) | Acceptable for now; a `jti` denylist would close it. |
| R-06 | HSTS not set (the container serves http behind the VPS TLS proxy) | Add `Strict-Transport-Security: max-age=31536000` on the TLS-terminating proxy for `fms.devsol.tech`. |
| R-07 | Spreadsheet formula injection in Excel/CSV exports (user-entered text beginning with `=`, `+`, `-`, `@`) | Low; recommend a shared cell-value sanitiser in a later pass (touches ~12 exporters). |
| R-08 | `SECRET_KEY` length | If your current key is shorter than 32 random characters, rotate it (all users sign in again once). |
