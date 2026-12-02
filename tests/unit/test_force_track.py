"""Emergency Force-Track (optional module FMS_FORCE_TRACK_ENABLED),
mobile device registration, and the FCM client.

The scope rule under test is the Rescue Map's: an officer reaches only
vehicles in their org scope (404 otherwise), the order is addressed to
the vehicle's CURRENT assignee, and only that person's phone may read
or report on it. A second vehicle in the same branch, held by someone
else, is always present -- the leak the rules exist to prevent.
"""
import json
import uuid
from datetime import timedelta

import pytest

from app.core.push.fcm import FcmClient, HttpResponse, PushResult
from app.core.security.password import hash_password
from app.extensions import db
from app.modules.force_track.models import (
    ForceTrackConsent, ForceTrackEvent, ForceTrackRequest)
from app.modules.force_track.service import ForceTrackService, utcnow
from app.modules.master_data.driver.models import Driver
from app.modules.master_data.driver.service import DriverService
from app.modules.master_data.org.models import Branch
from app.modules.master_data.reference.models import VehicleType
from app.modules.master_data.vehicle.assignment_service import (
    VehicleAssignmentService)
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.mobile_device.models import MobileDevice
from app.modules.system_admin.models import (
    InAppNotification, NotificationRule, SystemParameter)
from app.modules.user_management.models import Permission, Role, User
from app.modules.vehicle_location.models import VehicleTrackingSession


# ── fixtures ────────────────────────────────────────────────────────────────

def _perm(code):
    p = Permission.query.filter_by(code=code).first()
    if p is None:
        module, action = code.split(".")
        p = Permission(code=code, module=module, action=action)
        db.session.add(p)
        db.session.flush()
    return p


def _user(username, codes, branch_id=None):
    role = Role(name=f"r-{username}", description="r")
    db.session.add(role)
    db.session.flush()
    for c in codes:
        role.permissions.append(_perm(c))
    u = User(username=username, email=f"{username}@example.com",
             password_hash=hash_password("secret123"), is_active=True,
             branch_id=branch_id, mobile_access=True)
    u.roles.append(role)
    db.session.add(u)
    db.session.commit()
    return u


def _branch_scope(user, branch):
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)
    UserOrgScopeService().assign(user.id, scope_type="BRANCH",
                                 branch_id=branch.id)
    db.session.commit()


DRIVER = ["vehiclelocation.create"]
OFFICER = ["forcetrack.view", "forcetrack.create", "forcetrack.update",
           "vehiclelocation.view"]


class FakeFcm:
    """Stands in for FcmClient (app.config["FMS_FCM_CLIENT"])."""

    def __init__(self):
        self.sent = []
        self.results = {}

    def send(self, token, *, data, ttl_seconds=3600, collapse_key=None,
             apns_alert=None):
        self.sent.append({"token": token, "data": dict(data),
                          "ttl": ttl_seconds, "collapse_key": collapse_key,
                          "apns_alert": apns_alert})
        return self.results.get(token, PushResult(ok=True, message_id="m1"))


@pytest.fixture()
def fcm(app):
    fake = FakeFcm()
    app.config["FMS_FCM_CLIENT"] = fake
    yield fake
    app.config.pop("FMS_FCM_CLIENT", None)


@pytest.fixture()
def env(app):
    carmona = Branch(code="CAR", name="Carmona")
    cebu = Branch(code="CEB", name="Cebu")
    vt = VehicleType(code="LT", name="Light", category="LIGHT")
    db.session.add_all([carmona, cebu, vt])
    db.session.commit()

    juan_u = _user("juan", DRIVER, carmona.id)
    maria_u = _user("maria", DRIVER, carmona.id)
    officer = _user("officer", OFFICER, carmona.id)
    _branch_scope(officer, carmona)
    viewer = _user("viewer", ["forcetrack.view"], carmona.id)
    _branch_scope(viewer, carmona)
    issuer = _user("issuer", ["forcetrack.create", "forcetrack.view"],
                   carmona.id)
    _branch_scope(issuer, carmona)

    juan = Driver(person_id="PID-1", employee_number="EMP-001",
                  first_name="Juan", last_name="Cruz",
                  assignee_type="DRIVER", branch_id=carmona.id)
    maria = Driver(person_id="PID-2", employee_number="EMP-002",
                   first_name="Maria", last_name="Santos",
                   assignee_type="DRIVER", branch_id=carmona.id)
    db.session.add_all([juan, maria])
    db.session.commit()
    DriverService().link_user(juan.id, juan_u.id)
    DriverService().link_user(maria.id, maria_u.id)

    svc = VehicleService()
    mine = svc.create(vehicle_type_id=vt.id, brand="Mitsubishi",
                      model="Triton", year=2026, branch_id=carmona.id,
                      conduction_number="A-001", plate_number="AAK-3766")
    theirs = svc.create(vehicle_type_id=vt.id, brand="Isuzu", model="DMax",
                        year=2023, branch_id=carmona.id,
                        conduction_number="A-002", plate_number="KBH-412")
    idle = svc.create(vehicle_type_id=vt.id, brand="Toyota", model="Vios",
                      year=2022, branch_id=carmona.id,
                      conduction_number="A-004", plate_number="IDL-001")
    far = svc.create(vehicle_type_id=vt.id, brand="Toyota", model="Hilux",
                     year=2024, branch_id=cebu.id,
                     conduction_number="A-003", plate_number="CEB-900")
    db.session.commit()
    assign = VehicleAssignmentService()
    assign.assign(mine.id, juan.id, source="MANUAL")
    assign.assign(theirs.id, maria.id, source="MANUAL")
    return {"juan": juan_u, "maria": maria_u, "officer": officer,
            "viewer": viewer, "issuer": issuer, "mine": mine,
            "theirs": theirs, "idle": idle, "far": far}


def _hdr(client, username, native=True):
    body = {"username": username, "password": "secret123"}
    if native:
        body["client"] = "native"
    r = client.post("/api/v1/auth/token", json=body)
    tok = json.loads(r.get_data(as_text=True))["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def _body(r):
    return json.loads(r.get_data(as_text=True))


def _register(client, hdr, device_id, token="tok-juan", **extra):
    payload = {"device_id": device_id, "platform": "ANDROID",
               "push_token": token, "location_permission": "WHILE_IN_USE",
               "notifications_allowed": True, "background_session": True,
               "app_version": "1.5.0+9"}
    payload.update(extra)
    return client.post("/api/v1/devices/register", json=payload,
                       headers=hdr)


def _issue(client, hdr, vehicle, **extra):
    payload = {"vehicle_id": vehicle.id, "reason_code": "ACCIDENT",
               "reason_text": "Driver reported a collision on SLEX, "
                              "not answering calls.",
               "duration_minutes": 60}
    payload.update(extra)
    return client.post("/api/v1/force-track", json=payload, headers=hdr)


# ── FCM client ──────────────────────────────────────────────────────────────

def _service_account():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    return {"project_id": "fms-test", "client_email": "fcm@fms-test.iam",
            "private_key": pem, "private_key_id": "k1",
            "token_uri": "https://oauth2.example/token"}, key


class Transport:
    def __init__(self, send_statuses=(200,)):
        self.calls = []
        self._send = list(send_statuses)
        self.tokens_issued = 0

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if url.endswith("/token"):
            self.tokens_issued += 1
            return HttpResponse(200, json.dumps({
                "access_token": f"ya29.{self.tokens_issued}",
                "expires_in": 3600}).encode())
        status = self._send.pop(0) if self._send else 200
        if status == 200:
            return HttpResponse(200, b'{"name": "projects/x/messages/1"}')
        if status == 404:
            return HttpResponse(404, json.dumps({"error": {
                "status": "NOT_FOUND", "message": "Requested entity was "
                "not found.", "details": [{"errorCode": "UNREGISTERED"}]}}
            ).encode())
        return HttpResponse(status, b'{"error": {"message": "x"}}')


def test_fcm_signs_a_service_account_jwt_and_sends_a_high_priority_data_message():
    import jwt
    sa, key = _service_account()
    t = Transport()
    client = FcmClient(sa, transport=t, clock=lambda: 1_800_000_000)
    result = client.send("device-token", data={"action": "force_track",
                                               "interval": 10},
                         ttl_seconds=3600, collapse_key="force_track_1",
                         apns_alert={"title": "T", "body": "B"})
    assert result.ok and result.message_id
    token_call, send_call = t.calls
    assertion = dict(
        p.split("=", 1) for p in token_call[3].decode().split("&"))["assertion"]
    claims = jwt.decode(assertion, key.public_key(), algorithms=["RS256"],
                        audience="https://oauth2.example/token",
                        options={"verify_exp": False, "verify_iat": False})
    assert claims["iss"] == "fcm@fms-test.iam"
    assert "firebase.messaging" in claims["scope"]
    assert send_call[1].endswith("/projects/fms-test/messages:send")
    assert send_call[2]["Authorization"] == "Bearer ya29.1"
    msg = json.loads(send_call[3])["message"]
    assert msg["token"] == "device-token"
    assert msg["data"] == {"action": "force_track", "interval": "10"}
    assert msg["android"] == {"priority": "HIGH", "ttl": "3600s",
                              "collapse_key": "force_track_1"}
    assert msg["apns"]["payload"]["aps"]["alert"] == {"title": "T",
                                                      "body": "B"}

    client.send("device-token", data={"a": "b"})
    assert t.tokens_issued == 1  # the OAuth token is reused


def test_fcm_reports_a_dead_token_and_retries_once_on_401():
    sa, _ = _service_account()
    dead = Transport(send_statuses=(404,))
    r = FcmClient(sa, transport=dead).send("gone", data={})
    assert not r.ok and r.invalid_token

    stale = Transport(send_statuses=(401, 200))
    r = FcmClient(sa, transport=stale).send("tok", data={})
    assert r.ok and stale.tokens_issued == 2

    busy = Transport(send_statuses=(503,))
    r = FcmClient(sa, transport=busy).send("tok", data={})
    assert not r.ok and not r.invalid_token and "503" in r.error


# ── device registration ─────────────────────────────────────────────────────

def test_register_binds_the_device_to_the_caller_and_never_returns_the_token(
        app, client, env):
    juan = _hdr(client, "juan")
    r = _register(client, juan, "dev-1", location_permission="ALWAYS")
    assert r.status_code == 200
    device = _body(r)["device"]
    assert "push_token" not in json.dumps(device)
    assert device["push_ready"] and device["can_start_unattended"]
    row = MobileDevice.query.filter_by(device_id="dev-1").one()
    assert row.user_id == env["juan"].id and row.push_token == "tok-juan"

    # The same phone signed in as Maria now wakes up for Maria only.
    _register(client, _hdr(client, "maria"), "dev-1", token="tok-juan")
    db.session.refresh(row)
    assert row.user_id == env["maria"].id

    # A token re-registered by another installation leaves the old one.
    _register(client, juan, "dev-2", token="tok-juan")
    db.session.refresh(row)
    assert row.push_token is None

    assert _register(client, juan, "").status_code == 400


def test_unregister_on_sign_out_clears_the_binding(app, client, env):
    juan = _hdr(client, "juan")
    _register(client, juan, "dev-1")
    # Someone else cannot unregister Juan's phone.
    r = client.post("/api/v1/devices/unregister", json={"device_id": "dev-1"},
                    headers=_hdr(client, "maria"))
    assert _body(r)["unregistered"] is False
    r = client.post("/api/v1/devices/unregister", json={"device_id": "dev-1"},
                    headers=juan)
    assert _body(r)["unregistered"] is True
    row = MobileDevice.query.filter_by(device_id="dev-1").one()
    assert row.user_id is None and row.push_token is None


# ── issuing ─────────────────────────────────────────────────────────────────

def test_officer_issues_an_order_and_the_drivers_phone_gets_a_wake_up(
        app, client, env, fcm):
    db.session.add(NotificationRule(event_code="force_track_requested",
                                    channel="IN_APP",
                                    recipient_type="SUBMITTER"))
    db.session.commit()
    _register(client, _hdr(client, "juan"), "dev-juan")
    _register(client, _hdr(client, "maria"), "dev-maria", token="tok-maria")

    r = _issue(client, _hdr(client, "officer"), env["mine"],
               client_uuid=str(uuid.uuid4()),
               driver_user_id=env["juan"].id)
    assert r.status_code == 201, r.get_data(as_text=True)
    order = _body(r)["request"]
    assert order["document_number"].startswith("FTR-")
    assert order["status"] == "ACTIVE"
    assert order["delivery_state"] == "PUSH_SENT"
    assert order["interval_seconds"] == 10
    assert 3590 <= order["remaining_seconds"] <= 3600
    assert [e["event"] for e in order["events"]] == ["REQUESTED", "PUSH_SENT"]

    # Only Juan's phone was woken, with the documented payload.
    assert [s["token"] for s in fcm.sent] == ["tok-juan"]
    data = fcm.sent[0]["data"]
    assert data["action"] == "force_track"
    assert data["request_id"] == str(order["id"])
    assert data["interval"] == "10"
    assert 3590 <= int(data["duration"]) <= 3600
    assert fcm.sent[0]["apns_alert"]["title"]
    # ...and his bell has it too (a second route to the phone).
    note = InAppNotification.query.filter_by(user_id=env["juan"].id).one()
    assert note.reference_table == "force_track_requests"
    assert note.reference_id == order["id"]


def test_no_registered_phone_or_no_push_config_keeps_the_order_waiting(
        app, client, env):
    officer = _hdr(client, "officer")
    r = _issue(client, officer, env["mine"])
    assert r.status_code == 201
    assert _body(r)["request"]["delivery_state"] == "NO_DEVICE"

    _register(client, _hdr(client, "maria"), "dev-maria", token="tok-maria")
    r = _issue(client, officer, env["theirs"])
    order = _body(r)["request"]
    # No FMS_FCM_CLIENT / service-account file on this server.
    assert order["delivery_state"] == "PUSH_FAILED"
    assert "not configured" in order["events"][-1]["detail"]
    assert order["status"] == "ACTIVE"


def test_scope_and_permission(app, client, env, fcm):
    officer = _hdr(client, "officer")
    # Another branch: not found, never forbidden.
    assert _issue(client, officer, env["far"]).status_code == 404
    # No forcetrack.create.
    assert _issue(client, _hdr(client, "viewer"), env["mine"]).status_code \
        == 403
    # A driver cannot order tracking of anyone, themselves included.
    assert _issue(client, _hdr(client, "juan"), env["mine"]).status_code \
        == 403


def test_validation(app, client, env, fcm):
    officer = _hdr(client, "officer")
    r = _issue(client, officer, env["mine"], reason_text="crash")
    assert r.status_code == 400 and _body(r)["error"] == "validation"
    r = _issue(client, officer, env["mine"], reason_code="BORED")
    assert r.status_code == 400
    r = _issue(client, officer, env["mine"], duration_minutes=241)
    assert r.status_code == 400
    r = _issue(client, officer, env["mine"], duration_minutes=4)
    assert r.status_code == 400
    r = _issue(client, officer, env["idle"])
    assert _body(r)["error"] == "no_assignee"
    r = _issue(client, officer, env["mine"],
               driver_user_id=env["maria"].id)
    assert _body(r)["error"] == "assignee_changed"


def test_one_active_order_per_vehicle_and_idempotent_retries(
        app, client, env, fcm):
    officer = _hdr(client, "officer")
    key = str(uuid.uuid4())
    first = _issue(client, officer, env["mine"], client_uuid=key)
    again = _issue(client, officer, env["mine"], client_uuid=key)
    assert again.status_code == 200
    assert _body(again)["request"]["id"] == _body(first)["request"]["id"]
    other = _issue(client, officer, env["mine"])
    assert other.status_code == 409
    assert _body(other)["error"] == "already_active"
    assert ForceTrackRequest.query.count() == 1


# ── the driver's phone ──────────────────────────────────────────────────────

def test_only_the_target_sees_and_reports_on_the_order(app, client, env, fcm):
    db.session.add(NotificationRule(event_code="force_track_started",
                                    channel="IN_APP",
                                    recipient_type="SUBMITTER"))
    db.session.commit()
    order = _body(_issue(client, _hdr(client, "officer"),
                         env["mine"]))["request"]
    juan, maria = _hdr(client, "juan"), _hdr(client, "maria")

    mine = _body(client.get("/api/v1/my/force-track/active", headers=juan))
    assert [o["id"] for o in mine["items"]] == [order["id"]]
    assert mine["items"][0]["reason_text"].startswith("Driver reported")
    assert _body(client.get("/api/v1/my/force-track/active",
                            headers=maria))["items"] == []

    url = f"/api/v1/my/force-track/{order['id']}/events"
    assert client.post(url, json={"event": "STARTED"},
                       headers=maria).status_code == 404

    session_uuid = str(uuid.uuid4())
    for _ in range(2):  # a retried report is recorded once
        r = client.post(url, json={"event": "STARTED", "device_id": "dev-j",
                                   "session_uuid": session_uuid,
                                   "occurred_at": "2026-12-02T02:00:00Z"},
                        headers=juan)
        assert r.status_code == 200
    req = db.session.get(ForceTrackRequest, order["id"])
    assert req.delivery_state == "TRACKING"
    assert req.tracking_session_uuid == session_uuid
    assert ForceTrackEvent.query.filter_by(request_id=req.id,
                                           event="STARTED").count() == 1
    # The officer's bell says it started.
    assert InAppNotification.query.filter_by(
        user_id=env["officer"].id, event_code="force_track_started").count() \
        == 1

    assert client.post(url, json={"event": "DANCE"},
                       headers=juan).status_code == 400


def test_forced_session_ends_with_its_own_stop_reason(app, client, env):
    juan = _hdr(client, "juan")
    session = str(uuid.uuid4())
    vid = env["mine"].id
    client.post(f"/api/v1/my/vehicles/{vid}/tracking/start",
                json={"client_uuid": session}, headers=juan)
    r = client.post(f"/api/v1/my/vehicles/{vid}/tracking/stop",
                    json={"client_uuid": session,
                          "reason": "FORCE_TRACK_ENDED"}, headers=juan)
    assert r.status_code == 200
    row = VehicleTrackingSession.query.filter_by(client_uuid=session).one()
    assert row.stop_reason == "FORCE_TRACK_ENDED"


# ── cancel / expiry ─────────────────────────────────────────────────────────

def test_cancel_ends_the_order_and_tells_the_phone(app, client, env, fcm):
    _register(client, _hdr(client, "juan"), "dev-juan")
    officer = _hdr(client, "officer")
    order = _body(_issue(client, officer, env["mine"]))["request"]
    url = f"/api/v1/force-track/{order['id']}/cancel"

    # forcetrack.create alone may not cancel.
    assert client.post(url, json={}, headers=_hdr(client, "issuer")) \
        .status_code == 403

    r = client.post(url, json={"reason": "Driver called in, safe."},
                    headers=officer)
    assert r.status_code == 200
    assert _body(r)["request"]["status"] == "CANCELLED"
    assert fcm.sent[-1]["data"]["action"] == "force_track_cancel"
    assert _body(client.get("/api/v1/my/force-track/active",
                            headers=_hdr(client, "juan")))["items"] == []
    assert client.post(url, json={}, headers=officer).status_code == 409


def test_an_order_expires_by_itself(app, client, env, fcm):
    order = _body(_issue(client, _hdr(client, "officer"),
                         env["mine"]))["request"]
    req = db.session.get(ForceTrackRequest, order["id"])
    req.ends_at = utcnow() - timedelta(seconds=1)
    db.session.commit()

    assert _body(client.get("/api/v1/my/force-track/active",
                            headers=_hdr(client, "juan")))["items"] == []
    db.session.refresh(req)
    assert req.status == "EXPIRED" and req.ended_at == req.ends_at
    assert ForceTrackEvent.query.filter_by(request_id=req.id,
                                           event="EXPIRED").count() == 1
    # A new order for the vehicle is possible again.
    assert _issue(client, _hdr(client, "officer"),
                  env["mine"]).status_code == 201


def test_resend_reaches_a_phone_registered_after_the_order(
        app, client, env, fcm):
    officer = _hdr(client, "officer")
    order = _body(_issue(client, officer, env["mine"]))["request"]
    assert order["delivery_state"] == "NO_DEVICE"
    _register(client, _hdr(client, "juan"), "dev-juan")
    r = client.post(f"/api/v1/force-track/{order['id']}/resend",
                    headers=officer)
    assert _body(r)["push"] == {"devices": 1, "sent": 1, "failed": 0}
    assert _body(r)["request"]["delivery_state"] == "PUSH_SENT"


def test_a_dead_token_is_marked_and_not_used_again(app, client, env, fcm):
    _register(client, _hdr(client, "juan"), "dev-juan")
    fcm.results["tok-juan"] = PushResult(ok=False, invalid_token=True,
                                         error="FCM HTTP 404: UNREGISTERED")
    officer = _hdr(client, "officer")
    order = _body(_issue(client, officer, env["mine"]))["request"]
    assert order["delivery_state"] == "PUSH_FAILED"
    device = MobileDevice.query.filter_by(device_id="dev-juan").one()
    assert device.token_invalid_at is not None
    r = client.post(f"/api/v1/force-track/{order['id']}/resend",
                    headers=officer)
    assert _body(r)["push"]["devices"] == 0


# ── listing, detail, settings, consent, module switch ───────────────────────

def test_list_and_detail_follow_org_scope(app, client, env, fcm):
    _register(client, _hdr(client, "juan"), "dev-juan")
    order = _body(_issue(client, _hdr(client, "officer"),
                         env["mine"]))["request"]
    viewer = _hdr(client, "viewer")
    items = _body(client.get("/api/v1/force-track?status=ACTIVE",
                             headers=viewer))["items"]
    assert [i["id"] for i in items] == [order["id"]]
    detail = _body(client.get(f"/api/v1/force-track/{order['id']}",
                              headers=viewer))["request"]
    assert detail["devices"][0]["device_id"] == "dev-juan"
    assert "tok-juan" not in json.dumps(detail)

    outsider = _user("outsider", ["forcetrack.view"])
    cebu = Branch.query.filter_by(code="CEB").one()
    _branch_scope(outsider, cebu)
    far = _hdr(client, "outsider")
    assert _body(client.get("/api/v1/force-track", headers=far))["items"] \
        == []
    assert client.get(f"/api/v1/force-track/{order['id']}",
                      headers=far).status_code == 404


def test_settings_clamp_the_interval(app, client, env):
    db.session.add(SystemParameter(code="FORCE_TRACK_INTERVAL_SECONDS",
                                   value="2", data_type="INTEGER",
                                   group_name="FORCE_TRACK"))
    db.session.commit()
    s = _body(client.get("/api/v1/force-track/settings",
                         headers=_hdr(client, "officer")))
    assert s["interval_seconds"] == 5
    assert s["can_create"] and s["can_cancel"]
    assert {r["code"] for r in s["reasons"]} >= {"ACCIDENT", "NO_RESPONSE"}


def test_consent_is_recorded_on_the_server_per_wording(app, client, env):
    juan = _hdr(client, "juan")
    s = _body(client.get("/api/v1/force-track/settings", headers=juan))
    assert s["consented"] is False and not s["can_create"]
    r = client.post("/api/v1/force-track/consent",
                    json={"notice_hash": "stale"}, headers=juan)
    assert r.status_code == 409 and _body(r)["error"] == "notice_changed"
    r = client.post("/api/v1/force-track/consent",
                    json={"notice_hash": s["notice_hash"],
                          "device_id": "dev-juan"}, headers=juan)
    assert r.status_code == 200
    row = ForceTrackConsent.query.filter_by(user_id=env["juan"].id).one()
    assert row.notice_text == s["notice_text"]
    assert _body(client.get("/api/v1/force-track/settings",
                            headers=juan))["consented"] is True


def test_module_switched_off_hides_force_track_but_not_device_registration(
        app, client, env):
    app.config["FMS_FEATURES"] = {**app.config["FMS_FEATURES"],
                                  "force_track": False}
    officer = _hdr(client, "officer")
    r = _issue(client, officer, env["mine"])
    assert r.status_code == 404 and _body(r)["code"] == "FEATURE_DISABLED"
    assert client.get("/api/v1/my/force-track/active",
                      headers=_hdr(client, "juan")).status_code == 404
    assert _register(client, _hdr(client, "juan"), "dev-1").status_code \
        == 200
    me = _body(client.get("/api/v1/me", headers=officer))
    assert me["features"]["force_track"] is False
