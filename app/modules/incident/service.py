"""Incident reporting, investigation and resolution.

Status tracking, not an approval document (an incident is reported,
not requested):

    SUBMITTED ──> UNDER_INVESTIGATION ──> ACTION_REQUIRED ──┐
        │                │   ▲                 │            │
        │                │   └─────────────────┘            │
        │                └──────────> RESOLVED <────────────┘
        │                              │  │
        ▼                              │  └──> UNDER_INVESTIGATION (reopen)
    CANCELLED <── (also from           ▼
                  UNDER_INVESTIGATION) CLOSED (final)

Every change writes an IncidentStatusHistory row (who, when, remarks),
on top of the cross-cutting audit trail every BaseModel table gets.
Nothing is ever deleted: cancelling is a status.

Who may do what
---------------
- incident.update: every transition except CANCELLED; edit details and
  findings until CLOSED/CANCELLED; link a Work Order.
- incident.delete: CANCELLED (from SUBMITTED or UNDER_INVESTIGATION).
- The REPORTER, with no extra permission: see their own reports, and
  correct or cancel one while it is still SUBMITTED.

Visibility follows the vehicle -- VehicleService.apply_user_scope, the
same rule as the Vehicles list -- plus the reporter's own reports.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from sqlalchemy import or_

from app.extensions import db
from app.modules.incident.models import Incident, IncidentStatusHistory

DOCUMENT_TYPE_CODE = "INC"
REFERENCE_TABLE = "incidents"

STATUSES = ("SUBMITTED", "UNDER_INVESTIGATION", "ACTION_REQUIRED",
            "RESOLVED", "CLOSED", "CANCELLED")

TRANSITIONS = {
    "SUBMITTED": ("UNDER_INVESTIGATION", "CANCELLED"),
    "UNDER_INVESTIGATION": ("ACTION_REQUIRED", "RESOLVED", "CANCELLED"),
    "ACTION_REQUIRED": ("UNDER_INVESTIGATION", "RESOLVED"),
    "RESOLVED": ("CLOSED", "UNDER_INVESTIGATION"),
    "CLOSED": (),
    "CANCELLED": (),
}

#: A note is required to move here: what action, or how it was resolved.
REMARKS_REQUIRED = {"ACTION_REQUIRED", "RESOLVED"}

#: An occurrence time this far ahead of the server clock is a mistake,
#: not clock skew between a phone and the server.
_FUTURE_TOLERANCE = timedelta(minutes=10)

EDITABLE_FIELDS = ("incident_type", "occurred_at", "description",
                   "latitude", "longitude", "location_accuracy_m",
                   "location_text", "driver_id")


class IncidentError(ValueError):
    """Invalid input -- 400."""


class IncidentForbidden(Exception):
    """Not allowed for this user -- 403."""


class IncidentStateError(Exception):
    """Not allowed in the incident's current status -- 409."""


def _now():
    return datetime.now(timezone.utc)


def _naive_utc(dt):
    """Stored as naive UTC, like every other DateTime in this schema."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class IncidentService:

    # ── reference data ─────────────────────────────────────────────
    @staticmethod
    def incident_types():
        from app.modules.system_admin.services.lookup_service import (
            LookupService)
        return LookupService().get_by_type_with_fallback("INCIDENT_TYPE")

    def _valid_type(self, code):
        return any(t.code == code for t in self.incident_types())

    # ── numbering (self-registering, as Vehicle Handover does) ─────
    def _ensure_document_type(self):
        """Get-or-create the INC document type and its numbering scheme.

        COMMITS before returning: AutoNumberingService.generate() runs
        in an independent session and FK-locks the scheme row, so an
        uncommitted scheme here would deadlock the request against
        itself (see VehicleHandoverService._ensure_document_type).
        """
        from app.modules.document_config.models import (
            DocumentType, NumberingScheme)
        dt = DocumentType.query.filter_by(code=DOCUMENT_TYPE_CODE).first()
        created = False
        if dt is None:
            dt = DocumentType(
                code=DOCUMENT_TYPE_CODE, name="Incident Report",
                requires_approval=False, auto_numbering=True,
                printable=True, mobile_available=True,
                attachment_allowed=True,
                description="Accident & Incident Management report.")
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

    # ── scope ──────────────────────────────────────────────────────
    def can_view_all(self, user):
        return user.has_permission("incident.view")

    def visible_query(self, user):
        """Incidents `user` may see: their own reports, plus -- with
        incident.view -- every incident about a vehicle in their scope."""
        own = Incident.reported_by == user.id
        if not self.can_view_all(user):
            return Incident.query.filter(own)
        from app.modules.master_data.vehicle.models import Vehicle
        from app.modules.master_data.vehicle.service import VehicleService
        vehicles = VehicleService().apply_user_scope(
            db.session.query(Vehicle.id), user)
        return Incident.query.filter(
            or_(own, Incident.vehicle_id.in_(vehicles.subquery().select())))

    def get_visible(self, incident_id, user):
        return (self.visible_query(user)
                .filter(Incident.id == incident_id).first())

    @staticmethod
    def reportable_vehicle(vehicle_id, user):
        """A vehicle `user` may report about: one they can see in FMS
        (vehicle.view + scope), or one currently assigned to them."""
        from app.modules.master_data.vehicle.service import VehicleService
        if user.has_permission("vehicle.view"):
            v = VehicleService().get_visible(vehicle_id, user)
            if v is not None:
                return v
        from app.modules.user_management.assignee_scope_service import (
            AssigneeScopeService)
        if AssigneeScopeService().covers_vehicle(user, vehicle_id):
            return VehicleService().get(vehicle_id)
        return None

    # ── permissions on one incident ────────────────────────────────
    @staticmethod
    def is_reporter(incident, user):
        return incident.reported_by == user.id

    def allowed_transitions(self, incident, user):
        out = []
        for target in TRANSITIONS.get(incident.status, ()):
            if target == "CANCELLED":
                if user.has_permission("incident.delete") or (
                        self.is_reporter(incident, user)
                        and incident.status == "SUBMITTED"):
                    out.append(target)
            elif user.has_permission("incident.update"):
                out.append(target)
        return out

    def can_edit(self, incident, user):
        if incident.status in ("CLOSED", "CANCELLED"):
            return False
        if user.has_permission("incident.update"):
            return True
        return self.is_reporter(incident, user) \
            and incident.status == "SUBMITTED"

    @staticmethod
    def can_link_mo(incident, user):
        return (user.has_permission("incident.update")
                and incident.status not in ("CLOSED", "CANCELLED"))

    def can_attach(self, incident, user):
        if incident.status in ("CLOSED", "CANCELLED"):
            return False
        return user.has_permission("incident.update") \
            or self.is_reporter(incident, user)

    # ── validation ─────────────────────────────────────────────────
    @staticmethod
    def _parse_when(raw):
        if not isinstance(raw, str) or not raw.strip():
            raise IncidentError("When did it happen? occurred_at is required.")
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            raise IncidentError("occurred_at must be a date and time "
                                "(ISO 8601).") from None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt > _now() + _FUTURE_TOLERANCE:
            raise IncidentError("occurred_at cannot be in the future.")
        return _naive_utc(dt)

    @staticmethod
    def _coord(raw, name, limit):
        if raw is None or raw == "":
            return None
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            raise IncidentError(f"{name} must be a number.") from None
        if not value.is_finite() or abs(value) > limit:
            raise IncidentError(f"{name} is out of range.")
        return value

    def _location(self, data, current=None):
        lat = self._coord(data.get("latitude"), "latitude", 90)
        lng = self._coord(data.get("longitude"), "longitude", 180)
        if (lat is None) != (lng is None):
            raise IncidentError("Give both latitude and longitude, or "
                                "neither.")
        acc = self._coord(data.get("location_accuracy_m"),
                          "location_accuracy_m", 100000)
        return lat, lng, acc

    def _clean_text(self, raw, name, required=False, limit=None):
        value = (raw or "").strip() if isinstance(raw, str) else ""
        if raw is not None and not isinstance(raw, str):
            raise IncidentError(f"{name} must be text.")
        if required and not value:
            raise IncidentError(f"{name} is required.")
        if limit and len(value) > limit:
            raise IncidentError(f"{name} is too long (max {limit}).")
        return value or None

    @staticmethod
    def _driver(driver_id):
        if driver_id in (None, ""):
            return None
        from app.modules.master_data.driver.models import Driver
        if not isinstance(driver_id, int) or isinstance(driver_id, bool):
            raise IncidentError("driver_id must be a driver id.")
        driver = db.session.get(Driver, driver_id)
        if driver is None:
            raise IncidentError("Unknown driver.")
        return driver

    @staticmethod
    def _default_driver(vehicle, user):
        """The reporter's own assignee record, else the vehicle's
        current driver."""
        from app.modules.user_management.assignee_scope_service import (
            AssigneeScopeService)
        mine = AssigneeScopeService().assignee_for(user)
        if mine is not None:
            return mine
        if vehicle.assigned_driver is not None:
            return vehicle.assigned_driver
        from app.modules.master_data.vehicle.assignment_service import (
            VehicleAssignmentService)
        current = VehicleAssignmentService().current_for_vehicle(vehicle.id)
        return current.driver if current else None

    # ── report ─────────────────────────────────────────────────────
    def report(self, data, user):
        """File a new incident. Returns (incident, created).

        A report re-sent with the same client_uuid by the same person
        returns the original (created=False) instead of a duplicate.
        """
        client_uuid = data.get("client_uuid")
        if client_uuid is not None:
            if not isinstance(client_uuid, str) or not (8 <= len(client_uuid) <= 36):
                raise IncidentError("client_uuid must be a UUID string.")
            existing = Incident.query.filter_by(client_uuid=client_uuid).first()
            if existing is not None:
                if existing.reported_by != user.id:
                    raise IncidentError("client_uuid is already in use.")
                return existing, False

        vehicle_id = data.get("vehicle_id")
        if not isinstance(vehicle_id, int) or isinstance(vehicle_id, bool):
            raise IncidentError("Choose the vehicle involved.")
        vehicle = self.reportable_vehicle(vehicle_id, user)
        if vehicle is None:
            raise LookupError("vehicle")

        kind = data.get("incident_type")
        if not isinstance(kind, str) or not self._valid_type(kind):
            raise IncidentError("Choose a valid incident type.")
        occurred_at = self._parse_when(data.get("occurred_at"))
        description = self._clean_text(data.get("description"),
                                        "Description", required=True,
                                        limit=4000)
        lat, lng, acc = self._location(data)
        location_text = self._clean_text(data.get("location_text"),
                                         "Location", limit=255)
        driver = (self._driver(data.get("driver_id"))
                  if data.get("driver_id") not in (None, "")
                  else self._default_driver(vehicle, user))

        self._ensure_document_type()
        from app.core.numbering.numbering_service import AutoNumberingService
        number = AutoNumberingService().generate(DOCUMENT_TYPE_CODE)

        incident = Incident(
            document_number=number, incident_type=kind,
            occurred_at=occurred_at, vehicle_id=vehicle.id,
            driver_id=driver.id if driver else None,
            branch_id=vehicle.branch_id, company_id=vehicle.company_id,
            latitude=lat, longitude=lng, location_accuracy_m=acc,
            location_text=location_text, description=description,
            status="SUBMITTED", reported_by=user.id,
            client_uuid=client_uuid, created_by=user.id, updated_by=user.id)
        db.session.add(incident)
        db.session.flush()
        db.session.add(IncidentStatusHistory(
            incident_id=incident.id, from_status=None, to_status="SUBMITTED",
            changed_by=user.id, created_by=user.id))
        db.session.commit()
        self._notify("incident_reported", incident)
        return incident, True

    # ── edit ───────────────────────────────────────────────────────
    def update(self, incident, data, user):
        wants_findings = "findings" in data
        if wants_findings and not user.has_permission("incident.update"):
            raise IncidentForbidden("Only investigators record findings.")
        if not self.can_edit(incident, user):
            raise IncidentForbidden(
                "This incident can no longer be changed by you.")

        if "incident_type" in data:
            kind = data["incident_type"]
            if not isinstance(kind, str) or not self._valid_type(kind):
                raise IncidentError("Choose a valid incident type.")
            incident.incident_type = kind
        if "occurred_at" in data:
            incident.occurred_at = self._parse_when(data["occurred_at"])
        if "description" in data:
            incident.description = self._clean_text(
                data["description"], "Description", required=True, limit=4000)
        if "latitude" in data or "longitude" in data:
            merged = {"latitude": data.get("latitude", incident.latitude),
                      "longitude": data.get("longitude", incident.longitude),
                      "location_accuracy_m": data.get(
                          "location_accuracy_m", incident.location_accuracy_m)}
            incident.latitude, incident.longitude, \
                incident.location_accuracy_m = self._location(merged)
        if "location_text" in data:
            incident.location_text = self._clean_text(
                data["location_text"], "Location", limit=255)
        if "driver_id" in data:
            driver = self._driver(data["driver_id"])
            incident.driver_id = driver.id if driver else None
        if wants_findings:
            incident.findings = self._clean_text(data["findings"], "Findings",
                                                 limit=8000)
        incident.updated_by = user.id
        db.session.commit()
        return incident

    # ── status ─────────────────────────────────────────────────────
    def change_status(self, incident, target, user, remarks=None):
        if target not in STATUSES:
            raise IncidentError("Unknown status.")
        if target not in TRANSITIONS.get(incident.status, ()):
            raise IncidentStateError(
                f"An incident that is {incident.status} cannot move to "
                f"{target}.")
        if target not in self.allowed_transitions(incident, user):
            raise IncidentForbidden("You may not make this change.")
        note = self._clean_text(remarks, "Remarks", limit=4000)
        if target in REMARKS_REQUIRED and not note:
            raise IncidentError(
                "Say what action is required." if target == "ACTION_REQUIRED"
                else "Describe how it was resolved.")

        previous = incident.status
        incident.status = target
        now = _naive_utc(_now())
        if target == "RESOLVED":
            incident.resolution = note
            incident.resolved_at = now
        elif target == "CLOSED":
            incident.closed_at = now
        elif previous == "RESOLVED":
            # Reopened: no longer resolved.
            incident.resolved_at = None
        incident.updated_by = user.id
        db.session.add(IncidentStatusHistory(
            incident_id=incident.id, from_status=previous, to_status=target,
            remarks=note, changed_by=user.id, created_by=user.id))
        db.session.commit()
        self._notify("incident_status_changed", incident)
        return incident

    # ── Work Order / Maintenance Order link ────────────────────────
    @staticmethod
    def mo_candidates(incident, user, limit=20):
        from app.modules.transactions.maintenance_order.models import (
            MaintenanceOrder)
        from app.modules.transactions.maintenance_order.service import (
            MaintenanceOrderService)
        q = (MaintenanceOrderService()._visible_query(user=user)
             .filter(MaintenanceOrder.vehicle_id == incident.vehicle_id)
             .order_by(MaintenanceOrder.id.desc()))
        return q.limit(limit).all()

    def link_mo(self, incident, mo_id, user):
        if not self.can_link_mo(incident, user):
            raise IncidentForbidden("You may not link work orders here.")
        if mo_id is None:
            incident.maintenance_order_id = None
        else:
            if not isinstance(mo_id, int) or isinstance(mo_id, bool):
                raise IncidentError("maintenance_order_id must be an id.")
            from app.modules.transactions.maintenance_order.service import (
                MaintenanceOrderService)
            mo = MaintenanceOrderService().visible_by_id(mo_id, user)
            if mo is None:
                raise IncidentError("Work order not found.")
            if mo.vehicle_id != incident.vehicle_id:
                raise IncidentError(
                    "That work order is for a different vehicle.")
            incident.maintenance_order_id = mo.id
        incident.updated_by = user.id
        db.session.commit()
        return incident

    # ── notifications (Notification Rules, configurable) ───────────
    @staticmethod
    def _notify(event, incident):
        """Through the shared Notification Engine. Recipients come from
        Notification Rules (System Administration) for the event code:
        ROLE / SPECIFIC_USER, or SUBMITTER = the reporter. A failed
        notification never fails the report itself."""
        try:
            from app.modules.system_admin.services.notification_engine import (
                NotificationEngine)
            dt = None
            try:
                from app.modules.document_config.models import DocumentType
                dt = DocumentType.query.filter_by(
                    code=DOCUMENT_TYPE_CODE).first()
            except Exception:
                pass
            shim = SimpleNamespace(
                id=None, reference_table=REFERENCE_TABLE,
                reference_id=incident.id,
                submitted_by=incident.reported_by,
                approval_path=None, current_level=None, document_type=dt)
            NotificationEngine().dispatch(event, shim)
        except Exception:  # pragma: no cover - logged, never fatal
            import logging
            logging.getLogger(__name__).exception(
                "Incident notification %s failed for %s", event, incident.id)
            db.session.rollback()
