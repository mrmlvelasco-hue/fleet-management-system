"""Driver / Assignee bulk import from a fill-in Excel workbook.

Deliberately the same shape as the vendor and vehicle importers
(app/modules/master_data/vendor/import_service.py,
app/modules/master_data/vehicle/import_service.py) -- the client asked
to "proceed in the same process of vendor and vehicle upload" for
master-data creation week:

  * build_template()  -> the expected headers, one clearly-marked example
    row, and a Reference sheet with every column's rule plus this
    install's own Branch/Department codes and the valid lookup values,
    so nobody fills it in by guessing.
  * import_drivers()  -> validates (and, unless dry_run, saves) a
    filled-in workbook, reporting per-row problems instead of failing the
    whole file on one bad cell.

Rules agreed with the client (same as vendor/vehicle):
  * An employee_number or license_number that already exists is SKIPPED
    and reported. An import never changes an existing driver/assignee --
    corrections go through the Driver/Assignee form, where they are
    deliberate and audited one at a time.
  * A row that fails validation is skipped; the rest still import.
  * dry_run (the default upstream) runs EVERY check and writes nothing.

Lookup columns (branch_code, department_code, assignee_type, status) are
matched by CODE. Company is the exception: Company rows have no code and
their short names repeat (one per Region / Area), so the `company_id`
column takes the Company's unique ID, listed with its label on the
Reference sheet (UAT gap review G8, 2026-12-08 -- the import used to
require branch_code, and Branch is being retired).

**Photo is deliberately NOT a template column.** DriverService.create()
requires a photo file for every new record while System Parameter
REQUIRE_ASSIGNEE_PHOTO is at its default (True) -- and a bulk Excel
upload has no way to carry a photo per row. This importer calls
DriverService.create() exactly as /api/v1/drivers POST's own JSON path
already does for this same situation (see that route's docstring: "JSON
stays supported because the migration importer has no photo to send"),
so the established, pre-existing design is: turn REQUIRE_ASSIGNEE_PHOTO
(and, if the client's roster has no licenses on file yet,
REQUIRE_DRIVER_LICENSE) OFF in System Administration for the duration of
the bulk upload, then back ON afterward. The Driver/Assignee list's
`has_photo` column (see app/modules/api/drivers.py) exists for exactly
this follow-up: finding every imported record that still needs a photo
attached one at a time via Edit Driver. The Reference sheet below says
this plainly so it is not a surprise mid-import.
"""
import re
from io import BytesIO

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

from app.extensions import db
from app.modules.master_data.vehicle.import_coercion import (
    CoercionError, clean as _clean, coerce_date)

ASSIGNEE_TYPES = ("DRIVER", "EMPLOYEE", "THIRD_PARTY_DELIVERY", "CONSULTANT")
STATUSES = ("ACTIVE", "INACTIVE", "SUSPENDED")

# (column header, required?, human-readable note for the Reference sheet)
TEMPLATE_COLUMNS = [
    ("employee_number", False, "Unique employee number, e.g. EMP-0001. An "
                               "employee number already in the system is "
                               "skipped, never overwritten. Required "
                               "unless System Parameter "
                               "REQUIRE_EMPLOYEE_NUMBER has been switched "
                               "off for this import."),
    ("first_name", True, "Given name."),
    ("last_name", True, "Surname."),
    ("middle_name", False, "Shown as a middle initial on printed forms."),
    ("suffix", False, "e.g. Jr., Sr., III."),
    ("nickname", False, ""),
    ("assignee_type", False, "DRIVER, EMPLOYEE, THIRD_PARTY_DELIVERY or "
                             "CONSULTANT. Blank = DRIVER."),
    ("company_id", False, "The Company's ID number -- see Valid Company "
                          "IDs below. Short names repeat across Regions "
                          "and Areas, so the ID is what identifies one. "
                          "Blank = the Company selected on the import "
                          "screen, else the Branch's own Company."),
    ("branch_code", False, "Optional (legacy). Older templates may still "
                           "carry it; its Company must match the row's."),
    ("department_code", False, "See Department codes below. Looked up "
                               "within the row's own Company (or Branch)."),
    ("section", False, ""),
    ("position", False, ""),
    ("job_title", False, "Used on the PM Work Order report's Assignee "
                         "Position field; kept separate from Position."),
    ("cost_center", False, ""),
    ("employment_status", False, ""),
    ("employment_type", False, ""),
    ("license_number", False, "Required when assignee_type = DRIVER, "
                              "unless System Parameter "
                              "REQUIRE_DRIVER_LICENSE has been switched "
                              "off for this import."),
    ("license_expiry", False, "Date, e.g. 2027-05-15. Same requirement as "
                              "license_number."),
    ("license_type", False, "Same requirement as license_number."),
    ("phone", False, "Mobile number."),
    ("office_number", False, ""),
    ("home_number", False, ""),
    ("email", False, "e.g. juan.delacruz@client.ph"),
    ("complete_address", False, ""),
    ("emergency_contact_person", False, ""),
    ("emergency_contact_number", False, ""),
    ("business_name", False, "For THIRD_PARTY_DELIVERY / CONSULTANT "
                             "assignees representing an outside business."),
    ("business_address", False, ""),
    ("business_contact_no", False, ""),
    ("status", False, "ACTIVE, INACTIVE or SUSPENDED. Blank = ACTIVE."),
]

REQUIRED_COLUMNS = [c for c, required, _ in TEMPLATE_COLUMNS if required]

#: The model columns each plain-text template column writes to straight
#: through. Lengths are read from the model at import time, so a widened
#: column needs no change here.
_TEXT_FIELDS = (
    "employee_number", "first_name", "last_name", "middle_name", "suffix",
    "nickname", "section", "position", "job_title", "cost_center",
    "employment_status", "employment_type", "license_number",
    "license_type", "phone", "office_number", "home_number", "email",
    "complete_address", "emergency_contact_person",
    "emergency_contact_number", "business_name", "business_address",
    "business_contact_no",
)

# Deliberately loose: catches "not-an-email" and "a@b" typos without
# rejecting real-world addresses a strict RFC pattern would.
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_EXAMPLE_EMPLOYEE_NUMBER = "EXAMPLE-0001"


def _column_lengths():
    from app.modules.master_data.driver.models import Driver
    out = {}
    for name in _TEXT_FIELDS:
        length = getattr(Driver.__table__.columns[name].type, "length", None)
        if length:
            out[name] = length
    return out


def build_template(company_id: int = None) -> bytes:
    """Build the fill-in workbook.

    company_id, when given, scopes the "Valid Branch codes" reference
    list to branches under that Company, matching import_drivers()'s
    own scoping so the template only ever offers branch codes that
    will actually be accepted. Omitted, every active Branch is listed
    (unchanged, pre-existing behaviour).
    """
    from app.modules.master_data.org.models import Branch, Department

    wb = Workbook()
    ws = wb.active
    ws.title = "Drivers"

    headers = [c for c, _, _ in TEMPLATE_COLUMNS]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F3B4D")
    required_fill = PatternFill("solid", fgColor="7A1F1F")
    for idx, (name, required, _note) in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = ws.cell(row=1, column=idx)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = required_fill if required else header_fill
        ws.column_dimensions[cell.column_letter].width = max(16, len(name) + 6)

    example = {
        "employee_number": _EXAMPLE_EMPLOYEE_NUMBER, "first_name": "Juan",
        "last_name": "Dela Cruz", "middle_name": "Santos", "suffix": "",
        "nickname": "Johnny", "assignee_type": "DRIVER",
        "branch_code": "", "department_code": "", "section": "Logistics",
        "position": "Driver", "job_title": "Company Driver",
        "cost_center": "", "employment_status": "REGULAR",
        "employment_type": "FULL_TIME", "license_number": "N01-23-456789",
        "license_expiry": "2027-05-15", "license_type": "PROFESSIONAL",
        "phone": "0917 000 0000", "office_number": "", "home_number": "",
        "email": "juan.delacruz@example.ph",
        "complete_address": "123 Example St., Muntinlupa",
        "emergency_contact_person": "Maria Dela Cruz",
        "emergency_contact_number": "0918 000 0000", "business_name": "",
        "business_address": "", "business_contact_no": "", "status": "ACTIVE",
    }
    from app.modules.master_data.org.models import OrgCompany
    from app.core.company_resolution import company_label
    company_query = OrgCompany.query
    if company_id is not None:
        company_query = company_query.filter_by(id=company_id)
    companies = company_query.order_by(OrgCompany.short_name,
                                       OrgCompany.id).all()
    example["company_id"] = companies[0].id if companies else ""
    first_branch_query = Branch.query.filter_by(is_active=True)
    if company_id is not None:
        first_branch_query = first_branch_query.filter_by(
            company_id=company_id)
    first_branch = first_branch_query.order_by(Branch.code).first()
    # Branch is optional now; the example leaves it blank so a new file
    # is filed by Company alone.
    example["branch_code"] = ""
    ws.append([example.get(h, "") for h in headers])
    for idx in range(1, len(headers) + 1):
        ws.cell(row=2, column=idx).font = Font(italic=True, color="888888")
    ws.cell(row=3, column=1).value = (
        "^ Delete this example row before uploading.")
    ws.cell(row=3, column=1).font = Font(italic=True, bold=True, color="C00000")
    ws.freeze_panes = "A2"

    ref = wb.create_sheet("Reference")
    ref.append(["Column", "Required", "Notes"])
    for c in ref[1]:
        c.font = Font(bold=True)
    lengths = _column_lengths()
    for name, required, note in TEMPLATE_COLUMNS:
        limit = f" Max {lengths[name]} characters." if name in lengths else ""
        ref.append([name, "YES" if required else "optional", note + limit])
    ref.column_dimensions["A"].width = 24
    ref.column_dimensions["B"].width = 12
    ref.column_dimensions["C"].width = 90

    ref.append([])
    ref.append(["Photos are not uploaded here -- see the module notes "
               "(ask your implementer) for how to add each person's "
               "photo after this import, or how to temporarily switch "
               "off the photo requirement for this batch."])
    ref.cell(ref.max_row, 1).font = Font(italic=True, bold=True)

    ref.append([])
    ref.append(["Valid assignee_type values:"])
    ref.cell(ref.max_row, 1).font = Font(bold=True)
    for t in ASSIGNEE_TYPES:
        ref.append([t])

    ref.append([])
    ref.append(["Valid status values:"])
    ref.cell(ref.max_row, 1).font = Font(bold=True)
    for s in STATUSES:
        ref.append([s])

    ref.append([])
    ref.append(["Valid Company IDs (use the number in company_id):"])
    ref.cell(ref.max_row, 1).font = Font(bold=True)
    for c in companies:
        ref.append([c.id, company_label(c)])

    ref.append([])
    ref.append(["Valid Branch codes (optional, legacy):"])
    ref.cell(ref.max_row, 1).font = Font(bold=True)
    branch_query = Branch.query.filter_by(is_active=True)
    if company_id is not None:
        branch_query = branch_query.filter_by(company_id=company_id)
    for b in branch_query.order_by(Branch.code).all():
        ref.append([b.code, b.name])

    ref.append([])
    ref.append(["Valid Department codes (code is unique per Branch):"])
    ref.cell(ref.max_row, 1).font = Font(bold=True)
    for d in Department.query.filter_by(is_active=True).order_by(
            Department.code).all():
        ref.append([d.code, d.name,
                   d.branch.code if d.branch else ""])

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def import_blockers() -> list:
    """Reasons this install cannot import ANY driver row right now.

    Distinct from a row's own problems: nothing in the file can fix
    these, so reporting them once per row (313 identical lines, as UAT
    saw on 2026-11-14) hides the one thing the administrator has to do.
    The preview returns them as `blockers`, and the commit route refuses
    outright while any exist -- Review said "184 ready", the import then
    created 0, because only DriverService.create() knew about the rule.

    Read per call, like the service does: flipping the parameter has to
    take effect on the very next upload.
    """
    from app.modules.system_admin.services.system_parameter_service import (
        SystemParameterService)
    if SystemParameterService().get("REQUIRE_ASSIGNEE_PHOTO", default=True):
        return [
            "Nothing can be imported while the System Parameter "
            "REQUIRE_ASSIGNEE_PHOTO is on: every new driver or assignee "
            "must have a photo, and an Excel file cannot carry one. An "
            "administrator can switch it off in System Administration > "
            "System Parameters for this import and back on afterwards; "
            "each person's photo is then added from Edit Driver."]
    return []


def import_drivers(file_stream, dry_run: bool = True,
                   company_id: int = None, progress_callback=None) -> dict:
    """Validate (and optionally save) a filled-in template.

    company_id, when given, restricts which branches a row's
    branch_code may resolve to: the branch must belong to that
    Company, or the row is rejected with a distinct "does not belong
    to the selected Company" message (as opposed to a branch_code
    that is entirely unknown, which keeps its own "unknown branch
    code" message). Omitted (the default), behaviour is unchanged --
    every existing caller/test is unaffected.

    progress_callback, when given, is called as progress_callback(n)
    after every data row is counted -- n is stats["total_rows"] so
    far, i.e. "rows processed", not a percentage. Only the background
    async-import path (commit=1) passes one; the synchronous dry-run
    preview has no caller that needs it and omitting it changes
    nothing for every existing test/caller.

    Returns {total_rows, created, skipped, errors: [{row, identifier,
    problems}]} -- the vendor/vehicle importers' shape, so the React
    page and its result table are shared.
    """
    from app.modules.master_data.driver.models import Driver
    from app.modules.master_data.driver.service import (
        DriverService, DuplicateDriverError, InvalidAssigneeError)
    from app.modules.master_data.org.models import Branch, Department

    wb = load_workbook(file_stream, data_only=True)
    ws = wb["Drivers"] if "Drivers" in wb.sheetnames else wb[wb.sheetnames[0]]

    header_row = [(_clean(c.value) or "").lower() or None for c in ws[1]]
    missing = [c for c in REQUIRED_COLUMNS if c not in header_row]
    if missing:
        raise ValueError(
            f"The uploaded file is missing required column(s): "
            f"{', '.join(missing)}. Please start from the downloaded "
            f"template.")
    idx = {name: i for i, name in enumerate(header_row) if name}

    from app.modules.system_admin.services.system_parameter_service import (
        SystemParameterService)
    # Read ONCE per import call, not per row -- the file is a single
    # batch processed under one setting, and re-querying per row would
    # be pointless cost for a value that cannot change mid-upload.
    # Default stays strict, matching every other System Parameter this
    # importer depends on (REQUIRE_ASSIGNEE_PHOTO, REQUIRE_DRIVER_LICENSE).
    require_employee_number = SystemParameterService().get(
        "REQUIRE_EMPLOYEE_NUMBER", default=True)
    # The same rule DriverService.create() enforces, applied here so the
    # preview refuses exactly the rows a commit would.
    require_driver_license = SystemParameterService().get(
        "REQUIRE_DRIVER_LICENSE", default=True)

    all_branches = {b.code.upper(): b for b in Branch.query.all() if b.code}
    if company_id is None:
        branches = all_branches
    else:
        branches = {b.code.upper(): b
                   for b in Branch.query.filter_by(
                       company_id=company_id).all() if b.code}
    from app.modules.master_data.org.models import OrgCompany
    from app.core.company_resolution import effective_company_id
    companies = {c.id: c for c in OrgCompany.query.all()}
    departments_by_branch = {}
    departments_by_company = {}
    for d in Department.query.all():
        if d.code:
            departments_by_branch.setdefault(d.branch_id, {})[
                d.code.upper()] = d.id
            dept_company = effective_company_id(d)
            if dept_company is not None:
                departments_by_company.setdefault(dept_company, {})[
                    d.code.upper()] = d.id
    existing_employee_numbers = {
        e.upper() for (e,) in
        db.session.query(Driver.employee_number).all() if e}
    existing_license_numbers = {
        l.upper() for (l,) in
        db.session.query(Driver.license_number).all() if l}
    lengths = _column_lengths()
    seen_employee_numbers = set()
    seen_license_numbers = set()

    stats = {"total_rows": 0, "created": 0, "skipped": 0, "errors": [],
             "created_items": [], "blockers": import_blockers()}
    svc = DriverService()

    for row_number, row in enumerate(ws.iter_rows(min_row=2, values_only=True),
                                     start=2):
        if row is None or all(_clean(v) is None for v in row):
            continue
        get = lambda col: (_clean(row[idx[col]])
                           if col in idx and idx[col] < len(row) else None)

        employee_number = get("employee_number")
        # The template's own example row and its "delete me" note are
        # never data, even when someone forgets to delete them.
        if (employee_number == _EXAMPLE_EMPLOYEE_NUMBER
                or (employee_number or "").startswith("^ Delete")):
            continue

        stats["total_rows"] += 1
        if progress_callback is not None:
            progress_callback(stats["total_rows"])
        errors = []
        first_name = get("first_name")
        last_name = get("last_name")
        identifier = (employee_number or
                     f"{first_name or ''} {last_name or ''}".strip() or
                     "(blank)")

        if not employee_number:
            if require_employee_number:
                errors.append("employee_number is required")
        if not first_name:
            errors.append("first_name is required")
        if not last_name:
            errors.append("last_name is required")

        values = {f: get(f) for f in _TEXT_FIELDS}
        for field, limit in lengths.items():
            if values[field] and len(values[field]) > limit:
                errors.append(f"{field} must be at most {limit} characters "
                              f"(has {len(values[field])})")

        if employee_number:
            key = employee_number.upper()
            if key in seen_employee_numbers:
                errors.append(
                    f"employee_number '{employee_number}' appears more "
                    f"than once in this file -- only the first row is used")
            elif key in existing_employee_numbers:
                errors.append(
                    f"employee_number '{employee_number}' already exists "
                    f"-- skipped, the existing record was not changed")
            seen_employee_numbers.add(key)

        license_number = values["license_number"]
        if license_number:
            lkey = license_number.upper()
            if lkey in seen_license_numbers:
                errors.append(
                    f"license_number '{license_number}' appears more "
                    f"than once in this file -- only the first row is used")
            elif lkey in existing_license_numbers:
                errors.append(
                    f"license_number '{license_number}' already exists "
                    f"-- skipped, the existing record was not changed")
            seen_license_numbers.add(lkey)

        assignee_type = (get("assignee_type") or "DRIVER").upper()
        if assignee_type not in ASSIGNEE_TYPES:
            errors.append(f"assignee_type '{assignee_type}' must be one of "
                          f"{', '.join(ASSIGNEE_TYPES)}")

        status = (get("status") or "ACTIVE").upper()
        if status not in STATUSES:
            errors.append(f"status '{status}' must be one of "
                          f"{', '.join(STATUSES)}")

        email = values["email"]
        if email and not _EMAIL.match(email):
            errors.append(f"email '{email}' is not a valid email address")

        # ── Company, then the optional legacy Branch ────────────────
        row_company_id = None
        raw_company = row[idx["company_id"]] if (
            "company_id" in idx and idx["company_id"] < len(row)) else None
        raw_company = _clean(raw_company) if not isinstance(
            raw_company, (int, float)) else raw_company
        if raw_company not in (None, ""):
            try:
                as_number = float(raw_company)
                if as_number != int(as_number):
                    raise ValueError
                row_company_id = int(as_number)
            except (TypeError, ValueError):
                errors.append(
                    f"company_id '{raw_company}' must be the Company's ID "
                    f"number -- see Valid Company IDs on the Reference "
                    f"sheet")
            else:
                if row_company_id not in companies:
                    errors.append(f"unknown company_id '{row_company_id}'")
                    row_company_id = None
                elif (company_id is not None
                      and row_company_id != company_id):
                    errors.append(
                        f"company_id '{row_company_id}' is not the "
                        f"selected Company")
                    row_company_id = None
            company_cell_ok = row_company_id is not None
        else:
            company_cell_ok = False
            row_company_id = company_id

        branch_code = get("branch_code")
        branch = None
        if branch_code:
            branch = branches.get(branch_code.upper())
            if branch is None:
                if branch_code.upper() in all_branches:
                    errors.append(
                        f"branch_code '{branch_code}' does not belong to "
                        f"the selected Company")
                else:
                    errors.append(f"unknown branch code '{branch_code}'")
            elif (company_cell_ok and branch.company_id is not None
                  and branch.company_id != row_company_id):
                errors.append(
                    f"branch_code '{branch_code}' belongs to a different "
                    f"Company than company_id '{row_company_id}'")
                branch = None
        if row_company_id is None and branch is not None:
            # Older, branch-only file: the Branch's own Company.
            row_company_id = branch.company_id
        if (row_company_id is None and branch is None and not branch_code
                and raw_company in (None, "")):
            errors.append(
                "company_id is required (or, in an older file, a "
                "branch_code)")

        department_id = None
        department_code = get("department_code")
        if department_code:
            key = department_code.upper()
            if branch is not None:
                department_id = departments_by_branch.get(
                    branch.id, {}).get(key)
            if department_id is None and row_company_id is not None:
                department_id = departments_by_company.get(
                    row_company_id, {}).get(key)
            if department_id is None:
                if branch is None and row_company_id is None:
                    errors.append(
                        "department_code given without a resolvable "
                        "company_id or branch_code")
                else:
                    where = (f"branch '{branch_code}'" if branch is not None
                             else f"company_id '{row_company_id}'")
                    errors.append(
                        f"unknown department code '{department_code}' for "
                        f"{where}")

        license_expiry = None
        try:
            license_expiry = coerce_date(get("license_expiry"),
                                         "license_expiry")
        except CoercionError as exc:
            errors.append(str(exc))

        if (require_driver_license and assignee_type == "DRIVER"
                and not (license_number and license_expiry
                         and values["license_type"])):
            errors.append(
                "license_number, license_expiry and license_type are "
                "required for a DRIVER-type assignee (a blank "
                "assignee_type means DRIVER)")

        if errors:
            stats["skipped"] += 1
            stats["errors"].append({"row": row_number,
                                    "identifier": identifier,
                                    "problems": errors})
            continue

        if dry_run:
            stats["created"] += 1
            stats["created_items"].append(
                {"row": row_number, "identifier": identifier})
            continue

        try:
            optional = {f: values[f] for f in _TEXT_FIELDS
                        if f not in ("employee_number", "first_name",
                                    "last_name", "license_number",
                                    "license_type") and values[f]}
            optional["status"] = status
            if department_id:
                optional["department_id"] = department_id
            if row_company_id is not None:
                optional["company_id"] = row_company_id
            driver = svc.create(
                employee_number=employee_number, first_name=first_name,
                last_name=last_name,
                branch_id=branch.id if branch is not None else None,
                assignee_type=assignee_type,
                license_number=license_number,
                license_expiry=license_expiry,
                license_type=values["license_type"],
                photo_file=None, **optional)
            # Guarded: with REQUIRE_EMPLOYEE_NUMBER off, employee_number
            # may legitimately be None for this row.
            if employee_number:
                existing_employee_numbers.add(employee_number.upper())
            if license_number:
                existing_license_numbers.add(license_number.upper())
            stats["created"] += 1
            stats["created_items"].append(
                {"row": row_number, "identifier": identifier})
        except (DuplicateDriverError, InvalidAssigneeError) as exc:
            db.session.rollback()
            stats["skipped"] += 1
            stats["errors"].append({"row": row_number,
                                    "identifier": identifier,
                                    "problems": [str(exc)]})
        except Exception as exc:  # one bad row must not kill the batch
            db.session.rollback()
            stats["skipped"] += 1
            stats["errors"].append({"row": row_number,
                                    "identifier": identifier,
                                    "problems": [f"unexpected error: {exc}"]})

    return stats
