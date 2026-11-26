"""Vehicle Movement API.

Phase 1 scope in the project's master prompt, with zero API coverage
before this. Every rule stays in VehicleMovementService: the
MOVEMENT_TYPE validation, defaulting the driver from the vehicle's own
assignment, and the transit/complete transitions.

movement_type is validated against a configurable Lookup, never a
hardcoded list -- the master prompt's "All business rules must be
configurable through System Administration. No values shall be
hardcoded." The form-options endpoint below serves the SAME set the
service validates against, so a dropdown cannot drift from what will
actually be accepted.
"""
from flask import jsonify, request

from app.core.approval.display_status import resolve_display_status
from app.modules.api.approval_eligibility import can_act_on
from app.modules.api.auth import api_auth_required
from app.modules.api.coercion import Coercer, FieldValueError
from app.modules.api.routes import bp

_COERCER = Coercer(
    ints={"vehicle_id": "Vehicle", "driver_id": "Driver"},
    dates={"movement_date": "Movement Date"},
)


def _bad(message, field=None):
    return jsonify({"error": "validation", "message": message,
                    "fields": {field or "_": message}}), 400


def _submit_gate(api_user, mid):
    """Submit / Resubmit: the initiator's own movement, or
    vehiclemovement.update (see document_edit.submit_gate)."""
    from app.modules.api.document_edit import submit_gate
    from app.modules.transactions.vehicle_movement.service import (
        VehicleMovementService)
    return submit_gate(VehicleMovementService(), mid, api_user, _not_found)


def _not_found(label="Vehicle Movement"):
    return jsonify({"error": "not_found",
                    "message": f"{label} not found."}), 404


def _conflict(message):
    return jsonify({"error": "conflict", "message": message}), 409


def _parse_datetime(raw, label, field):
    """Movements record start and end TIMES, not just dates, so these
    are parsed here -- the shared Coercer handles ints/decimals/dates
    only, and widening it for one module's need would affect every
    other module that depends on it."""
    from datetime import datetime

    if raw in (None, ""):
        return None
    if isinstance(raw, datetime):
        return raw
    text = str(raw).strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise FieldValueError(f"{label} is not a valid date and time.", field)


def _iso(v):
    return v.isoformat() if v else None


def _mv_json(mv, *, detail=False, api_user=None):
    data = {
        "id": mv.id,
        "document_number": mv.document_number,
        "vehicle_id": mv.vehicle_id,
        "plate_number": (mv.vehicle.plate_number if mv.vehicle else None),
        "conduction_number": (mv.vehicle.conduction_number
                              if mv.vehicle else None),
        "vehicle_label": (
            " ".join(x for x in [getattr(mv.vehicle, "brand", None),
                                 getattr(mv.vehicle, "model", None)] if x)
            or None) if mv.vehicle else None,
        "driver_id": mv.driver_id,
        "driver": mv.driver.full_name if mv.driver else None,
        "employee_responsible": mv.employee_responsible,
        "purpose": mv.purpose,
        "movement_type": mv.movement_type,
        "from_location": mv.from_location,
        "to_location": mv.to_location,
        "movement_date": _iso(mv.movement_date),
        "movement_start_datetime": _iso(mv.movement_start_datetime),
        "movement_end_datetime": _iso(mv.movement_end_datetime),
        "remarks": mv.remarks,
        "status": mv.status,
        "display_status": resolve_display_status(
            mv.status, getattr(mv, "approval_instance", None)),
        "requested_by": mv.requester.username if mv.requester else None,
        "created_at": _iso(getattr(mv, "created_at", None)),
    }
    if detail:
        from app.modules.api.company_letterhead import company_letterhead
        data["company"] = company_letterhead()
        # Same gap found and fixed on Trip Tickets and Vehicle
        # Registrations: React's ApprovalWorkflow/MoDecisionPanel were
        # already wired to read these fields; this serializer never
        # populated any of them.
        from app.core.approval.engine import ApprovalEngine
        inst = getattr(mv, "approval_instance", None)
        engine = ApprovalEngine()
        chain = []
        if inst is not None:
            for entry in engine.get_approval_chain(inst):
                acted_at = entry.get("acted_at")
                chain.append({
                    "level_number": entry.get("level_number"),
                    "approver_label": entry.get("approver_label"),
                    "status": entry.get("status"),
                    "acted_by_name": entry.get("acted_by_name"),
                    "acted_at": acted_at.isoformat() if acted_at else None,
                    "remarks": entry.get("remarks"),
                })
            data["approval_instance_status"] = inst.status
            data["approval_current_level"] = inst.current_level
            data["can_act"] = can_act_on(inst, api_user,
                                          data.get("status"))
        else:
            data["approval_instance_status"] = None
            data["approval_current_level"] = None
            data["can_act"] = False
        data["approval_chain"] = chain
        data["has_approval_instance"] = inst is not None
        data["is_requester"] = bool(
            api_user is not None and mv.requested_by == getattr(api_user, "id", None))
    if detail and api_user is not None:
        # Edit policy for THIS viewer, on every detail response (view,
        # lifecycle actions, PATCH) so the screen never goes stale.
        from app.modules.api.document_edit import edit_info
        from app.modules.transactions.vehicle_movement.service import VehicleMovementService
        data.update(edit_info(VehicleMovementService(), mv, api_user))
    return data


@bp.route("/vehicle-movements/form-options", methods=["GET"])
@api_auth_required("vehiclemovement.view")
def vehicle_movement_form_options(api_user):
    """The configured MOVEMENT_TYPE set, so the form renders exactly
    what the service will accept.

    Uses get_by_type_with_fallback -- the same helper Flask's own route
    uses -- so a fresh install where `flask seed all` has not run still
    shows the code-registered defaults rather than an empty dropdown.
    """
    from app.modules.system_admin.services.lookup_service import LookupService

    rows = LookupService().get_by_type_with_fallback("MOVEMENT_TYPE")
    return jsonify({"movement_types": [
        {"code": r.code, "description": r.description} for r in rows]})


@bp.route("/vehicle-movements", methods=["GET"])
@api_auth_required("vehiclemovement.view")
def list_vehicle_movements(api_user):
    from app.modules.transactions.vehicle_movement.service import (
        VehicleMovementService)

    page = request.args.get("page", 1, type=int)
    page_size = min(request.args.get("page_size", 25, type=int), 100)
    from app.modules.api.coercion import company_arg
    _company_id, _cerr = company_arg()
    if _cerr:
        return _cerr
    rows, pagination = VehicleMovementService().list_filtered(
        user=api_user, search=request.args.get("q") or None,
        status=request.args.get("status") or None,
        company_id=_company_id,
        page=page, per_page=page_size)
    return jsonify({
        "items": [_mv_json(mv) for mv in rows],
        "total": pagination.total, "page": page, "page_size": page_size,
        "pages": pagination.pages,
    })


@bp.route("/vehicle-movements", methods=["POST"])
@api_auth_required("vehiclemovement.create")
def create_vehicle_movement(api_user):
    from app.modules.transactions.vehicle_movement.service import (
        InvalidMovementTypeError, VehicleMovementService)

    payload = request.get_json(silent=True) or {}
    try:
        fields = _COERCER.fields(payload, [
            "vehicle_id", "driver_id", "movement_date"])
        start_dt = _parse_datetime(payload.get("movement_start_datetime"),
                                   "Movement Start", "movement_start_datetime")
    except FieldValueError as exc:
        return _bad(str(exc), exc.field)

    if not fields.get("vehicle_id"):
        return _bad("Vehicle is required.", "vehicle_id")
    for required, label in (("from_location", "From Location"),
                            ("to_location", "To Location")):
        if not (payload.get(required) or "").strip():
            return _bad(f"{label} is required.", required)
    if not fields.get("movement_date"):
        return _bad("Movement Date is required.", "movement_date")
    if not payload.get("movement_type"):
        return _bad("Movement Type is required.", "movement_type")

    try:
        mv = VehicleMovementService().create(
            vehicle_id=fields["vehicle_id"],
            movement_type=payload["movement_type"],
            from_location=payload["from_location"],
            to_location=payload["to_location"],
            movement_date=fields["movement_date"], user=api_user,
            remarks=payload.get("remarks") or None,
            driver_id=fields.get("driver_id"),
            employee_responsible=payload.get("employee_responsible") or None,
            purpose=payload.get("purpose") or None,
            movement_start_datetime=start_dt)
    except InvalidMovementTypeError as exc:
        # The message names every valid code, because the set is
        # configurable and therefore not knowable from the code alone.
        return _bad(str(exc), "movement_type")
    except Exception as exc:
        return _conflict(str(exc))
    return jsonify(_mv_json(mv, detail=True, api_user=api_user)), 201


@bp.route("/vehicle-movements/<int:mid>", methods=["PUT", "PATCH"])
# view, not update: the initiator may edit their own document; the real
# gate is VehicleMovementService.can_edit (initiator or vehiclemovement.update, while open).
@api_auth_required("vehiclemovement.view")
def update_vehicle_movement(api_user, mid):
    from app.modules.api.document_edit import edit_document
    from app.modules.transactions.vehicle_movement.service import VehicleMovementService
    return edit_document(
        VehicleMovementService(), mid, api_user,
        lambda rec: _mv_json(rec, detail=True, api_user=api_user), _not_found)


@bp.route("/vehicle-movements/<int:mid>", methods=["GET"])
@api_auth_required("vehiclemovement.view")
def vehicle_movement_detail(api_user, mid):
    from app.modules.transactions.vehicle_movement.models import (
        VehicleMovement)

    mv = VehicleMovement.query.filter_by(id=mid).first()
    if mv is None:
        return _not_found()
    return jsonify(_mv_json(mv, detail=True, api_user=api_user))


def _lifecycle(api_user, mid, method_name):
    from app.modules.transactions.vehicle_movement.models import (
        VehicleMovement)
    from app.modules.transactions.vehicle_movement.service import (
        VehicleMovementService)

    if VehicleMovement.query.filter_by(id=mid).first() is None:
        return _not_found()
    p = request.get_json(silent=True) or {}
    svc = VehicleMovementService()
    try:
        if method_name == "start_transit":
            svc.start_transit(mid)
        elif method_name == "submit":
            # See purchase_requests.py's _lifecycle_action: submit()
            # takes (record_id, user) only, and forwarding remarks
            # unconditionally raised "submit() got an unexpected
            # keyword argument 'remarks'" on every submit call.
            svc.submit(mid, user=api_user)
        else:
            getattr(svc, method_name)(mid, user=api_user,
                                      remarks=p.get("remarks"))
    except Exception as exc:
        return _conflict(str(exc))
    mv = VehicleMovement.query.filter_by(id=mid).first()
    return jsonify(_mv_json(mv, detail=True, api_user=api_user))


@bp.route("/vehicle-movements/<int:mid>/submit", methods=["POST"])
@api_auth_required("vehiclemovement.view")  # real gate: submit_gate (own, or .update)
def submit_vehicle_movement(api_user, mid):
    gate = _submit_gate(api_user, mid)
    return gate or _lifecycle(api_user, mid, "submit")


@bp.route("/vehicle-movements/<int:mid>/approve", methods=["POST"])
@api_auth_required("vehiclemovement.view")
def approve_vehicle_movement(api_user, mid):
    return _lifecycle(api_user, mid, "approve")


@bp.route("/vehicle-movements/<int:mid>/reject", methods=["POST"])
@api_auth_required("vehiclemovement.view")
def reject_vehicle_movement(api_user, mid):
    return _lifecycle(api_user, mid, "reject")


@bp.route("/vehicle-movements/<int:mid>/return", methods=["POST"])
@api_auth_required("vehiclemovement.view")
def return_vehicle_movement(api_user, mid):
    """Was entirely missing, same class of gap as Trip Tickets and
    Vehicle Registrations: without this route a movement could never
    reach RETURNED via the API, making resubmit unreachable too."""
    return _lifecycle(api_user, mid, "return_document")


@bp.route("/vehicle-movements/<int:mid>/resubmit", methods=["POST"])
@api_auth_required("vehiclemovement.view")  # real gate: submit_gate (own, or .update)
def resubmit_vehicle_movement(api_user, mid):
    """resubmit() is on BaseTransactionService, same as every other
    module. Also entirely missing before this fix."""
    gate = _submit_gate(api_user, mid)
    return gate or _lifecycle(api_user, mid, "resubmit")


@bp.route("/vehicle-movements/<int:mid>/cancel", methods=["POST"])
@api_auth_required("vehiclemovement.update")
def cancel_vehicle_movement(api_user, mid):
    return _lifecycle(api_user, mid, "cancel")


@bp.route("/vehicle-movements/<int:mid>/start-transit", methods=["POST"])
@api_auth_required("vehiclemovement.update")
def start_transit_vehicle_movement(api_user, mid):
    return _lifecycle(api_user, mid, "start_transit")


@bp.route("/vehicle-movements/<int:mid>/complete", methods=["POST"])
@api_auth_required("vehiclemovement.update")
def complete_vehicle_movement(api_user, mid):
    """The end time is optional: a movement can be closed out after the
    fact without inventing a timestamp nobody recorded."""
    from app.modules.transactions.vehicle_movement.models import (
        VehicleMovement)
    from app.modules.transactions.vehicle_movement.service import (
        VehicleMovementService)

    if VehicleMovement.query.filter_by(id=mid).first() is None:
        return _not_found()

    payload = request.get_json(silent=True) or {}
    try:
        end_dt = _parse_datetime(payload.get("movement_end_datetime"),
                                 "Movement End", "movement_end_datetime")
    except FieldValueError as exc:
        return _bad(str(exc), exc.field)

    try:
        VehicleMovementService().complete(mid, movement_end_datetime=end_dt)
    except Exception as exc:
        return _conflict(str(exc))

    fresh = VehicleMovement.query.filter_by(id=mid).first()
    return jsonify(_mv_json(fresh, detail=True, api_user=api_user))
