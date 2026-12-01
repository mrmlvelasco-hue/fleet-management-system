"""REST API v1.

Scoped deliberately to the two confirmed consumers rather than exposing
everything:

  * GPS / telematics units posting odometer readings. This is the
    highest-value endpoint in the system -- Vehicle.current_odometer is
    what the PM due-calculation engine reads, so an automatic feed turns
    PM scheduling from "someone remembers to type the km in" into
    something that maintains itself.
  * A mobile app reading fleet and PM data.

Everything is versioned under /api/v1/ so a future breaking change can
ship as /api/v2/ without stranding devices already in the field --
firmware on a vehicle-mounted unit is not something you can redeploy
quickly.
"""
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from app.extensions import db
from app.modules.api.auth import api_auth_required, issue_token
from app.modules.api.pagination import default_page_size
from app.core.feature_flags import enabled_features
from app.modules.api.session_settings import (
    session_timeout_minutes, session_warning_minutes,
    session_remember_policy, refresh_token_lifetime, ALWAYS_TIMEOUT)
bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")


def _vehicle_json(v, include_pm=False):
    data = {
        "id": v.id,
        "plate_number": v.plate_number,
        "conduction_number": v.conduction_number,
        "brand": v.brand,
        "model": v.model,
        "year": v.year,
        "status": v.status,
        "current_odometer": v.current_odometer,
        "branch": v.branch.name if v.branch else None,
        "assigned_driver": (v.assigned_driver.full_name
                           if v.assigned_driver else None),
    }
    if include_pm:
        # Most urgent across ALL of the vehicle's PM profiles (tire, PMS,
        # aircon...). recommend(v) alone looks only at the first schedule
        # the database returns (schedules[0], unordered), so a vehicle
        # with a due PMS reported its not-yet-due tire package instead.
        from app.modules.maintenance_config.service import (
            PMScopeTemplateService)
        rec = PMScopeTemplateService().get_most_urgent_recommendation(v)
        pkg = rec.get("recommended_package")
        data["pm_status"] = {
            "status": rec["status"],
            "due_by": rec["due_by"],
            "due_odometer": rec["due_odometer"],
            "due_date": (rec["due_date"].isoformat()
                        if rec["due_date"] else None),
            "reason": rec["reason"],
            "recommended_package_id": pkg.id if pkg else None,
            "beyond_defined_cycle": rec.get("beyond_defined_cycle", False),
        }
    return data


def _is_native_client(payload):
    """Whether this caller holds its own credentials.

    Explicit opt-in from the client rather than sniffing the User-Agent
    or the Origin header: a WebView's UA is a browser UA, and guessing
    wrong in the permissive direction would hand the refresh token to a
    real browser in the response body, which is the one thing this must
    never do.
    """
    return str(payload.get("client") or "").lower() == "native"


@bp.route("/auth/token", methods=["POST"])
def auth_token():
    """Exchange username/password for a bearer token.

    Intentionally NOT rate-limited here -- that belongs at the reverse
    proxy / WAF layer where it can be applied per-IP across the whole
    app, rather than being re-implemented per endpoint.
    """
    payload = request.get_json(silent=True) or {}
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    if not username or not password:
        return jsonify({"error": "bad_request",
                       "message": "username and password are required."}), 400

    # Routed through AuthService rather than querying User and calling
    # verify_password directly (as this endpoint used to): that was the
    # actual lockout bug. Lockout is enforced in exactly one place
    # (AuthService.authenticate), by failed_login_attempts on the User
    # row; a login path that does its own credential check bypasses it
    # silently; this endpoint -- the one the React SPA and the mobile
    # app actually sign in through -- did exactly that, so an account
    # could never lock out no matter how many attempts failed here, even
    # though the server-rendered web login enforced it correctly.
    from app.modules.auth.service import AuthService, AccountLockedError
    try:
        user = AuthService().authenticate(username, password)
    except AccountLockedError as exc:
        return jsonify({"error": "account_locked", "message": str(exc)}), 423
    # Same generic message whether the username is unknown or the
    # password is wrong, so the endpoint can't be used to discover which
    # usernames exist.
    if user is None:
        return jsonify({"error": "unauthorized",
                       "message": "Invalid username or password."}), 401
    # The mobile channel gate.
    #
    # Checked AFTER the password, deliberately. Checked before it, the
    # endpoint would answer differently for a real username with the
    # wrong password than for one lacking mobile access -- an oracle for
    # which accounts exist and which are provisioned for the field app,
    # readable without knowing any password at all.
    #
    # Only the native branch. A browser never sends client=native, so a
    # user without mobile access is an ordinary web user, not a disabled
    # account. That separation is the whole reason this is a channel
    # flag rather than a permission or an is_active edit.
    if _is_native_client(payload) and not user.mobile_access:
        return jsonify({
            "error": "mobile_access_denied",
            "message": "This account is not enabled for the mobile app. "
                       "Ask your Fleet administrator to switch on Mobile "
                       "access in User Maintenance.",
        }), 403

    from app.modules.api.auth import (issue_refresh_token,
                                      set_refresh_cookie)
    refresh, expires_at = issue_refresh_token(
        user, lifetime=refresh_token_lifetime())
    body = issue_token(user, is_native=_is_native_client(payload))

    # A native client asks for the refresh token in the BODY.
    #
    # The cookie is the right answer for a browser -- a token
    # JavaScript can read is a token an injected script can steal -- but
    # it cannot serve a Capacitor WebView. The app's origin is
    # http://localhost while the API is on another host, so the cookie
    # is cross-site and SameSite=Lax means the browser will not send it.
    # A driver offline for a few hours would reopen the app logged out,
    # holding unsent checklist drafts: the exact failure the offline
    # work exists to prevent.
    #
    # Nothing is given up by this. The httpOnly cookie defends against
    # browser CSRF and script access, and a native app has no
    # attacker-controlled page from which to mount either. The token is
    # held in Keychain/Keystore on the device.
    # "Remember me". Defaults to TRUE, which is what the system has
    # always done -- flipping the default would silently start signing
    # everyone out daily, a change nobody asked for. Unchecking the box
    # is the new capability, not a new default.
    remember = payload.get("remember", True)
    if not isinstance(remember, bool):
        remember = str(remember).lower() not in ("false", "0", "no", "")

    if _is_native_client(payload):
        body["refresh_token"] = refresh
        body["refresh_expires_at"] = expires_at.isoformat()
        # The device decides whether to write this to the Keystore. Told
        # explicitly rather than inferred, so the app is not guessing at
        # the user's intent from a field it did not send.
        body["remember"] = remember
        return jsonify(body)

    response = jsonify(body)
    # Browser flow unchanged: the refresh token rides in an httpOnly
    # cookie and never appears in the body, so script can neither read
    # it nor replay it cross-site.
    # ALWAYS_TIMEOUT: the cookie always carries the (short) token expiry,
    # ticked or not, so a browser restart within the idle window still
    # works and after it nothing does. "Remember me" no longer extends a
    # session under this policy -- the login page offers "Remember my
    # username" instead.
    if session_remember_policy() == ALWAYS_TIMEOUT:
        remember = True
    return set_refresh_cookie(response, refresh, expires_at,
                              remember=remember)


@bp.route("/auth/refresh", methods=["POST"])
def auth_refresh():
    """Exchange the refresh cookie for a new access token.

    Deliberately takes NO Authorization header: this is the endpoint a
    freshly-opened tab calls when it has no access token at all, which
    is the situation the whole mechanism exists to serve.
    """
    from app.modules.api.auth import (REFRESH_COOKIE, issue_refresh_token,
                                      set_refresh_cookie,
                                      user_from_refresh_token)

    payload = request.get_json(silent=True) or {}
    # Body first, then cookie. A native client has no cookie jar at all,
    # which is precisely why it cannot use the browser flow.
    supplied = payload.get("refresh_token")
    user = user_from_refresh_token(
        supplied or request.cookies.get(REFRESH_COOKIE))
    if user is None:
        return jsonify({"error": "unauthorized",
                        "message": "Please sign in again."}), 401

    # The same gate again, and this is the one that makes the flag mean
    # anything.
    #
    # Gating only the login would leave a valid 14-day refresh token on
    # a device that has just been revoked, still minting access tokens
    # for a fortnight -- precisely the lost-phone case the switch exists
    # for. Re-checked here on every use for the same reason the account
    # state is: a decision to revoke has to take effect promptly, not
    # whenever the credential happens to expire.
    #
    # `supplied` is the native signal (a body token; a browser has none),
    # so the cookie path is untouched.
    #
    # Same message and status as an invalid token: a revoked device
    # learns it must sign in again, and learns nothing else.
    if supplied and not user.mobile_access:
        return jsonify({"error": "unauthorized",
                        "message": "Please sign in again."}), 401

    # Rotated on every use, so a token captured from an old response
    # stops working as soon as the legitimate client refreshes, and an
    # active session never has to re-login on a fixed schedule. Rotation
    # matters MORE on a device, not less: the token sits on hardware
    # that gets lost, lent and resold.
    refresh, expires_at = issue_refresh_token(
        user, lifetime=refresh_token_lifetime())
    # `supplied` (a body refresh token) is the same native signal
    # `_is_native_client` checks at login -- a browser never has one.
    body = issue_token(user, is_native=bool(supplied))

    # Answered the way it was asked. A client that sent its token in the
    # body gets the replacement there; a browser gets a fresh cookie and
    # nothing readable.
    if supplied:
        body["refresh_token"] = refresh
        body["refresh_expires_at"] = expires_at.isoformat()
        return jsonify(body)

    return set_refresh_cookie(jsonify(body), refresh, expires_at)


@bp.route("/auth/session-policy", methods=["GET"])
def auth_session_policy():
    """Public (no sign-in): the login page needs the policy BEFORE anyone
    signs in, to label the checkbox ("Remember my username" under
    ALWAYS_TIMEOUT, "Remember me on this device" under REMEMBER_EXTENDS).
    Reveals nothing about any user."""
    return jsonify({"session_remember_policy": session_remember_policy()})


# ── Per-user UI preferences ─────────────────────────────────────────────
import json
import re as _re

_PREF_KEY = _re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
#: A preference is a setting, not a document.
_PREF_MAX_BYTES = 2000


@bp.route("/me/preferences", methods=["GET"])
@api_auth_required()
def my_preferences(api_user):
    """The caller's own UI preferences as {key: value}. Per user, on the
    server, so a choice made on one device applies on every other (the
    mobile app renders the same Dashboard)."""
    from app.modules.user_management.models import UserPreference
    out = {}
    for p in UserPreference.query.filter_by(user_id=api_user.id).all():
        try:
            out[p.pref_key] = json.loads(p.value_json)
        except ValueError:
            continue        # a damaged row must not break the dashboard
    return jsonify(out)


@bp.route("/me/preferences/<pref_key>", methods=["PUT"])
@api_auth_required()
def set_my_preference(api_user, pref_key):
    """Save one preference for the caller. Body: {"value": <any JSON>}."""
    from app.modules.user_management.models import UserPreference
    if not _PREF_KEY.match(pref_key or ""):
        return jsonify({"error": "validation",
                        "message": "Invalid preference key."}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or "value" not in payload:
        return jsonify({"error": "validation",
                        "message": "Body must be {\"value\": ...}."}), 400
    value_json = json.dumps(payload["value"], separators=(",", ":"))
    if len(value_json.encode("utf-8")) > _PREF_MAX_BYTES:
        return jsonify({"error": "validation",
                        "message": "Preference value is too large."}), 400
    row = UserPreference.query.filter_by(
        user_id=api_user.id, pref_key=pref_key).first()
    if row is None:
        row = UserPreference(user_id=api_user.id, pref_key=pref_key,
                             value_json=value_json)
        db.session.add(row)
    else:
        row.value_json = value_json
    db.session.commit()
    return jsonify({"key": pref_key, "value": payload["value"]})


@bp.route("/auth/logout", methods=["POST"])
def auth_logout():
    """Clear the refresh cookie.

    The access token is not revoked -- it is stateless and short-lived,
    and a revocation list would be a bigger change than it earns here.
    What this guarantees is that no NEW access token can be minted, so
    the session ends within the access token's remaining lifetime.
    """
    from app.modules.api.auth import clear_refresh_cookie
    return clear_refresh_cookie(jsonify({"ok": True}))


@bp.route("/me", methods=["GET"])
@api_auth_required()
def me(api_user):
    """Who am I, and what may I do -- lets a mobile app hide actions the
    signed-in user can't perform, using the real permission list."""
    # The assignee this account is linked to, if any. Queried here
    # rather than reached through a relationship on User: the reverse
    # direction is wanted in this one endpoint, and a backref would
    # hang a relationship off User that every other query loading a
    # user would carry for nothing.
    from app.modules.master_data.driver.models import Driver
    assignee = Driver.query.filter_by(user_id=api_user.id).first()

    return jsonify({
        "id": api_user.id,
        "username": api_user.username,
        "full_name": api_user.full_name,
        "email": api_user.email,
        "roles": [r.name for r in api_user.roles],
        # User.branch_id is the single dashboard data-access boundary.
        # NULL deliberately means GLOBAL; React uses this only to reset
        # the branch selector when the authenticated user changes.
        "branch_id": api_user.branch_id,
        "permissions": sorted(
            p.code for r in api_user.roles for p in r.permissions),
        # Reported so the app can say something TRUE when the answer is
        # no. The only other signal is a bare 403 from the token
        # endpoint, which looks exactly like a wrong password from the
        # driver's side -- they would retype until the account locked.
        "mobile_access": bool(api_user.mobile_access),
        # The configured LIST_PAGES, so React's list hook uses the same
        # page size as the API instead of its own literal. Carried on
        # /me rather than a new endpoint because /me is already fetched
        # once per session and cached -- a settings call per list screen
        # would be a round trip to learn a number that never changes.
        "list_page_size": default_page_size(),
        # How long the SPA lets someone stay idle before logging them
        # out, and how much warning to give first -- both live reads of
        # System Parameters (SESSION_TIMEOUT_MINUTES/_WARNING_MINUTES),
        # carried on /me for the same reason list_page_size is: fetched
        # once per session already, no reason for a second round trip
        # to learn two numbers that rarely change.
        "session_timeout_minutes": session_timeout_minutes(),
        # ALWAYS_TIMEOUT | REMEMBER_EXTENDS (System Parameters). The app
        # keeps the refresh token alive while the user is active under
        # ALWAYS_TIMEOUT.
        "session_remember_policy": session_remember_policy(),
        "session_warning_minutes": session_warning_minutes(),
        # Optional modules switched on for this deployment (.env, read
        # at start-up). Plain booleans, the same for every user --
        # whether a user may USE a module is still their permissions.
        # Frontends use this only to decide what to draw; the API
        # enforces it independently (app/core/feature_flags.py).
        "features": enabled_features(),
        # Always present, null when unlinked. A client forced to tell
        # "no assignee" from "this server predates the field app" by a
        # missing key ends up guessing.
        "assignee": None if assignee is None else {
            "id": assignee.id,
            "person_id": assignee.person_id,
            "employee_number": assignee.employee_number,
            "full_name": assignee.full_name,
        },
    })


@bp.route("/vehicles", methods=["GET"])
@api_auth_required("vehicle.view")
def list_vehicles(api_user):
    from app.modules.master_data.vehicle.service import VehicleService
    plate = request.args.get("plate")
    if plate:
        # Exact-match lookup, the original behaviour. Kept separate from
        # the list path below: this answers "which vehicle is THIS
        # plate", and folding it into a fuzzy search would change what
        # existing integrations get back for a plate that is a prefix of
        # another.
        needle = plate.strip().upper()
        vehicles = [v for v in VehicleService().list(user=api_user)
                   if (v.plate_number or "").upper() == needle
                   or (v.conduction_number or "").upper() == needle]
        limit = min(request.args.get("limit", default=100, type=int), 500)
        return jsonify({"count": len(vehicles),
                       "results": [_vehicle_json(v) for v in vehicles[:limit]]})

    from app.modules.api.vehicles import build_vehicle_list
    return build_vehicle_list(api_user)


@bp.route("/vehicles/<int:vehicle_id>", methods=["GET"])
@api_auth_required("vehicle.view")
def get_vehicle(api_user, vehicle_id):
    from app.modules.master_data.vehicle.service import VehicleService
    vehicle = VehicleService().get_visible(vehicle_id, api_user)
    if vehicle is None:
        return jsonify({"error": "not_found",
                       "message": "Vehicle not found or not visible to "
                                  "this account."}), 404
    from app.modules.api.vehicles import detail_json
    return jsonify(detail_json(vehicle))


def _apply_odometer_update(vehicle, raw, api_user=None):
    """Shared by both the vehicle_id and plate-number odometer
    endpoints, so the two entry points can never enforce different
    rules -- there is exactly one place that decides what a valid
    reading looks like.

    Returns (response_dict, http_status). Does not commit if the
    reading is rejected.
    """
    if raw is None:
        return {"error": "bad_request",
               "message": "'odometer' is required."}, 400
    try:
        reading = int(float(str(raw).replace(",", "")))
    except (TypeError, ValueError):
        return {"error": "bad_request",
               "message": f"'odometer' must be a number, got {raw!r}."}, 400
    if reading < 0:
        return {"error": "bad_request",
               "message": "'odometer' cannot be negative."}, 400

    previous = vehicle.current_odometer
    if previous is not None and reading < previous:
        return {
            "error": "conflict",
            "message": f"Reading {reading:,} is lower than the vehicle's "
                       f"current odometer {previous:,}. An odometer cannot "
                       f"decrease; ignoring to protect PM scheduling.",
            "current_odometer": previous,
        }, 409

    # Logged as well as applied. This is the by-plate endpoint used by
    # telematics integrations, so source=API distinguishes a machine
    # feed from a driver's entry in the history -- which is most of the
    # value of having a history at all.
    from app.modules.master_data.vehicle.odometer_service import (
        OdometerService)
    # api_user is threaded in from the caller rather than read from a
    # global: this helper is shared by the vehicle_id and by-plate
    # endpoints precisely so the two can never enforce different rules,
    # and it must not start depending on which one called it.
    OdometerService().record(vehicle.id, reading, source="API",
                             user=api_user)

    return {
        "vehicle_id": vehicle.id,
        "plate_number": vehicle.plate_number or vehicle.conduction_number,
        "previous_odometer": previous,
        "current_odometer": reading,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        **{"pm_status": _vehicle_json(vehicle, include_pm=True)["pm_status"]},
    }, 200


@bp.route("/vehicles/<int:vehicle_id>/odometer", methods=["POST"])
@api_auth_required("vehicle.update")
def update_odometer(api_user, vehicle_id):
    """Record an odometer reading -- the GPS/telematics entry point.

    Two rules matter here and are enforced server-side, because the
    caller is an unattended device:

    * An odometer cannot go BACKWARDS. A GPS glitch, a device swap, or a
      replayed message would otherwise rewind the reading and silently
      reset every PM due calculation for that vehicle. A lower reading is
      rejected with 409 rather than quietly ignored, so the sending
      system can log and surface it.
    * The response includes the resulting PM status, so the telematics
      platform learns immediately that this reading has just made a
      service due -- without having to poll a second endpoint.
    """
    from app.modules.master_data.vehicle.service import VehicleService
    vehicle = VehicleService().get_visible(vehicle_id, api_user)
    if vehicle is None:
        return jsonify({"error": "not_found",
                       "message": "Vehicle not found or not visible to "
                                  "this account."}), 404

    payload = request.get_json(silent=True) or {}
    body, status = _apply_odometer_update(vehicle, payload.get("odometer"),
                                          api_user=api_user)
    return jsonify(body), status


@bp.route("/vehicles/by-plate/odometer", methods=["POST"])
@api_auth_required("vehicle.update")
def update_odometer_by_plate(api_user):
    """Same as POST /vehicles/<id>/odometer, but looked up by plate or
    conduction number instead of the internal vehicle id -- for a
    source system (an SMS-consolidation tool, a fleet-card reader) that
    only knows the plate, not this system's own database id.

    A body parameter rather than a URL path segment specifically
    because a plate number can contain characters ('/', spaces) that
    would need careful URL-encoding in a path; a JSON body avoids that
    entirely for the calling system.
    """
    payload = request.get_json(silent=True) or {}
    plate = (payload.get("plate_number") or "").strip()
    if not plate:
        return jsonify({"error": "bad_request",
                       "message": "'plate_number' is required."}), 400

    from app.modules.master_data.vehicle.service import VehicleService
    needle = plate.upper()
    match = next((v for v in VehicleService().list(user=api_user)
                 if (v.plate_number or "").upper() == needle
                 or (v.conduction_number or "").upper() == needle), None)
    if match is None:
        return jsonify({
            "error": "not_found",
            "message": f"No vehicle found with plate or conduction number "
                      f"'{plate}'.",
        }), 404

    body, status = _apply_odometer_update(match, payload.get("odometer"),
                                          api_user=api_user)
    return jsonify(body), status


@bp.route("/vehicles/<int:vehicle_id>/pm-status", methods=["GET"])
@api_auth_required("vehicle.view")
def vehicle_pm_status(api_user, vehicle_id):
    """PM due status on its own -- for a dashboard or a device that
    wants to check without posting a reading."""
    from app.modules.master_data.vehicle.service import VehicleService
    vehicle = VehicleService().get_visible(vehicle_id, api_user)
    if vehicle is None:
        return jsonify({"error": "not_found",
                       "message": "Vehicle not found or not visible to "
                                  "this account."}), 404
    return jsonify(_vehicle_json(vehicle, include_pm=True)["pm_status"])


# list_maintenance_orders moved to api/maintenance_orders.py