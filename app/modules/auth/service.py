"""AuthService: credential verification, failed-attempt lockout, last-login.

The ONLY place lockout is decided. Every authentication path -- the
server-rendered web login (auth/routes.py) and the JSON API token
endpoint used by the React SPA and the mobile app (api/routes.py) --
must call authenticate() rather than re-implementing the check, or a
new login surface silently has no lockout at all (that was the actual
bug: the API endpoint queried User and called verify_password directly,
never touching failed_login_attempts).
"""
from datetime import datetime, timezone

from flask import current_app

from app.extensions import db
from app.core.security.password import verify_password
from app.modules.user_management.models import User


class AccountLockedError(Exception):
    """Raised when a locked account attempts to authenticate."""


def max_failed_login_attempts() -> int:
    """The live threshold -- the SECURITY/MAX_FAILED_LOGIN_ATTEMPTS System
    Parameter, which administrators actually edit, NOT the
    MAX_FAILED_LOGIN_ATTEMPTS Flask config value (an env-var default with
    no connection to that screen at all: editing the parameter used to
    change nothing). The env var remains the fallback for an install that
    has not been seeded with the parameter row yet.
    """
    from app.modules.system_admin.services.system_parameter_service import (
        SystemParameterService)
    return int(SystemParameterService().get(
        "MAX_FAILED_LOGIN_ATTEMPTS",
        default=current_app.config["MAX_FAILED_LOGIN_ATTEMPTS"]))


class AuthService:
    def authenticate(self, username: str, password: str) -> "User | None":
        user = User.query.filter_by(username=username, is_active=True).first()
        if user is None:
            return None
        max_attempts = max_failed_login_attempts()
        if (not user.is_lockout_exempt
                and user.failed_login_attempts >= max_attempts):
            raise AccountLockedError(
                "Account locked after too many failed attempts. "
                "Contact an administrator.")
        if not verify_password(user.password_hash, password):
            # Still counted even for an exempt account -- a spike of
            # failed attempts against it is a real security signal an
            # administrator should be able to see, even though it never
            # actually blocks sign-in for this account.
            user.failed_login_attempts += 1
            db.session.commit()
            return None
        user.failed_login_attempts = 0
        user.last_login_at = datetime.now(timezone.utc)
        db.session.commit()
        return user
