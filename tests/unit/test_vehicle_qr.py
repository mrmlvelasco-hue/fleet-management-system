"""Vehicle QR Identification (FMS_VEHICLE_QR_ENABLED).

A QR sticker carries an opaque token ("FMSV1:<token>"), never the plate
or the server address: the token means nothing without an FMS login,
the sticker survives a plate change and a move to the client's own
domain, and a lost sticker can be replaced (the old one stops
resolving) without touching the vehicle.

Scope follows the vehicle: whoever can see a vehicle in FMS can resolve
its sticker -- org scope for vehicle.view holders, current assignment
for drivers -- and nobody else learns even that it exists (404).
"""
import datetime

import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.master_data.driver.models import Driver
from app.modules.master_data.vehicle.assignment_models import VehicleAssignment
from app.modules.master_data.vehicle.models import Vehicle
from app.modules.user_management.models import (
    Permission, Role, User, UserOrgScope)
from app.modules.vehicle_qr.models import VehicleQrCode
from app.modules.vehicle_qr.service import (
    PAYLOAD_PREFIX, QrNotRecognised, QrReplaced, VehicleQrService)

PW = "secret123"


@pytest.fixture()
def fleet(db, app):
    sync_permissions()
    from app.modules.master_data.org.models import Branch
    from app.modules.master_data.reference.models import VehicleType
    vt = VehicleType(code="QRV", name="Van", category="LIGHT")
    east = Branch(name="East", code="QE")
    hq = Branch(name="Head Office", code="QH")
    db.session.add_all([vt, east, hq])
    db.session.flush()

    def vehicle(plate, branch, far=None):
        v = Vehicle(plate_number=plate, brand="Toyota", model="Hiace",
                    vehicle_type_id=vt.id, year=2022, branch_id=branch.id,
                    far_number=far, is_active=True, status="ACTIVE")
        db.session.add(v)
        return v

    east_van = vehicle("ABC1234", east, far="FMS-0001")
    east_spare = vehicle("DEF5678", east)
    hq_van = vehicle("GHI9012", hq)
    db.session.flush()

    def user(name, codes, branch_scope=None):
        role = Role(name=f"r-{name}")
        role.permissions = Permission.query.filter(
            Permission.code.in_(codes)).all()
        u = User(username=name, email=f"{name}@e.com", is_active=True,
                 password_hash=hash_password(PW))
        u.roles = [role]
        db.session.add_all([role, u])
        db.session.flush()
        if branch_scope is not None:
            db.session.add(UserOrgScope(user_id=u.id, scope_type="BRANCH",
                                        branch_id=branch_scope.id,
                                        is_active=True))
        return u

    admin = user("qradmin", ["vehicle.view", "vehicleqr.generate",
                             "vehicleqr.print", "maintenanceorder.view",
                             "vehicleregistration.view", "checklist.view"])
    printer = user("qrprinter", ["vehicle.view", "vehicleqr.print"])
    east_officer = user("qreast", ["vehicle.view", "vehicleqr.generate",
                                   "vehicleqr.print"], branch_scope=east)
    viewer = user("qrviewer", ["vehicle.view"])
    driver_user = user("qrdriver", [])
    driver = Driver(first_name="Juan", last_name="Dela Cruz",
                    employee_number="EMP-QR1", user_id=driver_user.id,
                    branch_id=east.id, is_active=True)
    db.session.add(driver)
    db.session.flush()
    db.session.add(VehicleAssignment(vehicle_id=east_van.id,
                                     driver_id=driver.id, assigned_to=None,
                                     source="ATD"))
    db.session.commit()
    return {"east_van": east_van, "east_spare": east_spare,
            "hq_van": hq_van, "admin": admin, "east_officer": east_officer}


def _hdr(client, username):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": PW})
    return {"Authorization": f"Bearer {r.get_json()['access_token']}"}


# ── Service ─────────────────────────────────────────────────────────

def test_generate_creates_one_active_code(fleet):
    svc = VehicleQrService()
    code = svc.generate(fleet["east_van"], user=fleet["admin"])
    assert code.status == "ACTIVE"
    assert len(code.token) >= 20
    assert svc.payload(code) == PAYLOAD_PREFIX + code.token
    # Generating again without regenerate keeps the same sticker valid.
    again = svc.generate(fleet["east_van"], user=fleet["admin"])
    assert again.id == code.id


def test_payload_carries_no_vehicle_data(fleet):
    svc = VehicleQrService()
    payload = svc.payload(svc.generate(fleet["east_van"], user=fleet["admin"]))
    assert "ABC1234" not in payload
    assert "FMS-0001" not in payload
    assert "http" not in payload.lower()


def test_tokens_are_unique_per_vehicle(fleet):
    svc = VehicleQrService()
    a = svc.generate(fleet["east_van"], user=fleet["admin"])
    b = svc.generate(fleet["east_spare"], user=fleet["admin"])
    assert a.token != b.token


def test_regenerate_replaces_the_old_sticker(fleet):
    svc = VehicleQrService()
    old = svc.generate(fleet["east_van"], user=fleet["admin"])
    old_payload = svc.payload(old)
    new = svc.generate(fleet["east_van"], user=fleet["admin"],
                       regenerate=True)
    assert new.token != old.token
    assert VehicleQrCode.query.get(old.id).status == "REPLACED"
    assert svc.resolve(svc.payload(new))[0].id == fleet["east_van"].id
    with pytest.raises(QrReplaced):
        svc.resolve(old_payload)
    # History is kept, never deleted.
    assert VehicleQrCode.query.filter_by(
        vehicle_id=fleet["east_van"].id).count() == 2


@pytest.mark.parametrize("text", ["", "hello", "FMSV1:", "FMSV1:nope",
                                  "https://evil.example/FMSV1:x", None])
def test_unrecognised_text_is_rejected(fleet, text):
    with pytest.raises(QrNotRecognised):
        VehicleQrService().resolve(text)


def test_surrounding_whitespace_is_tolerated(fleet):
    svc = VehicleQrService()
    payload = svc.payload(svc.generate(fleet["east_van"], user=fleet["admin"]))
    assert svc.resolve(f"  {payload}\n")[0].id == fleet["east_van"].id


# ── API: generate / view ────────────────────────────────────────────

def test_generate_endpoint(client, fleet):
    hdr = _hdr(client, "qradmin")
    vid = fleet["east_van"].id
    r = client.post(f"/api/v1/vehicle-qr/vehicles/{vid}/generate", headers=hdr)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["generated"] is True
    assert body["payload"].startswith(PAYLOAD_PREFIX)
    assert body["plate_number"] == "ABC1234"
    assert body["asset_number"] == "FMS-0001"
    got = client.get(f"/api/v1/vehicle-qr/vehicles/{vid}", headers=hdr).get_json()
    assert got["payload"] == body["payload"]


def test_view_before_generation_says_not_generated(client, fleet):
    hdr = _hdr(client, "qrprinter")
    body = client.get(f"/api/v1/vehicle-qr/vehicles/{fleet['hq_van'].id}",
                      headers=hdr).get_json()
    assert body["generated"] is False
    assert body["payload"] is None


def test_generate_needs_the_generate_permission(client, fleet):
    hdr = _hdr(client, "qrprinter")
    r = client.post(f"/api/v1/vehicle-qr/vehicles/{fleet['east_van'].id}/generate",
                    headers=hdr)
    assert r.status_code == 403


def test_view_needs_the_print_permission(client, fleet):
    hdr = _hdr(client, "qrviewer")
    r = client.get(f"/api/v1/vehicle-qr/vehicles/{fleet['east_van'].id}",
                   headers=hdr)
    assert r.status_code == 403


def test_out_of_scope_vehicle_is_not_found(client, fleet):
    hdr = _hdr(client, "qreast")
    r = client.post(f"/api/v1/vehicle-qr/vehicles/{fleet['hq_van'].id}/generate",
                    headers=hdr)
    assert r.status_code == 404
    assert VehicleQrCode.query.count() == 0


def test_regenerate_through_the_api(client, fleet):
    hdr = _hdr(client, "qradmin")
    vid = fleet["east_van"].id
    first = client.post(f"/api/v1/vehicle-qr/vehicles/{vid}/generate",
                        headers=hdr).get_json()["payload"]
    second = client.post(f"/api/v1/vehicle-qr/vehicles/{vid}/generate",
                         headers=hdr, json={"regenerate": True}).get_json()
    assert second["payload"] != first


# ── API: bulk labels ────────────────────────────────────────────────

def test_labels_for_a_selection(client, fleet):
    hdr = _hdr(client, "qradmin")
    ids = [fleet["east_van"].id, fleet["hq_van"].id]
    r = client.post("/api/v1/vehicle-qr/labels", headers=hdr,
                    json={"vehicle_ids": ids, "generate_missing": True})
    assert r.status_code == 200, r.get_json()
    labels = r.get_json()["labels"]
    assert [lbl["vehicle_id"] for lbl in labels] == ids
    assert all(lbl["payload"] for lbl in labels)
    assert r.get_json()["generated_count"] == 2


def test_labels_without_generating_leave_missing_ones_empty(client, fleet):
    hdr = _hdr(client, "qrprinter")
    r = client.post("/api/v1/vehicle-qr/labels", headers=hdr,
                    json={"vehicle_ids": [fleet["east_van"].id]})
    assert r.get_json()["labels"][0]["payload"] is None


def test_generating_missing_labels_needs_the_generate_permission(client, fleet):
    hdr = _hdr(client, "qrprinter")
    r = client.post("/api/v1/vehicle-qr/labels", headers=hdr,
                    json={"vehicle_ids": [fleet["east_van"].id],
                          "generate_missing": True})
    assert r.status_code == 403


def test_labels_skip_vehicles_out_of_scope(client, fleet):
    hdr = _hdr(client, "qreast")
    r = client.post("/api/v1/vehicle-qr/labels", headers=hdr,
                    json={"vehicle_ids": [fleet["east_van"].id,
                                          fleet["hq_van"].id],
                          "generate_missing": True})
    body = r.get_json()
    assert [lbl["vehicle_id"] for lbl in body["labels"]] == [fleet["east_van"].id]
    assert body["skipped"] == [fleet["hq_van"].id]
    assert VehicleQrCode.query.filter_by(vehicle_id=fleet["hq_van"].id).count() == 0


@pytest.mark.parametrize("payload", [{}, {"vehicle_ids": []},
                                     {"vehicle_ids": "1"},
                                     {"vehicle_ids": ["x"]},
                                     {"vehicle_ids": list(range(1, 502))}])
def test_labels_validate_the_selection(client, fleet, payload):
    hdr = _hdr(client, "qradmin")
    r = client.post("/api/v1/vehicle-qr/labels", headers=hdr, json=payload)
    assert r.status_code == 400


# ── API: scan / resolve (mobile) ────────────────────────────────────

def _payload_for(vehicle, admin):
    svc = VehicleQrService()
    return svc.payload(svc.generate(vehicle, user=admin))


def test_scan_returns_the_vehicle_profile(client, fleet):
    payload = _payload_for(fleet["east_van"], fleet["admin"])
    hdr = _hdr(client, "qradmin")
    r = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                    json={"code": payload})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["vehicle"]["id"] == fleet["east_van"].id
    assert body["vehicle"]["plate_number"] == "ABC1234"
    assert body["vehicle"]["asset_number"] == "FMS-0001"
    assert body["vehicle"]["assigned_driver"] == "Juan Dela Cruz"
    for section in ("registration", "pm_status", "maintenance_orders",
                    "registrations", "inspections"):
        assert section in body, section


def test_driver_can_scan_their_assigned_vehicle(client, fleet):
    payload = _payload_for(fleet["east_van"], fleet["admin"])
    hdr = _hdr(client, "qrdriver")
    r = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                    json={"code": payload})
    assert r.status_code == 200
    body = r.get_json()
    # Sections the driver has no permission for are withheld, not empty
    # lists that would read as "no history".
    assert body["maintenance_orders"] is None
    assert body["inspections"] is None


def test_driver_cannot_scan_someone_elses_vehicle(client, fleet):
    payload = _payload_for(fleet["east_spare"], fleet["admin"])
    hdr = _hdr(client, "qrdriver")
    r = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                    json={"code": payload})
    assert r.status_code == 404


def test_out_of_scope_scan_is_indistinguishable_from_unknown(client, fleet):
    payload = _payload_for(fleet["hq_van"], fleet["admin"])
    hdr = _hdr(client, "qreast")
    out_of_scope = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                               json={"code": payload})
    unknown = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                          json={"code": PAYLOAD_PREFIX + "x" * 22})
    assert out_of_scope.status_code == unknown.status_code == 404
    assert out_of_scope.get_json() == unknown.get_json()


def test_scanning_a_replaced_sticker_says_so(client, fleet):
    svc = VehicleQrService()
    old = svc.payload(svc.generate(fleet["east_van"], user=fleet["admin"]))
    svc.generate(fleet["east_van"], user=fleet["admin"], regenerate=True)
    hdr = _hdr(client, "qradmin")
    r = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                    json={"code": old})
    assert r.status_code == 410
    assert r.get_json()["error"] == "qr_replaced"


def test_manual_plate_entry_fallback(client, fleet):
    hdr = _hdr(client, "qradmin")
    r = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                    json={"plate": " abc1234 "})
    assert r.status_code == 200
    assert r.get_json()["vehicle"]["id"] == fleet["east_van"].id


def test_manual_plate_entry_respects_scope(client, fleet):
    hdr = _hdr(client, "qrdriver")
    r = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                    json={"plate": "DEF5678"})
    assert r.status_code == 404


def test_resolve_needs_a_code_or_plate(client, fleet):
    hdr = _hdr(client, "qradmin")
    assert client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                       json={}).status_code == 400


# ── Feature flag ────────────────────────────────────────────────────

def test_every_qr_endpoint_is_refused_when_disabled(app, client, fleet):
    payload = _payload_for(fleet["east_van"], fleet["admin"])
    hdr = _hdr(client, "qradmin")
    app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": False}
    vid = fleet["east_van"].id
    calls = [
        client.get(f"/api/v1/vehicle-qr/vehicles/{vid}", headers=hdr),
        client.post(f"/api/v1/vehicle-qr/vehicles/{vid}/generate", headers=hdr),
        client.post("/api/v1/vehicle-qr/labels", headers=hdr,
                    json={"vehicle_ids": [vid]}),
        client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                    json={"code": payload}),
    ]
    for r in calls:
        assert r.status_code == 404
        assert r.get_json()["code"] == "FEATURE_DISABLED"


def test_disabling_keeps_the_codes(app, client, fleet):
    payload = _payload_for(fleet["east_van"], fleet["admin"])
    app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": False}
    assert VehicleQrCode.query.count() == 1
    app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": True}
    hdr = _hdr(client, "qradmin")
    r = client.post("/api/v1/vehicle-qr/resolve", headers=hdr,
                    json={"code": payload})
    assert r.status_code == 200


def test_vehicle_list_reports_qr_status_only_when_enabled(app, client, fleet):
    _payload_for(fleet["east_van"], fleet["admin"])
    hdr = _hdr(client, "qradmin")
    items = client.get("/api/v1/vehicles?page=1&page_size=50",
                       headers=hdr).get_json()["items"]
    by_plate = {i["plate_number"]: i for i in items}
    assert by_plate["ABC1234"]["qr_generated"] is True
    assert by_plate["DEF5678"]["qr_generated"] is False

    app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": False}
    items = client.get("/api/v1/vehicles?page=1&page_size=50",
                       headers=hdr).get_json()["items"]
    assert all("qr_generated" not in i for i in items)
