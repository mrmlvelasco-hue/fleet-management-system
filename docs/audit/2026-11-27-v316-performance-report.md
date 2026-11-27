# FMS Performance Optimization Report — Backend v316 / Frontend v255

**Date:** 2026-11-27  **Baseline:** Backend `v315`, Frontend `v254`
**Builds on:** `2026-11-08-full-system-performance-audit.md` (fuel, master-data pagination, dashboard counts/caching, vendor scope, `max_connections`, fuel export — all already fixed). This pass re-checked that audit's open items and looked for regressions/new hotspots since v308.
**Numbers:** **MEASURED** = executed in this session (synthetic SQLite dataset: 5,000 maintenance orders, 2,000 purchase requests, 200 vehicles; median of 7 runs, in-process Flask test client). MySQL in production will differ in absolute terms; the ratios are what matter. **Not done:** multi-user load test against the live stack (no access to it from here) — the Locust plan in the 2026-11-08 report still applies.

## 1. Summary

| ID | Finding | Severity | Status | Measured before → after |
|---|---|---|---|---|
| PERF-1 | Attachment (and comment) visibility checks loaded **every** visible transaction (`list_filtered(per_page=100000)`) to test one id — on every photo/document download and list | High | **Fixed** | attachment visibility check 214.6 ms → **1.5 ms** (~140×); `GET /maintenance-orders/<id>/attachments` 225.4 ms → **8.2 ms** |
| PERF-2 | MO and PR summary tiles hydrated every visible document (MO also lazy-loaded each `approval_instance` — N+1) to count in Python | High | **Fixed** | `GET /maintenance-orders/summary` 232.5 ms → **4.8 ms** (~48×); `GET /purchase-requests/summary` 21.0 ms → **2.8 ms** |
| PERF-3 | Frontend shipped as one entry chunk that had grown to **1,964 KB (526 KB gzip)** — every screen, incl. admin and the 455 KB SheetJS parser | Medium | **Fixed** (route code-splitting) | entry chunk **366 KB (111 KB gzip), −81%**; SheetJS loads only on import screens |
| PERF-4 | Notification badge polled every 10 s in every tab, hidden ones included (360 req/h per forgotten tab) | Low | **Fixed** | 0 requests while hidden; immediate refresh on return |
| PERF-5 | Vehicle list summary (`GET /vehicles/summary`) hydrates the filtered fleet and runs the full PM/registration due-calc each call | Medium | Open — recommendation | dominated by the due-calc (~120–270 ms at 5,000 vehicles per the 11-08 audit); recommend the same 12 s TTL cache the dashboard widgets got |
| PERF-6 | Tire/Battery/Driver `status` columns unindexed | Low | Open (unchanged decision from 11-08) | — |

The object-level authorization guard added for security (SEC-03) was designed not to cost anything for the common case: users with no org-scope rows or a GLOBAL/COMPANY scope take a no-query fast path; scoped users pay one indexed primary-key query per document request.

## 2. Details

### PERF-1 — One indexed query instead of hydrating every document
**Files:** `app/modules/transactions/base_service.py` (new `visible_by_id()`), `app/modules/api/attachments.py` (all eight `_visible_*` transaction helpers), reused by the new `object_scope.py`.
`visible_by_id()` applies the **same** `_visible_query()` that `list_filtered()` is built on and adds `WHERE id = :id` — so the answer is identical by construction (parity test for scoped and unscoped users), it just stops materialising up to 100,000 rows plus their eager-loaded relationships. Hydration test: one `MaintenanceOrder` loaded instead of all.

### PERF-2 — Summary tiles in SQL
**Files:** `app/modules/api/maintenance_orders.py` (`maintenance_orders_summary`), `app/modules/api/purchase_requests.py` (`purchase_requests_summary`), `base_service.visible_ids_subquery()`.
`GROUP BY status` (and, for MO, a join to `approval_instances` grouped by approval status) over `id IN (visible-ids subquery)`. Response shape and values unchanged — parity tests compare against the previous Python counting for scoped and unscoped users, plus `total_value` for PR; hydration tests assert **zero** documents loaded.

### PERF-3 — Route-level code splitting
**Files:** `src/App.tsx` (137 page components → `React.lazy`), `src/components/layout/AppLayout.tsx` (Suspense around `<Outlet>` so the sidebar stays during a chunk load), `src/styles/fms.css` (`.fms-route-loading`). Login and Dashboard remain in the entry chunk. Largest lazy chunks: ExcelImportPage 455 KB (SheetJS), MaintenanceOrders 131 KB, SweetAlert2 79 KB. Verified in headless Chrome: ten screens load through nginx with no errors. The mobile (Capacitor) build is unaffected (separate entry, 676 KB).

### PERF-4 — Hidden-tab polling
**File:** `src/components/layout/NotificationBell.tsx`. Interval skips `document.visibilityState === "hidden"`; the existing `visibilitychange`/`focus` handlers refresh immediately when the tab is viewed. Test with fake timers.

## 3. Database
No schema change and **no migration or index script is required** for v316. The indexes this pass relies on already exist: primary keys; `approval_instances(reference_table, reference_id, status)`; `document_comments(reference_table, reference_id)` (used by the visibility EXISTS); `attachments(reference_table, reference_id)`; FK indexes MySQL/InnoDB creates automatically (`maintenance_orders.approval_instance_id`, `vehicle_id`).

## 4. Recommendations (not applied)
1. PERF-5: wrap `vehicles._summary()` with the existing `ttl_cached` (12 s, keyed by user + filters), as done for the dashboard widgets on 2026-11-09.
2. Run the Section 6 Locust plan from the 2026-11-08 audit against UAT now that the remaining list/summary/attachment hotspots are fixed.
3. Re-evaluate PERF-6 indexes after measuring on the real UAT data volume.
