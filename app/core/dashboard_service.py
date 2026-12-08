"""Computes the KPI numbers behind the 6 dashboard widget cards (FLEET,
MAINTENANCE, APPROVALS, REGISTRATIONS, TIRES, BATTERIES). Every count is
org-scope aware — reuses the same list(user=...) filtering already built
into each master-data/transaction service, so a Manila-scoped user's Fleet
count reflects Manila's fleet, not the whole company."""
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.master_data.tire.service import TireService
from app.modules.master_data.battery.service import BatteryService
from app.core.approval.task_service import ApprovalTaskService
from app.core.ttl_cache import ttl_cached

# 2026-11-09 performance audit: unlike the chart widgets in
# dashboard_analytics_service.py, this count has no @request_cached at
# all, so it re-ran the full due-vehicle calculation on every single
# call -- including the two back-to-back calls dashboard_bootstrap()
# makes (this method, then its own separate due_reg block) within one
# request. The TTL cache below covers both the within-request and
# across-request cases in one place; see ttl_cache.py's module
# docstring for why this lives here and not inside the due-calc service
# itself.
_REGISTRATIONS_EXPIRING_TTL = 12


def _eff(vehicle):
    """A vehicle's effective Company, for covers() -- Company access
    (2026-12-09) as well as Branch."""
    from app.core.company_resolution import effective_company_id
    return effective_company_id(vehicle)


def _company_of(vehicle, mapped=None):
    """Effective Company of a vehicle: its own, else its branch's.

    The Python-side twin of company_resolution.company_filter, for the
    counts that filter in Python because their source is a calculation
    service rather than a query.
    """
    from app.core.company_resolution import effective_company_id
    return effective_company_id(vehicle)


def _company_ids(company_id):
    """Every Region/Area row of the company the filter names -- the
    dashboard lists each company once, so one choice covers them all."""
    from app.core.company_resolution import company_group_ids
    return company_group_ids(company_id)


class DashboardService:
    """Every method takes an optional `branch_id` so a caller can narrow
    to a single branch WITHOUT bypassing org-scoping: `user` is still
    applied, and `branch_id` only ever narrows further. A user who
    cannot see a branch therefore gets an empty result rather than that
    branch's data, even if they pass its id directly. The API layer
    additionally rejects unknown ids outright -- see
    app/modules/api/dashboard.py -- so a mistyped filter surfaces as an
    error rather than as silently company-wide figures.

    Defaults are None throughout, so the Jinja dashboard's existing
    calls are unchanged.
    """

    def fleet_count(self, user=None, branch_id=None, company_id=None) -> int:
        # 2026-11-09 performance audit: was len(VehicleService().list(...)),
        # which loads and org-scope-filters EVERY visible vehicle just to
        # count them -- measured at 130-220ms against a 5,000-vehicle
        # fleet, every time this KPI tile is drawn. list_page() already
        # does the same filtering (including Stage 3C's effective-
        # Company narrowing) as a SQL COUNT; page_size=1 asks for the
        # smallest page so at most one row is ever hydrated.
        _, total = VehicleService().list_page(
            user=user, branch_id=branch_id, company_id=company_id,
            page=1, page_size=1)
        return total

    def tire_stock_count(self, user=None, branch_id=None,
                         company_id=None) -> int:
        # Same fix as fleet_count() above. include_inactive=False matches
        # the previous TireService().list()'s own default exactly --
        # list_page() defaults to True, so it must be passed explicitly.
        _, total = TireService().list_page(
            include_inactive=False, status="IN_STOCK", user=user,
            branch_id=branch_id, company_id=company_id, page=1, page_size=1)
        return total

    def battery_stock_count(self, user=None, branch_id=None,
                            company_id=None) -> int:
        _, total = BatteryService().list_page(
            include_inactive=False, status="IN_STOCK", user=user,
            branch_id=branch_id, company_id=company_id, page=1, page_size=1)
        return total

    def maintenance_due_count(self, user=None, branch_id=None,
                              company_id=None) -> int:
        from app.core.maintenance.due_calculation_service import (
            PMDueCalculationService)
        due = PMDueCalculationService().get_all_due_vehicles()
        if branch_id is not None:
            due = [d for d in due if d["vehicle"].branch_id == branch_id]
        if company_id is not None:
            _co_ids = _company_ids(company_id)
            due = [d for d in due
                   if _company_of(d["vehicle"]) in _co_ids]
        if user is None:
            return len(due)
        from app.modules.user_management.org_scope_service import (
            UserOrgScopeService)
        scope_svc = UserOrgScopeService()
        return len([d for d in due
                   if scope_svc.covers(user.id, branch_id=d["vehicle"].branch_id,
                                      company_id=_eff(d["vehicle"]))])

    def recent_vehicles(self, user=None, limit: int = 10) -> list:
        """Return the most recent org-scoped vehicles for the Vehicle List
        dashboard widget. Reuses VehicleService.list so org-scope filtering
        is identical to the master-data list page."""
        vehicles = VehicleService().list(include_inactive=False, user=user)
        vehicles = sorted(vehicles, key=lambda v: v.id, reverse=True)
        return vehicles[:limit]

    def approvals_pending_count(self, user, branch_id=None,
                                company_id=None) -> int:
        """Tasks awaiting this user's decision, optionally scoped to one
        branch.

        branch_id was previously not accepted at all, while every other
        count on the same dashboard summary already took it -- so the
        approvals tile reported every branch regardless of the header's
        branch selector, and disagreed with the worklist beneath it.
        Same class of count/list disagreement already fixed once for
        registrations; see registrations_expiring_count below.
        """
        if user is None:
            return 0
        tasks = ApprovalTaskService().list_for_user(user)
        if branch_id is not None:
            tasks = [t for t in tasks if t.branch_id == branch_id]
        if company_id is not None:
            # company_id is the snapshot taken at submission (D7); a
            # task raised before that column existed carries None and is
            # correctly excluded from a Company-filtered view.
            _co_ids = _company_ids(company_id)
            tasks = [t for t in tasks
                     if getattr(t, "company_id", None) in _co_ids]
        return len(tasks)

    @ttl_cached(
        ttl_seconds=_REGISTRATIONS_EXPIRING_TTL,
        key_func=lambda self, user=None, days_ahead=30, branch_id=None,
        company_id=None: (getattr(user, "id", None), days_ahead,
                          branch_id, company_id))
    def registrations_expiring_count(self, user=None, days_ahead: int = 30,
                                     branch_id=None,
                                     company_id=None) -> int:
        """Count of vehicles needing registration attention.

        Deliberately uses the SAME RegistrationDueCalculationService that
        builds the "Vehicles Due for Registration Renewal" list directly
        below it on the dashboard. It previously called a separate
        get_expiring_registrations(days_ahead=...) lookup, which only
        looked FORWARD -- so an already-expired registration appeared in
        the list but not in the count, and the card read 0 while the list
        underneath it showed 1. One source means the two can no longer
        disagree.
        """
        from app.modules.registration_config.service import (
            RegistrationDueCalculationService)
        due = RegistrationDueCalculationService().get_all_due_vehicles()
        if branch_id is not None:
            due = [d for d in due if d["vehicle"].branch_id == branch_id]
        if company_id is not None:
            _co_ids = _company_ids(company_id)
            due = [d for d in due
                   if _company_of(d["vehicle"]) in _co_ids]
        if user is None:
            return len(due)
        from app.modules.user_management.org_scope_service import (
            UserOrgScopeService)
        scope_svc = UserOrgScopeService()
        return len([r for r in due
                   if scope_svc.covers(user.id,
                                      branch_id=r["vehicle"].branch_id,
                                      company_id=_eff(r["vehicle"]))])
