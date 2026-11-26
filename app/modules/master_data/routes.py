"""Master Data blueprint — all 10 modules (org, reference, asset masters).
Thin controllers: parse → service → render. All business logic in services."""
from datetime import date, datetime

from flask import (Blueprint, render_template, redirect, url_for,
                   flash, request, jsonify, send_from_directory, current_app,
                   abort)
from flask_login import login_required, current_user

from app.core.security.decorators import require_permission
from app.core.security.registry import registry
from app.core.attachments.service import AttachmentService, AttachmentError
from app.core.attachments.models import Attachment
from app.core.validation.date_utils import (
    parse_form_date, DateFormatError, RequiredFieldError)
from app.modules.system_admin.services.lookup_service import (
    LookupService, registry as lookup_registry)
from app.modules.master_data.org.models import Branch, Department, BusinessUnit
from app.modules.master_data.org.service import (
    BranchService, DepartmentService, BusinessUnitService, DuplicateCodeError)
from app.modules.master_data.reference.models import VehicleType, MaintenanceType
from app.modules.master_data.reference.service import (
    VehicleTypeService, MaintenanceTypeService)
from app.modules.master_data.vehicle.models import Vehicle
from app.modules.master_data.vehicle.service import (
    VehicleService, DuplicateVehicleError, InvalidVehicleDataError,
    BrandRequiredError, ModelRequiredError, InvalidBrandError,
    InvalidModelError, ModelBrandMismatchError)
from app.modules.master_data.vehicle_brand.models import (
    VehicleBrand, VehicleModel)
from app.modules.master_data.vehicle_brand.service import (
    VehicleBrandService, VehicleModelService,
    DuplicateBrandError, DuplicateModelError)
from app.modules.master_data.driver.models import Driver
from app.modules.master_data.driver.service import (
    DriverService, DuplicateDriverError, InvalidAssigneeError,
    DuplicateAssigneeLinkError, EmergencyContactService)
from app.modules.master_data.tire.models import Tire
from app.modules.master_data.tire.service import TireService, DuplicateSerialError
from app.modules.master_data.battery.models import Battery
from app.modules.master_data.battery.service import BatteryService
from app.modules.master_data.vendor.models import Vendor
from app.modules.master_data.vendor.service import VendorService
from app.extensions import db
import os

bp = Blueprint("master_data", __name__, url_prefix="/master",
               template_folder="templates")

# ── Register permissions ───────────────────────────────────────────────────
for _mod in ["vehicle", "driver", "tire", "battery", "vendor",
             "branch", "department", "businessunit",
             "vehicletype", "maintenancetype",
             "vehiclebrand", "vehiclemodel",
             "region", "areadistrict", "orgcompany"]:
    for _act in ["view", "create", "update", "delete"]:
        _code = f"{_mod}.{_act}"
        registry.register(_code, _mod, _act, f"{_act.title()} {_mod}")
for _act in ["upload", "delete"]:
    registry.register(f"attachment.{_act}", "attachment", _act,
                      f"{_act.title()} attachments")

# Lookup-driven dropdowns for Vehicle/Driver masters (idempotent seed via
# `flask seed all` -> sync_lookups()).
for _code, _desc, _order in [
    ("DIESEL", "Diesel", 1), ("GASOLINE", "Gasoline", 2),
    ("ELECTRIC", "Electric", 3), ("HYBRID", "Hybrid", 4), ("LPG", "LPG Gas", 5),
]:
    lookup_registry.register("FUEL_TYPE", _code, _desc, _order)

# Transmission -- was a hardcoded ['MANUAL','AUTOMATIC','CVT'] list inline
# in vehicle_form.html rather than a real Lookup, which is exactly why the
# importer's raw Excel text ("Manual") had nothing canonical to resolve
# against. Registered like FUEL_TYPE so both behave identically and the
# options stay extensible without a code change.
for _code, _desc, _order in [
    ("MANUAL", "Manual", 1), ("AUTOMATIC", "Automatic", 2),
    ("CVT", "CVT", 3),
]:
    lookup_registry.register("TRANSMISSION", _code, _desc, _order)

# Attachment document types. The OR and CR are the two people actually
# come looking for on a vehicle -- both arrive as scans, and before this
# nothing recorded which file was which, so the report could only show
# an undifferentiated gallery labelled by filename.
#
# Registered as a Lookup rather than an enum so the client can add types
# (deed of sale, LTO inspection report, gate pass) through Lookup
# Maintenance without a code release.
for _code, _desc, _order in [
    ("OR", "OR — Official Receipt", 1),
    ("CR", "CR — Certificate of Registration", 2),
    ("INSURANCE", "Insurance Policy", 3),
    ("DEED_OF_SALE", "Deed of Sale", 4),
    ("INSPECTION", "LTO Inspection Report", 5),
    # Front and back get their own codes: the Vehicle Assignment Memo's
    # Conforme page shows them side by side and labelled, which a
    # generic PHOTO type cannot distinguish.
    ("PHOTO_FRONT", "Vehicle Photo — Front", 6),
    ("PHOTO_BACK", "Vehicle Photo — Back", 7),
    ("PHOTO", "Vehicle Photo (other)", 8),
    ("OTHER", "Other Document", 99),
]:
    lookup_registry.register("ATTACHMENT_DOC_TYPE", _code, _desc, _order)

# Assignment Classification for the Vehicle Assignment Memo. Inherited
# from the legacy system, so the four values below seed the starting set
# -- but they live in Lookup Maintenance from here on, so entitlement
# categories can be renamed or extended when policy changes without
# needing a code release.
for _code, _desc, _order in [
    ("PERK", "Perk (Officer, Director, GM, GSM, Senior Manager)", 1),
    ("TOOL_OF_THE_TRADE",
     "Tool of the Trade (SM, BDM, FMM, SOOM, KAM, TSM, ADM, BDO, TSO, "
     "Channel Manager, Fleet Manager)", 2),
    ("OPERATIONS_SERVICE_UNIT",
     "Operations Service Unit (Pre-seller, Salesman, Marketing Services / "
     "Postmix Technician, Department Service Unit)", 3),
    ("EDS_UNIT",
     "EDS Unit (EDS-SR, MR-EDS, TPD, Business Partner, Operator)", 4),
]:
    lookup_registry.register("ASSIGNMENT_CLASSIFICATION", _code, _desc, _order)

for _code, _desc, _order in [
    ("SEDAN", "Sedan", 1), ("SUV", "SUV", 2), ("VAN", "Van", 3),
    ("PICKUP", "Pickup", 4), ("TRUCK", "Truck", 5), ("MOTORCYCLE", "Motorcycle", 6),
    ("BUS", "Bus", 7), ("OTHER", "Other", 8),
]:
    lookup_registry.register("VEHICLE_BODY_TYPE", _code, _desc, _order)

for _code, _desc, _order in [
    ("LIGHT_FLEET", "Light Fleet", 1), ("HEAVY_FLEET", "Heavy Fleet", 2),
    ("EXECUTIVE", "Executive", 3), ("POOL", "Pool", 4), ("OTHER", "Other", 5),
]:
    lookup_registry.register("COMPONENT_GROUP", _code, _desc, _order)

for _code, _desc, _order in [
    ("PROFESSIONAL", "Professional", 1),
    ("NON_PROFESSIONAL", "Non-Professional", 2),
    ("STUDENT_PERMIT", "Student Permit", 3),
]:
    lookup_registry.register("LICENSE_TYPE", _code, _desc, _order)

for _code, _desc, _order in [
    ("LIGHT", "Light Vehicle", 1), ("HEAVY", "Heavy Vehicle", 2),
    ("MOTORCYCLE", "Motorcycle", 3), ("SPECIAL", "Special Purpose", 4),
]:
    lookup_registry.register("VEHICLE_CATEGORY", _code, _desc, _order)

for _code, _desc, _order in [
    ("GOODS", "Goods", 1), ("SERVICES", "Services", 2), ("BOTH", "Both", 3),
]:
    lookup_registry.register("VENDOR_TYPE", _code, _desc, _order)

for _code, _desc, _order in [
    ("RADIAL", "Radial", 1), ("BIAS", "Bias", 2),
]:
    lookup_registry.register("TIRE_TYPE", _code, _desc, _order)

# Tire & battery reference lists (2026-10-15). Admin-maintained in
# Configuration > Lookups like every other code table: these are only the
# starting values. The MO Tire & Battery Work section and the tire/battery
# forms read their dropdowns from here, so "Bridgestone" and "BRIDGESTONE"
# can never become two brands in a report.
for _order, (_code, _desc) in enumerate([
    ("BRIDGESTONE", "Bridgestone"), ("GOODYEAR", "Goodyear"),
    ("MICHELIN", "Michelin"), ("YOKOHAMA", "Yokohama"),
    ("DUNLOP", "Dunlop"), ("TOYO", "Toyo"), ("CONTINENTAL", "Continental"),
    ("HANKOOK", "Hankook"), ("GT_RADIAL", "GT Radial"),
    ("MAXXIS", "Maxxis"), ("FIRESTONE", "Firestone"), ("OTHER", "Other"),
], start=1):
    lookup_registry.register("TIRE_BRAND", _code, _desc, _order)

for _order, _size in enumerate([
    "175/65 R14", "185/60 R15", "185/65 R15", "195/65 R15", "205/65 R15",
    "205/55 R16", "215/65 R16", "215/70 R16", "225/70 R17", "265/65 R17",
    "265/60 R18", "195 R15C", "7.00-15", "7.50-16",
], start=1):
    lookup_registry.register("TIRE_SIZE", _size, _size, _order)

for _order, (_code, _desc) in enumerate([
    ("MOTOLITE", "Motolite"), ("AMARON", "Amaron"), ("OUTLAST", "Outlast"),
    ("GS_YUASA", "GS Yuasa"), ("ENEROC", "Eneroc"), ("PANASONIC", "Panasonic"),
    ("OTHER", "Other"),
], start=1):
    lookup_registry.register("BATTERY_BRAND", _code, _desc, _order)

for _order, (_code, _desc) in enumerate([
    ("NS40ZL", "NS40ZL · 12 V 35 Ah"), ("NS60", "NS60 · 12 V 45 Ah"),
    ("2SM", "2SM · 12 V 65 Ah"), ("3SM", "3SM · 12 V 80 Ah"),
    ("DIN55", "DIN55 · 12 V 55 Ah"), ("DIN66", "DIN66 · 12 V 66 Ah"),
    ("N70", "N70 · 12 V 70 Ah"), ("N100", "N100 · 12 V 100 Ah"),
], start=1):
    lookup_registry.register("BATTERY_MODEL", _code, _desc, _order)

# Wheel positions, front to back, spare last. Configurable so trucks with
# dual rear wheels (RLO/RLI/RRO/RRI) or extra axles can be added.
for _order, (_code, _desc) in enumerate([
    ("FL", "Front left"), ("FR", "Front right"),
    ("RL", "Rear left"), ("RR", "Rear right"),
    ("RLO", "Rear left outer"), ("RLI", "Rear left inner"),
    ("RRI", "Rear right inner"), ("RRO", "Rear right outer"),
    ("SPARE", "Spare"),
], start=1):
    lookup_registry.register("WHEEL_POSITION", _code, _desc, _order)

for _code, _desc, _order in [
    ("TRANSFER", "Transfer", 1), ("DISPATCH", "Dispatch", 2),
    ("RETURN", "Return", 3), ("OTHER", "Other", 4),
]:
    lookup_registry.register("MOVEMENT_TYPE", _code, _desc, _order)

for _code, _desc, _order in [
    ("LOW", "Low", 1), ("MEDIUM", "Medium", 2), ("HIGH", "High", 3),
]:
    lookup_registry.register("PM_PRIORITY", _code, _desc, _order)

for _code, _desc, _order in [
    ("PM", "Preventive Maintenance", 1), ("CM", "Corrective Maintenance", 2),
    ("INSP", "Inspection", 3), ("AR", "Accident Repair", 4),
    ("RC", "Recall Campaign", 5), ("PD", "Predictive Maintenance (Future)", 6),
]:
    lookup_registry.register("MAINTENANCE_CATEGORY", _code, _desc, _order)

for _code, _desc, _order in [
    ("PARTS", "Parts", 1), ("LABOR", "Labor", 2), ("TIRES", "Tires", 3),
    ("BATTERY", "Battery", 4), ("OIL", "Oil", 5), ("LUBRICANTS", "Lubricants", 6),
    ("EXTERNAL_SERVICES", "External Services", 7), ("TOWING", "Towing", 8),
    ("MISC", "Miscellaneous", 9),
]:
    lookup_registry.register("EXPENSE_CATEGORY", _code, _desc, _order)

for _code, _desc, _order in [
    ("COMPANY", "Company Expense", 1), ("DEPARTMENT", "Department Expense", 2),
    ("EMPLOYEE", "Employee Charge", 3), ("INSURANCE_CLAIM", "Insurance Claim", 4),
    ("WARRANTY_CLAIM", "Warranty Claim", 5), ("VENDOR_WARRANTY", "Vendor Warranty", 6),
    ("ACCIDENT_CLAIM", "Accident Claim", 7), ("OTHERS", "Others", 8),
]:
    lookup_registry.register("CHARGE_TO", _code, _desc, _order)

for _code, _desc, _order in [
    ("EMPLOYEE", "Employee", 1), ("THIRD_PARTY_DELIVERY", "Third Party Delivery", 2),
    ("CONSULTANT", "Consultant", 3), ("DRIVER", "Driver", 4),
]:
    lookup_registry.register("ASSIGNEE_TYPE", _code, _desc, _order)

for _code, _desc, _order in [
    ("ACTIVE", "Active", 1), ("ON_LEAVE", "On Leave", 2),
    ("RESIGNED", "Resigned", 3), ("TERMINATED", "Terminated", 4),
    ("RETIRED", "Retired", 5),
]:
    lookup_registry.register("EMPLOYMENT_STATUS", _code, _desc, _order)

for _code, _desc, _order in [
    ("REGULAR", "Regular", 1), ("PROBATIONARY", "Probationary", 2),
    ("CONTRACTUAL", "Contractual", 3), ("PROJECT_BASED", "Project-Based", 4),
]:
    lookup_registry.register("EMPLOYMENT_TYPE", _code, _desc, _order)


# ── Helpers ────────────────────────────────────────────────────────────────

def _flash_confirm_script():
    return """<script>
document.querySelectorAll("form.fms-confirm").forEach(function(f){
  f.addEventListener("submit",function(e){e.preventDefault();
  Swal.fire({title:f.dataset.confirm,icon:"warning",showCancelButton:true,
  confirmButtonText:"Yes"}).then(function(r){if(r.isConfirmed)f.submit();});});});
</script>"""


def _attachment_rows(table, ref_id):
    return AttachmentService().list_for(table, ref_id)


# ── Branches ───────────────────────────────────────────────────────────────

@bp.route("/branches")
@login_required
@require_permission("branch.view")
def branch_list():
    items = BranchService().list(include_inactive=True)
    return render_template("master_data/branch_list.html", items=items)


@bp.route("/branches/new", methods=["GET", "POST"])
@login_required
@require_permission("branch.create")
def branch_new():
    if request.method == "POST":
        try:
            BranchService().create(**_branch_fields())
            flash("Branch created.", "success")
            return redirect(url_for("master_data.branch_list"))
        except DuplicateCodeError as e:
            flash(str(e), "danger")
    return render_template("master_data/branch_form.html",
                           item=None, title="New Branch")


@bp.route("/branches/<int:bid>/edit", methods=["GET", "POST"])
@login_required
@require_permission("branch.update")
def branch_edit(bid):
    item = db.session.get(Branch, bid)
    if request.method == "POST":
        BranchService().update(bid, **_branch_fields())
        flash("Branch updated.", "success")
        return redirect(url_for("master_data.branch_list"))
    return render_template("master_data/branch_form.html",
                           item=item, title=f"Edit Branch — {item.code}")


@bp.route("/branches/<int:bid>/deactivate", methods=["POST"])
@login_required
@require_permission("branch.delete")
def branch_deactivate(bid):
    BranchService().deactivate(bid)
    flash("Branch deactivated.", "info")
    return redirect(url_for("master_data.branch_list"))


def _branch_fields():
    return {k: request.form.get(k, "")
            for k in ["code", "name", "address", "city", "phone", "email"]}


# ── Departments ────────────────────────────────────────────────────────────

@bp.route("/departments")
@login_required
@require_permission("department.view")
def department_list():
    items = DepartmentService().list(include_inactive=True)
    branches = BranchService().list()
    return render_template("master_data/department_list.html",
                           items=items, branches=branches)


@bp.route("/departments/new", methods=["GET", "POST"])
@login_required
@require_permission("department.create")
def department_new():
    if request.method == "POST":
        try:
            DepartmentService().create(
                code=request.form["code"], name=request.form["name"],
                branch_id=int(request.form["branch_id"]),
                cost_center=(request.form.get("cost_center") or "").strip() or None,
                description=request.form.get("description", ""))
            flash("Department created.", "success")
            return redirect(url_for("master_data.department_list"))
        except DuplicateCodeError as e:
            flash(str(e), "danger")
    return render_template("master_data/department_form.html",
                           item=None, title="New Department")


@bp.route("/departments/<int:did>/edit", methods=["GET", "POST"])
@login_required
@require_permission("department.update")
def department_edit(did):
    item = db.session.get(Department, did)
    if request.method == "POST":
        DepartmentService().update(
            did, name=request.form["name"],
            cost_center=(request.form.get("cost_center") or "").strip() or None,
            description=request.form.get("description", ""))
        flash("Department updated.", "success")
        return redirect(url_for("master_data.department_list"))
    return render_template("master_data/department_form.html",
                           item=item,
                           title=f"Edit Department — {item.code}")


@bp.route("/departments/<int:did>/deactivate", methods=["POST"])
@login_required
@require_permission("department.delete")
def department_deactivate(did):
    DepartmentService().deactivate(did)
    flash("Department deactivated.", "info")
    return redirect(url_for("master_data.department_list"))


# ── Business Units ─────────────────────────────────────────────────────────

@bp.route("/business-units")
@login_required
@require_permission("businessunit.view")
def businessunit_list():
    items = BusinessUnitService().list(include_inactive=True)
    return render_template("master_data/businessunit_list.html", items=items)


@bp.route("/business-units/new", methods=["GET", "POST"])
@login_required
@require_permission("businessunit.create")
def businessunit_new():
    if request.method == "POST":
        try:
            BusinessUnitService().create(
                code=request.form["code"], name=request.form["name"],
                description=request.form.get("description", ""))
            flash("Business unit created.", "success")
            return redirect(url_for("master_data.businessunit_list"))
        except DuplicateCodeError as e:
            flash(str(e), "danger")
    return render_template("master_data/businessunit_form.html",
                           item=None, title="New Business Unit")


@bp.route("/business-units/<int:bid>/edit", methods=["GET", "POST"])
@login_required
@require_permission("businessunit.update")
def businessunit_edit(bid):
    item = db.session.get(BusinessUnit, bid)
    if request.method == "POST":
        BusinessUnitService().update(
            bid, name=request.form["name"],
            description=request.form.get("description", ""))
        flash("Business unit updated.", "success")
        return redirect(url_for("master_data.businessunit_list"))
    return render_template("master_data/businessunit_form.html",
                           item=item, title=f"Edit — {item.code}")


@bp.route("/business-units/<int:bid>/deactivate", methods=["POST"])
@login_required
@require_permission("businessunit.delete")
def businessunit_deactivate(bid):
    BusinessUnitService().deactivate(bid)
    flash("Business unit deactivated.", "info")
    return redirect(url_for("master_data.businessunit_list"))


# ── Vehicle Types ──────────────────────────────────────────────────────────

@bp.route("/vehicle-types")
@login_required
@require_permission("vehicletype.view")
def vehicletype_list():
    items = VehicleTypeService().list(include_inactive=True)
    return render_template("master_data/vehicletype_list.html", items=items)


@bp.route("/vehicle-types/new", methods=["GET", "POST"])
@login_required
@require_permission("vehicletype.create")
def vehicletype_new():
    from app.modules.system_admin.services.lookup_service import LookupService
    categories = LookupService().get_by_type_with_fallback("VEHICLE_CATEGORY")
    if request.method == "POST":
        try:
            VehicleTypeService().create(
                code=request.form["code"], name=request.form["name"],
                category=request.form["category"],
                description=request.form.get("description", ""))
            flash("Vehicle type created.", "success")
            return redirect(url_for("master_data.vehicletype_list"))
        except DuplicateCodeError as e:
            flash(str(e), "danger")
    return render_template("master_data/vehicletype_form.html",
                           item=None, categories=categories,
                           title="New Vehicle Type")


@bp.route("/vehicle-types/<int:vid>/edit", methods=["GET", "POST"])
@login_required
@require_permission("vehicletype.update")
def vehicletype_edit(vid):
    from app.modules.system_admin.services.lookup_service import LookupService
    categories = LookupService().get_by_type_with_fallback("VEHICLE_CATEGORY")
    item = db.session.get(VehicleType, vid)
    if request.method == "POST":
        VehicleTypeService().update(
            vid, name=request.form["name"],
            category=request.form["category"],
            description=request.form.get("description", ""))
        flash("Vehicle type updated.", "success")
        return redirect(url_for("master_data.vehicletype_list"))
    return render_template("master_data/vehicletype_form.html",
                           item=item, categories=categories,
                           title=f"Edit — {item.code}")


@bp.route("/vehicle-types/<int:vid>/deactivate", methods=["POST"])
@login_required
@require_permission("vehicletype.delete")
def vehicletype_deactivate(vid):
    VehicleTypeService().deactivate(vid)
    flash("Vehicle type deactivated.", "info")
    return redirect(url_for("master_data.vehicletype_list"))


# ── Maintenance Types ──────────────────────────────────────────────────────

@bp.route("/maintenance-types")
@login_required
@require_permission("maintenancetype.view")
def maintenancetype_list():
    items = MaintenanceTypeService().list(include_inactive=True)
    return render_template("master_data/maintenancetype_list.html",
                           items=items)


@bp.route("/maintenance-types/new", methods=["GET", "POST"])
@login_required
@require_permission("maintenancetype.create")
def maintenancetype_new():
    from app.modules.system_admin.services.lookup_service import LookupService
    categories = LookupService().get_by_type_with_fallback("MAINTENANCE_CATEGORY")
    if request.method == "POST":
        try:
            MaintenanceTypeService().create(
                code=request.form["code"], name=request.form["name"],
                category=request.form["category"],
                description=request.form.get("description", ""))
            flash("Maintenance type created.", "success")
            return redirect(url_for("master_data.maintenancetype_list"))
        except DuplicateCodeError as e:
            flash(str(e), "danger")
    return render_template("master_data/maintenancetype_form.html",
                           item=None, categories=categories,
                           title="New Maintenance Type")


@bp.route("/maintenance-types/<int:mid>/edit", methods=["GET", "POST"])
@login_required
@require_permission("maintenancetype.update")
def maintenancetype_edit(mid):
    from app.modules.system_admin.services.lookup_service import LookupService
    categories = LookupService().get_by_type_with_fallback("MAINTENANCE_CATEGORY")
    item = db.session.get(MaintenanceType, mid)
    if request.method == "POST":
        MaintenanceTypeService().update(
            mid, name=request.form["name"],
            category=request.form["category"],
            description=request.form.get("description", ""))
        flash("Maintenance type updated.", "success")
        return redirect(url_for("master_data.maintenancetype_list"))
    return render_template("master_data/maintenancetype_form.html",
                           item=item, categories=categories,
                           title=f"Edit — {item.code}")


@bp.route("/maintenance-types/<int:mid>/deactivate", methods=["POST"])
@login_required
@require_permission("maintenancetype.delete")
def maintenancetype_deactivate(mid):
    MaintenanceTypeService().deactivate(mid)
    flash("Maintenance type deactivated.", "info")
    return redirect(url_for("master_data.maintenancetype_list"))


# ── Vendors ────────────────────────────────────────────────────────────────

@bp.route("/vendors")
@login_required
@require_permission("vendor.view")
def vendor_list():
    items = VendorService().list(include_inactive=True, user=current_user)
    return render_template("master_data/vendor_list.html", items=items)


@bp.route("/vendors/new", methods=["GET", "POST"])
@login_required
@require_permission("vendor.create")
def vendor_new():
    from app.modules.system_admin.services.lookup_service import LookupService
    vendor_types = LookupService().get_by_type_with_fallback("VENDOR_TYPE")
    if request.method == "POST":
        try:
            vendor = VendorService().create(**_vendor_fields())
            branch_ids = [int(b) for b in request.form.getlist("branch_ids")]
            if branch_ids:
                VendorService().assign_branches(vendor.id, branch_ids)
            flash("Vendor created.", "success")
            return redirect(url_for("master_data.vendor_list"))
        except Exception as e:
            flash(str(e), "danger")
    return render_template("master_data/vendor_form.html",
                           item=None, vendor_types=vendor_types,
                           title="New Vendor")


@bp.route("/vendors/<int:vid>/edit", methods=["GET", "POST"])
@login_required
@require_permission("vendor.update")
def vendor_edit(vid):
    from app.modules.system_admin.services.lookup_service import LookupService
    vendor_types = LookupService().get_by_type_with_fallback("VENDOR_TYPE")
    item = VendorService().get_visible(vid, current_user)
    if item is None:
        abort(403)
    if request.method == "POST":
        VendorService().update(vid, **_vendor_fields(include_code=False))
        branch_ids = [int(b) for b in request.form.getlist("branch_ids")]
        VendorService().assign_branches(vid, branch_ids)
        flash("Vendor updated.", "success")
        return redirect(url_for("master_data.vendor_list"))
    return render_template("master_data/vendor_form.html",
                           item=item, vendor_types=vendor_types,
                           title=f"Edit — {item.code}")


@bp.route("/vendors/<int:vid>/deactivate", methods=["POST"])
@login_required
@require_permission("vendor.delete")
def vendor_deactivate(vid):
    VendorService().deactivate(vid)
    flash("Vendor deactivated.", "info")
    return redirect(url_for("master_data.vendor_list"))


@bp.route("/vendors/<int:vid>/contacts", methods=["POST"])
@login_required
@require_permission("vendor.update")
def vendor_contact_add(vid):
    from app.modules.master_data.vendor.service import VendorContactService
    f = request.form
    if f.get("contact_name"):
        VendorContactService().create(
            vendor_id=vid, contact_name=f["contact_name"],
            tel_number=f.get("tel_number") or None,
            cel_number=f.get("cel_number") or None,
            email=f.get("email") or None, position=f.get("position") or None)
        flash("Contact added.", "success")
    return redirect(url_for("master_data.vendor_edit", vid=vid))


@bp.route("/vendors/<int:vid>/contacts/<int:cid>/delete", methods=["POST"])
@login_required
@require_permission("vendor.update")
def vendor_contact_delete(vid, cid):
    from app.modules.master_data.vendor.service import VendorContactService
    VendorContactService().delete(cid)
    flash("Contact removed.", "info")
    return redirect(url_for("master_data.vendor_edit", vid=vid))


def _vendor_fields(include_code=True):
    fields = ["name", "address", "city", "phone", "email",
              "tin", "contact_person", "vendor_type"]
    if include_code:
        fields = ["code"] + fields
    return {k: request.form.get(k, "") for k in fields}


# ── Vehicle Brands ───────────────────────────────────────────────────────────

@bp.route("/vehicle-brands")
@login_required
@require_permission("vehiclebrand.view")
def vehiclebrand_list():
    items = VehicleBrandService().list(include_inactive=True)
    return render_template("master_data/vehiclebrand_list.html", items=items)


@bp.route("/vehicle-brands/new", methods=["GET", "POST"])
@login_required
@require_permission("vehiclebrand.create")
def vehiclebrand_new():
    if request.method == "POST":
        try:
            VehicleBrandService().create(name=request.form["name"])
            flash("Vehicle brand created.", "success")
            return redirect(url_for("master_data.vehiclebrand_list"))
        except DuplicateBrandError as e:
            flash(str(e), "danger")
    return render_template("master_data/vehiclebrand_form.html",
                           item=None, title="New Vehicle Brand")


@bp.route("/vehicle-brands/<int:bid>/edit", methods=["GET", "POST"])
@login_required
@require_permission("vehiclebrand.update")
def vehiclebrand_edit(bid):
    item = db.session.get(VehicleBrand, bid)
    if item is None:
        flash("Vehicle brand not found.", "warning")
        return redirect(url_for("master_data.vehiclebrand_list"))
    if request.method == "POST":
        try:
            VehicleBrandService().update(bid, name=request.form["name"])
            flash("Vehicle brand updated.", "success")
            return redirect(url_for("master_data.vehiclebrand_list"))
        except DuplicateBrandError as e:
            flash(str(e), "danger")
    return render_template("master_data/vehiclebrand_form.html",
                           item=item, title=f"Edit — {item.name}")


@bp.route("/vehicle-brands/<int:bid>/deactivate", methods=["POST"])
@login_required
@require_permission("vehiclebrand.delete")
def vehiclebrand_deactivate(bid):
    VehicleBrandService().deactivate(bid)
    flash("Vehicle brand deactivated.", "info")
    return redirect(url_for("master_data.vehiclebrand_list"))


# ── Vehicle Models ───────────────────────────────────────────────────────────

@bp.route("/vehicle-models")
@login_required
@require_permission("vehiclemodel.view")
def vehiclemodel_list():
    brand_id = request.args.get("brand_id", type=int)
    items = VehicleModelService().list(brand_id=brand_id, include_inactive=True)
    filter_brand = (db.session.get(VehicleBrand, brand_id)
                    if brand_id else None)
    return render_template("master_data/vehiclemodel_list.html",
                           items=items, filter_brand=filter_brand)


@bp.route("/vehicle-models/new", methods=["GET", "POST"])
@login_required
@require_permission("vehiclemodel.create")
def vehiclemodel_new():
    brands = VehicleBrandService().list()
    preselect_brand_id = request.args.get("brand_id", type=int)
    if request.method == "POST":
        try:
            brand_id = int(request.form["brand_id"])
            VehicleModelService().create(
                brand_id=brand_id, name=request.form["name"])
            flash("Vehicle model created.", "success")
            return redirect(url_for("master_data.vehiclemodel_list",
                                    brand_id=brand_id))
        except DuplicateModelError as e:
            flash(str(e), "danger")
            preselect_brand_id = int(request.form.get("brand_id") or 0) or None
    return render_template("master_data/vehiclemodel_form.html",
                           item=None, brands=brands, title="New Vehicle Model",
                           preselect_brand_id=preselect_brand_id)


@bp.route("/vehicle-models/<int:mid>/edit", methods=["GET", "POST"])
@login_required
@require_permission("vehiclemodel.update")
def vehiclemodel_edit(mid):
    item = db.session.get(VehicleModel, mid)
    brands = VehicleBrandService().list()
    if item is None:
        flash("Vehicle model not found.", "warning")
        return redirect(url_for("master_data.vehiclemodel_list"))
    if request.method == "POST":
        try:
            VehicleModelService().update(mid, name=request.form["name"])
            flash("Vehicle model updated.", "success")
            return redirect(url_for("master_data.vehiclemodel_list"))
        except DuplicateModelError as e:
            flash(str(e), "danger")
    return render_template("master_data/vehiclemodel_form.html",
                           item=item, brands=brands,
                           title=f"Edit — {item.name}")


@bp.route("/vehicle-models/<int:mid>/deactivate", methods=["POST"])
@login_required
@require_permission("vehiclemodel.delete")
def vehiclemodel_deactivate(mid):
    VehicleModelService().deactivate(mid)
    flash("Vehicle model deactivated.", "info")
    return redirect(url_for("master_data.vehiclemodel_list"))


# ── Vehicles ───────────────────────────────────────────────────────────────

@bp.route("/vehicles")
@login_required
@require_permission("vehicle.view")
def vehicle_list():
    show_disposed = request.args.get("show_disposed") == "1"
    items = VehicleService().list(include_inactive=True, user=current_user,
                                  include_disposed=show_disposed)
    # Filter dropdown options -- real data, not placeholder-only <select>
    # elements. Branch and Vehicle Type come from the same master lists
    # used everywhere else in the app; Status is the fixed set of values
    # the column actually holds.
    from app.modules.master_data.org.service import BranchService
    from app.modules.master_data.reference.service import VehicleTypeService
    branches = BranchService().list()
    vehicle_types = VehicleTypeService().list()
    statuses = ["ACTIVE", "INACTIVE", "IN_REPAIR", "DISPOSED"]

    # So the "Show/Hide Disposed Vehicles" toggle can say how many it
    # actually found -- without this, clicking it when there happen to
    # be zero disposed vehicles looks exactly like the click did
    # nothing, which is indistinguishable from a broken filter.
    all_including_disposed = VehicleService().list(
        include_inactive=True, user=current_user, include_disposed=True)
    disposed_count = sum(1 for v in all_including_disposed
                        if v.status == "DISPOSED")

    return render_template("master_data/vehicle_list.html", items=items,
                           show_disposed=show_disposed,
                           branches=branches, vehicle_types=vehicle_types,
                           statuses=statuses, disposed_count=disposed_count)


@bp.route("/reports/vehicle-activity-history")
@login_required
@require_permission("reportvehicleactivity.view")
def report_vehicle_activity_history():
    """Vehicle Activity History Report — full lifecycle timeline,
    utilization summary, and outlet/custodian history for one or more
    selected vehicles by plate number. Reuses the exact same service and
    template partial as the single-vehicle Vehicle Profile print, so a
    person can pull this for one vehicle or compare several at once."""
    from app.core.vehicle_activity_history_service import (
        VehicleActivityHistoryService)

    vehicle_ids = [int(v) for v in request.args.getlist("vehicle_ids") if v]
    vehicles = []
    if vehicle_ids:
        vehicles = [v for v in
                   (VehicleService().get_visible(vid, current_user)
                   for vid in vehicle_ids) if v is not None]

    activity_svc = VehicleActivityHistoryService()
    sections = []
    for v in vehicles:
        rows = activity_svc.get_activity_rows(v)
        sections.append({
            "vehicle": v, "activity_rows": rows,
            "utilization": activity_svc.get_utilization_summary(v, rows),
            "outlet_history": activity_svc.get_outlet_history(v),
        })

    return render_template("master_data/report_vehicle_activity_history.html",
                           sections=sections, selected_ids=vehicle_ids,
                           generated_at=datetime.now())


@bp.route("/reports/vehicle-activity-history/export.xlsx")
@login_required
@require_permission("reportvehicleactivity.view")
def report_vehicle_activity_history_export():
    from flask import send_file
    from io import BytesIO
    from app.core.reporting.generators import (
        generate_vehicle_activity_history_xlsx)
    vehicle_ids = [int(v) for v in request.args.getlist("vehicle_ids") if v]
    filename, data = generate_vehicle_activity_history_xlsx(
        vehicle_ids, user=current_user)
    return send_file(BytesIO(data), as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument"
                              ".spreadsheetml.sheet")


@bp.route("/vehicles/import/template")
@login_required
@require_permission("vehicle.create")
def vehicle_import_template():
    """Download the fill-in Excel template, pre-loaded with this
    install's own valid Vehicle Type and Branch codes."""
    from flask import send_file
    from io import BytesIO
    from app.modules.master_data.vehicle.import_service import build_template
    data = build_template()
    return send_file(
        BytesIO(data), as_attachment=True,
        download_name="Vehicle_Import_Template.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument"
                 ".spreadsheetml.sheet")


@bp.route("/vehicles/import", methods=["GET", "POST"])
@login_required
@require_permission("vehicle.create")
def vehicle_import():
    from app.modules.master_data.vehicle.import_service import import_vehicles
    result = None
    was_dry_run = True
    if request.method == "POST":
        upload = request.files.get("file")
        if not upload or not upload.filename:
            flash("Please choose a filled-in template file to upload.",
                  "warning")
        else:
            # Default to a preview: nothing is written unless the person
            # explicitly ticks "import for real", so an accidental
            # upload of the wrong file can't create hundreds of vehicles.
            was_dry_run = request.form.get("commit") != "1"
            try:
                result = import_vehicles(upload.stream,
                                         dry_run=was_dry_run)
                if was_dry_run:
                    flash(f"Preview only — nothing saved. "
                         f"{result['created']} row(s) would import, "
                         f"{result['skipped']} would be skipped.", "info")
                else:
                    flash(f"Import complete: {result['created']} vehicle(s) "
                         f"created, {result['skipped']} skipped.", "success")
            except Exception as exc:
                flash(str(exc), "danger")
    return render_template("master_data/vehicle_import.html",
                           result=result, was_dry_run=was_dry_run)


@bp.route("/vehicles/history-migration/template")
@login_required
@require_permission("historymigration.import")
def vehicle_history_import_template():
    from flask import send_file
    from io import BytesIO
    from app.modules.history_migration.import_service import build_template
    data = build_template()
    return send_file(
        BytesIO(data), as_attachment=True,
        download_name="Vehicle_History_Migration_Template.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument"
                "spreadsheetml.sheet")


@bp.route("/vehicles/history-migration", methods=["GET", "POST"])
@login_required
@require_permission("historymigration.import")
def vehicle_history_import():
    from app.modules.history_migration.import_service import (
        import_vehicle_history)
    from app.modules.history_migration.models import HistoricalImportBatch
    from app.modules.user_management.models import User

    result = None
    was_dry_run = True
    if request.method == "POST":
        upload = request.files.get("file")
        if not upload or not upload.filename:
            flash("Please choose a filled-in template file to upload.",
                 "warning")
        else:
            # Default to a preview: nothing is written unless the
            # person explicitly ticks "import for real", matching the
            # vehicle importer's own safety pattern -- an accidental
            # upload of the wrong file can't create hundreds of
            # historical records.
            was_dry_run = request.form.get("commit") != "1"
            try:
                result = import_vehicle_history(
                    upload.stream, dry_run=was_dry_run,
                    filename=upload.filename, user_id=current_user.id)
                if was_dry_run:
                    flash(f"Preview only — nothing saved. "
                         f"{result['maintenance']['created']} maintenance "
                         f"record(s) and "
                         f"{result['registration']['created']} "
                         f"registration record(s) would import.", "info")
                else:
                    flash(f"Import complete: "
                         f"{result['maintenance']['created']} maintenance "
                         f"record(s) and "
                         f"{result['registration']['created']} "
                         f"registration record(s) created.", "success")
            except Exception as exc:
                flash(str(exc), "danger")

    batches = (HistoricalImportBatch.query
              .order_by(HistoricalImportBatch.imported_at.desc())
              .limit(30).all())
    users = {u.id: u for u in User.query.all()}
    return render_template("master_data/vehicle_history_import.html",
                           result=result, was_dry_run=was_dry_run,
                           batches=batches, users=users)


@bp.route("/vehicles/history-migration/<int:batch_id>/delete",
         methods=["POST"])
@login_required
@require_permission("historymigration.import")
def vehicle_history_delete_batch(batch_id):
    """Undo one bad historical upload -- removes exactly the rows that
    one file created, across both Maintenance and Registration history
    at once."""
    from app.modules.history_migration.import_service import (
        delete_historical_batch)
    count = delete_historical_batch(batch_id)
    if count:
        flash(f"Removed {count} historical record(s) from that upload.",
             "success")
    else:
        flash("That batch was not found — it may already have been "
             "removed.", "warning")
    return redirect(url_for("master_data.vehicle_history_import"))


@bp.route("/vehicles/<int:vid>/print")
@login_required
@require_permission("vehicle.view")
def vehicle_print(vid):
    """Vehicle Profile — corporate letterhead print/PDF: vehicle photo,
    full specs, and complete Maintenance Order history (all statuses, not
    just completed, so it doubles as a service-record report)."""
    from app.modules.system_admin.services.company_service import (
        CompanyProfileService)

    item = VehicleService().get_visible(vid, current_user)
    if item is None:
        abort(403)

    company = CompanyProfileService().get()
    attachments = _attachment_rows("vehicles", vid)

    mo_history = []
    try:
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder)
        mo_history = (MaintenanceOrder.query
                     .filter_by(vehicle_id=vid)
                     .order_by(MaintenanceOrder.scheduled_date.desc())
                     .all())
    except Exception:
        pass

    from app.core.vehicle_activity_history_service import (
        VehicleActivityHistoryService)
    activity_svc = VehicleActivityHistoryService()
    activity_rows = activity_svc.get_activity_rows(item)
    utilization = activity_svc.get_utilization_summary(item, activity_rows)
    outlet_history = activity_svc.get_outlet_history(item)

    # Code -> human label, so the report can head each group with
    # "CR — Certificate of Registration" rather than the bare code.
    # Read from Lookup Maintenance, so a type the client adds later
    # gets a proper heading with no template change.
    doc_type_labels = {row.code: row.description
                       for row in AttachmentService().document_types()}

    return render_template("master_data/vehicle_print.html", item=item,
                           company=company, attachments=attachments,
                           attachment_doc_types=doc_type_labels,
                           mo_history=mo_history,
                           activity_rows=activity_rows,
                           utilization=utilization,
                           outlet_history=outlet_history,
                           generated_at=datetime.now())


@bp.route("/vehicles/register-report")
@login_required
@require_permission("reportvehicleregister.view")
def vehicle_register_report():
    """Vehicle Register Details report — legacy VEMS layout: one section
    per branch, one row per vehicle. Printable via the browser (Ctrl+P /
    the page's Print button) and exportable to Excel from the same page."""
    from app.modules.master_data.vehicle.report_service import (
        VehicleRegisterReportService)
    groups = VehicleRegisterReportService().get_grouped(user=current_user)
    return render_template("master_data/vehicle_register_report.html",
                           groups=groups,
                           generated_at=datetime.now())


@bp.route("/vehicles/register-report/export.xlsx")
@login_required
@require_permission("reportvehicleregister.view")
def vehicle_register_report_export():
    from flask import send_file
    from io import BytesIO
    from app.core.reporting.generators import generate_vehicle_register_xlsx

    filename, xlsx_bytes = generate_vehicle_register_xlsx(user=current_user)
    return send_file(
        BytesIO(xlsx_bytes), as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument"
                 ".spreadsheetml.sheet")


@bp.route("/vehicles/<int:vid>")
@login_required
@require_permission("vehicle.view")
def vehicle_detail(vid):
    item = VehicleService().get_visible(vid, current_user)
    if item is None:
        abort(403)
    attachments = _attachment_rows("vehicles", vid)
    maintenance_history = []
    registration_history = []
    try:
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder)
        maintenance_history = (MaintenanceOrder.query
                              .filter_by(vehicle_id=vid, status="COMPLETED")
                              .order_by(MaintenanceOrder.completed_date.desc())
                              .all())
    except Exception:
        pass  # transactions module may not be loaded in older phases
    try:
        from app.modules.transactions.vehicle_registration.models import (
            VehicleRegistration)
        registration_history = (VehicleRegistration.query
                               .filter_by(vehicle_id=vid)
                               .order_by(VehicleRegistration.id.desc())
                               .all())
    except Exception:
        pass

    registration_status = None
    try:
        from app.modules.registration_config.service import (
            RegistrationDueCalculationService)
        registration_status = RegistrationDueCalculationService().get_due_status(item)
    except Exception:
        pass

    return render_template("master_data/vehicle_detail.html",
                           item=item, vehicle=item, attachments=attachments,
                           maintenance_history=maintenance_history,
                           registration_history=registration_history,
                           registration_status=registration_status)


@bp.route("/vehicles/<int:vid>/clone")
@login_required
@require_permission("vehicle.create")
def vehicle_clone(vid):
    """Pre-fills the New Vehicle form with an existing vehicle's data —
    unique identifiers (plate/conduction/chassis/engine numbers) are
    deliberately left blank so the clone can't collide with the original."""
    from app.modules.maintenance_config.service import PMScheduleService
    from app.modules.master_data.vehicle_brand.service import VehicleBrandService
    from app.core.validation.form_echo import FormEcho
    clone_data = VehicleService().get_clone_data(vid)
    if not clone_data:
        abort(404)
    branch = (db.session.get(Branch, clone_data["branch_id"])
             if clone_data.get("branch_id") else None)
    item = FormEcho(clone_data, branch=branch)
    flash("Reviewing a clone of this vehicle — unique fields (Plate, "
         "Conduction, Chassis, Engine numbers) have been cleared; fill "
         "in new ones before saving.", "info")
    return render_template(
        "master_data/vehicle_form.html", item=item,
        vtypes=VehicleTypeService().list(), vehicle_types=VehicleTypeService().list(),
        departments=DepartmentService().list(), bus=BusinessUnitService().list(),
        fuel_types=LookupService().get_by_type("FUEL_TYPE"),
        transmissions=LookupService().get_by_type_with_fallback("TRANSMISSION"),
        vehicle_body_types=LookupService().get_by_type_with_fallback("VEHICLE_BODY_TYPE"),
        component_groups=LookupService().get_by_type_with_fallback("COMPONENT_GROUP"),
        pm_schedules=PMScheduleService().list(),
        vehicle_brands=VehicleBrandService().list(),
        brand_ids_by_name={b.name: b.id for b in VehicleBrandService().list()},
        error_field=None, title="New Vehicle (Cloned)")


@bp.route("/vehicles/new", methods=["GET", "POST"])
@login_required
@require_permission("vehicle.create")
def vehicle_new():
    from app.modules.maintenance_config.service import PMScheduleService
    from app.modules.master_data.vehicle_brand.service import VehicleBrandService
    from app.core.validation.form_echo import FormEcho
    vtypes = VehicleTypeService().list()
    departments = DepartmentService().list()
    bus = BusinessUnitService().list()
    fuel_types = LookupService().get_by_type("FUEL_TYPE")
    transmissions = LookupService().get_by_type_with_fallback("TRANSMISSION")
    vehicle_body_types = LookupService().get_by_type_with_fallback("VEHICLE_BODY_TYPE")
    component_groups = LookupService().get_by_type_with_fallback("COMPONENT_GROUP")
    pm_schedules = []
    vehicle_brands = VehicleBrandService().list()
    brand_ids_by_name = {b.name: b.id for b in vehicle_brands}
    item = None
    error_field = None
    if request.method == "POST":
        try:
            VehicleService().create(**_vehicle_fields(), strict=True)
            flash("Vehicle created.", "success")
            return redirect(url_for("master_data.vehicle_list"))
        except (DuplicateVehicleError, InvalidVehicleDataError,
                DateFormatError, RequiredFieldError,
                BrandRequiredError, ModelRequiredError, InvalidBrandError,
                InvalidModelError, ModelBrandMismatchError) as e:
            flash(str(e), "danger")
            error_field = _guess_error_field(e)
            branch = None
            if request.form.get("branch_id"):
                branch = db.session.get(Branch, int(request.form["branch_id"]))
            item = FormEcho(request.form, branch=branch)
    return render_template("master_data/vehicle_form.html",
                           item=item, vtypes=vtypes, vehicle_types=vtypes,
                           departments=departments,
                           bus=bus, fuel_types=fuel_types, transmissions=transmissions,
                           vehicle_body_types=vehicle_body_types,
                           component_groups=component_groups,
                           pm_schedules=pm_schedules,
                           vehicle_brands=vehicle_brands,
                           brand_ids_by_name=brand_ids_by_name,
                           error_field=error_field,
                           computed_assured_value=None,
                           title="New Vehicle")


@bp.route("/vehicles/<int:vid>/edit", methods=["GET", "POST"])
@login_required
@require_permission("vehicle.update")
def vehicle_edit(vid):
    from app.modules.maintenance_config.service import PMScheduleService
    from app.modules.master_data.vehicle_brand.service import VehicleBrandService
    from app.core.validation.form_echo import FormEcho
    item = db.session.get(Vehicle, vid)
    original_label = item.conduction_number or item.plate_number
    # Computed BEFORE any FormEcho reassignment below (FormEcho doesn't
    # have compute_assured_value() — it's a plain echo of submitted data,
    # not a real Vehicle instance).
    computed_assured_value = item.compute_assured_value() if item else None
    vtypes = VehicleTypeService().list()
    departments = DepartmentService().list()
    bus = BusinessUnitService().list()
    fuel_types = LookupService().get_by_type("FUEL_TYPE")
    transmissions = LookupService().get_by_type_with_fallback("TRANSMISSION")
    vehicle_body_types = LookupService().get_by_type_with_fallback("VEHICLE_BODY_TYPE")
    component_groups = LookupService().get_by_type_with_fallback("COMPONENT_GROUP")
    pm_schedules = PMScheduleService().list_applicable_for_criteria(
        brand_name=item.brand, model_name=item.model,
        vehicle_type_id=item.vehicle_type_id) if item else []
    if item and item.pm_schedule_id and item.pm_schedule_id not in [s.id for s in pm_schedules]:
        # Already explicitly assigned to something outside the current
        # filter criteria (e.g. a deliberate manual override) — don't
        # let it silently vanish from the dropdown.
        existing_assignment = PMScheduleService().get_by_id(item.pm_schedule_id)
        if existing_assignment:
            pm_schedules = [existing_assignment] + pm_schedules
    vehicle_brands = VehicleBrandService().list()
    brand_ids_by_name = {b.name: b.id for b in vehicle_brands}
    error_field = None
    if request.method == "POST":
        try:
            VehicleService().update(vid, **_vehicle_fields(include_conduction=False),
                                    strict=True)
            flash("Vehicle updated.", "success")
            return redirect(url_for("master_data.vehicle_detail", vid=vid))
        except (InvalidVehicleDataError, DateFormatError, RequiredFieldError,
                BrandRequiredError, ModelRequiredError, InvalidBrandError,
                InvalidModelError, ModelBrandMismatchError) as e:
            flash(str(e), "danger")
            error_field = _guess_error_field(e)
            # Show what the user just typed, not the stale saved values —
            # same fix as vehicle_new (preserve submitted data on error).
            branch = item.branch if item else None
            item = FormEcho(request.form, branch=branch)
    return render_template("master_data/vehicle_form.html",
                           item=item, vtypes=vtypes, vehicle_types=vtypes,
                           departments=departments,
                           bus=bus, fuel_types=fuel_types, transmissions=transmissions,
                           vehicle_body_types=vehicle_body_types,
                           component_groups=component_groups,
                           pm_schedules=pm_schedules,
                           vehicle_brands=vehicle_brands,
                           brand_ids_by_name=brand_ids_by_name,
                           error_field=error_field,
                           computed_assured_value=computed_assured_value,
                           title=f"Edit — {original_label}")


@bp.route("/vehicles/<int:vid>/deactivate", methods=["POST"])
@login_required
@require_permission("vehicle.delete")
def vehicle_deactivate(vid):
    VehicleService().deactivate(vid)
    flash("Vehicle deactivated.", "info")
    return redirect(url_for("master_data.vehicle_list"))


_ERROR_FIELD_HINTS = [
    ("acquisition date", "acquisition_date"),
    ("plate number", "plate_number"),
    ("conduction number", "conduction_number"),
    ("brand", "brand"),
    ("model", "model"),
    ("license expiry", "license_expiry"),
    ("registration date", "registration_date"),
    ("valid from", "valid_from"),
    ("valid to", "valid_to"),
    ("purchase date", "acquisition_date"),
]


def _guess_error_field(exc: Exception):
    """Best-effort mapping from a validation error's message to the form
    field it concerns, so the template can highlight it. Returns None
    (no highlight) if the message doesn't match a known hint — the error
    is still shown via flash either way, this is purely a UX nicety."""
    message = str(exc).lower()
    for hint, field_name in _ERROR_FIELD_HINTS:
        if hint in message:
            return field_name
    return None


def _vehicle_fields(include_conduction=True):
    f = request.form
    d = dict(
        vehicle_type_id=int(f["vehicle_type_id"]),
        brand=f.get("brand", ""),
        model=f.get("model", ""),
        year=int(f.get("year", 2024)),
        color=f.get("color", ""),
        fuel_type=f.get("fuel_type", ""),
        variant=f.get("variant") or None,
        engine_type=f.get("engine_type") or None,
        transmission=f.get("transmission") or None,
        current_engine_hours=int(f["current_engine_hours"]) if f.get("current_engine_hours") else None,
        branch_id=int(f["branch_id"]),
        department_id=int(f["department_id"]) if f.get("department_id") else None,
        business_unit_id=int(f["business_unit_id"]) if f.get("business_unit_id") else None,
        chassis_number=f.get("chassis_number") or None,
        engine_number=f.get("engine_number") or None,
        plate_number=f.get("plate_number") or None,
        acquisition_date=parse_form_date(f.get("acquisition_date"),
                                         "Purchase Date"),
        acquisition_cost=f.get("acquisition_cost") or None,
        current_odometer=int(f.get("current_odometer") or 0),
        pm_schedule_id=int(f["pm_schedule_id"]) if f.get("pm_schedule_id") else None,
        last_pm_odometer=int(f["last_pm_odometer"]) if f.get("last_pm_odometer") else None,
        last_pm_date=parse_form_date(f.get("last_pm_date"), "Last PM Service Date")
                    if f.get("last_pm_date") else None,
        assigned_driver_id=int(f["assigned_driver_id"]) if f.get("assigned_driver_id") else None,
        # The form has always POSTed `status`, but this function never
        # read it -- so selecting INACTIVE (or IN_REPAIR / DISPOSED) and
        # saving appeared to work and silently changed nothing, because
        # the key simply never reached VehicleService.update().
        #
        # Guarded against an empty/absent value rather than defaulting:
        # writing status="" would be worse than dropping it, and a form
        # that doesn't render the field at all (a future partial edit
        # screen) must not blank a vehicle's status as a side effect.
        **({"status": f["status"]} if f.get("status") else {}),
        notes=f.get("notes", ""),
        # ── Vehicle Master enhancement ──
        far_number=f.get("far_number") or None,
        cr_number=f.get("cr_number") or None,
        mv_file_number=f.get("mv_file_number") or None,
        remarks=f.get("remarks") or None,
        vehicle_body_type=f.get("vehicle_body_type") or None,
        displacement=f.get("displacement") or None,
        component_group=f.get("component_group") or None,
        supplier=f.get("supplier") or None,
        leasing_company=f.get("leasing_company") or None,
        top_up_amount=f.get("top_up_amount") or None,
        assured_value_current_year=f.get("assured_value_current_year") or None,
        delivery_date=parse_form_date(f.get("delivery_date"), "Delivery Date"),
        start_date=parse_form_date(f.get("start_date"), "Start Date"),
        end_date=parse_form_date(f.get("end_date"), "End Date"),
        insurance_reference_number=f.get("insurance_reference_number") or None,
        comprehensive_policy_number=f.get("comprehensive_policy_number") or None,
        comprehensive_insurance_provider=f.get("comprehensive_insurance_provider") or None,
        ctpl_policy_number=f.get("ctpl_policy_number") or None,
        ctpl_insurance_provider=f.get("ctpl_insurance_provider") or None,
        lto_office=f.get("lto_office") or None,
        last_known_registration_expiry=parse_form_date(
            f.get("last_known_registration_expiry"),
            "Last Known Registration Expiry"),
        has_ctpl=f.get("has_ctpl") == "on",
        ctpl_from_date=parse_form_date(f.get("ctpl_from_date"), "CTPL From Date"),
        ctpl_to_date=parse_form_date(f.get("ctpl_to_date"), "CTPL To Date"),
        has_od_theft_aon=f.get("has_od_theft_aon") == "on",
        od_theft_aon_from_date=parse_form_date(f.get("od_theft_aon_from_date"), "OD/THEFT/AON From Date"),
        od_theft_aon_to_date=parse_form_date(f.get("od_theft_aon_to_date"), "OD/THEFT/AON To Date"),
        has_vtpl_pd=f.get("has_vtpl_pd") == "on",
        vtpl_pd_from_date=parse_form_date(f.get("vtpl_pd_from_date"), "VTPL/PD From Date"),
        vtpl_pd_to_date=parse_form_date(f.get("vtpl_pd_to_date"), "VTPL/PD To Date"),
        has_vtpl_bi=f.get("has_vtpl_bi") == "on",
        vtpl_bi_from_date=parse_form_date(f.get("vtpl_bi_from_date"), "VTPL/BI From Date"),
        vtpl_bi_to_date=parse_form_date(f.get("vtpl_bi_to_date"), "VTPL/BI To Date"),
        has_inland_marine=f.get("has_inland_marine") == "on",
        assignment=f.get("assignment") or None,
        assignment_group_classification=f.get("assignment_group_classification") or None,
        vehicle_usage=f.get("vehicle_usage") or None,
        mr_eds=(f.get("mr_eds") == "YES") if f.get("mr_eds") else None,
        with_vehicle_contract=(f.get("with_vehicle_contract") == "YES") if f.get("with_vehicle_contract") else None,
    )
    if include_conduction:
        d["conduction_number"] = f.get("conduction_number") or None
    return d


# ── Drivers ────────────────────────────────────────────────────────────────

@bp.route("/drivers")
@login_required
@require_permission("driver.view")
def driver_list():
    items = DriverService().list(include_inactive=True, user=current_user)
    return render_template("master_data/driver_list.html", items=items,
                           today=date.today())


@bp.route("/drivers/<int:did>")
@login_required
@require_permission("driver.view")
def driver_detail(did):
    item = DriverService().get_visible(did, current_user)
    if item is None:
        abort(403)
    attachments = _attachment_rows("drivers", did)
    from app.modules.master_data.driver.models import EmergencyContact
    emergency_contacts = (EmergencyContact.query
                         .filter_by(person_record_id=did, is_active=True)
                         .order_by(EmergencyContact.id).all())
    from app.modules.master_data.vehicle.models import Vehicle
    assigned_vehicles = (Vehicle.query
                        .filter_by(assigned_driver_id=did, is_active=True)
                        .all())
    return render_template("master_data/driver_detail.html",
                           item=item, driver=item, attachments=attachments,
                           emergency_contacts=emergency_contacts,
                           assigned_vehicles=assigned_vehicles,
                           today=date.today())


@bp.route("/drivers/<int:did>/print")
@login_required
@require_permission("driver.view")
def driver_print(did):
    """Driver / Assignee Profile — corporate letterhead print/PDF,
    organized identically to the entry form's sections so what's printed
    always matches what's editable."""
    from app.modules.system_admin.services.company_service import (
        CompanyProfileService)
    from app.modules.master_data.driver.models import EmergencyContact
    from app.modules.master_data.vehicle.models import Vehicle

    item = DriverService().get_visible(did, current_user)
    if item is None:
        abort(403)

    company_svc = CompanyProfileService()
    company = company_svc.get()
    emergency_contacts = (EmergencyContact.query
                         .filter_by(person_record_id=did, is_active=True)
                         .order_by(EmergencyContact.id).all())
    assigned_vehicles = (Vehicle.query
                        .filter_by(assigned_driver_id=did, is_active=True)
                        .all())
    photo = next((a for a in _attachment_rows("drivers", did)
                 if (a.mime_type or "").startswith("image/")), None)

    return render_template("master_data/driver_print.html", item=item,
                           company=company,
                           logo_data_uri=company_svc.logo_data_uri(company),
                           photo=photo,
                           emergency_contacts=emergency_contacts,
                           assigned_vehicles=assigned_vehicles,
                           generated_at=datetime.now(), today=date.today())


def _linkable_users():
    """Active accounts offered in the System Account picker.

    Inactive accounts are excluded because link_user refuses them
    anyway; offering a choice the service will reject is a form that
    lies about what it accepts.

    Already-linked accounts are deliberately NOT excluded. Filtering
    them out would leave an administrator looking at an empty picker
    with no way to discover that the name they want is held elsewhere --
    the duplicate message names the assignee holding it, which is the
    information they actually need.
    """
    from app.modules.user_management.models import User
    return (User.query.filter_by(is_active=True)
            .order_by(User.username).all())


@bp.route("/drivers/new", methods=["GET", "POST"])
@login_required
@require_permission("driver.create")
def driver_new():
    departments = DepartmentService().list()
    license_types = LookupService().get_by_type("LICENSE_TYPE")
    assignee_types = LookupService().get_by_type_with_fallback("ASSIGNEE_TYPE")
    employment_statuses = LookupService().get_by_type_with_fallback("EMPLOYMENT_STATUS")
    employment_types = LookupService().get_by_type_with_fallback("EMPLOYMENT_TYPE")
    if request.method == "POST":
        try:
            created = DriverService().create(
                **_driver_fields(),
                photo_file=request.files.get("photo"),
                user=current_user)
            # The picker renders on this form too, so it has to work
            # here. Silently discarding the choice on create -- and only
            # on create -- is the kind of gap nobody reports as a bug;
            # they just quietly re-open the record and set it again.
            #
            # After create, because the link needs the new row's id.
            DriverService().link_user(created.id, request.form.get("user_id") or None)
            flash("Driver created.", "success")
            return redirect(url_for("master_data.driver_list"))
        except (DuplicateDriverError, DateFormatError,
                RequiredFieldError, InvalidAssigneeError) as e:
            flash(str(e), "danger")
        except DuplicateAssigneeLinkError as e:
            # The assignee itself was created; only the link was
            # refused. Said plainly, because "Driver created" alone
            # would leave someone believing the account was linked.
            flash(f"Assignee created, but the system account was not "
                  f"linked: {e}", "warning")
            return redirect(url_for("master_data.driver_list"))
    return render_template("master_data/driver_form.html",
                           item=None,
                           departments=departments,
                           license_types=license_types,
                           assignee_types=assignee_types,
                           employment_statuses=employment_statuses,
                           employment_types=employment_types,
                           linkable_users=_linkable_users(),
                           title="New Driver")


@bp.route("/drivers/<int:did>/edit", methods=["GET", "POST"])
@login_required
@require_permission("driver.update")
def driver_edit(did):
    item = db.session.get(Driver, did)
    departments = DepartmentService().list()
    license_types = LookupService().get_by_type("LICENSE_TYPE")
    assignee_types = LookupService().get_by_type_with_fallback("ASSIGNEE_TYPE")
    employment_statuses = LookupService().get_by_type_with_fallback("EMPLOYMENT_STATUS")
    employment_types = LookupService().get_by_type_with_fallback("EMPLOYMENT_TYPE")
    if request.method == "POST":
        f = request.form
        assignee_type = f.get("assignee_type", "DRIVER")
        is_driver = assignee_type == "DRIVER"
        try:
            DriverService().update(
                did,
                photo_file=request.files.get("photo"),
                user=current_user,
                assignee_type=assignee_type,
                first_name=f.get("first_name", ""),
                last_name=f.get("last_name", ""),
                middle_name=f.get("middle_name", ""),
                suffix=f.get("suffix") or None,
                nickname=f.get("nickname") or None,
                license_number=f.get("license_number") or None,
                license_expiry=parse_form_date(
                    f.get("license_expiry"), "License Expiry",
                    required=is_driver),
                license_type=f.get("license_type") or None,
                phone=f.get("phone", ""),
                office_number=f.get("office_number") or None,
                home_number=f.get("home_number") or None,
                email=f.get("email", ""),
                complete_address=f.get("complete_address") or None,
                emergency_contact_person=f.get("emergency_contact_person") or None,
                emergency_contact_number=f.get("emergency_contact_number") or None,
                business_name=f.get("business_name") or None,
                business_contact_no=f.get("business_contact_no") or None,
                business_address=f.get("business_address") or None,
                section=f.get("section") or None,
                position=f.get("position") or None,
                cost_center=f.get("cost_center") or None,
                employment_status=f.get("employment_status") or None,
                employment_type=f.get("employment_type") or None,
                job_title=f.get("job_title") or None,
                branch_id=int(f["branch_id"]),
                department_id=int(f["department_id"]) if f.get("department_id") else None)
            # Routed through link_user rather than the **kwargs above,
            # because the link has rules -- one account, one assignee;
            # the account must exist and be active -- and update() sets
            # whatever it is handed. A rule reachable through a second
            # door is not a rule.
            #
            # Applied AFTER the field update so a rejected link cannot
            # silently discard the other edits on the form.
            DriverService().link_user(did, f.get("user_id") or None)
            flash("Driver updated.", "success")
            return redirect(url_for("master_data.driver_detail", did=did))
        except (DateFormatError, RequiredFieldError) as e:
            flash(str(e), "danger")
        except (DuplicateAssigneeLinkError, InvalidAssigneeError) as e:
            # An administrator picking a name already taken is an
            # ordinary mistake and must read as one. Left to the UNIQUE
            # constraint it would surface as an IntegrityError at commit
            # -- a 500 page, three layers from the form they submitted.
            flash(str(e), "danger")
    return render_template("master_data/driver_form.html",
                           item=item,
                           departments=departments,
                           license_types=license_types,
                           assignee_types=assignee_types,
                           employment_statuses=employment_statuses,
                           employment_types=employment_types,
                           linkable_users=_linkable_users(),
                           title=f"Edit — {item.full_name}")


@bp.route("/drivers/<int:did>/deactivate", methods=["POST"])
@login_required
@require_permission("driver.delete")
def driver_deactivate(did):
    DriverService().deactivate(did)
    flash("Driver deactivated.", "info")
    return redirect(url_for("master_data.driver_list"))


@bp.route("/drivers/<int:did>/emergency-contacts", methods=["POST"])
@login_required
@require_permission("driver.update")
def driver_emergency_contact_add(did):
    f = request.form
    if f.get("contact_name"):
        EmergencyContactService().create(
            person_record_id=did, contact_name=f["contact_name"],
            relationship_type=f.get("relationship_type") or None,
            contact_number=f.get("contact_number") or None)
        flash("Emergency contact added.", "success")
    return redirect(url_for("master_data.driver_edit", did=did))


@bp.route("/drivers/<int:did>/emergency-contacts/<int:cid>/delete", methods=["POST"])
@login_required
@require_permission("driver.update")
def driver_emergency_contact_delete(did, cid):
    EmergencyContactService().delete(cid)
    flash("Emergency contact removed.", "info")
    return redirect(url_for("master_data.driver_edit", did=did))


def _driver_fields():
    f = request.form
    assignee_type = f.get("assignee_type", "DRIVER")
    is_driver = assignee_type == "DRIVER"
    return dict(
        employee_number=f.get("employee_number", ""),
        assignee_type=assignee_type,
        first_name=f.get("first_name", ""),
        last_name=f.get("last_name", ""),
        middle_name=f.get("middle_name", ""),
        suffix=f.get("suffix") or None,
        nickname=f.get("nickname") or None,
        license_number=f.get("license_number") or None,
        license_expiry=parse_form_date(f.get("license_expiry"),
                                       "License Expiry", required=is_driver),
        license_type=f.get("license_type") or None,
        branch_id=int(f["branch_id"]),
        department_id=int(f["department_id"]) if f.get("department_id") else None,
        section=f.get("section") or None,
        position=f.get("position") or None,
        cost_center=f.get("cost_center") or None,
        employment_status=f.get("employment_status") or None,
        employment_type=f.get("employment_type") or None,
        phone=f.get("phone", ""),
        office_number=f.get("office_number") or None,
        home_number=f.get("home_number") or None,
        email=f.get("email", ""),
        complete_address=f.get("complete_address") or None,
        emergency_contact_person=f.get("emergency_contact_person") or None,
        emergency_contact_number=f.get("emergency_contact_number") or None,
        business_name=f.get("business_name") or None,
        business_contact_no=f.get("business_contact_no") or None,
        business_address=f.get("business_address") or None,
        job_title=f.get("job_title") or None)


# ── Tires ──────────────────────────────────────────────────────────────────

@bp.route("/tires")
@login_required
@require_permission("tire.view")
def tire_list():
    items = TireService().list(include_inactive=True, user=current_user)
    return render_template("master_data/tire_list.html", items=items)


@bp.route("/tires/new", methods=["GET", "POST"])
@login_required
@require_permission("tire.create")
def tire_new():
    from app.modules.system_admin.services.lookup_service import LookupService
    tire_types = LookupService().get_by_type_with_fallback("TIRE_TYPE")
    if request.method == "POST":
        try:
            TireService().create(
                serial_number=request.form["serial_number"],
                brand=request.form["brand"], size=request.form["size"],
                tire_type=request.form["tire_type"],
                purchase_date=parse_form_date(
                    request.form.get("purchase_date"), "Purchase Date"),
                purchase_cost=request.form.get("purchase_cost") or None,
                vendor_id=int(request.form["vendor_id"]) if request.form.get("vendor_id") else None,
                branch_id=int(request.form["branch_id"]) if request.form.get("branch_id") else None)
            flash("Tire created.", "success")
            return redirect(url_for("master_data.tire_list"))
        except (DuplicateSerialError, DateFormatError,
                RequiredFieldError) as e:
            flash(str(e), "danger")
    return render_template("master_data/tire_form.html",
                           item=None, tire_types=tire_types,
                           title="New Tire")


@bp.route("/tires/<int:tid>/deactivate", methods=["POST"])
@login_required
@require_permission("tire.delete")
def tire_deactivate(tid):
    TireService().deactivate(tid)
    flash("Tire deactivated.", "info")
    return redirect(url_for("master_data.tire_list"))


# ── Batteries ──────────────────────────────────────────────────────────────

@bp.route("/batteries")
@login_required
@require_permission("battery.view")
def battery_list():
    items = BatteryService().list(include_inactive=True, user=current_user)
    return render_template("master_data/battery_list.html", items=items)


@bp.route("/batteries/new", methods=["GET", "POST"])
@login_required
@require_permission("battery.create")
def battery_new():
    if request.method == "POST":
        try:
            BatteryService().create(
                serial_number=request.form["serial_number"],
                brand=request.form["brand"],
                capacity_ah=int(request.form["capacity_ah"]) if request.form.get("capacity_ah") else None,
                voltage=int(request.form["voltage"]) if request.form.get("voltage") else None,
                purchase_date=parse_form_date(
                    request.form.get("purchase_date"), "Purchase Date"),
                purchase_cost=request.form.get("purchase_cost") or None,
                vendor_id=int(request.form["vendor_id"]) if request.form.get("vendor_id") else None,
                branch_id=int(request.form["branch_id"]) if request.form.get("branch_id") else None)
            flash("Battery created.", "success")
            return redirect(url_for("master_data.battery_list"))
        except Exception as e:
            flash(str(e), "danger")
    return render_template("master_data/battery_form.html",
                           item=None, title="New Battery")


@bp.route("/batteries/<int:bid>/deactivate", methods=["POST"])
@login_required
@require_permission("battery.delete")
def battery_deactivate(bid):
    BatteryService().deactivate(bid)
    flash("Battery deactivated.", "info")
    return redirect(url_for("master_data.battery_list"))


# ── Attachments ────────────────────────────────────────────────────────────

@bp.route("/attachments/list")
@login_required
def attachment_list_json():
    ref_table = request.args.get("reference_table")
    ref_id = request.args.get("reference_id")
    items = _attachment_rows(ref_table, int(ref_id)) if ref_table and ref_id else []
    return jsonify(attachments=[{
        "id": a.id, "filename": a.original_filename,
        "size": a.file_size, "mime_type": a.mime_type,
        "is_image": bool(a.mime_type and a.mime_type.startswith("image/")),
        "view_url": url_for("master_data.attachment_view", att_id=a.id),
        "download_url": url_for("master_data.attachment_download", att_id=a.id),
    } for a in items])


@bp.route("/attachments/<int:att_id>/extract", methods=["POST"])
@login_required
def attachment_extract(att_id):
    """Read what we can off a scanned document.

    Separate from applying, deliberately: reading is slow and
    repeatable, applying is fast and destructive. Combining them would
    mean re-running OCR every time somebody changed their mind about a
    tickbox.

    Runs in-request rather than through Celery. OCR on one CR takes a
    few seconds, the browser shows a spinner, and it keeps the moving
    parts down while this is still being proven. If it turns out slow on
    real scans, moving it to a task is a contained change -- the
    endpoint contract stays the same.
    """
    from app.core.attachments.attachment_service import AttachmentService
    from app.core.extraction import ocr as ocr_mod
    from app.core.extraction.cr_parser import parse_many
    from app.core.extraction.extraction_service import ExtractionService

    att = Attachment.query.get(att_id)
    if att is None or not att.is_active:
        abort(404)

    diag = ocr_mod.diagnose()
    if not diag["ok"]:
        # Report the ACTUAL reason. "pytesseract is not installed" and
        # "the binary is not where TESSERACT_CMD points" need completely
        # different fixes, and a single generic message sends whoever is
        # setting this up hunting in the wrong place.
        current_app.logger.warning("OCR unavailable: %s", diag["reason"])
        return jsonify(trusted={}, unverified={},
                      diagnostic=diag["reason"],
                      interpreter=diag.get("interpreter"),
                      in_container=diag.get("in_container"),
                      message=("Text extraction is not available: "
                               + diag["reason"]
                               + " You can still enter the details "
                                 "manually \u2014 nothing else is affected."))

    content = AttachmentService().get_bytes(att)
    if not content:
        return jsonify(trusted={}, unverified={}, message=(
            "That attachment has no readable content. Please enter the "
            "details manually."))

    passes = ocr_mod.read_passes(content)
    fields = parse_many(passes) if passes else {}
    proposal = ExtractionService().propose(fields)

    def _pack(group):
        return {name: {"value": f.value, "confidence": f.confidence,
                      "needs_review": f.needs_review, "note": f.note,
                      "raw": f.raw}
                for name, f in group.items()}

    return jsonify(trusted=_pack(proposal["trusted"]),
                   unverified=_pack(proposal["unverified"]),
                   message=proposal["message"])


@bp.route("/vehicles/<int:vid>/apply-extraction", methods=["POST"])
@login_required
@require_permission("vehicle.update")
def vehicle_apply_extraction(vid):
    """Write the fields a person selected onto the vehicle.

    The payload comes from the browser and is treated as untrusted: only
    names that are real Vehicle columns are ever written, and a field
    still needing review is refused unless explicitly confirmed.
    """
    from app.core.extraction.extraction_service import (
        ExtractionService, UnconfirmedFieldsError)
    from app.core.extraction.cr_parser import ExtractedField

    # get_visible enforces the org scope: someone may hold vehicle.update
    # and still have no business editing a vehicle outside their branch.
    vehicle = VehicleService().get_visible(vid, current_user)
    if vehicle is None:
        abort(404)

    payload = request.get_json(silent=True) or {}
    raw_fields = payload.get("fields") or {}
    fields = {
        name: ExtractedField(
            value=str(spec.get("value") or ""),
            confidence=spec.get("confidence") or "MEDIUM",
            note=spec.get("note") or "",
            needs_review=bool(spec.get("needs_review", True)))
        for name, spec in raw_fields.items()
        if isinstance(spec, dict)
    }
    try:
        applied = ExtractionService().apply(
            vehicle=vehicle, fields=fields,
            selected=payload.get("selected") or [],
            confirmed=payload.get("confirmed") or [],
            user=current_user)
    except UnconfirmedFieldsError as exc:
        return jsonify(ok=False, error=str(exc), fields=exc.fields), 400

    return jsonify(ok=True, applied=applied)


@bp.route("/attachments/upload", methods=["POST"])
@login_required
def attachment_upload():
    """Deliberately does NOT use @require_permission — that decorator's
    abort(403) renders an HTML error page, which the frontend's
    `r.json()` call can't parse, silently collapsing into a generic
    "Upload failed. Please try again." with zero indication of the real
    cause. Every failure path here returns real JSON instead, and
    unexpected exceptions are logged in full server-side (for admins)
    while the client only sees a safe, friendly message."""
    if not current_user.has_permission("attachment.upload"):
        return jsonify(ok=False,
                       error="You don't have permission to upload attachments."), 403
    ref_table = request.form.get("reference_table")
    ref_id = request.form.get("reference_id")
    file = request.files.get("file")
    if not ref_table or not ref_id:
        return jsonify(ok=False,
                       error="Missing reference information for this upload."), 400
    try:
        ref_id = int(ref_id)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Invalid reference ID."), 400

    try:
        att = AttachmentService().upload(
            file, ref_table, ref_id, user=current_user,
            document_type=request.form.get("document_type"))
        db.session.commit()
        return jsonify(ok=True, id=att.id,
                       filename=att.original_filename,
                       size=att.file_size,
                       mime_type=att.mime_type,
                       document_type=att.document_type,
                       # Surfaced at the moment of upload, while the
                       # person still has the document in hand and can
                       # rescan -- not after they have trusted an
                       # extraction taken from a 82 DPI thumbnail.
                       scan_warning=(getattr(att, "scan_quality", None) or {})
                                    .get("message"),
                       estimated_dpi=(getattr(att, "scan_quality", None) or {})
                                     .get("estimated_dpi"),
                       is_image=bool(att.mime_type and
                                    att.mime_type.startswith("image/")),
                       view_url=url_for("master_data.attachment_view",
                                        att_id=att.id),
                       download_url=url_for("master_data.attachment_download",
                                            att_id=att.id))
    except AttachmentError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(
            "Unexpected error uploading attachment (reference_table=%s, "
            "reference_id=%s, user=%s): %s",
            ref_table, ref_id, current_user.id, e)
        return jsonify(
            ok=False,
            error="The file could not be uploaded due to a server error. "
                 "Please try again, or contact your administrator if this "
                 "keeps happening."), 500


@bp.route("/attachments/<int:att_id>/delete", methods=["POST"])
@login_required
@require_permission("attachment.delete")
def attachment_delete(att_id):
    AttachmentService().delete(att_id, user=current_user)
    return jsonify(ok=True)


@bp.route("/attachments/<int:att_id>/download")
@login_required
def attachment_download(att_id):
    att = db.session.get(Attachment, att_id)
    if att is None or not att.is_active:
        flash("Attachment not found.", "warning")
        return redirect(url_for("main.dashboard"))
    data = AttachmentService().get_bytes(att)
    if data is not None:
        # Authoritative copy, from the shared database -- works no
        # matter which machine originally handled the upload.
        from flask import Response
        return Response(
            data, mimetype=att.mime_type or "application/octet-stream",
            headers={"Content-Disposition":
                    f'attachment; filename="{att.original_filename}"'})
    # Fallback for attachments uploaded before file_data existed, still
    # sitting on whichever machine's local disk originally received them.
    upload_dir = os.path.join(current_app.instance_path, "uploads",
                              att.reference_table)
    if not os.path.exists(os.path.join(upload_dir, att.filename)):
        flash("This file was uploaded before database storage was added "
              "and isn't available on this machine — try opening it from "
              "the machine it was originally uploaded on, or re-upload it "
              "here to migrate it into shared storage.", "warning")
        return redirect(request.referrer or url_for("main.dashboard"))
    return send_from_directory(upload_dir, att.filename,
                               download_name=att.original_filename)


@bp.route("/attachments/<int:att_id>/view")
@login_required
def attachment_view(att_id):
    """Serve the file inline (not as a download) so images can be
    previewed/embedded directly in the browser (e.g. <img> tags)."""
    att = db.session.get(Attachment, att_id)
    if att is None or not att.is_active:
        flash("Attachment not found.", "warning")
        return redirect(url_for("main.dashboard"))
    data = AttachmentService().get_bytes(att)
    if data is not None:
        from flask import Response
        return Response(data,
                        mimetype=att.mime_type or "application/octet-stream")
    upload_dir = os.path.join(current_app.instance_path, "uploads",
                              att.reference_table)
    if not os.path.exists(os.path.join(upload_dir, att.filename)):
        flash("This file was uploaded before database storage was added "
              "and isn't available on this machine.", "warning")
        return redirect(request.referrer or url_for("main.dashboard"))
    return send_from_directory(upload_dir, att.filename, as_attachment=False,
                               mimetype=att.mime_type)


# ── Master data configuration exports ──────────────────────────────────

# Which permission guards each export. An export is a full dump of a
# module, so it must require the same permission as viewing that module
# rather than one blanket "can export" right that would let someone pull
# data they can't see on screen.
_EXPORT_PERMISSIONS = {
    "pm-scope-templates": "pmscopetemplate.view",
    "pm-schedules": "pmschedule.view",
    "vehicles": "vehicle.view",
    "branches": "branch.view",
    "departments": "department.view",
    "vehicle-types": "vehicletype.view",
    "maintenance-types": "maintenancetype.view",
    "drivers": "driver.view",
    "vendors": "vendor.view",
    "vehicle-brands": "vehiclebrand.view",
    "vehicle-models": "vehiclemodel.view",
}


@bp.route("/exports/<key>.xlsx")
@login_required
def master_data_export(key):
    """Export one master data module's configuration to Excel.

    Exists so someone reviewing how the system is set up -- typically
    the client checking PM scope configuration -- can see the whole
    thing at once instead of paging through a screen.
    """
    from flask import send_file, abort
    from io import BytesIO
    from app.core.reporting.master_data_exports import (
        generate_master_data_xlsx, MASTER_DATA_EXPORTS)

    if key not in MASTER_DATA_EXPORTS:
        abort(404)
    required = _EXPORT_PERMISSIONS.get(key)
    if required and not current_user.has_permission(required):
        abort(403)

    data, filename = generate_master_data_xlsx(key)
    return send_file(
        BytesIO(data), as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument"
                ".spreadsheetml.sheet")
