"""One row per QR code ever issued to a vehicle.

A separate table rather than columns on `vehicles`: replacing a sticker
keeps the old row (status REPLACED) as history, so a scan of a stale
sticker can say "replaced" instead of "unknown", and the Vehicle master
is not altered by an optional module.
"""
from app.core.models.base import BaseModel
from app.extensions import db


class VehicleQrCode(db.Model, BaseModel):
    __tablename__ = "vehicle_qr_codes"

    vehicle_id = db.Column(db.Integer, db.ForeignKey("vehicles.id"),
                           nullable=False, index=True)
    #: Random, URL-safe. The whole secret: the sticker carries
    #: "FMSV1:<token>" and nothing else.
    token = db.Column(db.String(64), nullable=False, unique=True)
    #: ACTIVE | REPLACED. At most one ACTIVE per vehicle (service-enforced).
    status = db.Column(db.String(10), nullable=False, default="ACTIVE")
    replaced_at = db.Column(db.DateTime, nullable=True)
    replaced_by = db.Column(db.Integer, nullable=True)

    vehicle = db.relationship("Vehicle")
