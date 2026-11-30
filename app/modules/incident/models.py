"""Incident reports and their status history."""
from app.core.models.base import BaseModel
from app.extensions import db


class Incident(db.Model, BaseModel):
    __tablename__ = "incidents"

    #: INC-YYYY-NNNNNN, from the Auto Numbering Engine (document type INC).
    document_number = db.Column(db.String(40), unique=True, nullable=True,
                                index=True)
    #: Lookup INCIDENT_TYPE.
    incident_type = db.Column(db.String(40), nullable=False)
    occurred_at = db.Column(db.DateTime, nullable=False)
    vehicle_id = db.Column(db.Integer, db.ForeignKey("vehicles.id"),
                           nullable=False, index=True)
    driver_id = db.Column(db.Integer, db.ForeignKey("drivers.id"),
                          nullable=True)
    #: Copied from the vehicle when reported, for reporting by org unit.
    #: Visibility follows the vehicle's CURRENT scope, not these.
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"),
                          nullable=True)
    company_id = db.Column(db.Integer, db.ForeignKey("org_companies.id"),
                           nullable=True)

    latitude = db.Column(db.Numeric(10, 7), nullable=True)
    longitude = db.Column(db.Numeric(10, 7), nullable=True)
    location_accuracy_m = db.Column(db.Numeric(8, 1), nullable=True)
    location_text = db.Column(db.String(255), nullable=True)

    description = db.Column(db.Text, nullable=False)
    #: SUBMITTED | UNDER_INVESTIGATION | ACTION_REQUIRED | RESOLVED |
    #: CLOSED | CANCELLED -- see service.TRANSITIONS.
    status = db.Column(db.String(24), nullable=False, default="SUBMITTED",
                       index=True)
    reported_by = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    findings = db.Column(db.Text, nullable=True)
    resolution = db.Column(db.Text, nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)

    #: The corrective Work Order / Maintenance Order raised for it.
    maintenance_order_id = db.Column(
        db.Integer, db.ForeignKey("maintenance_orders.id"), nullable=True)

    #: Set by FMS Field so a report re-sent after a dropped connection is
    #: recognised instead of filed twice.
    client_uuid = db.Column(db.String(36), unique=True, nullable=True)

    vehicle = db.relationship("Vehicle")
    driver = db.relationship("Driver")
    reporter = db.relationship("User", foreign_keys=[reported_by])
    maintenance_order = db.relationship("MaintenanceOrder")
    history = db.relationship(
        "IncidentStatusHistory", order_by="IncidentStatusHistory.id",
        back_populates="incident", cascade="all, delete-orphan")

    @property
    def notification_description(self) -> str:
        """One line for notifications: type and vehicle."""
        kind = (self.incident_type or "Incident").replace("_", " ").title()
        v = self.vehicle
        plate = (v.plate_number or v.conduction_number) if v else None
        return f"{kind} -- {plate}" if plate else kind


class IncidentStatusHistory(db.Model, BaseModel):
    __tablename__ = "incident_status_history"

    incident_id = db.Column(db.Integer, db.ForeignKey("incidents.id"),
                            nullable=False, index=True)
    from_status = db.Column(db.String(24), nullable=True)
    to_status = db.Column(db.String(24), nullable=False)
    remarks = db.Column(db.Text, nullable=True)
    changed_by = db.Column(db.Integer, db.ForeignKey("users.id"),
                           nullable=True)

    incident = db.relationship("Incident", back_populates="history")
    user = db.relationship("User", foreign_keys=[changed_by])
