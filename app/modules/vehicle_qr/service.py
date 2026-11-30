"""Issuing and resolving vehicle QR codes.

What the sticker holds
----------------------
``FMSV1:<token>`` -- a random token and a format tag, nothing else.

- No plate, asset number or name: a photo of the sticker tells an
  outsider nothing, and the plate can change without reprinting.
- No URL: the stickers outlive the server address (UAT -> production ->
  the client's own domain), and only FMS Field is meant to read them.
- ``FMSV1`` lets a later format coexist with printed stickers.

Replacing a sticker (``regenerate``) retires the old token -- it then
resolves to "replaced", never to the vehicle -- and keeps it as history.
"""
import secrets
from datetime import datetime, timezone

from app.extensions import db
from app.modules.vehicle_qr.models import VehicleQrCode

PAYLOAD_PREFIX = "FMSV1:"
_TOKEN_BYTES = 16          # 22 URL-safe characters
_MAX_TOKEN_LEN = 64


class QrNotRecognised(Exception):
    """Not an FMS vehicle QR, or not one this server issued."""


class QrReplaced(Exception):
    """A real FMS sticker whose code has since been replaced."""

    def __init__(self, code):
        super().__init__("This QR code has been replaced.")
        self.code = code


class VehicleQrService:

    # ── reading ────────────────────────────────────────────────────
    def active_for(self, vehicle_id):
        return (VehicleQrCode.query
                .filter_by(vehicle_id=vehicle_id, status="ACTIVE")
                .order_by(VehicleQrCode.id.desc())
                .first())

    def active_map(self, vehicle_ids):
        """{vehicle_id: active code} in one query."""
        ids = [i for i in set(vehicle_ids or []) if i]
        if not ids:
            return {}
        rows = (VehicleQrCode.query
                .filter(VehicleQrCode.vehicle_id.in_(ids),
                        VehicleQrCode.status == "ACTIVE")
                .order_by(VehicleQrCode.id.asc())
                .all())
        return {r.vehicle_id: r for r in rows}   # latest id wins

    @staticmethod
    def payload(code):
        return None if code is None else PAYLOAD_PREFIX + code.token

    # ── issuing ────────────────────────────────────────────────────
    def generate(self, vehicle, user=None, regenerate=False, commit=True):
        """The vehicle's active code, creating one if it has none.

        ``regenerate=True`` replaces an existing code: the old sticker
        stops resolving. Without it an existing code is returned as is,
        so pressing Generate twice never invalidates a printed sticker.
        """
        current = self.active_for(vehicle.id)
        if current is not None and not regenerate:
            return current
        user_id = getattr(user, "id", None)
        if current is not None:
            current.status = "REPLACED"
            current.replaced_at = datetime.now(timezone.utc)
            current.replaced_by = user_id
        code = VehicleQrCode(vehicle_id=vehicle.id, token=self._new_token(),
                             status="ACTIVE", created_by=user_id,
                             updated_by=user_id)
        db.session.add(code)
        if commit:
            db.session.commit()
        else:
            db.session.flush()
        return code

    @staticmethod
    def _new_token():
        while True:
            token = secrets.token_urlsafe(_TOKEN_BYTES)
            if not VehicleQrCode.query.filter_by(token=token).first():
                return token

    # ── scanning ───────────────────────────────────────────────────
    @staticmethod
    def parse(text):
        """The token inside a scanned payload, or None."""
        if not isinstance(text, str):
            return None
        text = text.strip()
        if not text.startswith(PAYLOAD_PREFIX):
            return None
        token = text[len(PAYLOAD_PREFIX):]
        if not token or len(token) > _MAX_TOKEN_LEN \
                or not all(c.isalnum() or c in "-_" for c in token):
            return None
        return token

    def resolve(self, text):
        """(vehicle, code) for a scanned payload.

        Raises QrNotRecognised or QrReplaced. Scope is the CALLER's job:
        this answers "which vehicle is this sticker", not "may you see it".
        """
        token = self.parse(text)
        if token is None:
            raise QrNotRecognised()
        code = VehicleQrCode.query.filter_by(token=token).first()
        if code is None or code.vehicle is None:
            raise QrNotRecognised()
        if code.status != "ACTIVE":
            raise QrReplaced(code)
        return code.vehicle, code
