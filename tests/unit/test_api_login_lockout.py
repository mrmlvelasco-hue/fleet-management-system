"""Enhancement/bug-fix doc, item 1: Failed Login Attempt Lockout Validation.

Found during UAT: an account that should have been locked out after too
many failed attempts could still sign in. Root cause -- POST
/api/v1/auth/token (the endpoint the React SPA and the mobile app
actually use to sign in; the server-rendered /login form is a separate,
legacy path) queried User and checked the password directly instead of
going through AuthService, so failed_login_attempts was never consulted
and lockout never took effect on this path at all.

Also covers the secondary bug: the threshold itself was read from the
Flask config value MAX_FAILED_LOGIN_ATTEMPTS (an env-var default) rather
than from the live SECURITY/MAX_FAILED_LOGIN_ATTEMPTS System Parameter
that administrators actually edit on screen, so changing the parameter
silently changed nothing.
"""
from app.modules.user_management.service import UserService


def _create_user(db, **overrides):
    kwargs = dict(username="fielduser", email="field@example.com",
                 password="Passw0rd!23")
    kwargs.update(overrides)
    return UserService().create_user(**kwargs)


def test_token_endpoint_locks_out_after_max_attempts(app, db):
    """This is the regression: before the fix, every one of these wrong
    -password POSTs to /api/v1/auth/token returned 401 ("bad password")
    forever, no matter how many times it ran, because the endpoint never
    touched failed_login_attempts. After max_attempts, the account must
    report itself locked instead."""
    user = _create_user(db)
    max_attempts = app.config["MAX_FAILED_LOGIN_ATTEMPTS"]
    client = app.test_client()
    for _ in range(max_attempts):
        resp = client.post("/api/v1/auth/token",
                           json={"username": user.username, "password": "wrong"})
        assert resp.status_code == 401

    resp = client.post("/api/v1/auth/token",
                       json={"username": user.username, "password": "wrong"})
    assert resp.status_code == 423
    assert resp.get_json()["error"] == "account_locked"

    # And the account must stay locked even against the CORRECT password
    # -- the whole point of a lockout is that it isn't bypassed by finally
    # getting the password right.
    resp = client.post("/api/v1/auth/token",
                       json={"username": user.username, "password": "Passw0rd!23"})
    assert resp.status_code == 423


def test_token_endpoint_counts_failed_attempts_on_the_user_row(app, db):
    """The API endpoint used to do its own password check with no
    connection to failed_login_attempts at all; confirm it now
    increments the same counter the admin screens read."""
    user = _create_user(db)
    client = app.test_client()
    client.post("/api/v1/auth/token",
               json={"username": user.username, "password": "wrong"})
    db.session.refresh(user)
    assert user.failed_login_attempts == 1


def test_token_endpoint_success_resets_the_counter(app, db):
    user = _create_user(db)
    client = app.test_client()
    client.post("/api/v1/auth/token",
               json={"username": user.username, "password": "wrong"})
    resp = client.post("/api/v1/auth/token",
                       json={"username": user.username, "password": "Passw0rd!23"})
    assert resp.status_code == 200
    db.session.refresh(user)
    assert user.failed_login_attempts == 0


def test_lockout_exempt_user_never_locked_via_token_endpoint(app, db):
    """Mirrors the exemption behaviour already proven for the web login
    path (test_lockout_exemption.py) on the API path the actual bug was
    in."""
    user = _create_user(db, username="exemptapi", email="exemptapi@example.com",
                        is_lockout_exempt=True)
    max_attempts = app.config["MAX_FAILED_LOGIN_ATTEMPTS"]
    client = app.test_client()
    for _ in range(max_attempts + 2):
        client.post("/api/v1/auth/token",
                   json={"username": user.username, "password": "wrong"})
    resp = client.post("/api/v1/auth/token",
                       json={"username": user.username, "password": "Passw0rd!23"})
    assert resp.status_code == 200


def test_max_failed_login_attempts_reads_the_system_parameter(app, db):
    """The admin-facing SECURITY/MAX_FAILED_LOGIN_ATTEMPTS System
    Parameter must actually be the live threshold -- previously the code
    read only the Flask config value, so editing the parameter on the
    System Parameters screen changed nothing."""
    from app.modules.system_admin.services.system_parameter_service import (
        SystemParameterService)
    from app.cli import _seed_admin, _seed_system_parameters
    from app.core.security.registry import sync_permissions
    sync_permissions()
    db.session.commit()
    _seed_admin("Testpass123!")
    _seed_system_parameters()
    db.session.commit()

    SystemParameterService().set("MAX_FAILED_LOGIN_ATTEMPTS", "2")
    db.session.commit()

    from app.modules.auth.service import max_failed_login_attempts
    assert max_failed_login_attempts() == 2

    user = _create_user(db, username="paramuser", email="param@example.com")
    client = app.test_client()
    for _ in range(2):
        client.post("/api/v1/auth/token",
                   json={"username": user.username, "password": "wrong"})
    resp = client.post("/api/v1/auth/token",
                       json={"username": user.username, "password": "wrong"})
    assert resp.status_code == 423
