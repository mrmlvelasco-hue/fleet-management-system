"""FMS Field installation registration (push token, permissions).

  POST /devices/register     the phone you are signed in on; any
                             signed-in user (no permission needed)
  POST /devices/unregister   on sign-out

Not behind any module switch: generic push plumbing. The push token is
accepted but never returned.
"""
from flask import jsonify, request

from app.modules.api.auth import api_auth_required
from app.modules.api.routes import bp
from app.modules.mobile_device.service import DeviceError, MobileDeviceService


@bp.route("/devices/register", methods=["POST"])
@api_auth_required()
def device_register(api_user):
    """Body: device_id (required), platform ANDROID|IOS, push_token,
    app_version, os_version, device_model, location_permission
    ALWAYS|WHILE_IN_USE|DENIED|UNKNOWN, notifications_allowed,
    background_session, battery_unrestricted. Sent after sign-in, when
    FCM rotates the token, and when the app resumes (permissions can
    change in system settings)."""
    data = request.get_json(silent=True) or {}
    try:
        device = MobileDeviceService().register(api_user, data)
    except DeviceError as exc:
        return jsonify({"error": "validation", "message": str(exc)}), 400
    return jsonify({"device": MobileDeviceService.to_dict(device)})


@bp.route("/devices/unregister", methods=["POST"])
@api_auth_required()
def device_unregister(api_user):
    data = request.get_json(silent=True) or {}
    done = MobileDeviceService().unregister(api_user, data.get("device_id"))
    return jsonify({"unregistered": done})
