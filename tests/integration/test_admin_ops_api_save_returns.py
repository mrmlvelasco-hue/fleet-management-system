"""Two API PUT/PATCH endpoints returned a 500 on every successful save
(2026-12-11, reported live as "The FMS server ran into a problem" while
deactivating one widget on the Dashboard Configuration screen).

Root cause, in both cases: the save handler ended with
`return get_x(api_user)`, calling an already `@api_auth_required`-wrapped
view function directly. Re-entering that decorator authenticates the
live request again and calls the real function with `api_user=user` as a
keyword, colliding with the `api_user` already passed positionally --
`TypeError: get_x() got multiple values for argument 'api_user'`, a 500
for every single save, not just this one widget. The commit itself
always succeeded; only the response that was supposed to confirm it
crashed afterwards.

A `grep` for the same `return get_*(api_user)` / `return save_*` pattern
found the identical bug in /admin/backup (save_backup calling the
decorated get_backup); /admin/vehicles/lookup's call to the undecorated
helper build_vehicle_list was unaffected and is not retested here.
"""
import json

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.extensions import db as _db
from app.modules.system_admin.models import DashboardWidget, BackupConfig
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


def test_saving_dashboard_config_returns_200_not_500(db, client):
    sync_permissions()
    _user("dashadmin", ["dashboardconfig.view", "dashboardconfig.update"])
    _db.session.add_all([
        DashboardWidget(code="FLEET", label="Fleet", icon="bi-truck",
                         sort_order=1, default_visible=True),
        DashboardWidget(code="MAINTENANCE", label="Maintenance",
                         icon="bi-wrench", sort_order=2, default_visible=True),
    ])
    _db.session.commit()
    hdr = _hdr(client, "dashadmin")

    # Deactivate (uncheck) just FLEET -- the exact action reported live.
    r = client.put("/api/v1/admin/dashboard-config", headers=hdr,
                   json={"visible": ["MAINTENANCE"]})
    assert r.status_code == 200, r.get_data(as_text=True)
    body = json.loads(r.get_data(as_text=True))
    by_code = {i["code"]: i["visible"] for i in body["items"]}
    assert by_code == {"FLEET": False, "MAINTENANCE": True}

    # The change actually persisted, not just the response.
    r2 = client.get("/api/v1/admin/dashboard-config", headers=hdr)
    by_code2 = {i["code"]: i["visible"]
                for i in json.loads(r2.get_data(as_text=True))["items"]}
    assert by_code2 == {"FLEET": False, "MAINTENANCE": True}


def test_saving_backup_config_returns_200_not_500(db, client):
    """Same bug, same fix, in the sibling endpoint found by the same
    anti-pattern search."""
    sync_permissions()
    _user("backupadmin", ["backupconfig.view", "backupconfig.update"])
    hdr = _hdr(client, "backupadmin")
    r = client.put("/api/v1/admin/backup", headers=hdr,
                   json={"schedule": "DAILY", "retention_days": 14})
    assert r.status_code == 200, r.get_data(as_text=True)
    body = json.loads(r.get_data(as_text=True))
    assert body["schedule"] == "DAILY"
    assert body["retention_days"] == 14
    assert _db.session.query(BackupConfig).filter_by(
        is_active=True).first().schedule == "DAILY"
