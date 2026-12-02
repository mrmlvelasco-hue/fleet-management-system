"""Register / unregister FMS Field installations."""
from datetime import datetime, timezone

from app.extensions import db
from app.modules.mobile_device.models import (
    LOCATION_PERMISSIONS, PLATFORMS, MobileDevice)

MAX_TOKEN_LENGTH = 512


class DeviceError(ValueError):
    """Invalid registration -- 400."""


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _text(value, limit):
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] or None


class MobileDeviceService:

    def register(self, user, data: dict) -> MobileDevice:
        """Upsert by ``device_id`` and bind the device to ``user``.

        - The same phone signing in as someone else moves to them (a
          shared phone wakes up for whoever is signed in, never for the
          previous driver).
        - A push token can belong to one installation only: if another
          row still holds it (app data cleared, then re-installed), that
          row loses it.
        """
        device_id = _text(data.get("device_id"), 64)
        if not device_id:
            raise DeviceError("device_id is required.")
        platform = (_text(data.get("platform"), 10) or "ANDROID").upper()
        if platform not in PLATFORMS:
            raise DeviceError(f"platform must be one of {', '.join(PLATFORMS)}.")
        token = data.get("push_token")
        if token is not None:
            token = str(token).strip()
            if len(token) > MAX_TOKEN_LENGTH:
                raise DeviceError("push_token is too long.")
            token = token or None
        permission = (_text(data.get("location_permission"), 15)
                      or "UNKNOWN").upper()
        if permission not in LOCATION_PERMISSIONS:
            permission = "UNKNOWN"

        now = _now()
        device = MobileDevice.query.filter_by(device_id=device_id).first()
        if device is None:
            device = MobileDevice(device_id=device_id, created_by=user.id)
            db.session.add(device)
        if token:
            (MobileDevice.query
             .filter(MobileDevice.push_token == token,
                     MobileDevice.device_id != device_id)
             .update({"push_token": None}, synchronize_session=False))
            if token != device.push_token:
                device.push_token = token
                device.token_updated_at = now
                device.token_invalid_at = None
        device.user_id = user.id
        device.platform = platform
        device.push_provider = "FCM"
        device.app_version = _text(data.get("app_version"), 40)
        device.os_version = _text(data.get("os_version"), 60)
        device.device_model = _text(data.get("device_model"), 120)
        device.location_permission = permission
        device.notifications_allowed = bool(data.get("notifications_allowed"))
        device.background_session = bool(data.get("background_session"))
        battery = data.get("battery_unrestricted")
        device.battery_unrestricted = (None if battery is None
                                       else bool(battery))
        device.last_seen_at = now
        device.is_active = True
        device.updated_by = user.id
        db.session.commit()
        return device

    def unregister(self, user, device_id) -> bool:
        """Sign-out: the phone stops waking up for this user. The row is
        kept (it is the device history the audit trail points at)."""
        device = MobileDevice.query.filter_by(
            device_id=_text(device_id, 64) or "").first()
        if device is None or device.user_id != user.id:
            return False
        device.user_id = None
        device.push_token = None
        device.updated_by = user.id
        db.session.commit()
        return True

    @staticmethod
    def devices_for_user(user_id) -> list[MobileDevice]:
        """Active installations currently signed in as this user, newest
        first."""
        if not user_id:
            return []
        return (MobileDevice.query
                .filter(MobileDevice.user_id == user_id,
                        MobileDevice.is_active.is_(True))
                # No NULLS LAST: MySQL has no such syntax, and both MySQL
                # and SQLite already sort NULL last in a DESC order.
                .order_by(MobileDevice.last_seen_at.desc(),
                          MobileDevice.id.desc())
                .all())

    @staticmethod
    def mark_token_invalid(device: MobileDevice):
        device.token_invalid_at = _now()

    @staticmethod
    def to_dict(device: MobileDevice) -> dict:
        """Public shape. Never includes the push token itself."""
        def iso(dt):
            return dt.replace(microsecond=0).isoformat() + "Z" if dt else None
        return {
            "device_id": device.device_id,
            "platform": device.platform,
            "app_version": device.app_version,
            "os_version": device.os_version,
            "device_model": device.device_model,
            "location_permission": device.location_permission,
            "notifications_allowed": device.notifications_allowed,
            "background_session": device.background_session,
            "battery_unrestricted": device.battery_unrestricted,
            "push_ready": device.can_receive_push,
            "can_start_unattended": device.can_start_unattended,
            "last_seen_at": iso(device.last_seen_at),
        }
