"""Emergency Force-Track API -- optional module (FMS_FORCE_TRACK_ENABLED).

Officer (FMS Field, a role with the permission):
  GET  /force-track/settings              signed in   parameters, reasons,
                                                      notice + whether the
                                                      caller acknowledged it
  POST /force-track                       .create     issue an order
  GET  /force-track?vehicle_id=&status=   .view       orders in org scope
  GET  /force-track/<id>                  .view       order + timeline +
                                                      driver's devices +
                                                      latest location
  POST /force-track/<id>/resend           .create     push again
  POST /force-track/<id>/cancel           .update     end it now

Driver (the order's target; no extra permission):
  POST /force-track/consent               signed in   acknowledge notice
  GET  /my/force-track/active             signed in   orders addressed to
                                                      me that are in force
  POST /my/force-track/<id>/events        target      RECEIVED / STARTED /
                                                      AWAITING_DRIVER /
                                                      START_FAILED /
                                                      STOPPED_BY_PHONE

A vehicle or an order outside the caller's reach is 404, never 403 --
the same rule as the Rescue Map: a 403 would confirm it exists. Points
themselves go to the existing POST /my/vehicles/<id>/locations.
"""
from flask import jsonify, request

from app.core.feature_flags import feature_required
from app.modules.api.auth import api_auth_required
from app.modules.api.routes import bp
from app.modules.force_track.models import ForceTrackRequest
from app.modules.force_track.service import (
    CREATE, UPDATE, VIEW, ForceTrackConflict, ForceTrackError,
    ForceTrackService)

FEATURE = "force_track"
STATUSES = ("ACTIVE", "CANCELLED", "EXPIRED")


def _not_found(what="Force-track order"):
    return jsonify({"error": "not_found",
                    "message": f"{what} not found."}), 404


def _bad(exc: ForceTrackError):
    return jsonify({"error": exc.code, "message": str(exc)}), 400


# ── settings & consent ──────────────────────────────────────────────────────

@bp.route("/force-track/settings", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required()
def force_track_settings(api_user):
    svc = ForceTrackService()
    settings = svc.settings()
    return jsonify({
        **settings,
        "consented": svc.has_consented(api_user),
        "can_view": api_user.has_permission(VIEW),
        "can_create": api_user.has_permission(CREATE),
        "can_cancel": api_user.has_permission(UPDATE),
    })


@bp.route("/force-track/consent", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required()
def force_track_consent(api_user):
    data = request.get_json(silent=True) or {}
    try:
        row = ForceTrackService().record_consent(
            api_user, data.get("notice_hash"), data.get("device_id"))
    except ForceTrackError as exc:
        return jsonify({"error": exc.code, "message": str(exc)}), 409
    return jsonify({"consented": True,
                    "accepted_at": row.accepted_at.isoformat() + "Z"})


# ── officer ─────────────────────────────────────────────────────────────────

@bp.route("/force-track", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required(CREATE)
def force_track_issue(api_user):
    """Body: vehicle_id, reason_code, reason_text (>= 10 chars),
    duration_minutes (optional; default and maximum are System
    Parameters), client_uuid (recommended), driver_user_id (optional:
    the assignee the officer saw; a mismatch answers assignee_changed).

    201 with the order and the push summary; 200 for a repeated
    client_uuid; 409 already_active with the order in force."""
    data = request.get_json(silent=True) or {}
    svc = ForceTrackService()
    try:
        req, created = svc.issue(api_user, data)
    except LookupError:
        return _not_found("Vehicle")
    except ForceTrackError as exc:
        return _bad(exc)
    except ForceTrackConflict as exc:
        return jsonify({"error": "already_active", "message": str(exc),
                        "request": svc.to_dict(exc.existing)}), 409
    return jsonify({"request": svc.to_dict(req, detail=True)}), (
        201 if created else 200)


@bp.route("/force-track", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required(VIEW)
def force_track_list(api_user):
    svc = ForceTrackService()
    svc.expire_due()
    q = svc.visible_query(api_user)
    vehicle_id = request.args.get("vehicle_id", type=int)
    if vehicle_id:
        q = q.filter(ForceTrackRequest.vehicle_id == vehicle_id)
    status = (request.args.get("status") or "").upper()
    if status in STATUSES:
        q = q.filter(ForceTrackRequest.status == status)
    limit = min(max(request.args.get("limit", 50, type=int), 1), 200)
    rows = q.order_by(ForceTrackRequest.id.desc()).limit(limit).all()
    return jsonify({"items": [svc.to_dict(r) for r in rows]})


def _visible(request_id, user):
    svc = ForceTrackService()
    svc.expire_due()
    return svc, svc.get_visible(request_id, user)


@bp.route("/force-track/<int:request_id>", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required(VIEW)
def force_track_detail(request_id, api_user):
    svc, req = _visible(request_id, api_user)
    if req is None:
        return _not_found()
    return jsonify({"request": svc.to_dict(req, detail=True)})


@bp.route("/force-track/<int:request_id>/resend", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required(CREATE)
def force_track_resend(request_id, api_user):
    svc, req = _visible(request_id, api_user)
    if req is None:
        return _not_found()
    try:
        summary = svc.resend(req, api_user)
    except ForceTrackError as exc:
        return jsonify({"error": exc.code, "message": str(exc)}), 409
    return jsonify({"push": summary,
                    "request": svc.to_dict(req, detail=True)})


@bp.route("/force-track/<int:request_id>/cancel", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required(UPDATE)
def force_track_cancel(request_id, api_user):
    svc, req = _visible(request_id, api_user)
    if req is None:
        return _not_found()
    data = request.get_json(silent=True) or {}
    try:
        svc.cancel(req, api_user, data.get("reason"))
    except ForceTrackError as exc:
        return jsonify({"error": exc.code, "message": str(exc)}), 409
    return jsonify({"request": svc.to_dict(req, detail=True)})


# ── driver's phone ──────────────────────────────────────────────────────────

@bp.route("/my/force-track/active", methods=["GET"])
@feature_required(FEATURE)
@api_auth_required()
def my_force_track_active(api_user):
    """Orders addressed to the caller that are in force. The phone asks
    on every app open/resume and about once a minute while a forced
    session runs -- the fallback for a push that never arrived, and how
    a cancel reaches a phone that missed the cancel push."""
    svc = ForceTrackService()
    return jsonify({"items": [svc.to_dict(r, for_driver=True)
                              for r in svc.my_active(api_user)]})


@bp.route("/my/force-track/<int:request_id>/events", methods=["POST"])
@feature_required(FEATURE)
@api_auth_required()
def my_force_track_event(request_id, api_user):
    from app.extensions import db
    req = db.session.get(ForceTrackRequest, request_id)
    if req is None or req.target_user_id != api_user.id:
        return _not_found()
    svc = ForceTrackService()
    try:
        svc.record_phone_event(req, api_user,
                               request.get_json(silent=True) or {})
    except ForceTrackError as exc:
        return _bad(exc)
    except LookupError:
        return _not_found()
    return jsonify({"request": svc.to_dict(req, for_driver=True)})
