"""Vehicle master service.

Brand/Model validation: Vehicle.brand/Vehicle.model stay as plain strings
(for zero blast radius on existing templates, search services, and PM
Template matching — see the design spec), but are now validated against
the VehicleBrand/VehicleModel master tables:

- strict=True (used by the web form): rejects missing/unknown Brand or
  Model, and rejects a Model that doesn't belong to the selected Brand,
  with the exact friendly messages requested.
- strict=False (default — internal calls, CSV import, existing tests):
  get-or-create semantics, so programmatic callers keep working exactly as
  before while still backfilling the master tables for future
  standardization.
"""
from app.extensions import db
from app.modules.master_data.vehicle.models import Vehicle
from app.modules.master_data.vehicle_brand.models import (
    VehicleBrand, VehicleModel)
from app.modules.master_data.vehicle_brand.service import (
    VehicleBrandService, VehicleModelService)


class DuplicateVehicleError(Exception):
    pass


class InvalidVehicleDataError(Exception):
    pass


class BrandRequiredError(Exception):
    pass


class ModelRequiredError(Exception):
    pass


class InvalidBrandError(Exception):
    pass


class InvalidModelError(Exception):
    pass


class ModelBrandMismatchError(Exception):
    pass


def _resolve_brand_model(brand: str, model: str, strict: bool) -> tuple[str, str]:
    """Validate/normalize brand+model. Returns (brand_name, model_name) using
    the master data's canonical casing. Raises the friendly errors above."""
    brand = (brand or "").strip()
    model = (model or "").strip()

    if not brand:
        raise BrandRequiredError("Brand is required.")
    if not model:
        raise ModelRequiredError("Model is required.")

    brand_svc = VehicleBrandService()
    model_svc = VehicleModelService()
    brand_row = brand_svc.get_by_name(brand)

    if strict:
        if brand_row is None:
            raise InvalidBrandError(
                "Please select a valid Brand from the master list.")
        model_row = model_svc.get_by_name_and_brand(model, brand_row.id)
        if model_row is None:
            # Distinguish "model doesn't exist anywhere" from "model exists
            # but under a different brand" for the most helpful message.
            any_model = VehicleModel.query.filter(
                db.func.lower(VehicleModel.name) == model.lower(),
                VehicleModel.is_active.is_(True)).first()
            if any_model:
                raise ModelBrandMismatchError(
                    "Selected Model does not belong to the selected Brand.")
            raise InvalidModelError(
                "Please select a valid Model from the master list.")
        return brand_row.name, model_row.name

    # Non-strict (backward-compatible get-or-create for internal/CSV/test callers)
    if brand_row is None:
        brand_row = brand_svc.create(name=brand)
    model_row = model_svc.get_by_name_and_brand(model, brand_row.id)
    if model_row is None:
        model_row = model_svc.create(brand_id=brand_row.id, name=model)
    return brand_row.name, model_row.name


def _validate_business_rules(data: dict) -> None:
    """Cross-field validations that apply on both create() and update() —
    checked against the merged field set (existing values + incoming
    kwargs), since update() may only pass a subset of fields."""
    cost = data.get("acquisition_cost")
    if cost is not None and cost != "":
        try:
            cost = float(cost)
        except (TypeError, ValueError):
            raise InvalidVehicleDataError("Acquisition Cost must be a valid number.")
        if cost <= 0:
            raise InvalidVehicleDataError("Acquisition Cost must be greater than zero.")

    purchase = data.get("acquisition_date")
    delivery = data.get("delivery_date")
    if purchase and delivery and purchase > delivery:
        raise InvalidVehicleDataError(
            "Purchase Date cannot be later than Delivery Date.")

    for label, from_field, to_field in [
        ("CTPL", "ctpl_from_date", "ctpl_to_date"),
        ("OD/THEFT/AON", "od_theft_aon_from_date", "od_theft_aon_to_date"),
        ("VTPL/PD", "vtpl_pd_from_date", "vtpl_pd_to_date"),
        ("VTPL/BI", "vtpl_bi_from_date", "vtpl_bi_to_date"),
    ]:
        from_date, to_date = data.get(from_field), data.get(to_field)
        if from_date and to_date and from_date >= to_date:
            raise InvalidVehicleDataError(
                f"{label} 'From Date' must be earlier than 'To Date'.")


class VehicleService:
    def create(self, vehicle_type_id, brand, model, year,
               branch_id=None, conduction_number=None, plate_number=None,
               strict=False, documents=None, user=None, **kwargs):
        """documents: `{document type code: uploaded file}` -- the CR,
        OR and photos that arrive with the vehicle. Which of them are
        REQUIRED is a System Parameter (see enrollment_documents.py);
        any that are supplied are filed either way. user: recorded as
        the uploader.
        """
        # CONFIGURABLE, same migration rationale as the Driver
        # constraints (REQUIRE_EMPLOYEE_NUMBER etc.): a legacy vehicle's
        # paper record sometimes has neither a plate nor a conduction
        # number on file yet, and create() raising here would block the
        # whole row. Read PER CALL, never cached -- a parameter flipped
        # in System Administration takes effect immediately. Default is
        # STRICT: this used to be enforced only by the Excel importer,
        # with no way to switch it off; now the single-vehicle form, the
        # API and the importer all agree on one configurable rule.
        from app.modules.system_admin.services.system_parameter_service import (
            SystemParameterService)
        if SystemParameterService().get("REQUIRE_VEHICLE_IDENTIFIER",
                                        default=True):
            if not conduction_number and not plate_number:
                raise InvalidVehicleDataError(
                    "Conduction Number or Plate Number is required.")

        if conduction_number and Vehicle.query.filter_by(
                conduction_number=conduction_number).first():
            raise DuplicateVehicleError(
                f"Conduction number '{conduction_number}' already exists.")
        if plate_number and Vehicle.query.filter_by(
                plate_number=plate_number).first():
            raise DuplicateVehicleError(
                f"Plate number '{plate_number}' already exists.")
        engine_number = kwargs.get("engine_number")
        if engine_number and Vehicle.query.filter_by(
                engine_number=engine_number).first():
            raise DuplicateVehicleError(
                f"Engine number '{engine_number}' already exists.")
        _validate_business_rules(kwargs)
        brand, model = _resolve_brand_model(brand, model, strict)
        # Enforced here rather than in the routes, for the same reason
        # as the assignment below: every caller is funnelled, so the
        # React form, the legacy form and the Excel importer cannot
        # disagree about whether a vehicle may exist without its
        # documents. Checked AFTER the vehicle's own validation (a
        # duplicate plate is reported as a duplicate plate) and BEFORE
        # anything is written, so a refused enrollment leaves nothing
        # behind. Imported here: enrollment_documents imports this
        # module's error class.
        from app.modules.master_data.vehicle import (
            enrollment_documents as enrollment)
        documents = enrollment.check_documents(documents)
        # Intercepted here rather than in the routes, so EVERY caller is
        # funnelled -- the Vehicle form, the API, the importers and any
        # future one. The one-open-row invariant is enforced in the
        # service rather than by a database constraint (MySQL has no
        # filtered indexes), so a writer that set the column directly
        # would break it silently: the column would move while the
        # history stood still, with no error anywhere.
        assigned_driver_id = kwargs.pop("assigned_driver_id", None)
        obj = Vehicle(
            vehicle_type_id=vehicle_type_id, brand=brand, model=model,
            year=year, branch_id=branch_id,
            conduction_number=conduction_number,
            plate_number=plate_number, **kwargs)
        db.session.add(obj)
        self._commit_or_raise_friendly(conduction_number, plate_number,
                                       engine_number)
        # After the commit, because the assignment row needs the new
        # vehicle's id.
        if assigned_driver_id:
            self._apply_assignment(obj.id, assigned_driver_id)
        # After the commit too: an attachment references the vehicle's
        # id. Every file was already checked above, so this is not
        # expected to refuse one.
        if documents:
            enrollment.attach_documents(obj, documents, user=user)
        return obj

    def _apply_assignment(self, vehicle_id, driver_id):
        """Route an assignment change through the single writer.

        assign() is idempotent, so handing it the driver the vehicle
        already holds is a no-op rather than a spurious handover -- which
        matters because the Vehicle form POSTs assigned_driver_id on
        EVERY save, including edits that have nothing to do with the
        assignee.
        """
        from app.modules.master_data.vehicle.assignment_service import (
            VehicleAssignmentService)
        svc = VehicleAssignmentService()
        if driver_id:
            svc.assign(vehicle_id, driver_id, source="MANUAL")
        else:
            svc.release(vehicle_id, source="MANUAL")

    def _commit_or_raise_friendly(self, conduction_number, plate_number,
                                  engine_number=None):
        """Commits, translating any unique-constraint violation the
        pre-check couldn't catch (e.g. a race between two near-
        simultaneous requests) into the same friendly DuplicateVehicleError
        — a technical database error must never reach the end user."""
        from sqlalchemy.exc import IntegrityError
        try:
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            message = str(getattr(exc, "orig", exc)).lower()
            if plate_number and "plate_number" in message:
                raise DuplicateVehicleError(
                    f"Plate number '{plate_number}' already exists.")
            if conduction_number and "conduction_number" in message:
                raise DuplicateVehicleError(
                    f"Conduction number '{conduction_number}' already exists.")
            if engine_number and "engine_number" in message:
                raise DuplicateVehicleError(
                    f"Engine number '{engine_number}' already exists.")
            raise DuplicateVehicleError(
                "This vehicle could not be saved because one of its unique "
                "fields (Plate Number, Conduction Number, Chassis Number, "
                "or Engine Number) is already used by another vehicle. "
                "Please check and correct the highlighted field.")

    def update(self, record_id, strict=False, **kwargs):
        obj = db.session.get(Vehicle, record_id)
        if obj:
            engine_number = kwargs.get("engine_number")
            if engine_number and engine_number != obj.engine_number:
                existing = Vehicle.query.filter_by(
                    engine_number=engine_number).first()
                if existing and existing.id != obj.id:
                    raise DuplicateVehicleError(
                        f"Engine number '{engine_number}' already exists.")
            merged = {
                "acquisition_cost": kwargs.get("acquisition_cost", obj.acquisition_cost),
                "acquisition_date": kwargs.get("acquisition_date", obj.acquisition_date),
                "delivery_date": kwargs.get("delivery_date", obj.delivery_date),
                "ctpl_from_date": kwargs.get("ctpl_from_date", obj.ctpl_from_date),
                "ctpl_to_date": kwargs.get("ctpl_to_date", obj.ctpl_to_date),
                "od_theft_aon_from_date": kwargs.get("od_theft_aon_from_date", obj.od_theft_aon_from_date),
                "od_theft_aon_to_date": kwargs.get("od_theft_aon_to_date", obj.od_theft_aon_to_date),
                "vtpl_pd_from_date": kwargs.get("vtpl_pd_from_date", obj.vtpl_pd_from_date),
                "vtpl_pd_to_date": kwargs.get("vtpl_pd_to_date", obj.vtpl_pd_to_date),
                "vtpl_bi_from_date": kwargs.get("vtpl_bi_from_date", obj.vtpl_bi_from_date),
                "vtpl_bi_to_date": kwargs.get("vtpl_bi_to_date", obj.vtpl_bi_to_date),
            }
            _validate_business_rules(merged)
            if "brand" in kwargs or "model" in kwargs:
                brand = kwargs.pop("brand", obj.brand)
                model = kwargs.pop("model", obj.model)
                brand, model = _resolve_brand_model(brand, model, strict)
                obj.brand = brand
                obj.model = model
            # Absent means "not supplied", NOT "set to nobody" -- a
            # partial update must never release a vehicle as a side
            # effect. Only a key that is actually present is acted on.
            has_assignment_change = "assigned_driver_id" in kwargs
            assigned_driver_id = kwargs.pop("assigned_driver_id", None)
            for k, v in kwargs.items():
                setattr(obj, k, v)
            self._commit_or_raise_friendly(
                kwargs.get("conduction_number"), kwargs.get("plate_number"),
                engine_number)
            if has_assignment_change:
                self._apply_assignment(obj.id, assigned_driver_id)
        return obj

    def get_clone_data(self, record_id) -> dict:
        """Returns a dict of this vehicle's field values suitable for
        pre-filling a NEW vehicle form — every unique identifier (plate,
        conduction, chassis, engine numbers) is deliberately excluded so
        the clone can't collide with the original."""
        obj = db.session.get(Vehicle, record_id)
        if obj is None:
            return {}
        exclude = {"id", "plate_number", "conduction_number",
                  "chassis_number", "engine_number", "created_at",
                  "updated_at", "created_by", "updated_by"}
        return {c.name: getattr(obj, c.name)
               for c in obj.__table__.columns if c.name not in exclude}

    def assign_plate(self, vehicle_id, plate_number):
        obj = db.session.get(Vehicle, vehicle_id)
        if obj:
            obj.plate_number = plate_number
            db.session.commit()
        return obj

    def update_odometer(self, vehicle_id, reading):
        obj = db.session.get(Vehicle, vehicle_id)
        if obj:
            obj.current_odometer = reading
            db.session.commit()
        return obj

    def assign_driver(self, vehicle_id, driver_id):
        # Delegates rather than writing the column, so this path records
        # history like every other.
        obj = db.session.get(Vehicle, vehicle_id)
        if obj:
            self._apply_assignment(vehicle_id, driver_id)
        return obj

    def get(self, record_id, include_inactive=True):
        obj = db.session.get(Vehicle, record_id)
        if obj is None or (not include_inactive and not obj.is_active):
            return None
        return obj

    def get_visible(self, record_id, user):
        """Like get(), but returns None if `user` doesn't have visibility
        into this vehicle per organizational scope — mirrors the same
        pattern used for transaction detail pages."""
        obj = db.session.get(Vehicle, record_id)
        if obj is None:
            return None
        if user is None:
            return obj
        # Checked FIRST, before the created_by and org-scope allowances
        # below. Hiding a row from the list while this still returned
        # the record would leave the vehicle reachable by typing its id
        # into the URL -- which is how J1 was originally reachable.
        if getattr(user, "restrict_to_assigned_vehicles", False):
            from app.modules.user_management.assignee_scope_service import (
                AssigneeScopeService)
            if not AssigneeScopeService().covers_vehicle(user, obj.id):
                return None
            return obj
        if obj.created_by == getattr(user, "id", None):
            return obj
        from app.modules.user_management.org_scope_service import (
            UserOrgScopeService)
        # The Company as well as the Branch (2026-12-09): a vehicle filed
        # under a Company with no Branch used to read as "no org context"
        # here, so any user could open it by id.
        from app.core.company_resolution import effective_company_id
        if UserOrgScopeService().covers(
                user.id, branch_id=obj.branch_id,
                company_id=effective_company_id(obj)):
            return obj
        return None

    def list(self, include_inactive=False, branch_id=None, user=None,
             include_disposed=False, company_id=None):
        from sqlalchemy.orm import joinedload
        # Matches exactly what vehicle_list.html accesses per row
        # (v.vehicle_type.name, v.branch.name) -- without this, listing
        # N vehicles triggered up to 2*N extra lazy-load queries.
        q = Vehicle.query.options(
            joinedload(Vehicle.vehicle_type), joinedload(Vehicle.branch))
        if not include_inactive:
            q = q.filter_by(is_active=True)
        if not include_disposed:
            # Retired vehicles stay is_active=True (disposal isn't a soft
            # delete -- the record must remain fully intact for audit and
            # for reports like Vehicle Register Details, which query
            # regardless of this list() method), but shouldn't clutter
            # the everyday active-fleet list. Explicit opt-in surfaces
            # them again when actually needed (e.g. looking up disposal
            # history for a specific vehicle).
            q = q.filter(Vehicle.status != "DISPOSED")
        if branch_id:
            q = q.filter_by(branch_id=branch_id)
        if company_id:
            # Effective Company: the vehicle's own, else its branch's.
            # One shared definition so this count and the list screen
            # can never disagree about what belongs to a Company.
            from app.core.company_resolution import company_filter
            q = q.filter(company_filter(Vehicle, company_id))
        records = q.order_by(Vehicle.brand, Vehicle.model).all()
        if user is None:
            return records
        from app.modules.user_management.org_scope_service import (
            UserOrgScopeService)
        scope_svc = UserOrgScopeService()
        from app.core.company_resolution import effective_company_id
        visible = [v for v in records
                   if v.created_by == getattr(user, "id", None)
                   or scope_svc.covers(
                       user.id, branch_id=v.branch_id,
                       # Passed so a vehicle with NO branch resolves
                       # through its Company. Without it covers()
                       # short-circuits on the null branch and returns
                       # True, making the record visible to everyone.
                       company_id=effective_company_id(v))]
        # Same further narrowing as list_page(). A test asserts the two
        # return identical ids, because the dashboard counts through
        # this path and the screen pages through the other -- if they
        # drift the header states one number and the table shows a
        # different set.
        if getattr(user, "restrict_to_assigned_vehicles", False):
            from app.modules.user_management.assignee_scope_service import (
                AssigneeScopeService)
            assigned = set(AssigneeScopeService().assigned_vehicle_ids(user))
            visible = [v for v in visible if v.id in assigned]
        return visible

    @staticmethod
    def _companies_in_scope(scope):
        """Deprecated alias -- the shared definition now lives in
        app.core.company_resolution.companies_in_scope() so this and
        SearchableService._apply_org_scope() can't drift apart. Kept as
        a thin forwarder in case anything outside this module still
        calls it by this name."""
        from app.core.company_resolution import companies_in_scope
        return companies_in_scope(scope)

    def apply_user_scope(self, query, user):
        """Narrow a Vehicle query to what `user` may see.

        The list screen's rule (org scope, then the assigned-vehicles
        restriction), extracted unchanged from list_page() so another
        module can ask the SAME question -- e.g. "incidents about
        vehicles this user can see" -- without a second copy drifting
        from this one. Applies scope only: no is_active/status filter.
        """
        from sqlalchemy import or_
        from app.modules.user_management.org_scope_service import (
            UserOrgScopeService)
        if user is None:
            return query
        scope_svc = UserOrgScopeService()
        scopes = scope_svc.list_for_user(user.id)
        # No scopes assigned means unrestricted -- the same
        # backward-compatibility rule covers() applies, and getting
        # it wrong here would lock out every user an admin has not
        # yet configured.
        if scopes:
            unrestricted = any(
                sc.scope_type in ("GLOBAL", "COMPANY") for sc in scopes)
            if not unrestricted:
                ids = [sc.branch_id for sc in scopes
                       if sc.scope_type == "BRANCH" and sc.branch_id]
                allowed = [Vehicle.created_by == user.id]
                if ids:
                    allowed.append(Vehicle.branch_id.in_(ids))
                # Stage 3D: the org-scope types added in v274 must be
                # honoured HERE too, not only in list()'s Python
                # check. Without this an ORG_COMPANY-scoped user fell
                # through to the empty branch list and saw NOTHING on
                # the paged screen while list() showed them their
                # fleet -- the two disagreeing about the same
                # question, which a test now pins.
                # Access boundary: exactly the granted Company row(s),
                # never widened to the whole company.
                from app.core.company_resolution import (
                    exact_company_filter)
                for sc in scopes:
                    if sc.scope_type == "ORG_COMPANY" and sc.company_id:
                        allowed.append(
                            exact_company_filter(Vehicle, sc.company_id))
                    elif (sc.scope_type in ("ORG_REGION",
                                            "ORG_AREA_DISTRICT")):
                        for cid in self._companies_in_scope(sc):
                            allowed.append(
                                exact_company_filter(Vehicle, cid))
                query = query.filter(or_(*allowed))

        # Assignment scope, applied AFTER org scope and as a further
        # narrowing -- never as an alternative to it. A vehicle
        # assigned to someone in a branch their scope does not cover
        # stays hidden, or an assignment would become a way around
        # org scope.
        #
        # Note this also overrides the created_by escape above: a
        # restricted assignee who happens to have created a vehicle
        # record does not thereby keep sight of it once it is
        # someone else's to drive.
        if getattr(user, "restrict_to_assigned_vehicles", False):
            from app.modules.user_management.assignee_scope_service import (
                AssigneeScopeService)
            assigned_ids = AssigneeScopeService().assigned_vehicle_ids(user)
            # An empty list means "assigned nothing", which is a
            # real answer and must render an empty fleet. Falling
            # back to the branch here would reintroduce J1 through
            # the very flag written to prevent it.
            query = (query.filter(Vehicle.id.in_(assigned_ids))
                     if assigned_ids
                     else query.filter(db.false()))
        return query

    def list_page(self, user=None, q=None, status=None, vehicle_type_id=None,
                  branch_id=None, company_id=None, sort="plate",
                  direction="asc", page=1, page_size=20,
                  include_disposed=False):
        """One page of vehicles, filtered and sorted IN SQL.

        `list()` above loads every visible vehicle and filters visibility
        in Python. That is fine for a dashboard count and unusable for a
        5,000-vehicle list screen: measured at 1.25s just to materialise
        the rows, before any filtering, on every keystroke of a search.

        The Python predicate is
            created_by == me OR org scope covers the branch
        and it IS expressible in SQL once the visible branch ids are
        fetched once, which is what this does. (An earlier note in the
        API layer claimed otherwise; that was wrong.)

        Returns (rows, total). `total` counts the filtered set, not the
        page, so a caller can render "showing 1-20 of N".

        The two paths must agree exactly -- a test asserts list_page()
        returns the same ids as list() -- because the list screen and
        the dashboard would otherwise describe different fleets.
        """
        from sqlalchemy import or_, func
        from app.modules.user_management.org_scope_service import (
            UserOrgScopeService)

        query = Vehicle.query.filter_by(is_active=True)
        if not include_disposed:
            query = query.filter(Vehicle.status != "DISPOSED")
        if branch_id:
            query = query.filter(Vehicle.branch_id == branch_id)
        if company_id:
            # Same shared predicate list() uses, so the paged screen and
            # the dashboard count can never disagree about what belongs
            # to a Company.
            from app.core.company_resolution import company_filter
            query = query.filter(company_filter(Vehicle, company_id))

        query = self.apply_user_scope(query, user)

        if status:
            query = query.filter(Vehicle.status == status)
        if vehicle_type_id:
            query = query.filter(Vehicle.vehicle_type_id == vehicle_type_id)
        if q:
            like = f"%{q.lower()}%"
            query = query.filter(or_(
                func.lower(Vehicle.plate_number).like(like),
                func.lower(Vehicle.conduction_number).like(like),
                func.lower(Vehicle.brand).like(like),
                func.lower(Vehicle.model).like(like),
            ))

        columns = {
            "plate": Vehicle.plate_number,
            "vehicle": Vehicle.brand,
            "status": Vehicle.status,
            "odometer": Vehicle.current_odometer,
            "year": Vehicle.year,
        }
        col = columns.get(sort, Vehicle.plate_number)
        query = query.order_by(col.desc() if direction == "desc" else col.asc())

        total = query.order_by(None).count()
        rows = query.limit(page_size).offset((page - 1) * page_size).all()
        return rows, total

    def deactivate(self, record_id):
        obj = db.session.get(Vehicle, record_id)
        if obj:
            obj.is_active = False
            obj.status = "INACTIVE"
            db.session.commit()

    def reactivate(self, record_id):
        obj = db.session.get(Vehicle, record_id)
        if obj:
            obj.is_active = True
            obj.status = "ACTIVE"
            db.session.commit()
