"""POST /maintenance-orders/print-preview -- the New MO form's live VAM
preview, built by the same code as the real print.

The New Maintenance Order form used to assemble its print preview in the
browser from the form's small vehicle "prefill" summary. That summary
has no engine/chassis number, colour, FAR number, photos, company
letterhead, driver photo or Vehicle Use Agreement body, so the preview
showed "COMPANY NAME" and a row of dashes for things that were sitting
in the database -- and that the printed memo then showed correctly. A
preview that disagrees with the print is worse than none: the user
reasonably concludes the record is incomplete.

The endpoint builds an UNSAVED order from the form values and returns it
through exactly the serialisers the detail/print path uses
(_order_json, _vam_print_extras, company_letterhead, _oath_body_for), so
the two cannot drift apart. It must never write anything: no order row,
no document number consumed.
"""
import json
from datetime import date

import pytest

from app.cli import _seed_print_templates, _seed_transaction_types
from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.master_data.driver.service import DriverService
from app.modules.master_data.org.service import BranchService
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.system_admin.services.company_service import (
    CompanyProfileService)
from app.modules.transactions.maintenance_order.models import (
    MaintenanceOrder, TransactionType)
from app.modules.user_management.models import Permission, Role, User
from tests.conftest import tiny_jpeg_file


def _user(db, username, codes):
    role = Role(name=f"role-{username}")
    role.permissions = Permission.query.filter(Permission.code.in_(codes)).all()
    u = User(username=username, email=f"{username}@e.com",
             password_hash=hash_password("secret123"), is_active=True)
    u.roles = [role]
    db.session.add_all([role, u])


@pytest.fixture()
def env(db):
    sync_permissions()
    _seed_transaction_types()
    _seed_print_templates()
    db.session.commit()
    _user(db, "creator", ["maintenanceorder.create", "maintenanceorder.view"])
    _user(db, "viewer", ["maintenanceorder.view"])
    CompanyProfileService().save(company_name="Preview Test Company Inc.")
    branch = BranchService().create(code="BR-PV", name="Preview Branch")
    vt = VehicleTypeService().create(code="LV-PV", name="Light", category="LIGHT")
    v = VehicleService().create(
        vehicle_type_id=vt.id, brand="Mitsubishi", model="Xpander", year=2025,
        branch_id=branch.id, conduction_number="CS-PV-1", plate_number="PV 1234")
    v.engine_number = "4A91AB1234"
    v.chassis_number = "MK2NC4AXXRJ000123"
    v.color = "Quartz White Pearl"
    v.far_number = "FAR-2025-0412"
    d = DriverService().create(
        first_name="Jeremias Ray", last_name="Bondoc", employee_number="EMP-PV-1",
        branch_id=branch.id, license_number="N01-23-456789",
        license_expiry=date(2029, 2, 14), license_type="Professional",
        photo_file=tiny_jpeg_file())
    db.session.commit()
    tt = TransactionType.query.filter_by(code="DEP-ASSIGNMENT").first()
    return {"vehicle": v, "driver": d, "tt": tt}


def _post(client, username, body):
    tok = json.loads(client.post(
        "/api/v1/auth/token",
        json={"username": username, "password": "secret123"}).get_data(as_text=True)
    ).get("access_token")
    r = client.post("/api/v1/maintenance-orders/print-preview", json=body,
                    headers={"Authorization": f"Bearer {tok}"})
    return r.status_code, json.loads(r.get_data(as_text=True) or "{}")


def _body(env, **over):
    b = {"vehicle_id": env["vehicle"].id, "driver_id": env["driver"].id,
         "transaction_type_id": env["tt"].id, "order_category": "OPERATIONAL",
         "assignment_classification": "TOOL_OF_THE_TRADE",
         "scheduled_date": "2026-12-10", "odometer_at_service": 4200,
         "description": "Assignment to Area Sales Supervisor"}
    b.update(over)
    return b


def test_preview_carries_everything_the_printed_vam_shows(client, env):
    code, data = _post(client, "creator", _body(env))
    assert code == 200, data
    assert data["company"]["company_name"] == "Preview Test Company Inc."
    assert data["vehicle_engine_number"] == "4A91AB1234"
    assert data["vehicle_chassis_number"] == "MK2NC4AXXRJ000123"
    assert data["vehicle_color"] == "Quartz White Pearl"
    assert data["vehicle_far_number"] == "FAR-2025-0412"
    assert data["plate_number"] == "PV 1234"
    assert data["driver_employee_number"] == "EMP-PV-1"
    assert data["driver_photo_attachment_id"]
    assert data["print_template"] == "vehicle_assignment_memo"
    assert data["assignment_classification"] == "TOOL_OF_THE_TRADE"
    # The Vehicle Use Agreement body, rendered with the licence tokens.
    assert "N01-23-456789" in data["oath_body"]
    assert "2029-02-14" in data["oath_body"]


def test_preview_never_saves_an_order_or_consumes_a_number(client, db, env):
    before = MaintenanceOrder.query.count()
    code, data = _post(client, "creator", _body(env))
    assert code == 200
    db.session.expire_all()
    assert MaintenanceOrder.query.count() == before
    assert data["id"] is None
    assert data["document_number"] is None


def test_preview_works_before_a_driver_is_chosen(client, env):
    code, data = _post(client, "creator", _body(env, driver_id=None))
    assert code == 200, data
    assert data["vehicle_engine_number"] == "4A91AB1234"
    assert data["driver_photo_attachment_id"] is None


def test_preview_needs_create_permission(client, env):
    code, _ = _post(client, "viewer", _body(env))
    assert code == 403


def test_preview_rejects_an_unknown_vehicle(client, env):
    code, data = _post(client, "creator", _body(env, vehicle_id=999999))
    assert code == 404
