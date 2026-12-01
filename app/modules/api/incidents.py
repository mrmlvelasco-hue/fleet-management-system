"""Accident & Incident Management API (optional:
FMS_INCIDENT_MODULE_ENABLED).

Every route is under /api/v1/incidents, so the app-level feature guard
refuses all of them while the module is off; each also carries
@feature_required. Incident photos download through the generic
/attachments/<id>/download, which checks the switch itself (see
attachments._parent_visible).

  GET  /incidents                    list (scoped; filters; paged)
  GET  /incidents/summary            counts by status (scoped)
  GET  /incidents/form-options       incident types, statuses
  POST /incidents                    report            incident.create
  GET  /incidents/<id>               detail + history + what you may do
  PUT  /incidents/<id>               correct details / findings
  POST /incidents/<id>/status        move the status (with remarks)
  GET  /incidents/<id>/mo-candidates work orders for the same vehicle
  POST /incidents/<id>/link-mo       link / unlink a work order
  GET  /incidents/<id>/attachments   photos and files
  POST /incidents/<id>/attachments   add one

Out-of-scope or unknown incidents are 404, never 403: a 403 would
confirm the incident exists.

GET /incidents further narrows to the last MOBILE_INCIDENT_HISTORY_DAYS
days (System Parameters -> MOBILE, default 30) when the caller is the
native field app (its access token carries "client": "native" --
see auth.issue_token / auth.is_native_api_request). FMS Web is never
native and always sees the full history; this is a mobile-UX limit on
how much a phone has to load and page through, not a visibility rule
-- it narrows an already-scoped query the same way a date filter would,
never widens it.
"""
from datetime import datetime, timedelta, timezone

from flask import jsonify, request
from sqlalchemy import func, or_

from app.core.feature_flags import feature_required
from app.modules.api.auth import api_auth_required, is_native_api_request
from app.modules.api.mobile_settings import mobile_incident_history_days
from app.modules.api.routes import bp
from app.modules.incident.models import Incident
from app.modules.incident.service import (
    REFERENCE_TABLE, STATUSES, IncidentError, IncidentForbidden,
    IncidentService, IncidentStateError)

FEATURE = "incident"


def _err(kind, message, status):
    return jsonify({"error": kind, "message": message}), status


def _not_found():
    return _err("not_found", "Incident not found.", 404)


def _may_use_module(user):
    """Anyone who may see incidents, or report one (their own)."""
    return (user.has_permission("incident.view")
            or user.has_permission("incident.create"))


def _forbidden_module():
    return _err("forbidden",
                "This account lacks the 'incident.view' or "
                "'incident.create' permission.", 403)


def _iso(dt):
    return dt.isoformat() if dt else None


def _num(d):
    return float(d) if d is not None else None


def _type_labels():
    return {t.code: t.description for t in IncidentService.incident_types()}


def _row(i, labels=None):
    labels = labels if labels is not None else _type_labels()
    v = i.vehicle
    return {
        "id": i.id,
        "document_number": i.document_number,
        "incident_type": i.incident_type,
        "incident_type_label": labels.get(i.incident_type, i.incident_type),
        "status": i.status,
        "occurred_at": _iso(i.occurred_at),
        "reported_at": _iso(i.created_at),
        "vehicle": None if v is None else {
            "id": v.id, "plate_number": v.plate_number,
            "conduction_number": v.conduction_number,
            "asset_number": v.far_number,
            "brand": v.brand, "model": v.model,
        },
        "driver": None if i.driver is None else {
            "id": i.driver.id, "full_name": i.driver.full_name},
        "reported_by": (i.reporter.full_name or i.reporter.username)
        if i.reporter else None,
        "location_text": i.location_text,
        "maintenance_order_id": i.maintenance_order_id,
    }


def _detail(i, user, svc):
    out = _row(i)
    mo = i.maintenance_order
    out.update({
        "description": i.description,
        "latitude": _num(i.latitude),
        "longitude": _num(i.longitude),
        "location_accuracy_m": _num(i.location_accuracy_m),
        "findings": i.findings,
        "resolution": i.resolution,
        "resolved_at": _iso(i.resolved_at),
        "closed_at": _iso(i.closed_at),
        "branch": i.vehicle.branch.name if i.vehicle and i.vehicle.branch
        else None,
        "maintenance_order": None if mo is None else {
            "id": mo.id, "document_number": mo.document_number,
            "status": mo.status,
            "description": mo.notification_description,
        },
        "history": [{
            "from_status": h.from_status,
            "to_status": h.to_status,
            "remarks": h.remarks,
            "changed_by": (h.user.username if h.user else None),
            "changed_by_name": (h.user.full_name or h.user.username)
            if h.user else None,
            "changed_at": _iso(h.created_at),
        } for h in i.history],
        # What THIS user may do now -- the screens draw exactly these.
        "allowed_transitions": svc.allowed_transitions(i, user),
        "can_edit": svc.can_edit(i, user),
        "can_edit_findings": (svc.can_edit(i, user)
                              and user.has_permission("incident.update")),
        "can_link_mo": svc.can_link_mo(i, user),
        "can_attach": svc.can_attach(i, user),
        "is_reporter": svc.is_reporter(i, user),
    })
    return out


def _payload():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


# ── list / summary / options ────────────────────────────────────────

@bp.route("/incidents", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required()
def incidents_list(api_user):
    if not _may_use_module(api_user):
        return _forbidden_module()
    svc = IncidentService()
    q = svc.visible_query(api_user)
    if is_native_api_request():
        # Mobile-only narrowing, never a visibility rule: FMS Web (not
        # native) keeps the full history regardless of this value.
        # occurred_at is stored naive UTC (see incident/service.py's
        # _naive_utc) -- the cutoff must match or every comparison
        # would be off by the server's UTC offset (none here, but the
        # convention is what every other query in this schema follows).
        cutoff = (datetime.now(timezone.utc).replace(tzinfo=None)
                 - timedelta(days=mobile_incident_history_days()))
        q = q.filter(Incident.occurred_at >= cutoff)
    args = request.args
    if args.get("mine") == "1":
        q = q.filter(Incident.reported_by == api_user.id)
    status = args.get("status")
    if status == "OPEN":
        q = q.filter(Incident.status.notin_(("RESOLVED", "CLOSED",
                                             "CANCELLED")))
    elif status:
        q = q.filter(Incident.status == status)
    if args.get("incident_type"):
        q = q.filter(Incident.incident_type == args["incident_type"])
    vehicle_id = args.get("vehicle_id", type=int)
    if vehicle_id:
        q = q.filter(Incident.vehicle_id == vehicle_id)
    search = (args.get("q") or "").strip().lower()
    if search:
        from app.modules.master_data.vehicle.models import Vehicle
        like = f"%{search}%"
        q = (q.join(Vehicle, Vehicle.id == Incident.vehicle_id)
             .filter(or_(func.lower(Incident.document_number).like(like),
                         func.lower(Incident.description).like(like),
                         func.lower(Incident.location_text).like(like),
                         func.lower(Vehicle.plate_number).like(like),
                         func.lower(Vehicle.conduction_number).like(like))))

    try:
        page = max(1, int(args.get("page", 1)))
        page_size = min(max(1, int(args.get("page_size", 20))), 200)
    except (TypeError, ValueError):
        return _err("validation_error",
                    "page and page_size must be integers.", 400)
    total = q.count()
    rows = (q.order_by(Incident.occurred_at.desc(), Incident.id.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    labels = _type_labels()
    return jsonify({
        "items": [_row(i, labels) for i in rows],
        "total": total, "page": page, "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    })


@bp.route("/incidents/summary", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required()
def incidents_summary(api_user):
    if not _may_use_module(api_user):
        return _forbidden_module()
    q = IncidentService().visible_query(api_user)
    counts = dict(q.with_entities(Incident.status, func.count(Incident.id))
                  .group_by(Incident.status).all())
    by_status = {s: int(counts.get(s, 0)) for s in STATUSES}
    open_count = sum(by_status[s] for s in
                     ("SUBMITTED", "UNDER_INVESTIGATION", "ACTION_REQUIRED"))
    return jsonify({"total": sum(by_status.values()), "open": open_count,
                    "by_status": by_status})


@bp.route("/incidents/form-options", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required()
def incidents_form_options(api_user):
    if not _may_use_module(api_user):
        return _forbidden_module()
    return jsonify({
        "incident_types": [{"code": t.code, "label": t.description}
                           for t in IncidentService.incident_types()],
        "statuses": list(STATUSES),
    })


# ── report / detail / edit ──────────────────────────────────────────

@bp.route("/incidents", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required("incident.create")
def incidents_report(api_user):
    svc = IncidentService()
    try:
        incident, created = svc.report(_payload(), api_user)
    except IncidentError as exc:
        return _err("validation_error", str(exc), 400)
    except LookupError:
        return _err("not_found", "Vehicle not found, or not one you can "
                                 "report on.", 404)
    return jsonify(_detail(incident, api_user, svc)), (201 if created else 200)


@bp.route("/incidents/<int:incident_id>", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required()
def incidents_get(api_user, incident_id):
    svc = IncidentService()
    incident = svc.get_visible(incident_id, api_user)
    if incident is None:
        return _not_found()
    return jsonify(_detail(incident, api_user, svc))


@bp.route("/incidents/<int:incident_id>", methods=["PUT"])
@feature_required(FEATURE)
@api_auth_required()
def incidents_update(api_user, incident_id):
    svc = IncidentService()
    incident = svc.get_visible(incident_id, api_user)
    if incident is None:
        return _not_found()
    try:
        svc.update(incident, _payload(), api_user)
    except IncidentForbidden as exc:
        return _err("forbidden", str(exc), 403)
    except IncidentError as exc:
        return _err("validation_error", str(exc), 400)
    return jsonify(_detail(incident, api_user, svc))


@bp.route("/incidents/<int:incident_id>/status", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required()
def incidents_status(api_user, incident_id):
    svc = IncidentService()
    incident = svc.get_visible(incident_id, api_user)
    if incident is None:
        return _not_found()
    data = _payload()
    try:
        svc.change_status(incident, data.get("status"), api_user,
                          remarks=data.get("remarks"))
    except IncidentStateError as exc:
        return _err("conflict", str(exc), 409)
    except IncidentForbidden as exc:
        return _err("forbidden", str(exc), 403)
    except IncidentError as exc:
        return _err("validation_error", str(exc), 400)
    return jsonify(_detail(incident, api_user, svc))


# ── work orders ─────────────────────────────────────────────────────

@bp.route("/incidents/<int:incident_id>/mo-candidates", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required("incident.update")
def incidents_mo_candidates(api_user, incident_id):
    svc = IncidentService()
    incident = svc.get_visible(incident_id, api_user)
    if incident is None:
        return _not_found()
    if not api_user.has_permission("maintenanceorder.view"):
        return jsonify({"items": []})
    return jsonify({"items": [{
        "id": mo.id, "document_number": mo.document_number,
        "status": mo.status,
        "scheduled_date": mo.scheduled_date.isoformat()
        if mo.scheduled_date else None,
        "description": mo.notification_description,
    } for mo in svc.mo_candidates(incident, api_user)]})


@bp.route("/incidents/<int:incident_id>/link-mo", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required("incident.update")
def incidents_link_mo(api_user, incident_id):
    svc = IncidentService()
    incident = svc.get_visible(incident_id, api_user)
    if incident is None:
        return _not_found()
    data = _payload()
    if "maintenance_order_id" not in data:
        return _err("validation_error",
                    "maintenance_order_id is required (null to unlink).",
                    400)
    try:
        svc.link_mo(incident, data["maintenance_order_id"], api_user)
    except IncidentForbidden as exc:
        return _err("forbidden", str(exc), 403)
    except IncidentError as exc:
        return _err("validation_error", str(exc), 400)
    return jsonify(_detail(incident, api_user, svc))


# ── attachments (photos) ────────────────────────────────────────────

@bp.route("/incidents/<int:incident_id>/attachments", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required()
def incidents_attachments(api_user, incident_id):
    svc = IncidentService()
    incident = svc.get_visible(incident_id, api_user)
    if incident is None:
        return _not_found()
    from app.core.attachments.attachment_service import AttachmentService
    from app.modules.api.attachments import (
        _attachment_json, _attachments_allowed_for)
    rows = AttachmentService().list_for(REFERENCE_TABLE, incident.id)
    return jsonify({
        "items": [_attachment_json(a) for a in rows],
        "attachment_allowed": _attachments_allowed_for(REFERENCE_TABLE),
        "can_attach": svc.can_attach(incident, api_user),
    })


@bp.route("/incidents/<int:incident_id>/attachments", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required()
def incidents_attachment_upload(api_user, incident_id):
    svc = IncidentService()
    incident = svc.get_visible(incident_id, api_user)
    if incident is None:
        return _not_found()
    if not svc.can_attach(incident, api_user):
        return _err("forbidden", "You may not add files to this incident.",
                    403)
    from app.modules.api.attachments import (
        _attachment_json, _attachments_allowed_for, _attachments_blocked)
    if not _attachments_allowed_for(REFERENCE_TABLE):
        return _attachments_blocked(REFERENCE_TABLE)
    file = request.files.get("file")
    if file is None or not file.filename:
        return _err("bad_request", "No file was uploaded.", 400)
    from app.core.attachments.attachment_service import (
        AttachmentError, AttachmentService)
    try:
        att = AttachmentService().upload(
            file, REFERENCE_TABLE, incident.id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _err("validation_error", str(exc), 400)
    return jsonify(_attachment_json(att)), 201
