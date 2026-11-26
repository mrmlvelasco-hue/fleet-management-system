"""Fuel list: plate / conduction number filter does nothing (UAT finding,
2026-11-26).

Reported: Michael typed a plate number ("NKU9932") into the Fuel list's
plate filter and the list kept showing every vehicle's fills unchanged.

Root cause: GET /api/v1/fuel never read the `plate` or
`conduction_number` query params at all (only view, branch_id,
company_id, vehicle_status, date_from, date_to were handled) -- the
React side (Fuel.tsx) sends them, useServerList forwards them in the
URL, and the backend silently dropped them on the floor. A second,
related gap: the serializer (_txn_json) never returned
`conduction_number` in the first place, even though the React row type
expects it, so a vehicle with no plate (conduction-number-only) showed
nothing to filter by or to display.

Both are fixed together: GET /fuel now filters on
Vehicle.plate_number/conduction_number (case-insensitive, partial
match, matching the convention already used by
VehicleOdometerLogService), and _txn_json now serializes
conduction_number.
"""
import json

import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.master_data.org.service import BranchService, OrgCompanyService, RegionService, AreaDistrictService
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.user_management.models import Permission, Role, User


@pytest.fixture()
def env(db):
    sync_permissions()
    region = RegionService().create(code="RG-FPC", name="Region FPC")
    area = AreaDistrictService().create(code="AD-FPC", name="Area FPC",
                                        region_id=region.id)
    company = OrgCompanyService().create(short_name="Co FPC",
                                         region_id=region.id,
                                         area_district_id=area.id)
    branch = BranchService().create(code="BR-FPC", name="Branch FPC",
                                    company_id=company.id)
    vt = VehicleTypeService().create(code="LV-FPC", name="Light",
                                     category="LIGHT")
    vehicle_plated = VehicleService().create(
        vehicle_type_id=vt.id, brand="Mitsubishi", model="Strada", year=2022,
        branch_id=branch.id, plate_number="NKU9932")
    vehicle_conduction_only = VehicleService().create(
        vehicle_type_id=vt.id, brand="Mitsubishi", model="Xpander",
        year=2023, branch_id=branch.id, conduction_number="FPC-COND-1")

    role = Role(name="fpc-role")
    role.permissions = Permission.query.all()
    user = User(username="fpcuser", email="fpc@e.com",
               password_hash=hash_password("secret123"), is_active=True)
    user.roles = [role]
    db.session.add_all([role, user])
    db.session.commit()

    from app.modules.transactions.fuel.models import FuelTransaction
    from datetime import datetime
    txn_plated = FuelTransaction(
        vehicle_id=vehicle_plated.id, transaction_date=datetime(2026, 11, 1, 9, 0),
        station="JAGERI PETROLEUM", fuel_type="GASOLINE", litres=7, total_amount=584.5)
    txn_conduction_only = FuelTransaction(
        vehicle_id=vehicle_conduction_only.id,
        transaction_date=datetime(2026, 11, 1, 10, 0),
        station="Star Gas Station", fuel_type="DIESEL", litres=21.4, total_amount=2000)
    db.session.add_all([txn_plated, txn_conduction_only])
    db.session.commit()

    return {"vehicle_plated": vehicle_plated,
           "vehicle_conduction_only": vehicle_conduction_only}


def _hdr(client):
    r = client.post("/api/v1/auth/token",
                    json={"username": "fpcuser", "password": "secret123"})
    tok = json.loads(r.get_data(as_text=True))["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_filtering_by_plate_returns_only_that_vehicles_fills(client, db, env):
    hdr = _hdr(client)
    r = client.get("/api/v1/fuel?plate=NKU9932", headers=hdr)
    assert r.status_code == 200
    body = json.loads(r.get_data(as_text=True))
    assert body["total"] == 1
    assert body["items"][0]["plate_number"] == "NKU9932"


def test_filtering_by_plate_is_case_insensitive_and_partial(client, db, env):
    hdr = _hdr(client)
    r = client.get("/api/v1/fuel?plate=nku99", headers=hdr)
    body = json.loads(r.get_data(as_text=True))
    assert body["total"] == 1


def test_filtering_by_conduction_number_returns_only_that_vehicles_fills(
        client, db, env):
    hdr = _hdr(client)
    r = client.get("/api/v1/fuel?conduction_number=FPC-COND-1", headers=hdr)
    assert r.status_code == 200
    body = json.loads(r.get_data(as_text=True))
    assert body["total"] == 1
    assert body["items"][0]["conduction_number"] == "FPC-COND-1"


def test_unmatched_plate_yields_no_rows_rather_than_erroring(client, db, env):
    hdr = _hdr(client)
    r = client.get("/api/v1/fuel?plate=NOSUCHPLATE", headers=hdr)
    assert r.status_code == 200
    body = json.loads(r.get_data(as_text=True))
    assert body["total"] == 0


def test_conduction_number_is_always_serialized_even_without_a_filter(
        client, db, env):
    hdr = _hdr(client)
    r = client.get("/api/v1/fuel", headers=hdr)
    body = json.loads(r.get_data(as_text=True))
    by_vehicle = {i["vehicle_id"]: i for i in body["items"]}
    assert by_vehicle[env["vehicle_conduction_only"].id]["conduction_number"] == "FPC-COND-1"
