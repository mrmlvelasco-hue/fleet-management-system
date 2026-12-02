"""One row per FMS Field installation."""
from app.core.models.base import BaseModel
from app.extensions import db

PLATFORMS = ("ANDROID", "IOS")
#: What the phone reports about its own location permission. ALWAYS is
#: what lets Android start tracking from a push while the app is closed.
LOCATION_PERMISSIONS = ("ALWAYS", "WHILE_IN_USE", "DENIED", "UNKNOWN")


class MobileDevice(db.Model, BaseModel):
    """An installation of FMS Field, keyed by the random install id the
    app generates once (``DeviceIdentity`` on the phone; the same
    ``device_id`` already sent with every location point).

    ``user_id`` is whoever is signed in on it NOW; it is cleared on sign
    out, so a shared phone never wakes up for the previous driver.
    """
    __tablename__ = "mobile_devices"

    device_id = db.Column(db.String(64), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                        nullable=True, index=True)
    platform = db.Column(db.String(10), nullable=False, default="ANDROID")
    push_provider = db.Column(db.String(10), nullable=False, default="FCM")
    #: FCM registration token. Not a credential (it only lets someone
    #: holding the server key send to this phone), but still never
    #: returned by the API once stored.
    push_token = db.Column(db.String(512), nullable=True, index=True)
    token_updated_at = db.Column(db.DateTime, nullable=True)
    #: Set when FCM answered that the token is dead; cleared on the next
    #: registration with a new token.
    token_invalid_at = db.Column(db.DateTime, nullable=True)
    app_version = db.Column(db.String(40), nullable=True)
    os_version = db.Column(db.String(60), nullable=True)
    device_model = db.Column(db.String(120), nullable=True)
    location_permission = db.Column(db.String(15), nullable=False,
                                    default="UNKNOWN")
    notifications_allowed = db.Column(db.Boolean, nullable=False,
                                      default=False)
    #: The phone keeps a refresh token ("Remember me"), so it can upload
    #: while nobody has the app open. Without it a forced session can
    #: only record on the phone until the driver next signs in.
    background_session = db.Column(db.Boolean, nullable=False, default=False)
    battery_unrestricted = db.Column(db.Boolean, nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User")

    @property
    def can_receive_push(self) -> bool:
        return bool(self.is_active and self.user_id and self.push_token
                    and self.token_invalid_at is None)

    @property
    def can_start_unattended(self) -> bool:
        """Android may start GPS from a push with the app closed only
        with "Allow all the time" location access (or an MDM grant)."""
        return (self.platform == "ANDROID"
                and self.location_permission == "ALWAYS")
