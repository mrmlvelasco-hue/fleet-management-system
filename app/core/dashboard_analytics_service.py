"""Dashboard/Analytics chart data.

Every method returns a plain {labels: [...], data: [...]} shape ready
for Chart.js, computed with a single aggregate SQL query per chart --
deliberately not a Python loop over ORM objects, for the same reason the
due-calculation N+1 fixes mattered earlier in this project: this runs
on every dashboard load, and its cost must not scale with fleet size.

Org-scoping (branch visibility) is applied via a WHERE IN on the
branch ids a user can see, resolved once per call rather than per row.
"""
from datetime import date

from sqlalchemy import func, case, extract

from app.extensions import db
from app.core.request_cache import request_cached
from app.core.ttl_cache import ttl_cached

# 2026-11-09 performance audit: pm_compliance() and registration_status()
# each independently re-ran the full due-vehicle calculation on every
# call, with @request_cached only deduping calls *within* one request --
# two separate dashboard loads a few seconds apart got no benefit at
# all. A short TTL here, one layer above the due-calc service (whose own
# docstring says it must not be cached across requests -- see
# app/core/ttl_cache.py's module docstring for why this boundary is kept
# intact), mirrors the already-accepted precedent in
# app/modules/api/dashboard.py's _shared_due_rows().
_WIDGET_CACHE_TTL = 12


def _scope_key(self, user=None, branch_id=None, company_id=None):
    return (getattr(user, "id", None), branch_id, company_id)

# A fixed, deliberately small palette shared by every chart so status
# meanings stay visually consistent across the dashboard and the
# Analytics page (e.g. "ACTIVE" is always the same green everywhere).
COLORS = {
    "ACTIVE": "#2E9CA8", "IN_REPAIR": "#E8A33D", "INACTIVE": "#8592A3",
    "DISPOSED": "#B0392D",
    "OVERDUE": "#C0392B", "DUE": "#E8A33D", "DUE_SOON": "#E8A33D",
    "UPCOMING": "#1C7293", "GOOD": "#2E9CA8",
    "PM": "#065A82", "CORRECTIVE": "#E8A33D", "OPERATIONAL": "#6B7F8F",
    "PALETTE": ["#065A82", "#1C7293", "#2E9CA8", "#E8A33D", "#B0392D",
               "#6B7F8F", "#8592A3", "#3E7CB1"],
}


class DashboardAnalyticsService:

    def _visible_branch_ids(self, user):
        """None means unrestricted (skip the filter entirely, for
        efficiency); otherwise a list of branch ids to filter to.

        UserOrgScopeService has no bulk "list the branches this user can
        see" method -- only a per-branch covers() check, matching how
        org-scoping is already applied elsewhere (the due-vehicle lists
        filter their materialised Python results row by row). For a
        SQL-aggregated chart that isn't practical, so the branch-id set
        is resolved ONCE here from the user's own scope rows, then used
        as a single WHERE branch_id IN (...) -- covers() itself is not
        called per chart row.
        """
        if user is None:
            return None
        from app.modules.user_management.org_scope_service import (
            UserOrgScopeService, VehicleScope)

        # 2026-12-09: Company access, not Branch alone. A VehicleScope is
        # still a list of branch ids (so Branch.id.in_(visible) keeps
        # working for the branch drill-down) that also carries the
        # Company rows -- filter vehicles with _vehicle_filter(), which
        # covers both. Before, a Company / Region / Area scope "failed
        # open" here and the dashboard showed every company.
        svc = UserOrgScopeService()
        company_ids = svc.allowed_company_ids(user.id)
        if company_ids is None:
            return None
        return VehicleScope(svc.allowed_branch_ids(user.id) or [],
                            company_ids)

    def _scoped_branch_ids(self, user, branch_id=None):
        """The user's visible scope, optionally narrowed to one branch.

        `branch_id` may only ever NARROW the org scope, never widen it:
        a branch the user cannot see narrows to an empty scope, which
        filters everything out.
        """
        from app.modules.user_management.org_scope_service import (
            VehicleScope)
        visible = self._visible_branch_ids(user)
        if branch_id is None:
            return visible
        if visible is None:          # unrestricted user
            return VehicleScope([branch_id])
        from app.modules.master_data.org.models import Branch
        branch = db.session.get(Branch, branch_id)
        inside = branch_id in visible or (
            branch is not None and branch.company_id in visible.company_ids)
        return VehicleScope([branch_id]) if inside else VehicleScope()

    @staticmethod
    def _vehicle_filter(scope):
        """SQL on Vehicle for a dashboard scope (branch ids + Company
        rows), or a plain branch-id list from an older caller."""
        from app.modules.master_data.vehicle.models import Vehicle
        if hasattr(scope, "vehicle_clause"):
            return scope.vehicle_clause()
        return Vehicle.branch_id.in_(list(scope))

    @request_cached("chart_fleet_by_status")
    def fleet_by_status(self, user=None, branch_id=None,
                        company_id=None) -> dict:
        from app.modules.master_data.vehicle.models import Vehicle
        q = (db.session.query(Vehicle.status, func.count(Vehicle.id))
            .filter(Vehicle.is_active.is_(True))
            .group_by(Vehicle.status))
        branch_ids = self._scoped_branch_ids(user, branch_id)
        if branch_ids is not None:
            q = q.filter(self._vehicle_filter(branch_ids))
        if company_id:
            # Stage 3C: narrow by EFFECTIVE Company, the same shared
            # predicate the KPI counts use, so the chart and the tile
            # above it can never disagree.
            from app.core.company_resolution import company_filter
            q = q.filter(company_filter(Vehicle, company_id))
        rows = q.all()
        labels = [r[0] for r in rows]
        return {
            "labels": labels,
            "data": [r[1] for r in rows],
            "colors": [COLORS.get(l, COLORS["PALETTE"][i % 8])
                      for i, l in enumerate(labels)],
        }

    @request_cached("chart_fleet_by_branch")
    def fleet_by_branch(self, user=None) -> dict:
        from app.modules.master_data.vehicle.models import Vehicle
        from app.modules.master_data.org.models import Branch
        # Active, non-disposed -- matches what "Fleet" means everywhere
        # else on the dashboard (the KPI card excludes disposed too).
        q = (db.session.query(Branch.name, func.count(Vehicle.id))
            .join(Vehicle, Vehicle.branch_id == Branch.id)
            .filter(Vehicle.is_active.is_(True),
                   Vehicle.status != "DISPOSED")
            .group_by(Branch.name)
            .order_by(func.count(Vehicle.id).desc()))
        branch_ids = self._visible_branch_ids(user)
        if branch_ids is not None:
            q = q.filter(self._vehicle_filter(branch_ids))
        rows = q.all()
        return {
            "labels": [r[0] for r in rows],
            "data": [r[1] for r in rows],
            "colors": [COLORS["PALETTE"][i % 8] for i in range(len(rows))],
        }

    @request_cached("chart_maintenance_cost_trend")
    def maintenance_cost_trend(self, months: int = 6, user=None) -> dict:
        """Actual cost of COMPLETED maintenance orders, summed per
        calendar month, for the last `months` months including the
        current one."""
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder)

        today = date.today()
        month_keys = []
        y, m = today.year, today.month
        for _ in range(months):
            month_keys.append((y, m))
            m -= 1
            if m == 0:
                m, y = 12, y - 1
        month_keys.reverse()
        earliest_year, earliest_month = month_keys[0]
        start = date(earliest_year, earliest_month, 1)

        q = (db.session.query(
                extract("year", MaintenanceOrder.completed_date),
                extract("month", MaintenanceOrder.completed_date),
                func.coalesce(func.sum(MaintenanceOrder.actual_cost), 0))
            .filter(MaintenanceOrder.status == "COMPLETED",
                   MaintenanceOrder.completed_date >= start)
            .group_by(
                extract("year", MaintenanceOrder.completed_date),
                extract("month", MaintenanceOrder.completed_date)))
        branch_ids = self._visible_branch_ids(user)
        if branch_ids is not None:
            from app.modules.master_data.vehicle.models import Vehicle
            q = (q.join(Vehicle, Vehicle.id == MaintenanceOrder.vehicle_id)
                .filter(self._vehicle_filter(branch_ids)))
        totals = {(int(yr), int(mo)): float(total) for yr, mo, total in q.all()}

        labels = [date(yr, mo, 1).strftime("%b %Y") for yr, mo in month_keys]
        data = [round(totals.get((yr, mo), 0), 2) for yr, mo in month_keys]
        return {"labels": labels, "data": data}

    def maintenance_cost_trend_grouped(self, months: int = 6, user=None,
                                      group_by: str = "BRANCH",
                                      branch_id=None,
                                      company_id=None) -> dict:
        """Maintenance cost per month, split into one series per branch
        -- or per department when drilling into a single Company.

        Deliberately a SEPARATE method from maintenance_cost_trend()
        rather than a parameter on it: that one returns a single series
        and is consumed by an existing chart. Widening its return shape
        would have meant changing every caller, and a mistake there
        would break a working chart to add a new one.

        group_by:
          BRANCH      -- one line per branch (the overview). Kept for
                        callers other than the Dashboard chart, which no
                        longer offers it as a selection (2026-11-05).
          COMPANY     -- one line per effective Company (Michael,
                        2026-11-02: "the analysis Maintenance Cost Trend
                        by Branch that should be company"). Uses the
                        SAME effective-company rule as the rest of the
                        app (Vehicle.company_id, else its Branch's), so
                        this chart can't disagree with the Company
                        picker or the KPI tiles about which Company a
                        vehicle belongs to. A vehicle whose branch is
                        not yet mapped to a Company (the normal state
                        mid-cutover) is bucketed into its own "Unmapped"
                        series rather than dropped, so the grand total
                        here always matches the BRANCH total.
          DEPARTMENT  -- one line per department, scoped to one Company
                        (2026-11-05, Michael: "...for the vehicle view
                        and edit must be remove should be company only
                        ... this branch still visib in the UI" -- Branch
                        was the last required anchor for this
                        breakdown; it is now Company). A Company can
                        span several branches, so this covers every
                        department under any of them via the same
                        effective-company rule COMPANY uses --
                        company_id is therefore required. Grouped by
                        Department.id (not code), so two departments
                        that happen to share a code across branches are
                        never merged.

        Cost is attributed through the VEHICLE's branch/department, the
        same chain the Cost Center uses -- so this chart and the cost
        centre on a Maintenance Order can never disagree about which
        department an expense belongs to.

        Months with no spend return 0 rather than being omitted, so
        every series has a value at every point and the lines stay
        aligned across the x-axis.
        """
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder)
        from app.modules.master_data.vehicle.models import Vehicle
        from app.modules.master_data.org.models import Branch, Department
        from app.core.company_resolution import company_filter

        today = date.today()
        month_keys = []
        y, m = today.year, today.month
        for _ in range(months):
            month_keys.append((y, m))
            m -= 1
            if m == 0:
                m, y = 12, y - 1
        month_keys.reverse()
        start = date(month_keys[0][0], month_keys[0][1], 1)

        group_by = (group_by or "BRANCH").upper()
        if group_by == "DEPARTMENT":
            if not company_id:
                # Refused rather than silently returning cross-company
                # departments merged together -- that would look like
                # real data and be wrong.
                return {"labels": [], "datasets": [], "group_by": "DEPARTMENT",
                       "error": "Select a company to break down by department."}
            group_col = Department.name
            group_id_col = Department.id
        elif group_by == "COMPANY":
            # The same "own company_id, else branch's" rule as
            # app.core.company_resolution.effective_company_id, expressed
            # as a SQL GROUP BY expression -- that function itself works
            # row-by-row in Python and isn't usable inside an aggregate
            # query, so this mirrors it rather than calling it.
            group_id_col = func.coalesce(Vehicle.company_id, Branch.company_id)
            group_col = None   # resolved to a label in Python, below
        else:
            group_col = Branch.name
            group_id_col = Branch.id

        select_cols = [group_id_col] + ([group_col] if group_col is not None else [])
        q = (db.session.query(
                *select_cols,
                extract("year", MaintenanceOrder.completed_date),
                extract("month", MaintenanceOrder.completed_date),
                func.coalesce(func.sum(MaintenanceOrder.actual_cost), 0))
            .join(Vehicle, Vehicle.id == MaintenanceOrder.vehicle_id)
            .filter(MaintenanceOrder.status == "COMPLETED",
                   MaintenanceOrder.completed_date >= start))

        if group_by == "DEPARTMENT":
            q = (q.join(Department, Department.id == Vehicle.department_id)
                .filter(company_filter(Vehicle, int(company_id))))
        else:
            # COMPANY also needs the Branch join, for its company_id
            # fallback above.
            q = q.join(Branch, Branch.id == Vehicle.branch_id)

        visible = self._visible_branch_ids(user)
        if visible is not None:
            q = q.filter(self._vehicle_filter(visible))

        q = q.group_by(*select_cols,
                      extract("year", MaintenanceOrder.completed_date),
                      extract("month", MaintenanceOrder.completed_date))

        totals = {}
        names = {}
        if group_by == "COMPANY":
            for gid, yr, mo, total in q.all():
                names[gid] = None  # resolved in bulk below
                totals[(gid, int(yr), int(mo))] = float(total)

            from app.modules.master_data.org.models import OrgCompany
            from app.core.company_resolution import company_label
            company_ids = [gid for gid in names if gid is not None]
            companies = {c.id: c for c in OrgCompany.query.filter(
                OrgCompany.id.in_(company_ids)).all()} if company_ids else {}
            for gid in names:
                names[gid] = (company_label(companies[gid])
                             if gid is not None and gid in companies
                             else "Unmapped")
        else:
            for gid, gname, yr, mo, total in q.all():
                names[gid] = gname
                totals[(gid, int(yr), int(mo))] = float(total)

        labels = [date(yr, mo, 1).strftime("%b %Y") for yr, mo in month_keys]
        # A distinct ordering for multi-series lines. The standard
        # PALETTE opens with two dark blues (#065A82, #1C7293) which are
        # fine as adjacent bars but nearly indistinguishable as two
        # overlapping trend lines -- confirmed visually before changing
        # it. This reorders for maximum separation between the FIRST few
        # series, which is what a branch comparison actually shows.
        palette = ["#065A82", "#B0392D", "#2E9CA8", "#E8A33D",
                  "#6B4E8F", "#3E7CB1", "#8592A3", "#1C7293"]
        datasets = []
        # Largest spender first, so the most significant line is the one
        # at the top of the legend rather than whichever id sorted first.
        ordered = sorted(
            names.items(),
            key=lambda kv: -sum(totals.get((kv[0], yr, mo), 0)
                               for yr, mo in month_keys))
        for i, (gid, gname) in enumerate(ordered):
            datasets.append({
                "label": gname,
                "data": [round(totals.get((gid, yr, mo), 0), 2)
                        for yr, mo in month_keys],
                "color": palette[i % len(palette)],
            })

        return {"labels": labels, "datasets": datasets,
               "group_by": group_by,
               "branch_id": int(branch_id) if branch_id else None,
               "company_id": int(company_id) if company_id else None}

    @ttl_cached(ttl_seconds=_WIDGET_CACHE_TTL, key_func=_scope_key)
    @request_cached("chart_pm_compliance")
    def pm_compliance(self, user=None, branch_id=None,
                      company_id=None) -> dict:
        """Reuses the SAME due-calculation the dashboard's due-list and
        KPI already use, so this chart can never disagree with them --
        the exact bug fixed earlier when the KPI and list used two
        different sources. GOOD is derived as (visible fleet) minus
        (vehicles appearing in the due list), since GOOD vehicles are
        deliberately never materialised by that service.

        company_id (2026-11-02): this panel ("Maintenance Management")
        was the one chart left out when Company narrowing was added to
        its sibling, registration_status -- same shape, same fix,
        mirrored line for line so the two panels can't drift apart
        again.
        """
        from app.core.maintenance.due_calculation_service import (
            PMDueCalculationService)
        from app.modules.master_data.vehicle.models import Vehicle

        due = PMDueCalculationService().get_all_due_vehicles(
            exclude_with_open_order=False)
        # Scope the due list to the SAME set the total below is counted
        # from. Filtering only the total lets a segment exceed the whole
        # it is drawn against, which renders as a donut slice larger than
        # the circle. Only applied when branch_id is given, so the
        # existing user-only path the Jinja dashboard uses is untouched.
        if branch_id is not None:
            due = [d for d in due if d["vehicle"].branch_id == branch_id]
        if company_id is not None:
            from app.core.company_resolution import (
                company_group_ids, effective_company_id)
            _co_ids = company_group_ids(company_id)
            due = [d for d in due
                   if effective_company_id(d["vehicle"]) in _co_ids]
        counts = {"OVERDUE": 0, "DUE_SOON": 0, "UPCOMING": 0}
        flagged_vehicle_ids = set()
        for d in due:
            status = d["status"]
            if status in counts:
                counts[status] += 1
            flagged_vehicle_ids.add(d["vehicle"].id)

        q = db.session.query(func.count(Vehicle.id)).filter(
            Vehicle.is_active.is_(True), Vehicle.status != "DISPOSED")
        branch_ids = self._scoped_branch_ids(user, branch_id)
        if branch_ids is not None:
            q = q.filter(self._vehicle_filter(branch_ids))
        if company_id:
            # Same reasoning as registration_status: the due list above
            # and this total must be scoped to the same set, or a
            # segment can exceed the whole it is drawn against.
            from app.core.company_resolution import company_filter
            q = q.filter(company_filter(Vehicle, company_id))
        total_fleet = q.scalar() or 0
        counts["GOOD"] = max(0, total_fleet - len(flagged_vehicle_ids))

        order = ["OVERDUE", "DUE_SOON", "UPCOMING", "GOOD"]
        display = {"OVERDUE": "Overdue", "DUE_SOON": "Due",
                  "UPCOMING": "Upcoming", "GOOD": "Good"}
        return {
            "labels": [display[k] for k in order],
            "data": [counts[k] for k in order],
            "colors": [COLORS[k] for k in order],
        }

    @request_cached("chart_mo_by_type")
    def maintenance_orders_by_type(self, user=None) -> dict:
        """Orders split by maintenance discipline, per the client's
        reporting specification.

        Classification comes from TransactionType.maintenance_class --
        DATA, not a hardcoded CASE. The requirement arrived as a 40-code
        SQL CASE, but 25 of those codes are just "every OPERATIONAL
        type", which order_category already answers, and putting the
        rest in a query would mean a newly added transaction type
        silently falls into Unclassified until someone edits SQL. As a
        column it is visible and editable in MO Transaction Types.

        Scope is limited by the DASHBOARD_MO_CHART_YEARS system
        parameter (default 1 = current year only), so this chart doesn't
        get slower and less meaningful every year the system runs. Set
        it to 0 for the whole history.

        CANCELLED orders are excluded -- they represent work that never
        happened and would overstate every bucket.
        """
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder, TransactionType, MAINTENANCE_CLASS_LABELS)
        from app.modules.system_admin.services.system_parameter_service import (
            SystemParameterService)

        label_of = MAINTENANCE_CLASS_LABELS

        bucket = case(
            # An OPERATIONAL order is operational regardless of anything
            # else -- this single test replaces 25 hardcoded codes.
            (MaintenanceOrder.order_category == "OPERATIONAL", "OPERATIONAL"),
            (TransactionType.maintenance_class.isnot(None),
             TransactionType.maintenance_class),
            # No transaction type recorded (the older PM orders, which
            # predate transaction types) is preventive by definition.
            (MaintenanceOrder.transaction_type_id.is_(None), "PREVENTIVE"),
            else_="UNCLASSIFIED")

        q = (db.session.query(bucket, func.count(MaintenanceOrder.id))
            .outerjoin(TransactionType,
                      TransactionType.id == MaintenanceOrder.transaction_type_id)
            .filter(MaintenanceOrder.status != "CANCELLED")
            .group_by(bucket))

        years = SystemParameterService().get("DASHBOARD_MO_CHART_YEARS", 1)
        try:
            years = int(years)
        except (TypeError, ValueError):
            years = 1
        if years > 0:
            first_year = date.today().year - (years - 1)
            q = q.filter(
                extract("year", MaintenanceOrder.scheduled_date) >= first_year)

        branch_ids = self._visible_branch_ids(user)
        if branch_ids is not None:
            from app.modules.master_data.vehicle.models import Vehicle
            q = (q.join(Vehicle, Vehicle.id == MaintenanceOrder.vehicle_id)
                .filter(self._vehicle_filter(branch_ids)))

        rows = [r for r in q.all() if r[1] > 0]
        rows.sort(key=lambda r: r[1], reverse=True)
        return {
            "labels": [label_of.get(r[0], "Unclassified") for r in rows],
            "data": [r[1] for r in rows],
            "colors": [COLORS["PALETTE"][i % 8] for i in range(len(rows))],
            "years": years,
        }

    # Each chart's data, keyed by the name the front end asks for.
    # Values are the bound method, not the result -- so a caller wanting
    # one chart pays for one chart.
    def _chart_builders(self, user=None, branch_id=None, company_id=None):
        """branch_id is threaded only into the charts that support it.

        fleet_by_branch is deliberately excluded: it exists to COMPARE
        branches, so narrowing it to one would leave a chart with a
        single bar and no meaning. The cost-trend and MO-by-type charts
        do not take it yet -- they are not on the Phase 1 dashboard, and
        adding a parameter they silently ignore would be worse than not
        offering it.
        """
        return {
            "fleet_by_status": lambda: self.fleet_by_status(
                user=user, branch_id=branch_id, company_id=company_id),
            "fleet_by_branch": lambda: self.fleet_by_branch(user=user),
            "maintenance_cost_trend": lambda: self.maintenance_cost_trend(user=user),
            "pm_compliance": lambda: self.pm_compliance(
                user=user, branch_id=branch_id, company_id=company_id),
            "mo_by_type": lambda: self.maintenance_orders_by_type(user=user),
            "registration_status": lambda: self.registration_status(
                user=user, branch_id=branch_id, company_id=company_id),
        }

    def all_charts(self, user=None, only=None, branch_id=None,
                   company_id=None) -> dict:
        """Chart payloads. `only` limits it to the named charts.

        Why this matters: these six have wildly different costs.
        registration_status and mo_by_type are simple aggregates
        (milliseconds); pm_compliance runs the full fleet-wide PM due
        calculation, evaluating every vehicle against every applicable
        schedule.

        Returned as one combined payload, the cheap charts could not
        render until the most expensive one had finished -- so
        "Vehicle Registration Status" and "Maintenance Management",
        which are individually among the fastest, appeared to take as
        long as the slowest thing on the page. Letting the front end
        request charts individually means each one appears as soon as
        its OWN data is ready.
        """
        builders = self._chart_builders(user=user, branch_id=branch_id,
                                        company_id=company_id)
        if only:
            wanted = [k for k in only if k in builders]
        else:
            wanted = list(builders)
        return {k: builders[k]() for k in wanted}

    @request_cached("chart_approval_workflow")
    def approval_workflow_counts(self, user=None, branch_id=None,
                                 company_id=None) -> dict:
        """Live counts for the Approval Workflow timeline, optionally
        scoped to one branch.

        Real counts from ApprovalInstance / MaintenanceOrder status, not
        illustrative numbers -- this sits on an executive dashboard where
        a wrong figure would be read as fact.

        branch_id was previously not accepted at all, while every
        sibling KPI on the same dashboard already took it (see
        DashboardService.approvals_pending_count) -- so this panel kept
        showing every branch's figures regardless of the header's branch
        selector. MaintenanceOrder carries no branch_id of its own, so
        it's scoped through its vehicle, the same join every other
        MO-based dashboard count already uses; ApprovalInstance carries
        its own branch_id directly (set by the submitting module), so
        it's filtered on that column instead.
        """
        from app.core.approval.models import ApprovalInstance
        from app.modules.master_data.vehicle.models import Vehicle
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder)

        from app.core.company_resolution import company_filter

        def _mo_count(**filters):
            q = db.session.query(func.count(MaintenanceOrder.id)).filter_by(**filters)
            # An MO carries no branch/company of its own, so both axes
            # are scoped through its vehicle -- the same join every
            # other MO-based dashboard count already uses.
            if branch_id is not None or company_id is not None:
                q = q.join(Vehicle, MaintenanceOrder.vehicle_id == Vehicle.id)
            if branch_id is not None:
                q = q.filter(Vehicle.branch_id == branch_id)
            if company_id is not None:
                q = q.filter(company_filter(Vehicle, company_id))
            return q.scalar() or 0

        def _instance_count(**filters):
            if branch_id is not None:
                filters = {**filters, "branch_id": branch_id}
            if company_id is not None:
                # The snapshot taken at submission (D7). An instance
                # raised before that column existed carries None and is
                # correctly outside a Company-filtered view.
                filters = {**filters, "company_id": company_id}
            return db.session.query(func.count(ApprovalInstance.id)).filter_by(
                **filters).scalar() or 0

        return {
            "draft": _mo_count(status="DRAFT"),
            "submitted": _instance_count(status="PENDING"),
            "for_approval": _instance_count(status="PENDING"),
            "approved": _instance_count(status="APPROVED"),
            "completed": _mo_count(status="COMPLETED"),
        }

    @request_cached("kpi_trends")
    def kpi_trends(self, user=None) -> dict:
        """Month-over-month change for the KPI cards.

        Computed from each model's created_at against the same day last
        month. Where a meaningful comparison cannot be made (no history
        yet, or a prior count of zero, which would make any percentage
        meaningless) the key is simply ABSENT and the card renders
        without a trend row -- deliberately, rather than showing a
        placeholder or a fabricated figure that a client would read as
        real.
        """
        from datetime import date, timedelta
        from app.modules.master_data.vehicle.models import Vehicle
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder)

        cutoff = date.today() - timedelta(days=30)
        trends = {}

        def _trend(key, model, **filters):
            q = db.session.query(func.count(model.id))
            if filters:
                q = q.filter_by(**filters)
            now = q.scalar() or 0
            before = (q.filter(model.created_at < cutoff).scalar() or 0)
            delta = now - before
            if before > 0:
                change = delta / before * 100
                trends[key] = {
                    "pct": round(abs(change), 1),
                    "dir": "up" if change > 0 else
                           ("down" if change < 0 else "flat")}
            elif delta > 0:
                # No baseline: a month ago there were none of these, so a
                # percentage is undefined -- 0 to 156 is not "+100%", and
                # printing one would be inventing a statistic. This is
                # the normal state right after a migration, when the
                # whole fleet was imported on a single day.
                #
                # The ABSOLUTE change is real and measurable, so show
                # that instead of leaving the tile bare.
                trends[key] = {"delta": delta, "dir": "up"}

        def _spark(key, model, **filters):
            """A 6-point monthly series of the running total, for the
            card's sparkline. Real cumulative counts from created_at --
            the same source as the percentage above it, so the line and
            the number can never tell different stories.

            Omitted entirely (like the trend) when there is no history
            to draw: a flat line invented from a single data point would
            imply stability that hasn't been measured."""
            series, base = [], db.session.query(func.count(model.id))
            if filters:
                base = base.filter_by(**filters)
            for months_ago in range(5, -1, -1):
                edge = date.today() - timedelta(days=30 * months_ago)
                series.append(base.filter(model.created_at < edge).scalar() or 0)
            series[-1] = base.scalar() or 0   # today, not 'before today'
            if len(set(series)) <= 1:
                return                        # nothing to show
            trends.setdefault(key, {})["spark"] = series

        _trend("FLEET", Vehicle, is_active=True)
        _trend("MAINTENANCE", MaintenanceOrder)
        _spark("FLEET", Vehicle, is_active=True)
        _spark("MAINTENANCE", MaintenanceOrder)
        return trends

    @ttl_cached(ttl_seconds=_WIDGET_CACHE_TTL, key_func=_scope_key)
    @request_cached("chart_registration_status")
    def registration_status(self, user=None, branch_id=None,
                            company_id=None) -> dict:
        """Registration health of the whole fleet, as the mockup's
        'Vehicle Registration Status' donut: Active / Expiring Soon /
        For Renewal, with counts and percentages.

        Replaces an unbounded table on the dashboard. With ~100 vehicles
        overdue after a migration, that table pushed everything below it
        off the screen; a fleet manager needs the SHAPE here and the
        detail on the report.

        Uses the SAME RegistrationDueCalculationService the due list and
        the Registrations KPI already use, so this panel cannot disagree
        with either.
        """
        from app.modules.registration_config.service import (
            RegistrationDueCalculationService)
        from app.modules.master_data.vehicle.models import Vehicle

        due = RegistrationDueCalculationService().get_all_due_vehicles(
            exclude_with_open_order=False)
        # See pm_compliance: the due list and the total must be scoped to
        # the same set, or "For Renewal" can exceed the fleet it is drawn
        # against.
        if branch_id is not None:
            due = [d for d in due if d["vehicle"].branch_id == branch_id]
        if company_id is not None:
            from app.core.company_resolution import (
                company_group_ids, effective_company_id)
            _co_ids = company_group_ids(company_id)
            due = [d for d in due
                   if effective_company_id(d["vehicle"]) in _co_ids]
        overdue = sum(1 for d in due if d["status"] == "OVERDUE")
        soon = sum(1 for d in due if d["status"] == "DUE_SOON")
        flagged = {d["vehicle"].id for d in due}

        q = db.session.query(func.count(Vehicle.id)).filter(
            Vehicle.is_active.is_(True), Vehicle.status != "DISPOSED")
        branch_ids = self._scoped_branch_ids(user, branch_id)
        if branch_ids is not None:
            q = q.filter(self._vehicle_filter(branch_ids))
        if company_id:
            # The due list above and this total MUST be scoped to the
            # same set, or "For Renewal" can exceed the fleet it is
            # drawn against -- the donut would show more overdue
            # vehicles than vehicles.
            from app.core.company_resolution import company_filter
            q = q.filter(company_filter(Vehicle, company_id))
        total = q.scalar() or 0
        active = max(0, total - len(flagged))

        rows = [("Active", active, COLORS["ACTIVE"]),
               ("Expiring Soon", soon, COLORS["DUE"]),
               ("For Renewal", overdue, COLORS["OVERDUE"])]
        return {
            "labels": [r[0] for r in rows],
            "data": [r[1] for r in rows],
            "colors": [r[2] for r in rows],
            "total": total,
            # Percentages computed server-side so the donut, the legend
            # and any export all quote the same rounded figure.
            "pct": [round(r[1] / total * 100, 1) if total else 0.0
                   for r in rows],
        }
