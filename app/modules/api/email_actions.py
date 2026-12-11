"""Secure email approval endpoints (v329).

The email's buttons open the React page /email-action#t=<token>. The
token lives in the URL FRAGMENT, which browsers never send to a server,
so it does not appear in access logs; the page forwards it in the
X-FMS-Action-Token header (GETs) or the JSON body (POSTs).

    GET  /email-actions/status    no sign-in. Is the LINK still usable?
                                   Never reveals the document.
    GET  /email-actions/preview   signed in. Validate everything, return
                                   what the approver confirms. Read-only:
                                   it never decides and never spends the
                                   token, so mail scanners that pre-open
                                   links cannot act.
    POST /email-actions/execute   signed in + {"token", "confirm": true,
                                   "remarks"}. Re-validates everything
                                   under row locks and runs the module's
                                   own approve/reject/return.
    POST /email-actions/resend    signed in + {"token"}. A fresh email to
                                   the same approver for a link that
                                   expired or was replaced.

The caller's identity is ALWAYS the bearer token's user. Nothing in a
request -- user ids, document ids, action names, statuses -- is trusted:
the token row decides which document, step and action; the live
approval records decide whether it may still happen.

CSRF: the API is bearer-token only and non-credentialed (no cookie
authenticates any of these routes; see app/core/cors.py), so a cross-
site form or image cannot carry the caller's credential. ``confirm:
true`` is additionally required so no accidental POST can decide.
"""
from flask import jsonify, request

from app.core.approval.email_action.service import (
    EmailApprovalService, Outcome, INVALID)
from app.modules.api.auth import api_auth_required
from app.modules.api.routes import bp

_HEADER = "X-FMS-Action-Token"


def _reply(outcome: Outcome):
    response = jsonify(outcome.to_json())
    # Never cached by a browser or proxy: the body describes a live
    # decision and must be re-checked every time it is shown.
    response.headers["Cache-Control"] = "no-store"
    return response, outcome.http_status


def _header_token():
    return (request.headers.get(_HEADER) or "").strip()


def _body_token():
    payload = request.get_json(silent=True) or {}
    value = payload.get("token")
    return value.strip() if isinstance(value, str) else ""


@bp.route("/email-actions/status", methods=["GET"])
def email_action_status():
    raw = _header_token()
    if not raw:
        return _reply(Outcome(INVALID))
    return _reply(EmailApprovalService().status(raw))


@bp.route("/email-actions/preview", methods=["GET"])
@api_auth_required()
def email_action_preview(api_user):
    raw = _header_token()
    if not raw:
        return _reply(Outcome(INVALID))
    return _reply(EmailApprovalService().preview(raw, api_user))


@bp.route("/email-actions/execute", methods=["POST"])
@api_auth_required()
def email_action_execute(api_user):
    payload = request.get_json(silent=True) or {}
    raw = _body_token()
    if not raw:
        return _reply(Outcome(INVALID))
    remarks = payload.get("remarks")
    if remarks is not None and not isinstance(remarks, str):
        remarks = None
    return _reply(EmailApprovalService().execute(
        raw, api_user, remarks=remarks,
        confirm=payload.get("confirm") is True))


@bp.route("/email-actions/resend", methods=["POST"])
@api_auth_required()
def email_action_resend(api_user):
    raw = _body_token()
    if not raw:
        return _reply(Outcome(INVALID))
    return _reply(EmailApprovalService().resend(raw, api_user))
