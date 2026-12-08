"""Organizational-scope assignment and coverage checks for approval
eligibility — the core of F1 (org-scoped approval resolution). A Role
alone (e.g. "Fleet Manager") is never sufficient to determine an approver;
the acting user's scope must also cover the transaction's branch/business
unit, unless they hold COMPANY/GLOBAL scope."""
from app.extensions import db
from app.modules.user_management.models import UserOrgScope

VALID_SCOPE_TYPES = {"BRANCH", "BUSINESS_UNIT", "COMPANY", "GLOBAL",
                     "ORG_COMPANY", "ORG_REGION", "ORG_AREA_DISTRICT",
                     "ORG_COMPANY_ALL"}

# ORG_COMPANY_ALL (2026-12-09): a WHOLE company -- every Region / Area row
# of it, the same unit as the dashboard's Company filter. Set from the
# user form's Company field; company_id holds any row of the company.
# ORG_COMPANY stays one row (one location) for the Access screen.
WHOLE_COMPANY = "ORG_COMPANY_ALL"

# Stage 3B: these three are the real per-company scopes, kept deliberately
# separate from the legacy "COMPANY" value (which means unrestricted, same
# as GLOBAL -- see UserOrgScope's docstring). Covering any of these means
# the scope narrows the user to one Company/Region/Area-District rather
# than opening everything up.
ORG_SCOPE_TYPES = {"ORG_COMPANY", "ORG_REGION", "ORG_AREA_DISTRICT"}


class InvalidScopeError(Exception):
    pass


class UserOrgScopeService:
    def assign(self, user_id: int, *, scope_type: str, branch_id: int = None,
               business_unit_id: int = None, company_id: int = None,
               region_id: int = None, area_district_id: int = None
               ) -> UserOrgScope:
        if scope_type not in VALID_SCOPE_TYPES:
            raise InvalidScopeError(
                f"'{scope_type}' is not a valid scope type. Must be one "
                f"of: {', '.join(sorted(VALID_SCOPE_TYPES))}.")
        if scope_type == "BRANCH" and not branch_id:
            raise InvalidScopeError("BRANCH scope requires a branch_id.")
        if scope_type == "BUSINESS_UNIT" and not business_unit_id:
            raise InvalidScopeError(
                "BUSINESS_UNIT scope requires a business_unit_id.")
        if scope_type in ("ORG_COMPANY", WHOLE_COMPANY) and not company_id:
            raise InvalidScopeError(
                "ORG_COMPANY scope requires a company_id.")
        if scope_type == "ORG_REGION" and not region_id:
            raise InvalidScopeError(
                "ORG_REGION scope requires a region_id.")
        if scope_type == "ORG_AREA_DISTRICT" and not area_district_id:
            raise InvalidScopeError(
                "ORG_AREA_DISTRICT scope requires an area_district_id.")

        # The referenced row must exist: a scope pointing at nothing
        # would restrict the user to an empty set without saying why.
        from app.modules.master_data.org.models import (
            AreaDistrict, Branch, OrgCompany, Region)
        for kind, model, value in (
                ("BRANCH", Branch, branch_id),
                ("ORG_COMPANY", OrgCompany, company_id),
                (WHOLE_COMPANY, OrgCompany, company_id),
                ("ORG_REGION", Region, region_id),
                ("ORG_AREA_DISTRICT", AreaDistrict, area_district_id)):
            if scope_type == kind and db.session.get(model, value) is None:
                raise InvalidScopeError(
                    f"{kind} scope refers to a record that does not "
                    f"exist (id {value}).")

        scope = UserOrgScope(
            user_id=user_id, scope_type=scope_type,
            branch_id=branch_id if scope_type == "BRANCH" else None,
            business_unit_id=business_unit_id
            if scope_type == "BUSINESS_UNIT" else None,
            company_id=company_id
            if scope_type in ("ORG_COMPANY", WHOLE_COMPANY) else None,
            region_id=region_id if scope_type == "ORG_REGION" else None,
            area_district_id=area_district_id
            if scope_type == "ORG_AREA_DISTRICT" else None)
        db.session.add(scope)
        db.session.commit()
        # A request that GRANTS a scope and then re-reads it must not
        # see the answer it cached moments earlier.
        self.invalidate_cache()
        return scope

    def list_for_user(self, user_id: int, include_inactive: bool = False) -> list:
        """A user's org scopes, memoised for the life of the request.

        covers() calls this on EVERY invocation, and covers() is called
        once per row when filtering a list by org scope. Measured on the
        dashboard at 5,000 vehicles: 6,589 identical queries returning
        the same handful of rows -- 99% of every query the dashboard
        issued, and about two seconds of it.

        Stored on `flask.g` AND cleared by a teardown_request hook
        registered in the app factory.

        Both halves are required, and the second is easy to miss:
        flask.g is scoped to the APP context, not the request. Under a
        long-lived app context -- a Celery worker, or a test that pushes
        one around several requests -- g survives from one request to
        the next, so a scope revoked between them would still read as
        granted. A test caught exactly that. The teardown hook is what
        makes the lifetime actually per-request.

        Outside a request context (CLI, Celery task bodies) it falls
        straight through to the query rather than caching at all.

        include_inactive is part of the key: the two answers differ, and
        sharing one slot would let a maintenance screen asking for
        inactive rows poison the security check that must not see them.
        """
        def _query():
            q = UserOrgScope.query.filter_by(user_id=user_id)
            if not include_inactive:
                q = q.filter_by(is_active=True)
            return q.all()

        try:
            from flask import g, has_request_context
            if not has_request_context():
                return _query()
        except Exception:
            return _query()

        cache = getattr(g, "_fms_org_scopes", None)
        if cache is None:
            cache = {}
            g._fms_org_scopes = cache
        key = (user_id, include_inactive)
        if key not in cache:
            cache[key] = _query()
        return cache[key]

    @staticmethod
    def invalidate_cache():
        """Drop the per-request memo.

        Called after a scope is added or removed so a request that
        CHANGES scopes and then re-reads them does not see the stale
        answer it cached moments earlier.
        """
        try:
            from flask import g, has_request_context
            if has_request_context() and hasattr(g, "_fms_org_scopes"):
                del g._fms_org_scopes
        except Exception:
            pass

    def remove(self, scope_id: int) -> None:
        scope = db.session.get(UserOrgScope, scope_id)
        if scope:
            scope.is_active = False
            db.session.commit()
            self.invalidate_cache()

    def allowed_branch_ids(self, user_id: int):
        """The branch ids a user's own scope restricts them to, for a
        plain "scope this query by branch" join -- the same rule every
        module that does this (Vehicle.list(), the dashboards, Data
        Quality) already applies inline, pulled out once so a module
        that has NOT been scoped yet (Fuel, at the time this was
        added) can reuse it rather than re-deriving it.

        Returns None when the user is UNRESTRICTED -- no scope rows at
        all (not yet opted into org-scoping, same backward-compatible
        default as covers()), or a GLOBAL/COMPANY scope -- meaning
        "don't filter". Returns a (possibly empty) list of branch ids
        otherwise; an empty list means "no branch this user can see",
        not "unrestricted".
        """
        scopes = self.list_for_user(user_id)
        if not scopes:
            return None
        if any(sc.scope_type in ("GLOBAL", "COMPANY") for sc in scopes):
            return None
        return [sc.branch_id for sc in scopes
               if sc.scope_type == "BRANCH" and sc.branch_id is not None]

    def allowed_company_ids(self, user_id: int):
        """The Company ROWS a user's scope reaches, or None when the user
        is unrestricted (no scope rows, or GLOBAL / legacy COMPANY).

        Company-level access (client decision 2026-12-08, UAT gap review
        G4): every Branch is linked to one Company row, and a BRANCH
        scope reaches that Company -- so a branch-scoped user also sees
        the Company's records that carry no Branch at all (every vehicle
        enrolled since 2026-10-30), and nobody has to be reassigned.
        ORG_COMPANY gives its own row; ORG_REGION / ORG_AREA_DISTRICT
        every row filed under them.

        Exact rows, never the whole-company group: an access boundary
        must not widen to the company's other Regions/Areas (see
        exact_company_filter).
        """
        from app.core.company_resolution import (
            companies_in_scope, company_group_ids)
        from app.modules.master_data.org.models import Branch
        scopes = self.list_for_user(user_id)
        if not scopes:
            return None
        if any(sc.scope_type in ("GLOBAL", "COMPANY") for sc in scopes):
            return None
        ids = set()
        branch_ids = [sc.branch_id for sc in scopes
                      if sc.scope_type == "BRANCH" and sc.branch_id]
        if branch_ids:
            ids.update(cid for (cid,) in db.session.query(Branch.company_id)
                       .filter(Branch.id.in_(branch_ids),
                               Branch.company_id.isnot(None)).all())
        for sc in scopes:
            if sc.scope_type == "ORG_COMPANY" and sc.company_id:
                ids.add(sc.company_id)
            elif sc.scope_type == WHOLE_COMPANY and sc.company_id:
                ids.update(company_group_ids(sc.company_id))
            elif sc.scope_type in ("ORG_REGION", "ORG_AREA_DISTRICT"):
                ids.update(companies_in_scope(sc))
        return ids

    # ── the user form's Company field (2026-12-09) ──────────────────────

    def company_access_ids(self, user) -> list:
        """The companies the user form shows as picked: one id per
        company (its lowest row id, as the dashboard list sends). A user
        still carrying only the legacy User.branch_id is shown that
        Branch's company, so saving the form moves them across."""
        from app.core.company_resolution import company_group_ids
        from app.modules.master_data.org.models import Branch
        picked = [sc.company_id for sc in self.list_for_user(user.id)
                  if sc.scope_type == WHOLE_COMPANY and sc.company_id]
        if not picked and getattr(user, "branch_id", None):
            branch = db.session.get(Branch, user.branch_id)
            if branch is not None and branch.company_id:
                picked = [branch.company_id]
        out = set()
        for cid in picked:
            group = company_group_ids(cid)
            out.add(min(group) if group else cid)
        return sorted(out)

    def set_company_access(self, user_id: int, company_ids) -> None:
        """Make the user's whole-company access exactly `company_ids`
        (any row of each company; two rows of one company are one).
        Empty = no company restriction from this field -- global, unless
        a Region / Area / location scope from the Access screen remains.
        Other scope types are left alone."""
        from app.core.company_resolution import company_group_ids
        from app.modules.master_data.org.models import OrgCompany
        wanted = {}
        for cid in company_ids or []:
            try:
                cid = int(cid)
            except (TypeError, ValueError):
                raise InvalidScopeError(f"Company id {cid!r} is not a number.")
            if db.session.get(OrgCompany, cid) is None:
                raise InvalidScopeError(
                    f"Company id {cid} does not exist.")
            group = company_group_ids(cid) or {cid}
            wanted[min(group)] = True
        for sc in list(self.list_for_user(user_id)):
            if sc.scope_type == WHOLE_COMPANY:
                db.session.delete(sc)
        for cid in sorted(wanted):
            db.session.add(UserOrgScope(user_id=user_id,
                                        scope_type=WHOLE_COMPANY,
                                        company_id=cid))
        db.session.commit()
        self.invalidate_cache()

    def allowed_company_options(self, user):
        """The Company FILTER options a user may be offered -- one per
        company, as on the dashboard (company_options). Every company for
        an unrestricted user; otherwise only companies the user's access
        reaches. The module lists and the dashboard both use this, so a
        filter never suggests data the user cannot see."""
        from app.core.company_resolution import company_options
        from app.modules.master_data.org.models import Branch, OrgCompany
        q = OrgCompany.query.filter_by(is_active=True)
        if user is not None:
            allowed = self.allowed_company_ids(user.id)
            if allowed is None and getattr(user, "branch_id", None):
                # Legacy: the single User.branch_id with no scope rows.
                branch = db.session.get(Branch, user.branch_id)
                own = getattr(branch, "company_id", None)
                allowed = {own} if own else set()
            if allowed is not None:
                q = q.filter(OrgCompany.id.in_(list(allowed) or [-1]))
        return company_options(q.order_by(OrgCompany.short_name).all())

    def vehicle_scope_clause(self, user_id: int):
        """SQL on Vehicle for "this user's scope reaches this vehicle",
        WITHOUT the created_by escape hatch -- for records reached
        THROUGH a vehicle (fuel, transactions). None = unrestricted.

        A vehicle is reached by its Branch being in a BRANCH scope, or
        its effective Company (own, else its Branch's) being one of
        allowed_company_ids()."""
        from sqlalchemy import or_
        from app.modules.master_data.vehicle.models import Vehicle
        company_ids = self.allowed_company_ids(user_id)
        if company_ids is None:
            return None
        branch_ids = self.allowed_branch_ids(user_id) or []
        return _vehicle_reach_clause(Vehicle, branch_ids, company_ids)

    def sql_visibility_clause(self, user_id: int, model):
        """SQL equivalent of the `created_by == me OR covers(branch,
        company)` predicate that list() applies row-by-row in Python
        on every master-data module shaped like Vehicle: a single
        `branch_id` plus a single `company_id` column.

        Extracted from VehicleService.list_page(), which proved this
        translation (and carries its own parity test against the
        Python path) -- Tire, Battery and Driver share that exact
        shape, so this gives them the same fast, SQL-level visibility
        filter without re-deriving or duplicating the logic.

        Returns a SQLAlchemy clause to AND onto the caller's query, or
        None when the user is unrestricted (no scope rows at all, or a
        GLOBAL/COMPANY scope) -- the caller should skip filtering
        entirely in that case rather than ANDing in an always-true
        clause, so an unrestricted user's query stays index-friendly.

        Not a fit for Vendor, whose visibility is a many-to-many
        across branches/business units/companies/regions/area-
        districts rather than this single-column shape -- that stays
        on the Python path (_is_visible()) for now.
        """
        from sqlalchemy import or_
        # An access boundary is ONE Company row -- exact_company_filter,
        # never the whole-company company_filter the list filters use.
        from app.core.company_resolution import companies_in_scope, \
            exact_company_filter

        scopes = self.list_for_user(user_id)
        if not scopes:
            return None
        if any(sc.scope_type in ("GLOBAL", "COMPANY") for sc in scopes):
            return None

        allowed = [model.created_by == user_id]
        ids = [sc.branch_id for sc in scopes
              if sc.scope_type == "BRANCH" and sc.branch_id]
        if ids and hasattr(model, "branch_id"):
            allowed.append(model.branch_id.in_(ids))
        if hasattr(model, "company_id"):
            # Every Company row the scope reaches -- including a BRANCH
            # scope's own Company (2026-12-08), so records filed under
            # the Company with no Branch are not hidden from it.
            for cid in sorted(self.allowed_company_ids(user_id) or ()):
                allowed.append(exact_company_filter(model, cid))
        return or_(*allowed)

    @staticmethod
    def _company_org_ids(company_id: int):
        """The (region_id, area_district_id) the given Company is filed
        under, for resolving ORG_REGION/ORG_AREA_DISTRICT coverage — a
        scope holder never needs to know every Company in their Region,
        just the Region itself. Returns (None, None) if the company_id
        does not resolve (defensive; should not happen in practice)."""
        from app.modules.master_data.org.models import OrgCompany
        company = db.session.get(OrgCompany, company_id)
        if company is None:
            return None, None
        return company.region_id, company.area_district_id

    def covers_org(self, user_id: int, *, company_id: int = None,
                  region_id: int = None, area_district_id: int = None
                  ) -> bool:
        """Does this user's scope cover the given Company/Region/
        Area-District, given DIRECTLY rather than resolved from a
        transaction's company_id? covers() can only ask "does this
        scope cover Company X" (and derives X's region/area to check an
        ORG_REGION/ORG_AREA_DISTRICT scope) -- it has no way to ask
        "does this scope cover Region X" when nothing has told it which
        Company, which is exactly what a Vendor assigned directly to a
        Region/Area-District (Batch 7) needs to ask.

        Exactly one of the three kwargs is expected; passing none at
        all is the same backward-compatible "nothing to check" rule
        covers() uses. A broader user scope covers a narrower target
        (ORG_REGION covers a Company or Area/District inside it) and a
        narrower user scope covers a broader target it sits inside
        (ORG_COMPANY covers its own Region), so the match is symmetric
        around whichever of region/area the target resolves to.
        """
        if company_id is None and region_id is None \
                and area_district_id is None:
            return True

        scopes = self.list_for_user(user_id)
        if not scopes:
            return True

        target_region_id, target_area_id = region_id, area_district_id
        if company_id is not None:
            target_region_id, target_area_id = \
                self._company_org_ids(company_id)
        elif area_district_id is not None and target_region_id is None:
            from app.modules.master_data.org.models import AreaDistrict
            area = db.session.get(AreaDistrict, area_district_id)
            target_region_id = area.region_id if area else None

        for scope in scopes:
            if scope.scope_type in ("GLOBAL", "COMPANY"):
                return True
            if (scope.scope_type == "ORG_COMPANY" and company_id is not None
                    and scope.company_id == company_id):
                return True
            if (scope.scope_type == "ORG_AREA_DISTRICT"
                    and area_district_id is not None
                    and scope.area_district_id == area_district_id):
                return True
            if (scope.scope_type == "ORG_AREA_DISTRICT"
                    and target_area_id is not None
                    and scope.area_district_id == target_area_id):
                return True
            if (scope.scope_type == "ORG_COMPANY" and area_district_id is not None
                    and scope.company_id is not None):
                _, sc_area_id = self._company_org_ids(scope.company_id)
                if sc_area_id == area_district_id:
                    return True
            if (scope.scope_type == "ORG_REGION" and target_region_id is not None
                    and scope.region_id == target_region_id):
                return True
            if (scope.scope_type == "ORG_COMPANY" and region_id is not None
                    and scope.company_id is not None):
                sc_region_id, _ = self._company_org_ids(scope.company_id)
                if sc_region_id == region_id:
                    return True
            if (scope.scope_type == "ORG_AREA_DISTRICT" and region_id is not None
                    and scope.area_district_id is not None):
                from app.modules.master_data.org.models import AreaDistrict
                sc_area = db.session.get(AreaDistrict, scope.area_district_id)
                if sc_area is not None and sc_area.region_id == region_id:
                    return True
        return False

    def covers(self, user_id: int, branch_id: int = None,
              business_unit_id: int = None, company_id: int = None) -> bool:
        """Does this user hold a scope that covers the given branch/BU/
        Company?

        No context passed at all → nothing to check → True (backward
        compatibility for approval instances with no recorded org
        context).

        User has been assigned NO scope rows at all → treated as not yet
        opted into org-scoping → True (backward compatibility: rolling out
        F1 must not silently lock out every existing approver who hasn't
        been explicitly assigned a scope yet — only users an admin has
        actually configured a UserOrgScope for become restricted to it).
        """
        if branch_id is None and business_unit_id is None and company_id is None:
            return True

        scopes = self.list_for_user(user_id)
        if not scopes:
            return True

        company_region_id = company_area_id = None
        company_org_ids_resolved = False

        for scope in scopes:
            if scope.scope_type in ("GLOBAL", "COMPANY"):
                return True
            if (scope.scope_type == "BRANCH" and branch_id is not None
                    and scope.branch_id == branch_id):
                return True
            # A Branch scope reaches its Branch's Company (client
            # decision 2026-12-08): a record filed under that Company
            # with no Branch of its own is still this user's.
            if (scope.scope_type == "BRANCH" and company_id is not None
                    and scope.branch_id is not None
                    and getattr(scope.branch, "company_id", None)
                    == company_id):
                return True
            if (scope.scope_type == WHOLE_COMPANY and company_id is not None
                    and scope.company_id is not None):
                from app.core.company_resolution import company_group_ids
                if company_id in company_group_ids(scope.company_id):
                    return True
            if (scope.scope_type == "BUSINESS_UNIT" and business_unit_id is not None
                    and scope.business_unit_id == business_unit_id):
                return True
            if scope.scope_type == "ORG_COMPANY" and company_id is not None \
                    and scope.company_id == company_id:
                return True
            if scope.scope_type in ("ORG_REGION", "ORG_AREA_DISTRICT") \
                    and company_id is not None:
                if not company_org_ids_resolved:
                    company_region_id, company_area_id = \
                        self._company_org_ids(company_id)
                    company_org_ids_resolved = True
                if scope.scope_type == "ORG_REGION" \
                        and scope.region_id == company_region_id:
                    return True
                if scope.scope_type == "ORG_AREA_DISTRICT" \
                        and scope.area_district_id == company_area_id:
                    return True
        return False


def _vehicle_reach_clause(Vehicle, branch_ids, company_ids):
    """Vehicles in any of `branch_ids`, or whose effective Company (own,
    else their Branch's) is one of `company_ids` -- exact rows. One
    definition for every path that reaches records through a vehicle."""
    from sqlalchemy import false, or_
    from app.modules.master_data.org.models import Branch
    parts = []
    if branch_ids:
        parts.append(Vehicle.branch_id.in_(list(branch_ids)))
    if company_ids:
        ids = list(company_ids)
        parts.append(Vehicle.company_id.in_(ids))
        parts.append(db.and_(
            Vehicle.company_id.is_(None),
            Vehicle.branch_id.in_(db.session.query(Branch.id)
                                  .filter(Branch.company_id.in_(ids)))))
    return or_(*parts) if parts else false()


class VehicleScope(list):
    """What a restricted user may see of records reached through a
    vehicle (fuel, the dashboard): the branch ids (the list
    itself, so a caller written for the old list keeps working) plus the
    Company rows their scope reaches (`company_ids`).

    Company-level access, client decision 2026-12-08 (UAT gap review G4):
    fuel used to be scoped by Branch alone, so a user holding only a
    Company / Region / Area scope saw no fuel at all, and a branch-scoped
    user missed every vehicle filed under their Company with no Branch.
    Use vehicle_clause() / covers_vehicle() rather than the bare list.
    """

    def __init__(self, branch_ids=(), company_ids=()):
        super().__init__(branch_ids)
        self.company_ids = set(company_ids)

    def vehicle_clause(self):
        from app.modules.master_data.vehicle.models import Vehicle
        return _vehicle_reach_clause(Vehicle, list(self), self.company_ids)

    def covers_vehicle(self, vehicle) -> bool:
        if vehicle is None:
            return False
        from app.core.company_resolution import effective_company_id
        return (vehicle.branch_id in self
                or effective_company_id(vehicle) in self.company_ids)
