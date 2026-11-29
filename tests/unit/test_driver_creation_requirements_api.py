"""GET /api/v1/drivers/creation-requirements

The New Driver/Assignee enrollment form previously hardcoded Employee
Number as visually required regardless of the REQUIRE_EMPLOYEE_NUMBER
System Parameter's actual live value -- harmless during normal
operation (the backend is the real gate, and already attributes its
rejection to the right field), but actively misleading during a
migration window where an administrator has switched the parameter
off specifically so legacy records missing an employee number can be
entered: the asterisk kept claiming the field was mandatory anyway.

This endpoint lets the form ask, on every open, same pattern as
/vehicles/enrollment-requirements -- so flipping the switch in System
Administration changes the form immediately, with no release needed.
"""
import json

import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.system_admin.models import SystemParameter
from app.modules.user_management.models import Permission, Role, User


def _param(db, code, value, group="DRIVER"):
    row = SystemParameter.query.filter_by(code=code).first()
    if row is None:
        row = SystemParameter(code=code, value=str(value),
                              data_type="BOOLEAN", group_name=group,
                              description=f"Migration switch: {code}",
                              is_active=True)
        db.session.add(row)
    else:
        row.value = str(value)
    db.session.commit()


@pytest.fixture()
def env(db):
    sync_permissions()

    def mk(username, codes):
        role = Role(name=f"role-{username}")
        role.permissions = Permission.query.filter(
            Permission.code.in_(codes)).all()
        u = User(username=username, email=f"{username}@e.com",
                password_hash=hash_password("secret123"), is_active=True)
        u.roles = [role]
        db.session.add_all([role, u])

    mk("creator", ["driver.create"])
    mk("viewer", ["driver.view"])
    db.session.commit()


def _hdr(client, username="creator"):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": "secret123"})
    tok = json.loads(r.get_data(as_text=True))["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_requires_driver_create(client, db, env):
    r = client.get("/api/v1/drivers/creation-requirements",
                   headers=_hdr(client, "viewer"))
    assert r.status_code == 403


def test_reports_the_parameter_on_by_default(client, db, env):
    r = client.get("/api/v1/drivers/creation-requirements",
                   headers=_hdr(client))
    assert r.status_code == 200
    assert r.get_json() == {"require_employee_number": True}


def test_reports_the_parameter_off_once_switched(client, db, env):
    _param(db, "REQUIRE_EMPLOYEE_NUMBER", "NO")
    r = client.get("/api/v1/drivers/creation-requirements",
                   headers=_hdr(client))
    assert r.get_json() == {"require_employee_number": False}


def test_an_absent_parameter_reports_the_strict_default(client, db, env):
    SystemParameter.query.filter_by(code="REQUIRE_EMPLOYEE_NUMBER").delete()
    db.session.commit()
    r = client.get("/api/v1/drivers/creation-requirements",
                   headers=_hdr(client))
    assert r.get_json() == {"require_employee_number": True}
