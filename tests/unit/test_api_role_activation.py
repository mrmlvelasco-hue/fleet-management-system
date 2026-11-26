"""Enhancement/bug-fix doc item 2: Role Maintenance Activation/Deactivation,
exercised through the REST API the React admin screens actually call
(POST /api/v1/admin/roles/<id>/deactivate, /activate).

Role.is_active already existed and was already shown read-only; what
was missing was any way to flip it -- no route existed at all, and the
one service method that came close (delete_role) was unreachable dead
code with no caller.
"""
import json

import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.extensions import db as _db
from app.modules.user_management.models import Permission, Role, User


@pytest.fixture()
def env(db):
    sync_permissions()
    db.session.commit()
    role = Role(name="RBAC Admin")
    role.permissions = Permission.query.filter(Permission.code.in_([
        "role.view", "role.create", "role.update", "role.delete",
    ])).all()
    admin = User(username="rbacadmin", email="rbac@example.com",
                password_hash=hash_password("secret123"), is_active=True)
    admin.roles = [role]

    target = Role(name="Dispatcher")
    system_role = Role(name="SuperAdmin", is_system_role=True)
    _db.session.add_all([role, admin, target, system_role])
    _db.session.commit()
    return {"admin": admin, "target": target, "system_role": system_role}


def _token(client, username="rbacadmin", password="secret123"):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": password})
    return json.loads(r.get_data(as_text=True))["access_token"]


def _auth(client, token):
    return {"Authorization": f"Bearer {token}"}


def test_deactivate_role(db, client, env):
    token = _token(client)
    r = client.post(f"/api/v1/admin/roles/{env['target'].id}/deactivate",
                    headers=_auth(client, token))
    assert r.status_code == 200
    db.session.refresh(env["target"])
    assert env["target"].is_active is False


def test_reactivate_role(db, client, env):
    token = _token(client)
    client.post(f"/api/v1/admin/roles/{env['target'].id}/deactivate",
               headers=_auth(client, token))
    r = client.post(f"/api/v1/admin/roles/{env['target'].id}/activate",
                    headers=_auth(client, token))
    assert r.status_code == 200
    body = json.loads(r.get_data(as_text=True))
    assert body["is_active"] is True
    db.session.refresh(env["target"])
    assert env["target"].is_active is True


def test_system_role_cannot_be_deactivated_via_api(db, client, env):
    token = _token(client)
    r = client.post(
        f"/api/v1/admin/roles/{env['system_role'].id}/deactivate",
        headers=_auth(client, token))
    assert r.status_code == 409
    db.session.refresh(env["system_role"])
    assert env["system_role"].is_active is True


def test_deactivate_requires_role_delete_permission(db, client, env):
    weak_role = Role(name="ReadOnlyRbac")
    weak_role.permissions = Permission.query.filter(
        Permission.code == "role.view").all()
    weak_user = User(username="weakadmin", email="weak@example.com",
                     password_hash=hash_password("secret123"), is_active=True)
    weak_user.roles = [weak_role]
    _db.session.add_all([weak_role, weak_user])
    _db.session.commit()

    token = _token(client, username="weakadmin")
    r = client.post(f"/api/v1/admin/roles/{env['target'].id}/deactivate",
                    headers=_auth(client, token))
    assert r.status_code == 403


def test_list_roles_reports_is_active(db, client, env):
    """The React picker needs is_active on every row to decide which
    roles it may offer for new assignment."""
    token = _token(client)
    client.post(f"/api/v1/admin/roles/{env['target'].id}/deactivate",
               headers=_auth(client, token))
    r = client.get("/api/v1/admin/roles", headers=_auth(client, token))
    items = json.loads(r.get_data(as_text=True))["items"]
    row = next(i for i in items if i["id"] == env["target"].id)
    assert row["is_active"] is False
