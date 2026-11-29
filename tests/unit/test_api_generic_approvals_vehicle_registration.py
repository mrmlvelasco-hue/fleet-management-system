"""Mobile Vehicle Registration approval: "Not found" (UAT finding,
2026-11-26).

Reported: approving a Vehicle Registration from the Flutter app failed
with a "Not found" message at the approver's decision step, while
approving the SAME request from the React web app worked with no
error.

Root cause: the mobile app's Approval Details screen only ever talks to
the generic, module-agnostic endpoints in app/modules/api/approvals.py
(/approvals/<table>/<id>/card, /summary, /approve, /reject, /return) --
never the module's own /vehicle-registrations/<id>/approve route, which
is what the React web app uses instead. The read-side card/inbox
endpoints resolve a table generically through SQLAlchemy's own model
registry (_model_for_table), so the document showed up and opened fine
on the phone. But the ACTION endpoints (approval_summary,
approval_action) go through a second, hand-maintained REGISTRY dict
that -- unlike _model_for_table -- had never been given a
"vehicle_registrations" entry, so every approve/reject/return call for
that table 404'd with {"message": "Not found."} regardless of which
approval level the caller was deciding.
"""
import json
import uuid
from datetime import date

import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.master_data.org.service import BranchService
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.transactions.vehicle_registration.service import (
    VehicleRegistrationService)
from app.modules.user_management.models import Permission, Role, User


@pytest.fixture()
def env(db):
    sync_permissions()
    db.session.commit()

    role = Role(name="VR Generic Approver")
    role.permissions = Permission.query.filter(
        Permission.code.in_(["vehicleregistration.view"])).all()
    approver = User(username="vrgenapprover", email="vrga@e.com",
                    password_hash=hash_password("secret123"), is_active=True)
    approver.roles = [role]
    db.session.add_all([role, approver])

    branch = BranchService().create(code="BR-VRGA", name="VRGA Branch")
    vt = VehicleTypeService().create(code="LV-VRGA", name="Light",
                                     category="LIGHT")
    vehicle = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Hilux", year=2024,
        branch_id=branch.id, conduction_number="VRGA-000")
    db.session.commit()
    return {"approver": approver, "branch": branch, "vt": vt,
           "vehicle": vehicle}


def _registration(env, vehicle=None):
    # Each call needs its OWN vehicle -- a vehicle can carry only one
    # active NEW registration at a time (DuplicateActiveRegistrationError).
    if vehicle is None:
        vehicle = VehicleService().create(
            vehicle_type_id=env["vt"].id, brand="Toyota", model="Hilux",
            year=2024, branch_id=env["branch"].id,
            conduction_number=f"VRGA-{uuid.uuid4().hex[:8]}")
    return VehicleRegistrationService().create(
        vehicle_id=vehicle.id, registration_type="NEW",
        registration_date=date.today(), validity_years=3, or_cr_cost=1500,
        user=env["approver"])


def _token(client):
    r = client.post("/api/v1/auth/token",
                    json={"username": "vrgenapprover", "password": "secret123"})
    return json.loads(r.get_data(as_text=True)).get("access_token")


def _get(client, url, token):
    r = client.get(url, headers={"Authorization": f"Bearer {token}"})
    return r.status_code, json.loads(r.get_data(as_text=True))


def test_vehicle_registrations_is_a_registered_approval_table():
    from app.modules.api.approvals import REGISTRY, resolve_entry
    assert "vehicle_registrations" in REGISTRY
    entry = resolve_entry("vehicle_registrations")
    assert entry is not None
    assert entry.permission == "vehicleregistration.view"


def test_generic_summary_no_longer_404s_for_vehicle_registrations(
        db, client, env):
    reg = _registration(env)
    status, body = _get(
        client, f"/api/v1/approvals/vehicle_registrations/{reg.id}/summary",
        _token(client))
    assert status == 200
    assert body["reference_table"] == "vehicle_registrations"
    assert body["document_label"] == "Vehicle Registration"


def test_generic_route_answers_identically_to_the_module_route(
        db, client, env):
    """Two equivalent fresh registrations, one decided through each
    route: the two must not be able to diverge (the mobile app's phone
    call and the web app's call are the same decision)."""
    reg_via_generic = _registration(env)
    reg_via_module = _registration(env)
    token = _token(client)

    generic_status, generic_body = _post(
        client,
        f"/api/v1/approvals/vehicle_registrations/{reg_via_generic.id}/approve",
        token)
    module_status, module_body = _post(
        client, f"/api/v1/vehicle-registrations/{reg_via_module.id}/approve",
        token)
    assert generic_status == module_status
    assert generic_body.get("message") == module_body.get("message")


def _post(client, url, token, body=None):
    r = client.post(url, json=body or {"remarks": "ok"},
                    headers={"Authorization": f"Bearer {token}"})
    return r.status_code, json.loads(r.get_data(as_text=True))
