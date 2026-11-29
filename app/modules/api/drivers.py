"""Driver / Assignee list endpoint for the React Master Data screens.

Built from `docs/parity-driver.md` (React repo), which was written from
`driver_list.html`. Not from a component, and not from the Driver model:
the model has 35 columns and the list shows 8 of them.

The module is **Driver / Assignee Master**, not "Drivers". It holds
drivers, consultants and third-party delivery personnel, and
`assignee_type` decides which. Calling it Drivers anywhere user-facing
misdescribes what is in it.

Envelope matches the vehicle list exactly, so one frontend scaffold
drives both.

2026-11-08 performance audit, section 2.1: GET /drivers now pages via
`DriverService.list_page()`, which pushes org-scoping into SQL through
the shared `UserOrgScopeService.sql_visibility_clause()` helper --
the same translation `VehicleService.list_page` proved first, exactly
as the note below once anticipated. `_filtered()` (Python-side,
`DriverService.list()`) stays in place for `drivers_export()`, which
needs every matching row rather than one page.
"""
from datetime import date

from flask import jsonify, request

from app.modules.api.auth import api_auth_required
from app.modules.api.coercion import Coercer, FieldValueError
from app.modules.api.routes import bp

#: Three values, and NOT the vehicle vocabulary. SUSPENDED has no
#: vehicle equivalent and matters on its own: a suspended driver must
#: remain findable but must never read as assignable.
_DRIVER_STATUSES = ("ACTIVE", "INACTIVE", "SUSPENDED")

#: Days ahead that counts as "expiring", matching
#: DriverService.get_expiring_licenses' own default.
_EXPIRING_DAYS = 30


def _bad(message):
    return jsonify({"error": "bad_request", "message": message}), 400


def _display_name(d):
    """"Last, First M." -- the Jinja list's format.

    The middle name renders as an INITIAL with a full stop, never in
    full. Assembled server-side so the two apps cannot show a person
    under two different names, which is the kind of difference that
    makes someone think they are looking at two records.
    """
    name = f"{d.last_name}, {d.first_name}"
    if d.middle_name:
        name = f"{name} {d.middle_name[0]}."
    return name


def _effective_company(d):
    """Effective Company of a driver as display fields, or empties.

    Uses the one shared resolution rule (own company_id, else the
    branch's) so this list cannot disagree with the dashboard or the
    vehicle screens about what a record belongs to.
    """
    from app.extensions import db
    from app.core.company_resolution import effective_company_id
    from app.modules.master_data.org.models import OrgCompany
    cid = effective_company_id(d)
    co = db.session.get(OrgCompany, cid) if cid else None
    if co is None:
        return {}
    return {"id": co.id, "short_name": co.short_name,
            "region": co.region.name if co.region else None,
            "area_district": (co.area_district.name
                              if co.area_district else None)}


def _serialise(d):
    return {
        "id": d.id,
        "person_id": d.person_id,
        "employee_number": d.employee_number,
        "display_name": _display_name(d),
        "first_name": d.first_name,
        "last_name": d.last_name,
        "assignee_type": d.assignee_type,
        "license_number": d.license_number,
        "license_expiry": d.license_expiry.isoformat()
        if d.license_expiry else None,
        "license_type": d.license_type,
        # Computed HERE, not in the browser. "Expired" is a comparison
        # against today, and doing it client-side makes a compliance
        # flag depend on the user's device clock.
        #
        # A driver with no licence recorded is NOT expired. Consultants
        # have none at all, and flagging them would put a red badge on
        # every non-driver in the list and train people to ignore the
        # one that matters.
        "license_expired": bool(
            d.license_expiry and d.license_expiry < date.today()),
        "branch": d.branch.name if d.branch else None,
        "branch_id": d.branch_id,
        # Stage 3D: without these there was no field for a Company
        # column to render, and the form could not read back what it
        # saved. Resolved through the branch when the record carries no
        # Company of its own -- the §20 inheritance rule.
        # company_id is the record's OWN column -- what the form edits
        # and writes back. The display fields below are the EFFECTIVE
        # values (own, else inherited through the branch). Keeping them
        # apart matters: if company_id returned the inherited value, the
        # form would read it back and the next save would silently turn
        # an inherited Company into an explicitly assigned one.
        "company_id": d.company_id,
        "company": _effective_company(d).get("short_name"),
        "region": _effective_company(d).get("region"),
        "area_district": _effective_company(d).get("area_district"),
        "department": d.department.name if d.department else None,
        "status": d.status,
        # Not the id -- the list does not render photos. But with
        # REQUIRE_ASSIGNEE_PHOTO waived for migration, "which records
        # still need a photograph" becomes a real question, and the
        # list is where it gets answered.
        "has_photo": d.photo_attachment_id is not None,
        # The linked system account. `username` travels with the id so
        # the list can render the column without fetching every user to
        # resolve one name -- and seeing at a glance which assignees can
        # sign in is the entire reason the column exists.
        "user_id": d.user_id,
        "username": d.user_account.username if d.user_account else None,
    }


def _filtered(api_user):
    """The caller's visible drivers, narrowed by the query string.

    Shared by the list and its export. Two filter implementations over
    one query string is how a spreadsheet ends up meaning something
    subtly different from the screen it came from -- and the
    spreadsheet is the copy that gets emailed on.

    Returns (rows, None) or (None, error_response).
    """
    from app.modules.master_data.driver.service import DriverService

    q = (request.args.get("q") or "").strip().lower()
    status = (request.args.get("status") or "").strip().upper()
    assignee_type = (request.args.get("assignee_type") or "").strip().upper()
    expiring = request.args.get("license_expiring") == "1"

    if status and status not in _DRIVER_STATUSES:
        return None, _bad(f"Unknown status '{status}'.")

    try:
        branch_id = request.args.get("branch_id")
        branch_id = int(branch_id) if branch_id else None
        company_id = request.args.get("company_id")
        company_id = int(company_id) if company_id else None
    except (TypeError, ValueError):
        return None, _bad("branch_id and company_id must be integers.")

    # include_inactive=True: the list has its own status filter, and
    # hiding INACTIVE rows here would make that filter unable to show
    # them. Soft-deleted rows are a separate concern from status.
    rows = DriverService().list(include_inactive=True, branch_id=branch_id,
                                company_id=company_id,
                                user=api_user)

    if status:
        rows = [d for d in rows if d.status == status]
    if assignee_type:
        rows = [d for d in rows if d.assignee_type == assignee_type]
    if q:
        rows = [d for d in rows
                if q in (d.employee_number or "").lower()
                or q in (d.first_name or "").lower()
                or q in (d.last_name or "").lower()
                or q in (d.license_number or "").lower()]
    if expiring:
        # Expired OR expiring within the window. A licence that lapsed
        # last week is more urgent than one lapsing next week, so a
        # filter that showed only the future would hide the worse case.
        from datetime import timedelta
        threshold = date.today() + timedelta(days=_EXPIRING_DAYS)
        rows = [d for d in rows if d.license_expiry
                and d.license_expiry <= threshold]

    return rows, None


@bp.route("/drivers/linkable-users", methods=["GET"])
@api_auth_required("driver.update")
def linkable_users(api_user):
    """Active accounts offered in the Assignee form's System Account picker.

    Guarded by `driver.update`, NOT `user.view`. The Flask form fills
    this picker server-side, so anyone maintaining assignees can use it;
    routing React through /admin/users instead would have required
    `user.view`, a System Administration permission a Fleet Officer very
    plausibly lacks. For them the picker would have rendered EMPTY while
    the Jinja form worked -- not an error, just a control that looks
    broken, which is the kind of defect nobody reports.

    Three fields only. This is reachable with a lower permission than
    /admin/users, so it must not become a back door to the same data: no
    email, no roles, no branch, no login history.

    Registered ABOVE /drivers/<int:did> is unnecessary here -- Flask
    matches the int converter, so "linkable-users" cannot be captured by
    it -- but the route stays adjacent to the other collection routes
    for readability.

    Inactive users are excluded because DriverService.link_user refuses
    them; offering a choice the service will reject is a form that lies
    about what it accepts. Already-linked accounts ARE still offered,
    matching Flask: filtering them would leave an administrator staring
    at an empty picker with no way to discover the name they want is
    held elsewhere, whereas the duplicate error names the assignee
    holding it.
    """
    from app.extensions import db
    from app.modules.user_management.models import User

    # Server-side search, mirroring what Flask's Select2 does through
    # api_search. A capped client-side list is the failure mode
    # SearchPicker exists to avoid: at 400 users a plain dropdown shows
    # the first N and NOTHING SAYS SO, so a username outside them reads
    # as "that person has no account".
    q = (request.args.get("q") or "").strip()
    query = User.query.filter_by(is_active=True)
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(
            User.username.ilike(like),
            User.first_name.ilike(like),
            User.last_name.ilike(like),
            User.email.ilike(like),
        ))

    limit = 20
    rows = query.order_by(User.username).limit(limit + 1).all()
    # has_more caps how many MATCHES are shown rather than what is
    # SELECTABLE, and says so, instead of implying the list is complete.
    has_more = len(rows) > limit
    rows = rows[:limit]

    return jsonify({
        "items": [{
            "id": u.id,
            # `label` is what SearchPicker renders. username and
            # full_name stay for any caller that wants the parts.
            "label": (f"{u.username} — {u.full_name}"
                      if getattr(u, "full_name", None) else u.username),
            "username": u.username,
            "full_name": getattr(u, "full_name", None) or u.username,
        } for u in rows],
        "has_more": has_more,
        "total": len(rows),
    })


@bp.route("/drivers", methods=["GET"])
@api_auth_required("driver.view")
def list_drivers(api_user):
    """Filter/sort/page the caller's visible drivers.

    2026-11-08 performance audit, section 2.1: pushed into SQL via
    DriverService.list_page(), the same translation the module
    docstring above already pointed to as "the worked example"
    (VehicleService.list_page) once this roster grows enough to need
    it. _filtered() (Python-side) stays in place for drivers_export(),
    which genuinely needs every matching row rather than one page.
    """
    from app.modules.master_data.driver.service import DriverService

    q = (request.args.get("q") or "").strip() or None
    status = (request.args.get("status") or "").strip().upper()
    assignee_type = (request.args.get("assignee_type") or "").strip().upper()
    expiring = request.args.get("license_expiring") == "1"

    if status and status not in _DRIVER_STATUSES:
        return _bad(f"Unknown status '{status}'.")

    try:
        branch_id = request.args.get("branch_id")
        branch_id = int(branch_id) if branch_id else None
        company_id = request.args.get("company_id")
        company_id = int(company_id) if company_id else None
    except (TypeError, ValueError):
        return _bad("branch_id and company_id must be integers.")

    try:
        page = int(request.args.get("page", 1))
        page_size = int(request.args.get("page_size", 20))
    except (TypeError, ValueError):
        return _bad("page and page_size must be integers.")
    if page < 1 or page_size < 1:
        return _bad("page and page_size must be 1 or greater.")
    page_size = min(page_size, 200)

    rows, total = DriverService().list_page(
        include_inactive=True, status=status or None,
        assignee_type=assignee_type or None, user=api_user,
        branch_id=branch_id, company_id=company_id, search=q,
        expiring_days=_EXPIRING_DAYS if expiring else None,
        page=page, page_size=page_size)

    return jsonify({
        "items": [_serialise(d) for d in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    })


@bp.route("/drivers/import/template", methods=["GET"])
@api_auth_required("driver.create")
def driver_import_template_api(api_user):
    """Fill-in Excel template for the Driver/Assignee bulk import, with
    this install's own Branch and Department codes on its Reference
    sheet. Same pattern and permission rule as /vendors/import/template
    and /vehicles/import/template: importing is creating.

    Optional `company_id` query param scopes the Reference sheet's
    Branch codes to that Company, matching /drivers/import's own
    scoping.
    """
    from io import BytesIO
    from flask import send_file
    from app.modules.master_data.driver.import_service import build_template
    company_id = request.args.get("company_id")
    try:
        company_id = int(company_id) if company_id else None
    except (TypeError, ValueError):
        return jsonify({"error": "validation",
                        "message": "company_id must be a number."}), 400
    return send_file(
        BytesIO(build_template(company_id=company_id)), as_attachment=True,
        download_name="Driver_Assignee_Import_Template.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument"
                 ".spreadsheetml.sheet")


@bp.route("/drivers/import", methods=["POST"])
@api_auth_required("driver.create")
def driver_import_api(api_user):
    """Validate (and, only with commit=1, save) a filled-in template.

    Multipart: `file` (.xlsx), `commit` ("1" to save), optional
    `company_id` -- when given, every row's branch_code must resolve
    to a Branch under that Company, matching the template's own
    scoping. A preview is the default, as for vendors/vehicles --
    uploading the wrong file saves nothing. Existing employee/license
    numbers are skipped and reported, never overwritten.

    Returns {dry_run, total_rows, created, skipped,
             errors: [{row, identifier, problems: [...]}]}.
    An unreadable file, or one missing required columns, is a 400.

    No photo is ever attached by this route -- see
    import_service.py's module docstring. REQUIRE_ASSIGNEE_PHOTO (and,
    if needed, REQUIRE_DRIVER_LICENSE) should be switched off in System
    Administration for the duration of a bulk import.

    Registered BEFORE /drivers/<int:driver_id>: "import" is not an int,
    so the order is not load-bearing today, but keeping the literal
    routes first means a future <employee_number> route cannot capture
    it.

    commit=1 does not save synchronously -- it starts the real import
    on a background thread and returns {job_id} (202) immediately (see
    app/modules/api/import_jobs.py for how progress/result is polled
    afterward). commit=0 (the default, dry-run preview) is unchanged.
    """
    from app.modules.master_data.driver.import_service import import_drivers
    uploaded = request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return jsonify({"error": "validation",
                        "message": "Choose a filled-in template file to "
                                   "upload."}), 400
    dry_run = request.form.get("commit") != "1"
    company_id = request.form.get("company_id")
    try:
        company_id = int(company_id) if company_id else None
    except (TypeError, ValueError):
        return jsonify({"error": "validation",
                        "message": "company_id must be a number."}), 400
    if dry_run:
        try:
            stats = import_drivers(uploaded.stream, dry_run=True,
                                   company_id=company_id)
        except ValueError as exc:      # e.g. missing required columns
            return jsonify({"error": "validation", "message": str(exc)}), 400
        except Exception as exc:       # not an .xlsx, corrupt file, ...
            return jsonify({"error": "validation",
                            "message": f"Could not read the file: {exc}"}), 400
        return jsonify({"dry_run": True, **stats})

    # Refused here rather than started: with a blocker in force the job
    # would run to the end and skip every row for the same reason.
    from app.modules.master_data.driver.import_service import (
        import_blockers)
    blockers = import_blockers()
    if blockers:
        return jsonify({"error": "validation",
                        "message": " ".join(blockers)}), 400

    from flask import current_app
    from app.core.import_jobs.import_job_service import ImportJobService
    from app.core.import_jobs.async_runner import start_import_job
    try:
        total_rows = int(request.form.get("total_rows") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "validation",
                        "message": "total_rows must be a number."}), 400
    file_bytes = uploaded.stream.read()
    job = ImportJobService.create(job_type="driver", total_rows=total_rows,
                                  created_by=api_user.id)
    from app.extensions import db
    db.session.commit()
    start_import_job(current_app._get_current_object(), job.id,
                     import_drivers, file_bytes, company_id=company_id)
    return jsonify({"job_id": job.id}), 202


@bp.route("/drivers/summary", methods=["GET"])
@api_auth_required("driver.view")
def drivers_summary(api_user):
    """Counts for the stat chips.

    Expiring and expired are kept APART. They are two different facts
    needing two different responses -- renew soon, versus stop
    dispatching this person now -- and one combined figure would bury
    the urgent case inside the routine one.

    Drivers with no licence recorded (consultants, third-party delivery)
    count toward neither. Including them would make the chip permanently
    non-zero and therefore ignored.
    """
    from datetime import timedelta

    from app.modules.master_data.driver.service import DriverService

    rows = DriverService().list(include_inactive=True, user=api_user)
    today = date.today()
    threshold = today + timedelta(days=_EXPIRING_DAYS)

    licensed = [d for d in rows if d.license_expiry]
    return jsonify({
        "total": len(rows),
        "active": sum(1 for d in rows if d.status == "ACTIVE"),
        "suspended": sum(1 for d in rows if d.status == "SUSPENDED"),
        "license_expired": sum(1 for d in licensed
                               if d.license_expiry < today),
        "license_expiring": sum(1 for d in licensed
                                if today <= d.license_expiry <= threshold),
    })


@bp.route("/drivers/export.xlsx", methods=["GET"])
@api_auth_required("driver.view")
def drivers_export(api_user):
    """The roster as an Excel file, respecting the active filter.

    Same divergence from Flask as the vehicle export, for the same
    reason: Flask's Export dumps the whole table regardless of what is
    on screen, and handing over the entire roster when the user was
    looking at one branch is what gets noticed in front of a client.
    Clearing the filters still gets everyone.

    No paging. The list caps page_size at 200; inheriting that would
    produce a truncated file that looks complete.
    """
    from io import BytesIO

    from flask import send_file

    from app.core.reporting.generators import generate_driver_list_xlsx

    rows, error = _filtered(api_user)
    if error:
        return error

    filename, xlsx = generate_driver_list_xlsx(rows)
    return send_file(
        BytesIO(xlsx), as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument"
                 ".spreadsheetml.sheet")


def _emergency_contacts(driver):
    """Related Emergency Contact records, keyed by driver id
    (person_record_id FK → drivers.id).

    Separate from the driver's own emergency_contact_person /
    _number columns, which are ALSO shown under the same heading in
    Jinja. Two records of the same fact that can disagree, with nothing
    reconciling them -- mirrored here rather than quietly merged, and
    flagged in docs/parity-driver.md for the client.
    """
    from app.modules.master_data.driver.service import EmergencyContactService
    return [
        {"id": c.id,
         "contact_name": c.contact_name,
         "relationship_type": c.relationship_type,
         "contact_number": c.contact_number}
        for c in EmergencyContactService().list_for_person(driver.id)]


def _assigned_vehicles(driver):
    """Vehicles this person is currently assigned.

    The only place in the system that answers "what is this person
    driving", and what makes the expired-licence flag actionable: an
    expired licence matters precisely because a vehicle is attached to
    it. The id is carried so the client can link back to vehicle
    detail, which is the value of the section.
    """
    from app.modules.master_data.vehicle.models import Vehicle
    rows = (Vehicle.query
            .filter_by(assigned_driver_id=driver.id, is_active=True)
            .order_by(Vehicle.plate_number)
            .all())
    return [
        {"id": v.id,
         "plate_number": v.plate_number or v.conduction_number,
         "brand": v.brand,
         "model": v.model,
         "branch": v.branch.name if v.branch else None,
         # Mirrors vehicles.py's own serialiser exactly (own company_id
         # only, no branch fallback) so this cannot disagree with how
         # the Vehicle list or detail screen shows the same vehicle's
         # Company.
         "company": v.company.short_name if v.company else None,
         "company_id": v.company_id}
        for v in rows]


@bp.route("/drivers/<int:driver_id>", methods=["GET"])
@api_auth_required("driver.view")
def driver_detail(api_user, driver_id):
    """One driver, shaped for the detail screen.

    Built from docs/parity-driver.md §7, itself from
    driver_detail.html. Not from the model: that has 35 columns, and the
    screen shows a specific subset under specific headings.

    `show_license` and `show_business` are decided HERE because
    driver_detail.html decides them in Jinja -- unlike the FORM, which
    decides the same thing in jQuery. The detail screen is the more
    honest implementation of the rule, so the API follows it. Sending
    the decision rather than the raw assignee_type means the client
    cannot re-derive the rule slightly differently and drift.
    """
    from app.modules.master_data.driver.service import DriverService

    d = DriverService().get_visible(driver_id, api_user)
    if d is None:
        # Same 404 a missing record gives, so this cannot be used to
        # discover which ids exist.
        return jsonify({"error": "not_found",
                        "message": "Driver not found or not visible to "
                                   "this account."}), 404

    return jsonify(_serialise_detail(d))


def _serialise_detail(d):
    """One shape for GET, POST and PUT.

    A write that answered in a different shape from the read would make
    the client re-fetch after every save, or worse, render a
    half-populated record from the response it just got.
    """
    return {
        # Basic
        "id": d.id,
        "person_id": d.person_id,
        "employee_number": d.employee_number,
        # The MODEL's own property ("First M. Last Suffix"). The list
        # uses "Last, First M." -- both correct for their screen. What
        # must not happen is a third format invented in the API.
        "full_name": d.full_name,
        "first_name": d.first_name,
        "middle_name": d.middle_name,
        "last_name": d.last_name,
        "suffix": d.suffix,
        "nickname": d.nickname,
        # The ID, not a URL: the client builds the download URL from the
        # attachment endpoint it already uses, so there is one
        # definition of where an attachment lives. Null when absent --
        # 0 would be a valid-looking id that 404s on fetch.
        "photo_attachment_id": d.photo_attachment_id,
        "assignee_type": d.assignee_type,
        "status": d.status,
        # Organization
        "branch": d.branch.name if d.branch else None,
        "branch_id": d.branch_id,
        # The detail shape is also what POST and PUT answer with, so
        # omitting Company here meant the form could not read back what
        # it had just saved.
        # company_id is the record's OWN column -- what the form edits
        # and writes back. The display fields below are the EFFECTIVE
        # values (own, else inherited through the branch). Keeping them
        # apart matters: if company_id returned the inherited value, the
        # form would read it back and the next save would silently turn
        # an inherited Company into an explicitly assigned one.
        "company_id": d.company_id,
        "company": _effective_company(d).get("short_name"),
        "region": _effective_company(d).get("region"),
        "area_district": _effective_company(d).get("area_district"),
        "department": d.department.name if d.department else None,
        "department_id": d.department_id,
        "section": d.section,
        "position": d.position,
        "job_title": d.job_title,
        "cost_center": d.cost_center,
        "employment_status": d.employment_status,
        "employment_type": d.employment_type,
        # License
        "license_number": d.license_number,
        "license_type": d.license_type,
        "license_expiry": d.license_expiry.isoformat()
        if d.license_expiry else None,
        "license_expired": bool(
            d.license_expiry and d.license_expiry < date.today()),
        # Contact. `phone` is labelled "Mobile Number" on screen; the
        # roster distinguishes mobile from office and home.
        "phone": d.phone,
        "office_number": d.office_number,
        "home_number": d.home_number,
        "email": d.email,
        "complete_address": d.complete_address,
        # Business
        "business_name": d.business_name,
        "business_contact_no": d.business_contact_no,
        "business_address": d.business_address,
        # Emergency
        "emergency_contact_person": d.emergency_contact_person,
        "emergency_contact_number": d.emergency_contact_number,
        "emergency_contacts": _emergency_contacts(d),
        # Assignment
        "assigned_vehicles": _assigned_vehicles(d),
        # The linked system account. Deliberately NOT in _WRITABLE
        # below: the link has rules (one account, one assignee; the
        # account must exist and be active) and those live in
        # DriverService.link_user. Letting it through the generic
        # setattr path would be a second door onto the same column that
        # bypasses every one of them.
        "user_id": d.user_id,
        "username": d.user_account.username if d.user_account else None,
        # Section visibility, decided server-side (see docstring).
        "show_license": d.assignee_type == "DRIVER",
        "show_business": d.assignee_type in ("THIRD_PARTY_DELIVERY",
                                             "CONSULTANT"),
    }


# ── Write ───────────────────────────────────────────────────────────────────

#: Fields a client may set. An allow-list, not **payload: `person_id` is
#: GENERATED by the service, and letting a client supply one would break
#: the traceability the generator exists to provide. `id`,
#: `photo_attachment_id` and the audit columns are excluded for the same
#: reason -- they are the system's record of what happened, not input.
_WRITABLE = [
    # Basic
    "employee_number", "first_name", "middle_name", "last_name", "suffix",
    "nickname", "assignee_type", "status",
    # License
    "license_number", "license_expiry", "license_type",
    # Organization
    "branch_id", "company_id", "department_id", "section", "cost_center",
    "position",
    "job_title", "employment_status", "employment_type",
    # Contact
    "phone", "office_number", "home_number", "email", "complete_address",
    "emergency_contact_person", "emergency_contact_number",
    # Business
    "business_name", "business_address", "business_contact_no",
]

#: Labels match the Jinja form's, so both apps report the same problem in
#: the same words.
_COERCER = Coercer(
    ints={"branch_id": "Branch", "company_id": "Company",
          "department_id": "Department"},
    dates={"license_expiry": "License Expiry"},
)

#: Service errors carry no field name, so they would otherwise all land
#: at form level -- "something is wrong" against a six-section form.
_FIELD_FOR_MESSAGE = [
    ("license", "license_number"),
    ("photo", "photo"),
    ("employee number", "employee_number"),
    ("person id", "person_id"),
]


def _field_for(exc):
    """Best-effort attribution of a service error to an input."""
    if isinstance(exc, FieldValueError):
        return exc.field
    text = str(exc).lower()
    for needle, field in _FIELD_FOR_MESSAGE:
        if needle in text:
            return field
    # "_" is the honest answer when the error cannot be attributed:
    # blaming a field that may be correct is worse than form level.
    return "_"


def _read_payload():
    """Fields and an optional photo, from JSON or multipart.

    Returns (payload_dict, photo_file_or_None).

    Multipart values are all strings, which is what the coercer is for;
    JSON may already carry typed values, which it passes through
    untouched.
    """
    if request.files or request.form:
        return dict(request.form), request.files.get("photo")
    return (request.get_json(silent=True) or {}), None


def _write_errors():
    from app.modules.master_data.driver import service as dsvc
    return (FieldValueError, dsvc.DuplicateDriverError,
            dsvc.InvalidAssigneeError,
            # Raised by link_user for the one-account-one-assignee
            # rule. Without it that rule would surface as a 500 with
            # no message the administrator could act on.
            dsvc.DuplicateAssigneeLinkError)


def _validation_response(exc):
    field = _field_for(exc)
    return jsonify({"error": "validation", "message": str(exc),
                    "fields": {field: str(exc)}}), 400


@bp.route("/drivers/creation-requirements", methods=["GET"])
@api_auth_required("driver.create")
def driver_creation_requirements(api_user):
    """Whether Employee Number is currently mandatory for a new driver
    or assignee.

    {require_employee_number}. Same pattern as
    /vehicles/enrollment-requirements: asked by the form on every open
    rather than built into it, so switching REQUIRE_EMPLOYEE_NUMBER in
    System Administration changes what the form shows immediately. The
    backend remains the real gate either way (DriverService.create) --
    this only lets the Employee Number field's required indicator agree
    with it, rather than always claiming the field is mandatory even
    during a migration window where it has deliberately been switched
    off.
    """
    from app.modules.system_admin.services.system_parameter_service import (
        SystemParameterService)
    require_employee_number = SystemParameterService().get(
        "REQUIRE_EMPLOYEE_NUMBER", default=True)
    return jsonify({"require_employee_number": bool(require_employee_number)})


@bp.route("/drivers", methods=["POST"])
@api_auth_required("driver.create")
def create_driver(api_user):
    """Enrol a driver or assignee.

    Wraps DriverService.create, which owns every rule -- including the
    two configurable creation constraints (REQUIRE_DRIVER_LICENSE,
    REQUIRE_ASSIGNEE_PHOTO). Re-checking any of them here would be a
    second definition that drifts from the Jinja form.

    Accepts EITHER JSON or multipart/form-data.

    Both are needed. REQUIRE_ASSIGNEE_PHOTO defaults to strict, and a
    photo can only arrive as a file -- so a JSON-only endpoint could
    never create a driver on a normally-configured install, and would
    work solely during migration with the parameter switched off. That
    is a create endpoint that breaks the moment the client finishes
    migrating, which is exactly when they would stop expecting
    breakage.

    JSON stays supported because the migration importer has no photo to
    send and building a multipart body for a field it does not have
    would be noise.
    """
    from app.modules.master_data.driver.service import DriverService

    payload, photo_file = _read_payload()
    try:
        fields = _COERCER.fields(payload, _WRITABLE)
        # Company replaced Branch as the required org field on the FORM
        # (2026-10-30). The API rule is the broader one: the record must
        # resolve to a Company, whether by company_id or by a branch
        # mapped to one -- see coercion.org_anchor_error.
        from app.modules.api.coercion import org_anchor_error
        anchor_error = org_anchor_error(fields, "assignee")
        if anchor_error:
            return anchor_error
        svc = DriverService()
        driver = svc.create(user=api_user, photo_file=photo_file, **fields)
        # Same separate link step as update() and as Flask's own create
        # route -- see the note there for why user_id is not in
        # _WRITABLE. Without this a new assignee silently loses the
        # system account chosen on the form.
        if payload.get("user_id"):
            driver = svc.link_user(driver.id, payload["user_id"])
    except _write_errors() as exc:
        return _validation_response(exc)
    except TypeError as exc:
        # A required argument the service names positionally.
        return _bad(str(exc))

    return jsonify(_serialise_detail(driver)), 201


@bp.route("/drivers/<int:driver_id>", methods=["PUT", "PATCH"])
@api_auth_required("driver.update")
def update_driver(api_user, driver_id):
    """Partial update.

    Only the keys PRESENT in the payload are applied. A sparse request
    must not blank the fields it omits -- the form posts whole sections,
    and anything else sending a subset would otherwise silently clear
    the rest of the record.
    """
    from app.modules.master_data.driver.service import DriverService

    svc = DriverService()
    # Visibility first, and the same 404 a missing record gives, so a
    # write attempt cannot be used to discover which ids exist.
    if svc.get_visible(driver_id, api_user) is None:
        return jsonify({"error": "not_found",
                        "message": "Driver not found or not visible to "
                                   "this account."}), 404

    payload, photo_file = _read_payload()
    try:
        fields = _COERCER.fields(payload, _WRITABLE)
        driver = svc.update(driver_id, user=api_user, photo_file=photo_file,
                            **fields)
        # The system-account link, applied as a SEPARATE step -- exactly
        # what Flask's Jinja route does (master_data/routes.py). It is
        # kept out of _WRITABLE on purpose: the link has rules (the
        # account must exist and be active; one account links to at most
        # one assignee) that live in DriverService.link_user, and a rule
        # reachable through a second door is not a rule.
        #
        # Presence-checked, not defaulted. This is a PARTIAL update: a
        # payload that omits user_id must leave an existing link alone,
        # or editing an unrelated field would silently unlink someone.
        # An explicit "" or None DOES clear it, which is how the React
        # picker reports "cleared".
        if "user_id" in payload:
            driver = svc.link_user(driver_id, payload.get("user_id") or None)
    except _write_errors() as exc:
        return _validation_response(exc)

    return jsonify(_serialise_detail(driver))



@bp.route("/drivers/<int:driver_id>/print", methods=["GET"])
@api_auth_required("driver.view")
def driver_print(api_user, driver_id):
    """Everything the printable driver sheet needs.

    Same detail payload the screen uses, plus company letterhead and a
    timestamp. The React client lays it out; a second server-rendered
    HTML definition of the record would drift from this one.
    """
    from datetime import datetime
    from app.modules.master_data.driver.service import DriverService

    d = DriverService().get_visible(driver_id, api_user)
    if d is None:
        return jsonify({"error": "not_found",
                        "message": "Driver not found or not visible to "
                                   "this account."}), 404

    from app.modules.api.company_letterhead import company_letterhead

    return jsonify({
        "driver": _serialise_detail(d),
        # The SHARED helper. This hand-rolled block read
        # `address_line`, which is not a CompanyProfile column (the real
        # one is address_line1), so the printed address had always been
        # blank -- the same silent drift company_letterhead's docstring
        # records from ATD, repeated here in a second module.
        "company": company_letterhead(),
        "generated_at": datetime.now().isoformat(),
    })


@bp.route("/drivers/<int:driver_id>/emergency-contacts", methods=["POST"])
@api_auth_required("driver.update")
def driver_emergency_contact_add(api_user, driver_id):
    """Add a related emergency contact on an existing driver.

    Edit-only, matching Jinja: create has no parent id to attach to.
    person_record_id is the driver row id (drivers.id).
    """
    from app.modules.master_data.driver.service import (
        DriverService, EmergencyContactService)

    if DriverService().get_visible(driver_id, api_user) is None:
        return jsonify({"error": "not_found",
                        "message": "Driver not found or not visible to "
                                   "this account."}), 404

    payload, _ = _read_payload()
    name = (payload.get("contact_name") or "").strip()
    if not name:
        return jsonify({"error": "validation",
                        "message": "Contact name is required.",
                        "fields": {"contact_name": "Contact name is required."}}), 400

    contact = EmergencyContactService().create(
        person_record_id=driver_id,
        contact_name=name,
        relationship_type=(payload.get("relationship_type") or None) or None,
        contact_number=(payload.get("contact_number") or None) or None,
    )
    return jsonify({
        "id": contact.id,
        "contact_name": contact.contact_name,
        "relationship_type": contact.relationship_type,
        "contact_number": contact.contact_number,
    }), 201


@bp.route("/drivers/<int:driver_id>/emergency-contacts/<int:contact_id>",
          methods=["DELETE"])
@api_auth_required("driver.update")
def driver_emergency_contact_delete(api_user, driver_id, contact_id):
    """Soft-delete a related emergency contact."""
    from app.modules.master_data.driver.service import (
        DriverService, EmergencyContactService)
    from app.modules.master_data.driver.models import EmergencyContact

    if DriverService().get_visible(driver_id, api_user) is None:
        return jsonify({"error": "not_found",
                        "message": "Driver not found or not visible to "
                                   "this account."}), 404

    contact = EmergencyContact.query.filter_by(
        id=contact_id, person_record_id=driver_id).first()
    if contact is None:
        return jsonify({"error": "not_found",
                        "message": "Emergency contact not found."}), 404

    EmergencyContactService().delete(contact_id)
    return jsonify({"ok": True})



@bp.route("/drivers/<int:driver_id>/deactivate", methods=["POST"])
@api_auth_required("driver.delete")
def deactivate_driver(api_user, driver_id):
    """Soft-deactivate a driver (is_active=False).

    Matches Jinja master_data.driver_deactivate. Status can still be
    ACTIVE/SUSPENDED/INACTIVE independently; this removes the row from
    the default active roster.
    """
    from app.modules.master_data.driver.service import DriverService

    svc = DriverService()
    if svc.get_visible(driver_id, api_user) is None:
        return jsonify({"error": "not_found",
                        "message": "Driver not found or not visible to "
                                   "this account."}), 404
    svc.deactivate(driver_id)
    return jsonify({"ok": True})
