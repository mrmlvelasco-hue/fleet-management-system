"""Vehicle QR Identification API (optional: FMS_VEHICLE_QR_ENABLED).

Every route lives under /api/v1/vehicle-qr, so the app-level feature
guard refuses all of them while the module is switched off; each also
carries @feature_required so the rule is visible here.

  GET  /vehicle-qr/vehicles/<id>            the vehicle's QR (print)
  POST /vehicle-qr/vehicles/<id>/generate   create or replace (generate)
  POST /vehicle-qr/labels                   bulk labels      (print [+generate])
  POST /vehicle-qr/resolve                  scan -> vehicle profile (any user
                                            who can see the vehicle)

Scope: a vehicle the caller cannot see is 404 -- the same answer as a
vehicle that doesn't exist -- so neither printing nor scanning confirms
that a vehicle outside someone's scope exists.
"""
from flask import jsonify, request

from app.core.feature_flags import feature_required
from app.modules.api.auth import api_auth_required
from app.modules.api.routes import bp
from app.modules.vehicle_qr.service import (
    QrNotRecognised, QrReplaced, VehicleQrService)

FEATURE = "vehicle_qr"
GENERATE = "vehicleqr.generate"
PRINT = "vehicleqr.print"
#: Bulk printing ceiling per request. A full fleet prints in a few
#: batches; one request can't tie up a worker building thousands.
MAX_LABELS = 500
#: Rows per history section in the scan profile.
PROFILE_ROWS = 5

_NOT_FOUND = {"error": "not_found",
              "message": "Vehicle not found or not visible to this account."}
_UNKNOWN_QR = {"error": "qr_not_recognised",
               "message": "This QR code is not a vehicle registered in FMS, "
                          "or not one you can view."}


# ── scope ───────────────────────────────────────────────────────────

def _visible_vehicle(vehicle_id, user):
    """The vehicle if `user` may see it, else None.

    vehicle.view holders: the vehicle module's own rule (org scope, and
    the assigned-vehicles restriction when set). Everyone else: only a
    vehicle CURRENTLY assigned to them -- the driver scanning the van
    they drive.
    """
    from app.modules.master_data.vehicle.service import VehicleService
    if user.has_permission("vehicle.view"):
        return VehicleService().get_visible(vehicle_id, user)
    from app.modules.user_management.assignee_scope_service import (
        AssigneeScopeService)
    if AssigneeScopeService().covers_vehicle(user, vehicle_id):
        return VehicleService().get(vehicle_id)
    return None


# ── shapes ──────────────────────────────────────────────────────────

def _company(v):
    if v.company is None:
        return None
    from app.core.company_resolution import company_label
    return company_label(v.company)


def _assigned_driver(v):
    if v.assigned_driver is not None:
        return v.assigned_driver.full_name
    from app.modules.master_data.vehicle.assignment_service import (
        VehicleAssignmentService)
    current = VehicleAssignmentService().current_for_vehicle(v.id)
    return current.driver.full_name if current and current.driver else None


def _label(v, code):
    """What a printed label can show. The payload is the only part the
    QR itself encodes; the rest is human-readable text beside it."""
    return {
        "vehicle_id": v.id,
        "plate_number": v.plate_number,
        "conduction_number": v.conduction_number,
        # FAR (fixed-asset register) number, shown as "Asset No.".
        "asset_number": v.far_number,
        "brand": v.brand,
        "model": v.model,
        "year": v.year,
        "branch": v.branch.name if v.branch else None,
        "company": _company(v),
        "generated": code is not None,
        "payload": VehicleQrService.payload(code),
        "generated_at": (code.created_at.isoformat()
                         if code is not None and code.created_at else None),
    }


def _date(d):
    return d.isoformat() if d else None


def _profile(v, user):
    """Everything FMS Field's vehicle screen shows after a scan, in one
    call. A history section the user has no permission for is null --
    not an empty list, which would read as "no history"."""
    from app.modules.api.routes import _vehicle_json
    from app.modules.registration_config.service import (
        RegistrationDueCalculationService)

    reg = RegistrationDueCalculationService().get_due_status(v)
    profile = {
        "vehicle": {
            "id": v.id,
            "plate_number": v.plate_number,
            "conduction_number": v.conduction_number,
            "asset_number": v.far_number,
            "brand": v.brand,
            "model": v.model,
            "variant": v.variant,
            "year": v.year,
            "vehicle_type": v.vehicle_type.name if v.vehicle_type else None,
            "fuel_type": v.fuel_type,
            "color": v.color,
            "status": v.status,
            "current_odometer": v.current_odometer,
            "branch": v.branch.name if v.branch else None,
            "company": _company(v),
            "assigned_driver": _assigned_driver(v),
        },
        "registration": {
            "status": reg.get("status"),
            "next_due_date": _date(reg.get("next_due_date")),
            "days_remaining": reg.get("days_remaining"),
            "or_cr_number": reg.get("or_cr_number"),
            "plate_schedule": reg.get("plate_schedule"),
        },
        "pm_status": _vehicle_json(v, include_pm=True)["pm_status"],
        "maintenance_orders": None,
        "registrations": None,
        "inspections": None,
    }

    if user.has_permission("maintenanceorder.view"):
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder)
        rows = (MaintenanceOrder.query.filter_by(vehicle_id=v.id)
                .order_by(MaintenanceOrder.scheduled_date.desc(),
                          MaintenanceOrder.id.desc())
                .limit(PROFILE_ROWS).all())
        profile["maintenance_orders"] = [{
            "id": mo.id,
            "document_number": mo.document_number,
            "maintenance_type": (mo.maintenance_type.name
                                 if mo.maintenance_type else None),
            "status": mo.status,
            "scheduled_date": _date(mo.scheduled_date),
            "completed_date": _date(mo.completed_date),
        } for mo in rows]

    if user.has_permission("vehicleregistration.view"):
        from app.modules.transactions.vehicle_registration.models import (
            VehicleRegistration)
        rows = (VehicleRegistration.query.filter_by(vehicle_id=v.id)
                .order_by(VehicleRegistration.id.desc())
                .limit(PROFILE_ROWS).all())
        profile["registrations"] = [{
            "id": r.id,
            "document_number": r.document_number,
            "registration_type": r.registration_type,
            "status": r.status,
            "registration_date": _date(r.registration_date),
            "expiry_date": _date(r.expiry_date),
        } for r in rows]

    if user.has_permission("checklist.view"):
        from app.modules.transactions.vehicle_checklist.models import (
            VehicleChecklist)
        rows = (VehicleChecklist.query.filter_by(vehicle_id=v.id)
                .order_by(VehicleChecklist.inspection_date.desc(),
                          VehicleChecklist.id.desc())
                .limit(PROFILE_ROWS).all())
        profile["inspections"] = [{
            "id": c.id,
            "document_number": c.document_number,
            "inspection_date": _date(c.inspection_date),
            "status": c.status,
            "result": c.result,
        } for c in rows]

    return profile


# ── routes ──────────────────────────────────────────────────────────

@bp.route("/vehicle-qr/vehicles/<int:vehicle_id>", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required(PRINT)
def vehicle_qr_get(api_user, vehicle_id):
    v = _visible_vehicle(vehicle_id, api_user)
    if v is None:
        return jsonify(_NOT_FOUND), 404
    return jsonify(_label(v, VehicleQrService().active_for(v.id)))


@bp.route("/vehicle-qr/vehicles/<int:vehicle_id>/generate", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required(GENERATE)
def vehicle_qr_generate(api_user, vehicle_id):
    v = _visible_vehicle(vehicle_id, api_user)
    if v is None:
        return jsonify(_NOT_FOUND), 404
    payload = request.get_json(silent=True) or {}
    code = VehicleQrService().generate(
        v, user=api_user, regenerate=payload.get("regenerate") is True)
    return jsonify(_label(v, code))


@bp.route("/vehicle-qr/labels", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required(PRINT)
def vehicle_qr_labels(api_user):
    payload = request.get_json(silent=True) or {}
    ids = payload.get("vehicle_ids")
    if (not isinstance(ids, list) or not ids
            or not all(isinstance(i, int) and not isinstance(i, bool)
                       for i in ids)):
        return jsonify({"error": "validation_error",
                        "message": "vehicle_ids must be a non-empty list "
                                   "of vehicle ids."}), 400
    if len(ids) > MAX_LABELS:
        return jsonify({"error": "validation_error",
                        "message": f"Print at most {MAX_LABELS} labels "
                                   f"at a time."}), 400
    generate_missing = payload.get("generate_missing") is True
    if generate_missing and not api_user.has_permission(GENERATE):
        return jsonify({"error": "forbidden",
                        "message": f"This account lacks the '{GENERATE}' "
                                   f"permission."}), 403

    # Keep the caller's order (it is their print order) and drop repeats.
    ordered = list(dict.fromkeys(ids))
    svc = VehicleQrService()
    codes = svc.active_map(ordered)
    labels, skipped, generated = [], [], 0
    for vid in ordered:
        v = _visible_vehicle(vid, api_user)
        if v is None:
            skipped.append(vid)
            continue
        code = codes.get(vid)
        if code is None and generate_missing:
            code = svc.generate(v, user=api_user, commit=False)
            generated += 1
        labels.append(_label(v, code))
    if generated:
        from app.extensions import db
        db.session.commit()
    return jsonify({"labels": labels, "skipped": skipped,
                    "generated_count": generated})


@bp.route("/vehicle-qr/resolve", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required()
def vehicle_qr_resolve(api_user):
    """Scan (``code``) or the scanner's "Enter Plate No. Instead"
    (``plate``) -> the vehicle's profile."""
    payload = request.get_json(silent=True) or {}
    code_text = payload.get("code")
    plate = payload.get("plate")

    if isinstance(code_text, str) and code_text.strip():
        try:
            vehicle, _ = VehicleQrService().resolve(code_text)
        except QrReplaced as exc:
            # Only say "replaced" to someone who could see the vehicle;
            # anyone else gets the same answer as an unknown code.
            if _visible_vehicle(exc.code.vehicle_id, api_user) is None:
                return jsonify(_UNKNOWN_QR), 404
            return jsonify({
                "error": "qr_replaced",
                "message": "This QR sticker has been replaced. Use the "
                           "vehicle's new sticker, or enter its plate "
                           "number."}), 410
        except QrNotRecognised:
            return jsonify(_UNKNOWN_QR), 404
        v = _visible_vehicle(vehicle.id, api_user)
        if v is None:
            return jsonify(_UNKNOWN_QR), 404
        return jsonify(_profile(v, api_user))

    if isinstance(plate, str) and plate.strip():
        from app.modules.master_data.vehicle.models import Vehicle
        from sqlalchemy import func, or_
        needle = plate.strip().upper()
        candidate = (Vehicle.query
                     .filter(or_(func.upper(Vehicle.plate_number) == needle,
                                 func.upper(Vehicle.conduction_number)
                                 == needle))
                     .first())
        v = (_visible_vehicle(candidate.id, api_user)
             if candidate is not None else None)
        if v is None:
            return jsonify(_NOT_FOUND), 404
        return jsonify(_profile(v, api_user))

    return jsonify({"error": "validation_error",
                    "message": "Scan a QR code or enter a plate number."}), 400
