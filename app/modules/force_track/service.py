"""Emergency Force-Track: issue, deliver, follow, cancel, expire.

LIFECYCLE
---------
    issue ──> ACTIVE ──(ends_at passes)──> EXPIRED
                 └────(officer cancels)──> CANCELLED

Expiry is applied lazily (``expire_due``) at the top of every read and
write, so no scheduler is needed for correctness; the phone enforces
``ends_at`` on its own as well, offline included.

DELIVERY (``delivery_state``, what we know about the phone)
-----------------------------------------------------------
    NO_DEVICE / PUSH_FAILED / PUSH_SENT    server side, set by push()
    RECEIVED                               the app saw the order
    AWAITING_DRIVER                        Android/iOS would not let the
                                           app start GPS by itself; a
                                           "tap to share location"
                                           notification is on screen
    TRACKING                               the phone's tracking service
                                           runs for this order
    START_FAILED / STOPPED_BY_PHONE        it could not start / it ended
                                           early (GPS off, permission
                                           revoked) -- the order stays
                                           ACTIVE so a re-send can retry

WHO
---
The order is addressed to the vehicle's current assignee (VehicleAssignment
-> Driver -> user account) at the time of issue. The requester needs
forcetrack.create and the vehicle inside their org scope; outside it the
answer is "not found", as everywhere a vehicle is concerned.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.extensions import db
from app.modules.force_track.models import (
    ForceTrackConsent, ForceTrackEvent, ForceTrackRequest)
from app.modules.mobile_device.service import MobileDeviceService

log = logging.getLogger(__name__)

DOCUMENT_TYPE_CODE = "FTR"
REFERENCE_TABLE = "force_track_requests"

VIEW = "forcetrack.view"
CREATE = "forcetrack.create"
UPDATE = "forcetrack.update"

REASONS = (
    ("ACCIDENT", "Accident reported"),
    ("NO_RESPONSE", "Driver not responding"),
    ("BREAKDOWN", "Breakdown / stranded"),
    ("MEDICAL", "Medical emergency"),
    ("SECURITY", "Security incident (hijack, theft, threat)"),
    ("OTHER", "Other"),
)
REASON_CODES = tuple(code for code, _ in REASONS)
MIN_REASON_TEXT = 10
MAX_REASON_TEXT = 500

PHONE_EVENTS = ("RECEIVED", "AWAITING_DRIVER", "STARTED", "START_FAILED",
                "STOPPED_BY_PHONE")
#: delivery_state values set by the server's push attempt; a phone
#: report always moves on from these, a later push never moves back to
#: them from a phone-reported state.
_SERVER_STATES = ("NO_DEVICE", "PUSH_FAILED", "PUSH_SENT")

DEFAULT_NOTICE = (
    "In an emergency -- an accident, a breakdown, a security incident, or "
    "when you cannot be reached -- an authorised fleet officer can start "
    "location tracking on this phone for the vehicle assigned to you, "
    "even if you cannot open the app. It runs for a limited time only, "
    "the reason is recorded and shown to you, and a notification stays "
    "on screen the whole time. You cannot stop it yourself; it ends when "
    "the time runs out or the fleet office cancels it. Every request is "
    "logged.")

#: (code, default). The code's own default applies when the row is
#: missing, so an install that has not run the seed still works.
PARAMETERS = {
    "interval_seconds": ("FORCE_TRACK_INTERVAL_SECONDS", 10),
    "default_duration_minutes": ("FORCE_TRACK_DEFAULT_DURATION_MINUTES", 60),
    "max_duration_minutes": ("FORCE_TRACK_MAX_DURATION_MINUTES", 240),
    "notice_text": ("FORCE_TRACK_NOTICE_TEXT", DEFAULT_NOTICE),
}
MIN_DURATION_MINUTES = 5
#: The interval is clamped to this range whatever the parameter says:
#: below 5 s the phone's GPS cannot keep up and the battery suffers for
#: nothing; above 5 minutes it is not "emergency" tracking any more.
INTERVAL_RANGE = (5, 300)


class ForceTrackError(ValueError):
    """Invalid input -- 400 (``code`` is machine-readable)."""

    def __init__(self, message, code="validation"):
        super().__init__(message)
        self.code = code


class ForceTrackConflict(Exception):
    """An order is already active for this vehicle -- 409."""

    def __init__(self, existing):
        super().__init__("An emergency force-track is already active for "
                         "this vehicle.")
        self.existing = existing


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(dt):
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


def _parse_phone_time(value):
    """ISO-8601 with zone -> naive UTC; anything else -> None (the event
    is still recorded, with the server's time only)."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


class ForceTrackService:

    # ── settings ───────────────────────────────────────────────────────

    @staticmethod
    def settings() -> dict:
        from app.modules.system_admin.services.system_parameter_service \
            import SystemParameterService
        svc = SystemParameterService()
        out = {}
        for key, (code, default) in PARAMETERS.items():
            try:
                value = svc.get(code, default=default)
            except Exception:
                value = default
            out[key] = value
        try:
            interval = int(out["interval_seconds"])
        except (TypeError, ValueError):
            interval = PARAMETERS["interval_seconds"][1]
        out["interval_seconds"] = min(max(interval, INTERVAL_RANGE[0]),
                                      INTERVAL_RANGE[1])
        try:
            maximum = int(out["max_duration_minutes"])
        except (TypeError, ValueError):
            maximum = PARAMETERS["max_duration_minutes"][1]
        maximum = max(maximum, MIN_DURATION_MINUTES)
        try:
            default = int(out["default_duration_minutes"])
        except (TypeError, ValueError):
            default = PARAMETERS["default_duration_minutes"][1]
        out["max_duration_minutes"] = maximum
        out["default_duration_minutes"] = min(
            max(default, MIN_DURATION_MINUTES), maximum)
        text = str(out["notice_text"] or "").strip() or DEFAULT_NOTICE
        out["notice_text"] = text
        out["notice_hash"] = hashlib.sha256(text.encode()).hexdigest()
        out["min_duration_minutes"] = MIN_DURATION_MINUTES
        out["min_reason_length"] = MIN_REASON_TEXT
        out["reasons"] = [{"code": c, "label": label} for c, label in REASONS]
        return out

    # ── consent (the driver acknowledged the notice) ──────────────────

    def has_consented(self, user) -> bool:
        current = self.settings()["notice_hash"]
        return ForceTrackConsent.query.filter_by(
            user_id=user.id, notice_hash=current).first() is not None

    def record_consent(self, user, notice_hash, device_id=None):
        settings = self.settings()
        if notice_hash != settings["notice_hash"]:
            raise ForceTrackError(
                "The notice has changed since it was shown. Read it again.",
                code="notice_changed")
        row = ForceTrackConsent.query.filter_by(
            user_id=user.id, notice_hash=notice_hash).first()
        if row is None:
            row = ForceTrackConsent(
                user_id=user.id, notice_hash=notice_hash,
                notice_text=settings["notice_text"],
                device_id=(str(device_id)[:64] if device_id else None))
            db.session.add(row)
            db.session.commit()
        return row

    # ── scope ──────────────────────────────────────────────────────────

    @staticmethod
    def visible_vehicle(vehicle_id, user):
        from app.modules.master_data.vehicle.service import VehicleService
        try:
            vehicle_id = int(vehicle_id)
        except (TypeError, ValueError):
            return None
        return VehicleService().get_visible(vehicle_id, user)

    def visible_query(self, user):
        """Orders about vehicles in ``user``'s org scope (needs
        forcetrack.view; the API checks that)."""
        from app.modules.master_data.vehicle.models import Vehicle
        from app.modules.master_data.vehicle.service import VehicleService
        vehicles = VehicleService().apply_user_scope(
            db.session.query(Vehicle.id), user)
        return ForceTrackRequest.query.filter(
            ForceTrackRequest.vehicle_id.in_(vehicles.subquery().select()))

    def get_visible(self, request_id, user):
        return self.visible_query(user).filter(
            ForceTrackRequest.id == request_id).first()

    @staticmethod
    def current_assignee(vehicle_id):
        """(Driver, User) holding the vehicle now, or (None, None)."""
        from app.modules.master_data.driver.models import Driver
        from app.modules.master_data.vehicle.assignment_models import (
            VehicleAssignment)
        row = (db.session.query(Driver)
               .join(VehicleAssignment,
                     VehicleAssignment.driver_id == Driver.id)
               .filter(VehicleAssignment.vehicle_id == vehicle_id,
                       VehicleAssignment.assigned_to.is_(None))
               .first())
        if row is None:
            return None, None
        return row, row.user_account

    # ── expiry (lazy) ──────────────────────────────────────────────────

    def expire_due(self, now=None) -> int:
        now = now or utcnow()
        due = ForceTrackRequest.query.filter(
            ForceTrackRequest.status == "ACTIVE",
            ForceTrackRequest.ends_at <= now).all()
        for req in due:
            req.status = "EXPIRED"
            req.ended_at = req.ends_at
            self._event(req, "EXPIRED", "The requested duration ended.")
        if due:
            db.session.commit()
        return len(due)

    # ── issue ──────────────────────────────────────────────────────────

    def issue(self, user, data: dict) -> tuple[ForceTrackRequest, bool]:
        """Create an order and try to deliver it. Returns (order, created);
        created is False when ``client_uuid`` matched an earlier order."""
        self.expire_due()
        client_uuid = data.get("client_uuid")
        if client_uuid:
            client_uuid = str(client_uuid).strip()[:36] or None
        if client_uuid:
            existing = ForceTrackRequest.query.filter_by(
                client_uuid=client_uuid).first()
            if existing is not None:
                if existing.requested_by != user.id:
                    raise ForceTrackError("client_uuid is already in use.")
                return existing, False

        vehicle = self.visible_vehicle(data.get("vehicle_id"), user)
        if vehicle is None:
            raise LookupError("vehicle")

        settings = self.settings()
        reason_code = str(data.get("reason_code") or "").strip().upper()
        if reason_code not in REASON_CODES:
            raise ForceTrackError(
                f"reason_code must be one of {', '.join(REASON_CODES)}.")
        reason_text = " ".join(str(data.get("reason_text") or "").split())
        if len(reason_text) < MIN_REASON_TEXT:
            raise ForceTrackError(
                f"Describe the emergency in at least {MIN_REASON_TEXT} "
                f"characters -- the driver and the audit log both see it.")
        reason_text = reason_text[:MAX_REASON_TEXT]
        minutes = data.get("duration_minutes")
        if minutes in (None, ""):
            minutes = settings["default_duration_minutes"]
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            raise ForceTrackError("duration_minutes must be a whole number.")
        if not (MIN_DURATION_MINUTES <= minutes
                <= settings["max_duration_minutes"]):
            raise ForceTrackError(
                f"duration_minutes must be between {MIN_DURATION_MINUTES} "
                f"and {settings['max_duration_minutes']}.")

        driver, target = self.current_assignee(vehicle.id)
        if driver is None:
            raise ForceTrackError(
                "This vehicle has no current driver assignment, so there "
                "is no phone to track.", code="no_assignee")
        if target is None or not target.is_active:
            raise ForceTrackError(
                "The assigned driver has no active FMS Field account.",
                code="no_driver_account")
        expected = data.get("driver_user_id")
        if expected not in (None, "") and str(expected) != str(target.id):
            # The officer was looking at a different assignee: the vehicle
            # changed hands in between. Make them look again.
            raise ForceTrackError(
                "The vehicle's driver has changed. Refresh and try again.",
                code="assignee_changed")

        active = ForceTrackRequest.query.filter_by(
            vehicle_id=vehicle.id, status="ACTIVE").first()
        if active is not None:
            raise ForceTrackConflict(active)

        now = utcnow()
        req = ForceTrackRequest(
            client_uuid=client_uuid, vehicle_id=vehicle.id,
            driver_id=driver.id, target_user_id=target.id,
            requested_by=user.id, reason_code=reason_code,
            reason_text=reason_text, duration_seconds=minutes * 60,
            interval_seconds=settings["interval_seconds"],
            starts_at=now, ends_at=now + timedelta(minutes=minutes),
            status="ACTIVE", delivery_state="NO_DEVICE",
            created_by=user.id, updated_by=user.id)
        db.session.add(req)
        db.session.flush()
        self._event(req, "REQUESTED",
                    f"{reason_code}: {reason_text}"[:500], actor=user)
        db.session.commit()

        self._assign_number(req)
        self.push(req, actor=user)
        self._notify("force_track_requested", req, req.target_user_id)
        return req, True

    def _assign_number(self, req):
        try:
            self._ensure_document_type()
            from app.core.numbering.numbering_service import (
                AutoNumberingService)
            req.document_number = AutoNumberingService().generate(
                DOCUMENT_TYPE_CODE)
            db.session.commit()
        except Exception:  # pragma: no cover - a number is not essential
            log.exception("Could not number force-track request %s", req.id)
            db.session.rollback()

    def _ensure_document_type(self):
        """Get-or-create FTR and its numbering scheme. Commits first: the
        numbering service FK-locks the scheme row in its own session (see
        IncidentService._ensure_document_type)."""
        from app.modules.document_config.models import (
            DocumentType, NumberingScheme)
        dt = DocumentType.query.filter_by(code=DOCUMENT_TYPE_CODE).first()
        created = False
        if dt is None:
            dt = DocumentType(
                code=DOCUMENT_TYPE_CODE, name="Emergency Force-Track",
                requires_approval=False, auto_numbering=True,
                printable=False, mobile_available=True,
                attachment_allowed=False,
                description="Emergency Force-Track order (FMS Field).")
            db.session.add(dt)
            db.session.flush()
            created = True
        if dt.numbering_scheme is None:
            db.session.add(NumberingScheme(
                document_type_id=dt.id, prefix=DOCUMENT_TYPE_CODE,
                include_year=True, include_month=False, digit_count=6,
                separator="-", reset_policy="YEARLY"))
            created = True
        if created:
            db.session.commit()
        return dt

    # ── delivery ───────────────────────────────────────────────────────

    @staticmethod
    def push_payload(req, action="force_track") -> dict[str, str]:
        remaining = max(0, int((req.ends_at - utcnow()).total_seconds()))
        return {
            "type": "force_track",
            "action": action,
            "request_id": str(req.id),
            "vehicle_id": str(req.vehicle_id),
            "duration": str(remaining),
            "interval": str(req.interval_seconds),
            "ends_at": iso(req.ends_at),
        }

    def push(self, req, *, actor=None, resend=False) -> dict:
        """Send the order to every installation signed in as the target.

        Never raises: a push problem is recorded on the timeline and the
        order stays ACTIVE (the phone also checks when the app opens).
        """
        from app.core.push.fcm import PushNotConfigured, get_client
        devices = [d for d in MobileDeviceService.devices_for_user(
            req.target_user_id) if d.can_receive_push]
        req.push_attempts = (req.push_attempts or 0) + 1
        req.last_push_at = utcnow()
        if resend:
            self._event(req, "RESENT", None, actor=actor)
        summary = {"devices": len(devices), "sent": 0, "failed": 0}
        if not devices:
            self._server_state(req, "NO_DEVICE")
            self._event(req, "NO_DEVICE",
                        "No FMS Field installation is signed in as the "
                        "driver with notifications registered. The order "
                        "is picked up the next time the driver opens the "
                        "app.")
            db.session.commit()
            return summary
        try:
            client = get_client()
        except PushNotConfigured as exc:
            self._server_state(req, "PUSH_FAILED")
            self._event(req, "PUSH_FAILED", str(exc)[:500])
            db.session.commit()
            summary["failed"] = len(devices)
            return summary
        payload = self.push_payload(req)
        ttl = max(60, int(payload["duration"]))
        for device in devices:
            result = client.send(
                device.push_token, data=payload, ttl_seconds=ttl,
                collapse_key=f"force_track_{req.id}",
                apns_alert={
                    "title": "Emergency tracking requested",
                    "body": "Your fleet office needs this vehicle's "
                            "location. Open FMS Field to share it."})
            if result.ok:
                summary["sent"] += 1
                self._event(req, "PUSH_SENT", None, device=device.device_id)
            else:
                summary["failed"] += 1
                if result.invalid_token:
                    MobileDeviceService.mark_token_invalid(device)
                self._event(req, "PUSH_FAILED", result.error,
                            device=device.device_id)
        self._server_state(
            req, "PUSH_SENT" if summary["sent"] else "PUSH_FAILED")
        db.session.commit()
        return summary

    @staticmethod
    def _server_state(req, state):
        if req.delivery_state in _SERVER_STATES or req.delivery_state in (
                "START_FAILED", "STOPPED_BY_PHONE"):
            req.delivery_state = state

    def resend(self, req, user) -> dict:
        self.expire_due()
        if req.status != "ACTIVE":
            raise ForceTrackError("This order is no longer active.",
                                  code="not_active")
        return self.push(req, actor=user, resend=True)

    # ── cancel ─────────────────────────────────────────────────────────

    def cancel(self, req, user, reason=None):
        self.expire_due()
        if req.status != "ACTIVE":
            raise ForceTrackError("This order is no longer active.",
                                  code="not_active")
        now = utcnow()
        req.status = "CANCELLED"
        req.cancelled_by = user.id
        req.cancelled_at = now
        req.ended_at = now
        req.cancel_reason = (" ".join(str(reason or "").split()) or None)
        if req.cancel_reason:
            req.cancel_reason = req.cancel_reason[:255]
        req.updated_by = user.id
        self._event(req, "CANCELLED", req.cancel_reason, actor=user)
        db.session.commit()
        # Best effort: the phone also re-checks the order about every
        # minute while tracking, so a lost push still ends it.
        try:
            from app.core.push.fcm import get_client
            client = get_client()
            payload = self.push_payload(req, action="force_track_cancel")
            for device in MobileDeviceService.devices_for_user(
                    req.target_user_id):
                if device.can_receive_push:
                    client.send(device.push_token, data=payload,
                                ttl_seconds=600,
                                collapse_key=f"force_track_{req.id}")
        except Exception:
            pass
        return req

    # ── the driver's phone ─────────────────────────────────────────────

    def my_active(self, user) -> list[ForceTrackRequest]:
        self.expire_due()
        return (ForceTrackRequest.query
                .filter_by(target_user_id=user.id, status="ACTIVE")
                .order_by(ForceTrackRequest.starts_at.desc())
                .all())

    def record_phone_event(self, req, user, data: dict):
        """What the phone reports. Only the order's target may report."""
        if req.target_user_id != user.id:
            raise LookupError("request")
        event = str(data.get("event") or "").strip().upper()
        if event not in PHONE_EVENTS:
            raise ForceTrackError(
                f"event must be one of {', '.join(PHONE_EVENTS)}.")
        device_id = (str(data.get("device_id"))[:64]
                     if data.get("device_id") else None)
        session_uuid = (str(data.get("session_uuid"))[:36]
                        if data.get("session_uuid") else None)
        detail = data.get("detail")
        detail = str(detail)[:500] if detail else None
        occurred = _parse_phone_time(data.get("occurred_at"))

        # A retried report (the phone resends until it gets an answer)
        # is recorded once.
        if event in ("RECEIVED", "STARTED", "AWAITING_DRIVER"):
            dup = ForceTrackEvent.query.filter_by(
                request_id=req.id, event=event, device_id=device_id).first()
            if dup is not None and (event != "STARTED"
                                    or req.tracking_session_uuid
                                    == session_uuid):
                return req

        if req.status == "ACTIVE":
            state = req.delivery_state
            if event == "RECEIVED":
                if state in _SERVER_STATES:
                    req.delivery_state = "RECEIVED"
            elif event == "AWAITING_DRIVER":
                if state != "TRACKING":
                    req.delivery_state = "AWAITING_DRIVER"
            elif event == "STARTED":
                first = req.tracking_started_at is None
                req.delivery_state = "TRACKING"
                req.tracking_session_uuid = session_uuid
                req.tracking_device_id = device_id
                req.tracking_started_at = (req.tracking_started_at
                                           or occurred or utcnow())
            elif event == "START_FAILED":
                if state != "TRACKING":
                    req.delivery_state = "START_FAILED"
            elif event == "STOPPED_BY_PHONE":
                req.delivery_state = "STOPPED_BY_PHONE"
        req.updated_by = user.id
        self._event(req, event, detail, actor=user, device=device_id,
                    occurred=occurred)
        db.session.commit()
        if event == "STARTED" and req.status == "ACTIVE" and first:
            self._notify("force_track_started", req, req.requested_by)
        return req

    # ── output ─────────────────────────────────────────────────────────

    def to_dict(self, req, *, detail=False, for_driver=False) -> dict:
        vehicle = req.vehicle
        out = {
            "id": req.id,
            "document_number": req.document_number,
            "vehicle_id": req.vehicle_id,
            "plate_number": getattr(vehicle, "plate_number", None),
            "conduction_number": getattr(vehicle, "conduction_number", None),
            "reason_code": req.reason_code,
            "reason_label": dict(REASONS).get(req.reason_code,
                                              req.reason_code),
            "reason_text": req.reason_text,
            "status": req.status,
            "delivery_state": req.delivery_state,
            "interval_seconds": req.interval_seconds,
            "duration_seconds": req.duration_seconds,
            "starts_at": iso(req.starts_at),
            "ends_at": iso(req.ends_at),
            "remaining_seconds": (
                max(0, int((req.ends_at - utcnow()).total_seconds()))
                if req.status == "ACTIVE" else 0),
            "tracking_session_uuid": req.tracking_session_uuid,
            "tracking_started_at": iso(req.tracking_started_at),
            "requested_by_name": _name(req.requester),
            "ended_at": iso(req.ended_at),
        }
        if for_driver:
            return out
        out.update({
            "target_user_id": req.target_user_id,
            "driver_name": _name(req.target_user),
            "cancelled_by_name": _name(req.canceller),
            "cancelled_at": iso(req.cancelled_at),
            "cancel_reason": req.cancel_reason,
            "push_attempts": req.push_attempts,
            "last_push_at": iso(req.last_push_at),
        })
        if detail:
            out["events"] = [{
                "event": e.event, "detail": e.detail,
                "actor_name": _name(e.actor), "device_id": e.device_id,
                "occurred_at": iso(e.occurred_at),
                "recorded_at": iso(e.recorded_at),
            } for e in req.events]
            out["devices"] = [
                MobileDeviceService.to_dict(d) for d in
                MobileDeviceService.devices_for_user(req.target_user_id)]
            out["last_location"] = self._last_location(req)
        return out

    @staticmethod
    def _last_location(req):
        from app.modules.vehicle_location.models import VehicleLastLocation
        from app.modules.vehicle_location.service import (
            VehicleLocationService)
        row = db.session.get(VehicleLastLocation, req.vehicle_id)
        if row is None or row.log is None:
            return None
        return VehicleLocationService.location_dict(row.log)

    # ── internals ──────────────────────────────────────────────────────

    @staticmethod
    def _event(req, event, detail=None, *, actor=None, device=None,
               occurred=None):
        db.session.add(ForceTrackEvent(
            request_id=req.id, event=event,
            detail=(detail[:500] if detail else None),
            actor_user_id=getattr(actor, "id", None),
            device_id=device, occurred_at=occurred))

    @staticmethod
    def _notify(event, req, recipient_user_id):
        """Bell message through the shared Notification Engine. Recipients
        come from Notification Rules; SUBMITTER here means the person the
        message is about (the driver for _requested, the requester for
        _started). Never fails the order."""
        try:
            from app.modules.system_admin.services.notification_engine \
                import NotificationEngine
            from app.modules.document_config.models import DocumentType
            dt = DocumentType.query.filter_by(code=DOCUMENT_TYPE_CODE).first()
            shim = SimpleNamespace(
                id=None, reference_table=REFERENCE_TABLE,
                reference_id=req.id, submitted_by=recipient_user_id,
                approval_path=None, current_level=None, document_type=dt)
            NotificationEngine().dispatch(event, shim)
        except Exception:  # pragma: no cover - logged, never fatal
            log.exception("Force-track notification %s failed for %s",
                          event, req.id)
            db.session.rollback()


def _name(user):
    return user.full_name if user is not None else None
