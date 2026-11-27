# Modified Files & Applied Fixes — Backend v316 / Frontend v255

Finding IDs refer to `2026-11-27-v316-security-audit.md` (SEC-xx) and `2026-11-27-v316-performance-report.md` (PERF-x).

## Backend — `fleet-management-system`, v315 (`956ab6f`) → v316

| File | Change | Finding |
|---|---|---|
| `docker-compose.yml` | Hard-coded `DATABASE_URL` (with password) removed from web + scheduler → `${DATABASE_URL:?}`; scheduler `SECRET_KEY` mandatory | SEC-01 |
| `.env.docker.example` | Documents the now-required `DATABASE_URL` | SEC-01 |
| `app/config.py` | `check_secret_key()`, `INSECURE_SECRET_KEYS` | SEC-05 |
| `app/__init__.py` | Calls `check_secret_key()` (production fails fast); registers security headers | SEC-05, SEC-09 |
| `app/core/security/headers.py` *(new)* | CSP/XFO/nosniff/Referrer-Policy/Permissions-Policy; API `sandbox` CSP + `no-store` | SEC-09 |
| `app/core/security/template_sandbox.py` *(new)* | `render_admin_template()` on Jinja `SandboxedEnvironment` | SEC-03b |
| `app/modules/system_admin/tasks.py` | Email rendering through the sandbox | SEC-03b |
| `app/modules/system_admin/services/email_template_service.py` | Same | SEC-03b |
| `app/modules/system_admin/routes.py` | Same (legacy "send test email") | SEC-03b |
| `app/modules/system_admin/services/print_template_service.py` | Token values `html.escape()`d | SEC-02 |
| `app/modules/api/object_scope.py` *(new)* | Central object-level authorization for transaction routes; approver exemption; `table_record_visible()` | SEC-03, SEC-06, SEC-07 |
| `app/modules/api/auth.py` | Calls the object-scope guard; refuses tokens issued before the last password change | SEC-03, SEC-08 |
| `app/modules/api/comments.py` | Record visibility on list/post | SEC-06 |
| `app/modules/api/approvals.py` | Record visibility on `/summary` | SEC-07 |
| `app/modules/api/admin_rbac.py` | Delegation guard (roles, permissions, target user), password policy, scope-ownership check | SEC-04, SEC-12, SEC-13 |
| `app/modules/api/admin_config.py` | Inline pictures only for raster image types; `nosniff` | SEC-11 |
| `app/modules/transactions/base_service.py` | `visible_by_id()`, `visible_ids_subquery()` | PERF-1, PERF-2, SEC-03 |
| `app/modules/api/attachments.py` | Visibility helpers use `visible_by_id()` (no 100k-row hydration) | PERF-1 |
| `app/modules/api/maintenance_orders.py` | Summary tiles via SQL `GROUP BY` | PERF-2 |
| `app/modules/api/purchase_requests.py` | Summary tiles via SQL `GROUP BY` / `SUM` | PERF-2 |
| `tests/unit/test_v316_security_audit.py` *(new)* | 33 tests | all SEC |
| `tests/unit/test_v316_performance_audit.py` *(new)* | 7 tests | PERF-1/2 |
| `tests/unit/test_csrf_session_expiry.py` | Production-config test supplies a real `SECRET_KEY` | SEC-05 |
| `docs/audit/*` *(new)* | Audit, performance, test reports, this list | — |

**Database migrations / index scripts:** none required. No model, column or index changed.

## Frontend — `FMS_Fleet_React`, v254 (`443b80d`) → v255

| File | Change | Finding |
|---|---|---|
| `src/lib/printTemplate.ts` | DOM allow-list `sanitizeTemplateHtml()` replaces the bypassable regex sanitizer | SEC-02 |
| `src/components/maintenance/MoPrintLayouts.tsx` | VAM Oath HTML sanitized before `dangerouslySetInnerHTML` | SEC-02 |
| `nginx-security-headers.conf` *(new)* | SPA CSP and security headers | SEC-09 |
| `nginx.conf` | Includes headers per location; login `limit_req` + JSON 429; real client IP; `server_tokens off`; `gzip_vary` | SEC-09, SEC-10 |
| `Dockerfile` | Copies the headers snippet; healthcheck on `127.0.0.1` | SEC-09 |
| `package.json`, `package-lock.json` | `react-router-dom` 7.9.1 → 7.18.7 | SEC-14 |
| `src/App.tsx` | 137 pages lazy-loaded; `Suspense`; `RouteFallback` | PERF-3 |
| `src/components/layout/AppLayout.tsx` | `Suspense` around `<Outlet>` | PERF-3 |
| `src/styles/fms.css` | `.fms-route-loading` | PERF-3 |
| `src/components/layout/NotificationBell.tsx` | No polling while the tab is hidden | PERF-4 |
| `src/__tests__/v255_template_sanitizer.test.ts` *(new)* | 16 tests | SEC-02 |
| `src/__tests__/v255_performance_audit.test.tsx` *(new)* | 4 tests | PERF-3/4 |
