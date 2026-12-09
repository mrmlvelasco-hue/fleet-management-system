"""Account status on the user form (2026-12-09 user-form redesign).

The new form has an Active switch / Account Status. Deactivation already
existed (POST /admin/users/<id>/deactivate); there was no way back, so a
deactivated account could never be reinstated from the screen. Now
POST /admin/users/<id>/activate restores it, under the same permission
(user.delete) and the same target guard.
"""
import json

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.extensions import db as _db
from app.modules.user_management.models import Permission, Role, User


def _user(name, perms):
    role = Role(name=f"Role {name}")
    role.permissions = Permission.query.filter(
        Permission.code.in_(perms)).all()
    u = User(username=name, email=f"{name}@e.com",
             password_hash=hash_password("secret123"), is_active=True)
    u.roles = [role]
    _db.session.add_all([role, u])
    _db.session.commit()
    return u


def _hdr(client, name):
    tok = json.loads(client.post(
        "/api/v1/auth/token", json={"username": name, "password": "secret123"}
    ).get_data(as_text=True))["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_deactivate_then_activate_round_trip(db, client):
    sync_permissions()
    _user("boss", ["user.view", "user.update", "user.delete"])
    target = _user("worker", ["user.view"])
    hdr = _hdr(client, "boss")
    r = client.post(f"/api/v1/admin/users/{target.id}/deactivate", headers=hdr)
    assert r.status_code == 200
    # A rollback here distinguishes a real commit from a flush still
    # sitting in the test's own open transaction: expire_all() alone
    # re-reads through the same connection and would pass either way
    # (2026-12-09 regression: deactivate_user flushed but never committed).
    _db.session.rollback()
    assert _db.session.get(User, target.id).is_active is False
    r = client.post(f"/api/v1/admin/users/{target.id}/activate", headers=hdr)
    assert r.status_code == 200, r.get_data(as_text=True)
    assert json.loads(r.get_data(as_text=True))["is_active"] is True
    _db.session.expire_all()
    assert _db.session.get(User, target.id).is_active is True


def test_activate_needs_user_delete(db, client):
    sync_permissions()
    _user("editor", ["user.view", "user.update"])
    target = _user("worker2", ["user.view"])
    target.is_active = False
    _db.session.commit()
    r = client.post(f"/api/v1/admin/users/{target.id}/activate",
                    headers=_hdr(client, "editor"))
    assert r.status_code == 403
    _db.session.expire_all()
    assert _db.session.get(User, target.id).is_active is False


def test_activate_unknown_user_is_404(db, client):
    sync_permissions()
    _user("boss2", ["user.view", "user.update", "user.delete"])
    r = client.post("/api/v1/admin/users/999999/activate",
                    headers=_hdr(client, "boss2"))
    assert r.status_code == 404


def test_activate_respects_the_target_guard(db, client):
    """An admin may not reinstate an account that holds more power than
    their own -- the same guard as edit and deactivate."""
    sync_permissions()
    _user("smalladmin", ["user.view", "user.update", "user.delete"])
    big = _user("bigone", ["user.view", "role.update", "role.delete"])
    big.is_active = False
    _db.session.commit()
    r = client.post(f"/api/v1/admin/users/{big.id}/activate",
                    headers=_hdr(client, "smalladmin"))
    assert r.status_code == 403
