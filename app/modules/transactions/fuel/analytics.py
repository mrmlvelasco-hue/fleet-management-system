"""Fuel analytics and anomaly detection.

Consumption reporting is the visible part; anomaly detection is usually
where the money is. Fuel is the line item where fleet losses concentrate,
and the patterns worth catching are specific:

  * a fill larger than the tank can physically hold
  * two fills close together in time (a card used twice, or shared)
  * efficiency suddenly worsening against the vehicle's own history
  * a price per litre well outside the prevailing rate

Every check compares a vehicle against ITS OWN history rather than a
fleet-wide average. A 3-tonne truck and a sedan have nothing to say about
each other's efficiency, and a fleet-wide threshold would flag every
truck and miss every sedan.

Anomalies are advisory. They flag a transaction for a human to look at;
nothing is blocked or reversed automatically, because the honest
explanations (a long uphill route, a genuinely replaced odometer, a
legitimate jerrycan fill) are common enough that automatic action would
generate more harm than the losses it prevents.
"""
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func

from app.extensions import db
from app.core.request_cache import request_cached


class FuelScope(list):
    """What a restricted user may see of fuel: the branch ids (the list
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
        from app.modules.user_management.org_scope_service import (
            _vehicle_reach_clause)
        return _vehicle_reach_clause(Vehicle, list(self), self.company_ids)

    def covers_vehicle(self, vehicle) -> bool:
        if vehicle is None:
            return False
        from app.core.company_resolution import effective_company_id
        return (vehicle.branch_id in self
                or effective_company_id(vehicle) in self.company_ids)


def fuel_vehicle_clause(scope):
    """SQL on Vehicle for a fuel scope: a FuelScope's full reach, or --
    for a plain list from an older caller -- its branch ids."""
    from app.modules.master_data.vehicle.models import Vehicle
    if isinstance(scope, FuelScope):
        return scope.vehicle_clause()
    return Vehicle.branch_id.in_(list(scope))


def fuel_scope_ids(user, branch_id=None):
    """The scope a fuel query/summary should apply for this user and an
    already-requested branch_id filter, if any.

    One shared rule for every fuel screen (API list/export, the Jinja
    list/export/analytics pages) rather than re-deriving it per screen,
    which is exactly how the row list and its own KPI summary drifted
    apart in the first place.

    Returns None for "no filter at all" (an unrestricted user with no
    explicit branch_id asked for). Otherwise a FuelScope (a list of
    branch ids that also carries the Company rows reached); an explicit
    branch_id outside a restricted user's own scope resolves to an EMPTY
    scope rather than being honoured, so a crafted filter can never reach
    outside that user's access.
    """
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)
    svc = UserOrgScopeService()
    company_ids = (svc.allowed_company_ids(user.id)
                   if user is not None else None)
    if company_ids is None:
        return FuelScope([branch_id]) if branch_id is not None else None
    allowed = svc.allowed_branch_ids(user.id) or []
    if branch_id is not None:
        from app.extensions import db
        from app.modules.master_data.org.models import Branch
        branch = db.session.get(Branch, branch_id)
        inside = branch_id in allowed or (
            branch is not None and branch.company_id in company_ids)
        # Narrowed to the one branch asked for -- never widened.
        return FuelScope([branch_id]) if inside else FuelScope()
    return FuelScope(allowed, company_ids)


class FuelAnomalyCodes:
    OVER_TANK = "OVER_TANK"
    RAPID_REFILL = "RAPID_REFILL"
    EFFICIENCY_DROP = "EFFICIENCY_DROP"
    PRICE_OUTLIER = "PRICE_OUTLIER"
    ODOMETER_SUSPECT = "ODOMETER_SUSPECT"

    LABELS = {
        OVER_TANK: "Fill exceeds tank capacity",
        RAPID_REFILL: "Refilled again very soon after",
        EFFICIENCY_DROP: "Efficiency well below this vehicle's norm",
        PRICE_OUTLIER: "Price per litre outside the usual range",
        ODOMETER_SUSPECT: "Odometer reading not trustworthy",
    }


class FuelAnalyticsService:

    # A fill this far above the vehicle's largest previous fill is
    # physically questionable. Generous, because tanks are refilled from
    # varying levels and a jerrycan top-up is legitimate.
    TANK_TOLERANCE = Decimal("1.35")
    RAPID_REFILL_HOURS = 6
    # Efficiency must fall this far below the vehicle's own average
    # before it is worth a person's attention. Tight enough to catch
    # siphoning, loose enough to ignore a hilly week.
    EFFICIENCY_DROP_RATIO = Decimal("0.65")
    PRICE_TOLERANCE = Decimal("0.25")   # ±25% of the fleet median

    def detect_anomalies(self, txn, commit=True):
        """Flag a single transaction. Returns the list of codes set."""
        from app.modules.transactions.fuel.models import FuelTransaction

        flags = []

        if txn.odometer_status == "SUSPECT":
            flags.append(FuelAnomalyCodes.ODOMETER_SUSPECT)

        history = (FuelTransaction.query
                  .filter(FuelTransaction.vehicle_id == txn.vehicle_id,
                          FuelTransaction.id != (txn.id or -1),
                          FuelTransaction.transaction_date
                          < txn.transaction_date)
                  .order_by(FuelTransaction.transaction_date.desc())
                  .limit(20).all())

        if history and txn.litres:
            biggest = max((Decimal(str(h.litres)) for h in history
                          if h.litres), default=None)
            if biggest and Decimal(str(txn.litres)) > biggest * self.TANK_TOLERANCE:
                flags.append(FuelAnomalyCodes.OVER_TANK)

            previous = history[0]
            gap = txn.transaction_date - previous.transaction_date
            if gap < timedelta(hours=self.RAPID_REFILL_HOURS):
                flags.append(FuelAnomalyCodes.RAPID_REFILL)

            # Compared against the vehicle's OWN average, not the fleet's.
            past_efficiency = [Decimal(str(h.km_per_litre)) for h in history
                              if h.km_per_litre]
            if txn.km_per_litre and len(past_efficiency) >= 3:
                average = sum(past_efficiency) / len(past_efficiency)
                if (average > 0 and Decimal(str(txn.km_per_litre))
                        < average * self.EFFICIENCY_DROP_RATIO):
                    flags.append(FuelAnomalyCodes.EFFICIENCY_DROP)

        if txn.price_per_litre:
            median = self._recent_median_price(txn.transaction_date)
            if median:
                price = Decimal(str(txn.price_per_litre))
                if (price > median * (1 + self.PRICE_TOLERANCE)
                        or price < median * (1 - self.PRICE_TOLERANCE)):
                    flags.append(FuelAnomalyCodes.PRICE_OUTLIER)

        txn.anomaly_flags = ",".join(flags) if flags else None
        if commit:
            db.session.commit()
        return flags

    def _recent_median_price(self, on_date, window_days=30):
        """Fleet median price around this date.

        Median rather than mean: a single mistyped price of 9,999 would
        drag a mean far enough to mask every real outlier.
        """
        from app.modules.transactions.fuel.models import FuelTransaction
        start = on_date - timedelta(days=window_days)
        prices = [Decimal(str(p[0])) for p in
                 db.session.query(FuelTransaction.price_per_litre)
                 .filter(FuelTransaction.price_per_litre.isnot(None),
                        FuelTransaction.transaction_date >= start,
                        FuelTransaction.transaction_date <= on_date).all()]
        if len(prices) < 5:
            return None          # too little data to call anything an outlier
        prices.sort()
        middle = len(prices) // 2
        if len(prices) % 2:
            return prices[middle]
        return (prices[middle - 1] + prices[middle]) / 2

    def exceptions_count(self, user=None) -> dict:
        """How many transactions the Exceptions view will actually show.

        Deliberately ALL TIME, not scoped to the 30-day summary() window:
        an unresolved SUSPECT reading from two months ago is still a real
        open problem (arguably a more urgent one, since it's been sitting
        longer), and the count driving a badge must match what clicking
        through actually reveals. Using summary()'s 30-day figure here
        previously meant an older flagged transaction could show "0" on
        the badge while the Exceptions tab still listed it -- confirmed
        directly: a flagged row from 60 days back showed 0+0 on the badge
        while the list itself returned 1.
        """
        from app.modules.transactions.fuel.models import FuelTransaction
        query = FuelTransaction.query.filter(
            FuelTransaction.needs_review.is_(True))
        return {"count": query.count()}

    @request_cached("fuel_summary")
    def summary(self, user=None, days=30, branch_id=None,
               company_id=None) -> dict:
        """Fleet-wide fuel summary for the given window, optionally
        scoped to one branch and/or one Company.

        If the window contains nothing but the fleet DOES have fuel
        history, this falls back to reporting ALL of it rather than
        showing 0 fills / P0 spend next to a transaction list that
        plainly has rows in it -- which is exactly the kind of
        misleading zero this project avoids everywhere else (a missing
        odometer reading shows as missing, not 0; a KPI card with no
        baseline shows no percentage, not 0%). A demo or a freshly
        imported statement dated slightly more than `days` ago must not
        look like the import silently failed.

        `is_all_time` tells the caller whether the fallback engaged, so
        the UI can label the figure honestly ("All time" instead of
        "Last 30 days") rather than let a wider window pass silently as
        if it were the one that was asked for.

        branch_id was previously not accepted at all, while every
        sibling KPI on the same dashboard already took it -- so this
        panel kept showing every branch's figures regardless of the
        header's branch selector. FuelTransaction carries no branch_id
        of its own, so it's scoped through its vehicle, the same join
        every other vehicle-based dashboard count already uses.

        branch_id also accepts a list/tuple/set of ids, for a user
        restricted to several branches by their own org scope rather
        than by a single explicit filter -- an empty collection means
        "none of this user's branches", not "unrestricted", and
        correctly yields the zero summary below rather than falling
        back to the whole fleet.

        company_id (2026-11-02): the Company twin of branch_id, added
        because every other KPI tile beside a Company-filtered list
        already honours company_id while this one didn't -- the exact
        same drift branch_id was added here to close. Resolved through
        the vehicle's EFFECTIVE company (its own company_id, else its
        branch's), the same rule company_filter() applies everywhere
        else, so this panel can never disagree with the list it sits
        beside. Single id only (no list/tuple form): nothing in this
        codebase currently asks for more than one Company at a time.

        Performance (2026-11-08 fleet-scale audit): this used to load
        every matching row into Python as full ORM objects via `.all()`
        and sum litres/spend/efficiency in a loop. At 5,000 vehicles x
        ~200 fuel-ups each that meant hydrating tens of thousands of
        objects on EVERY call to GET /api/v1/fuel, dwarfing the cost of
        the paginated list query it sits beside (measured: ~2.5-3s of a
        ~2.5-3s total request, scaling with rows-in-window, not with
        page size). It now does the counting and summing in SQL
        (COUNT/SUM/AVG) so the cost is flat regardless of how many rows
        match.
        """
        from app.modules.transactions.fuel.models import FuelTransaction
        from app.modules.master_data.vehicle.models import Vehicle
        from app.core.company_resolution import company_filter
        from datetime import date
        from sqlalchemy import case, func
        start = date.today() - timedelta(days=days)

        def _scoped(q):
            if branch_id is not None or company_id is not None:
                q = q.join(Vehicle, FuelTransaction.vehicle_id == Vehicle.id)
                if branch_id is not None:
                    if isinstance(branch_id, (list, tuple, set)):
                        q = q.filter(fuel_vehicle_clause(branch_id))
                    else:
                        q = q.filter(Vehicle.branch_id == branch_id)
                if company_id is not None:
                    q = q.filter(company_filter(Vehicle, company_id))
            return q

        def _aggregate(q):
            """One SQL statement: counts and sums, never a Python loop
            over the matched rows. needs_review is the same derived,
            indexed boolean column the Exceptions view filters on, so
            this count can never drift from it."""
            row = q.with_entities(
                func.count(FuelTransaction.id),
                func.coalesce(func.sum(FuelTransaction.litres), 0),
                func.coalesce(func.sum(FuelTransaction.total_amount), 0),
                func.avg(FuelTransaction.km_per_litre),
                func.sum(case(
                    (FuelTransaction.anomaly_flags.isnot(None), 1),
                    else_=0)),
                func.sum(case(
                    (FuelTransaction.odometer_status.in_(
                        ("SUSPECT", "MISSING")), 1),
                    else_=0)),
                func.sum(case(
                    (FuelTransaction.needs_review.is_(True), 1), else_=0)),
            ).one()
            return row

        (fills, litres, spend, avg_kmpl, flagged, untrusted,
         needs_review) = _aggregate(
            _scoped(FuelTransaction.query)
            .filter(FuelTransaction.transaction_date >= start))
        is_all_time = False
        if not fills:
            all_time_count = _scoped(FuelTransaction.query).with_entities(
                func.count(FuelTransaction.id)).scalar()
            if all_time_count:
                (fills, litres, spend, avg_kmpl, flagged, untrusted,
                 needs_review) = _aggregate(_scoped(FuelTransaction.query))
                is_all_time = True
        if not fills:
            return {"fills": 0, "litres": 0, "spend": 0, "avg_price": 0,
                   "avg_kmpl": None, "flagged": 0, "untrusted_odometer": 0,
                   "needs_review": 0, "is_all_time": False}

        litres = Decimal(str(litres))
        spend = Decimal(str(spend))
        return {
            "fills": int(fills),
            "litres": round(litres, 2),
            "spend": round(spend, 2),
            "avg_price": round(spend / litres, 2) if litres else 0,
            # None, not 0, when nothing is measurable -- 0 km/L would read
            # as catastrophic efficiency rather than "not yet known".
            "avg_kmpl": (round(Decimal(str(avg_kmpl)), 2)
                        if avg_kmpl is not None else None),
            "flagged": int(flagged or 0),
            "untrusted_odometer": int(untrusted or 0),
            # A row can carry BOTH an anomaly flag and a suspect odometer
            # at once, so flagged + untrusted_odometer would double-count
            # it. This is the genuine "needs a person to look at it"
            # total, used by the dashboard tile. Computed with the same
            # OR clause as the count above, so it can't drift from it.
            "needs_review": int(needs_review or 0),
            "is_all_time": is_all_time,
        }

    @request_cached("fuel_by_vehicle")
    def by_vehicle(self, user=None, days=90, limit=50) -> list:
        """Per-vehicle consumption, worst efficiency first."""
        from app.modules.transactions.fuel.models import FuelTransaction
        from datetime import date
        start = date.today() - timedelta(days=days)

        buckets = {}
        for row in (FuelTransaction.query
                   .filter(FuelTransaction.transaction_date >= start).all()):
            bucket = buckets.setdefault(row.vehicle_id, {
                "vehicle": row.vehicle, "fills": 0,
                "litres": Decimal(0), "spend": Decimal(0),
                "distance": 0, "flagged": 0})
            bucket["fills"] += 1
            bucket["litres"] += Decimal(str(row.litres or 0))
            bucket["spend"] += Decimal(str(row.total_amount or 0))
            bucket["distance"] += row.distance_km or 0
            if row.anomaly_flags:
                bucket["flagged"] += 1

        out = []
        for data in buckets.values():
            kmpl = (Decimal(data["distance"]) / data["litres"]
                   if data["litres"] and data["distance"] else None)
            out.append({
                "vehicle": data["vehicle"],
                "fills": data["fills"],
                "litres": round(data["litres"], 2),
                "spend": round(data["spend"], 2),
                "distance": data["distance"],
                "km_per_litre": round(kmpl, 2) if kmpl else None,
                "cost_per_km": (round(data["spend"] / data["distance"], 2)
                               if data["distance"] else None),
                "flagged": data["flagged"],
            })
        # Vehicles with no measurable efficiency sort last: they are a
        # data problem, not an efficiency problem, and mixing them into
        # the "worst performers" list would be misleading.
        out.sort(key=lambda r: (r["km_per_litre"] is None,
                               r["km_per_litre"] or 0))
        return out[:limit]

    def flagged_transactions(self, limit=100):
        from app.modules.transactions.fuel.models import FuelTransaction
        return (FuelTransaction.query
               .filter(FuelTransaction.needs_review.is_(True))
               .order_by(FuelTransaction.transaction_date.desc())
               .limit(limit).all())
