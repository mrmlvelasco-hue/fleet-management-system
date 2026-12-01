"""Accident & Incident Management (optional: FMS_INCIDENT_MODULE_ENABLED).

Field users report; fleet staff investigate and resolve. Status
tracking, not an approval document:

    SUBMITTED -> UNDER_INVESTIGATION -> ACTION_REQUIRED <-> ...
              -> RESOLVED -> CLOSED          (and CANCELLED)

Visibility follows the VEHICLE, exactly as the Vehicles list does
(VehicleService.apply_user_scope), plus the reporter always sees their
own report. Nothing is ever deleted: cancelling is a status, and
switching the module off only hides it.
"""
import io
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.incident.models import Incident, IncidentStatusHistory
from app.modules.master_data.driver.models import Driver
from app.modules.master_data.vehicle.assignment_models import VehicleAssignment
from app.modules.master_data.vehicle.models import Vehicle
from app.modules.system_admin.models import InAppNotification, NotificationRule
from app.modules.user_management.models import (
    Permission, Role, User, UserOrgScope)

PW = "secret123"


@pytest.fixture()
def env(db, app):
    sync_permissions()
    from app.modules.master_data.org.models import Branch
    from app.modules.master_data.reference.models import VehicleType
    vt = VehicleType(code="INV", name="Van", category="LIGHT")
    east = Branch(name="East", code="IE")
    hq = Branch(name="Head Office", code="IH")
    db.session.add_all([vt, east, hq])
    db.session.flush()

    def vehicle(plate, branch):
        v = Vehicle(plate_number=plate, brand="Toyota", model="Hiace",
                    vehicle_type_id=vt.id, year=2022, branch_id=branch.id,
                    is_active=True, status="ACTIVE")
        db.session.add(v)
        return v

    east_van, hq_van = vehicle("ABC1234", east), vehicle("GHI9012", hq)
    db.session.flush()

    roles = {}

    def user(name, codes, branch_scope=None):
        role = Role(name=f"r-{name}")
        role.permissions = Permission.query.filter(
            Permission.code.in_(codes)).all()
        roles[name] = role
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

    officer = user("officer", ["incident.view", "incident.update",
                               "incident.delete", "maintenanceorder.view",
                               "vehicle.view"])
    user("eastview", ["incident.view", "vehicle.view"], branch_scope=east)
    driver_user = user("driver", ["incident.create"])
    user("otherdriver", ["incident.create"])
    user("nobody", ["vehicle.view"])
    driver = Driver(first_name="Juan", last_name="Dela Cruz",
                    employee_number="EMP-INC1", user_id=driver_user.id,
                    branch_id=east.id, is_active=True)
    db.session.add(driver)
    db.session.flush()
    db.session.add(VehicleAssignment(vehicle_id=east_van.id,
                                     driver_id=driver.id, assigned_to=None,
                                     source="ATD"))
    db.session.commit()
    return {"east_van": east_van, "hq_van": hq_van, "officer": officer,
            "driver": driver, "driver_user": driver_user, "roles": roles}


def _hdr(client, username):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": PW})
    return {"Authorization": f"Bearer {r.get_json()['access_token']}"}


def _native_hdr(client, username):
    """Like _hdr, but logs in as the field app does (client: native),
    so the resulting access token carries the claim
    incidents_list()'s MOBILE_INCIDENT_HISTORY_DAYS narrowing checks.
    Requires the user to have mobile_access=True (the channel gate)."""
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": PW,
                          "client": "native"})
    assert r.status_code == 200, r.get_json()
    return {"Authorization": f"Bearer {r.get_json()['access_token']}"}


def _when(minutes_ago=30):
    return (datetime.now(timezone.utc)
            - timedelta(minutes=minutes_ago)).isoformat()


def _report(client, env, who="driver", vehicle="east_van", **extra):
    body = {"vehicle_id": env[vehicle].id, "incident_type": "ACCIDENT",
            "occurred_at": _when(),
            "description": "Minor collision in the parking area.",
            "latitude": 14.5995, "longitude": 120.9842,
            "location_text": "Makati City"}
    body.update(extra)
    return client.post("/api/v1/incidents", headers=_hdr(client, who),
                       json=body)


def _status(client, who, iid, status, **extra):
    return client.post(f"/api/v1/incidents/{iid}/status",
                       headers=_hdr(client, who),
                       json={"status": status, **extra})


# ── Reporting ───────────────────────────────────────────────────────

def test_a_driver_reports_an_incident_on_their_vehicle(client, env):
    r = _report(client, env)
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert body["document_number"].startswith("INC-")
    assert body["status"] == "SUBMITTED"
    assert body["vehicle"]["plate_number"] == "ABC1234"
    # Defaults to the reporter's own assignee record.
    assert body["driver"]["id"] == env["driver"].id
    assert body["latitude"] == pytest.approx(14.5995)
    inc = Incident.query.get(body["id"])
    assert inc.branch_id == env["east_van"].branch_id
    hist = IncidentStatusHistory.query.filter_by(incident_id=inc.id).all()
    assert [(h.from_status, h.to_status) for h in hist] == [(None, "SUBMITTED")]


def test_a_driver_cannot_report_on_a_vehicle_they_dont_hold(client, env):
    r = _report(client, env, vehicle="hq_van")
    assert r.status_code == 404
    assert Incident.query.count() == 0


def test_resending_the_same_offline_report_does_not_duplicate(client, env):
    first = _report(client, env, client_uuid="7f1c2a1e-0000-4000-8000-000000000001")
    again = _report(client, env, client_uuid="7f1c2a1e-0000-4000-8000-000000000001")
    assert first.status_code == 201
    assert again.status_code == 200
    assert again.get_json()["id"] == first.get_json()["id"]
    assert Incident.query.count() == 1


def test_someone_elses_client_uuid_is_not_returned(client, env):
    uuid = "7f1c2a1e-0000-4000-8000-000000000002"
    _report(client, env, client_uuid=uuid)
    r = _report(client, env, who="officer", client_uuid=uuid)
    # The officer lacks incident.create, so this is refused outright --
    # and nobody can fish out another person's report by its uuid.
    assert r.status_code == 403


@pytest.mark.parametrize("bad", [
    {"incident_type": "EXPLOSION"},
    {"description": "   "},
    {"occurred_at": "yesterday"},
    {"occurred_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()},
    {"latitude": 91, "longitude": 10},
    {"latitude": 14.5, "longitude": None},
    {"vehicle_id": None},
])
def test_report_validation(client, env, bad):
    r = _report(client, env, **bad)
    assert r.status_code == 400, (bad, r.get_json())


def test_location_is_optional(client, env):
    r = _report(client, env, latitude=None, longitude=None, location_text=None)
    assert r.status_code == 201
    assert r.get_json()["latitude"] is None


# ── Visibility ──────────────────────────────────────────────────────

def test_lists_follow_vehicle_scope_and_own_reports(client, env, db):
    east = _report(client, env).get_json()["id"]
    hq = Incident(vehicle_id=env["hq_van"].id, incident_type="BREAKDOWN",
                  occurred_at=datetime.now(timezone.utc), description="x",
                  status="SUBMITTED", reported_by=env["officer"].id,
                  branch_id=env["hq_van"].branch_id)
    db.session.add(hq)
    db.session.commit()

    def ids(who):
        r = client.get("/api/v1/incidents", headers=_hdr(client, who))
        assert r.status_code == 200, r.get_json()
        return sorted(i["id"] for i in r.get_json()["items"])

    assert ids("officer") == sorted([east, hq.id])
    assert ids("eastview") == [east]
    assert ids("driver") == [east]           # their own
    assert ids("otherdriver") == []


def test_restrict_to_assigned_vehicles_narrows_incident_view_below_branch_scope(
        client, env, db):
    """A field account can hold incident.view (e.g. to track its own
    vehicle's case) without that meaning "see every incident in the
    branch" -- that is exactly what the per-user
    restrict_to_assigned_vehicles flag (the "Only vehicles assigned to
    this person" checkbox in User Maintenance) is for. It is NOT a
    separate incident-module rule: IncidentService.visible_query()
    already asks VehicleService.apply_user_scope() the same question
    Vehicles/ATD/etc. ask, so switching the flag on for this user is
    enough -- no code change needed, only confirming it actually
    narrows below branch scope as documented. Admin/Fleet Supervisor
    accounts are untouched because they simply don't have the flag.
    """
    from app.modules.master_data.driver.models import Driver
    east = env["east_van"].branch_id
    # A second East-branch vehicle, NOT assigned to the restricted user
    # below -- without the flag, branch scope alone would show its
    # incident too.
    other_east_van = Vehicle(plate_number="EAST-999", brand="Isuzu",
                             model="Elf", vehicle_type_id=env["east_van"]
                             .vehicle_type_id, year=2021, branch_id=east,
                             is_active=True, status="ACTIVE")
    db.session.add(other_east_van)
    db.session.flush()

    role = Role(name="r-fieldviewer")
    role.permissions = Permission.query.filter(
        Permission.code.in_(["incident.view", "incident.create"])).all()
    fieldviewer = User(username="fieldviewer", email="fv@e.com",
                       is_active=True, password_hash=hash_password(PW),
                       restrict_to_assigned_vehicles=True)
    fieldviewer.roles = [role]
    db.session.add_all([role, fieldviewer])
    db.session.flush()
    db.session.add(UserOrgScope(user_id=fieldviewer.id, scope_type="BRANCH",
                                branch_id=east, is_active=True))
    driver = Driver(first_name="Ana", last_name="Reyes",
                    employee_number="EMP-INC2", user_id=fieldviewer.id,
                    branch_id=east, is_active=True)
    db.session.add(driver)
    db.session.flush()
    db.session.add(VehicleAssignment(vehicle_id=env["east_van"].id,
                                     driver_id=driver.id, assigned_to=None,
                                     source="ATD"))
    mine = Incident(vehicle_id=env["east_van"].id, incident_type="BREAKDOWN",
                    occurred_at=datetime.now(timezone.utc), description="x",
                    status="SUBMITTED", reported_by=env["officer"].id,
                    branch_id=east)
    other = Incident(vehicle_id=other_east_van.id, incident_type="BREAKDOWN",
                     occurred_at=datetime.now(timezone.utc), description="y",
                     status="SUBMITTED", reported_by=env["officer"].id,
                     branch_id=east)
    db.session.add_all([mine, other])
    db.session.commit()

    r = client.get("/api/v1/incidents",
                   headers=_hdr(client, "fieldviewer"))
    assert r.status_code == 200, r.get_json()
    ids = sorted(i["id"] for i in r.get_json()["items"])
    # Same branch, same incident.view permission as "eastview" above --
    # the ONLY difference is this flag, and it must cut `other` out.
    assert ids == [mine.id], (
        "restrict_to_assigned_vehicles did not narrow the incident list "
        "to this user's assigned vehicle -- branch scope alone leaked "
        "through")

    # Officer (no restriction) still sees both East incidents plus the
    # HQ one from the earlier part of this suite's env, proving the
    # flag only narrows THIS user, not the module.
    r2 = client.get("/api/v1/incidents", headers=_hdr(client, "officer"))
    officer_ids = {i["id"] for i in r2.get_json()["items"]}
    assert {mine.id, other.id} <= officer_ids


def test_detail_out_of_scope_is_not_found(client, env, db):
    hq = Incident(vehicle_id=env["hq_van"].id, incident_type="BREAKDOWN",
                  occurred_at=datetime.now(timezone.utc), description="x",
                  status="SUBMITTED", reported_by=env["officer"].id)
    db.session.add(hq)
    db.session.commit()
    assert client.get(f"/api/v1/incidents/{hq.id}",
                      headers=_hdr(client, "eastview")).status_code == 404
    assert client.get(f"/api/v1/incidents/{hq.id}",
                      headers=_hdr(client, "officer")).status_code == 200


def test_no_incident_permission_at_all_is_forbidden(client, env):
    assert client.get("/api/v1/incidents",
                      headers=_hdr(client, "nobody")).status_code == 403


def test_native_mobile_sees_only_recent_incidents_web_sees_everything(
        client, env, db):
    """The field app's Incidents list is capped to
    MOBILE_INCIDENT_HISTORY_DAYS (default 30) so a phone isn't paging
    through years of history; FMS Web -- never a "client": "native"
    token -- always sees the full list regardless. This is a UX limit
    on the mobile channel, layered on top of (not instead of) the
    vehicle-scope/own-report visibility rule already proven above.
    """
    env["officer"].mobile_access = True
    db.session.commit()
    recent = Incident(vehicle_id=env["east_van"].id, incident_type="BREAKDOWN",
                      occurred_at=datetime.now(timezone.utc) - timedelta(days=2),
                      description="recent", status="SUBMITTED",
                      reported_by=env["officer"].id,
                      branch_id=env["east_van"].branch_id)
    old = Incident(vehicle_id=env["east_van"].id, incident_type="BREAKDOWN",
                   occurred_at=datetime.now(timezone.utc) - timedelta(days=45),
                   description="old", status="SUBMITTED",
                   reported_by=env["officer"].id,
                   branch_id=env["east_van"].branch_id)
    db.session.add_all([recent, old])
    db.session.commit()

    native_ids = {i["id"] for i in client.get(
        "/api/v1/incidents",
        headers=_native_hdr(client, "officer")).get_json()["items"]}
    assert native_ids == {recent.id}, (
        "native (mobile) caller should only see incidents within "
        "MOBILE_INCIDENT_HISTORY_DAYS, not the full history")

    web_ids = {i["id"] for i in client.get(
        "/api/v1/incidents",
        headers=_hdr(client, "officer")).get_json()["items"]}
    assert old.id in web_ids and recent.id in web_ids, (
        "FMS Web must never be narrowed by the mobile-only history "
        "window")


def test_mobile_incident_history_days_is_configurable(client, env, db):
    """Lowering the System Parameter narrows the native window further
    -- proves the limit is actually read from configuration each
    request, not a hardcoded 30."""
    from app.modules.system_admin.models import SystemParameter
    from app.modules.system_admin.services.system_parameter_service import (
        SystemParameterService)
    env["officer"].mobile_access = True
    # Tests don't run `flask seed all`, so the row doesn't exist yet --
    # .set() only updates an existing parameter, it never creates one.
    db.session.add(SystemParameter(code="MOBILE_INCIDENT_HISTORY_DAYS",
                                   value="30", data_type="INTEGER",
                                   group_name="MOBILE", is_active=True))
    db.session.commit()
    almost_old = Incident(vehicle_id=env["east_van"].id,
                          incident_type="BREAKDOWN",
                          occurred_at=datetime.now(timezone.utc)
                          - timedelta(days=10),
                          description="within 30, not within 5",
                          status="SUBMITTED", reported_by=env["officer"].id,
                          branch_id=env["east_van"].branch_id)
    db.session.add(almost_old)
    db.session.commit()

    before = {i["id"] for i in client.get(
        "/api/v1/incidents",
        headers=_native_hdr(client, "officer")).get_json()["items"]}
    assert almost_old.id in before

    # 7 is the helper's own defensive floor (below it, a likely typo
    # falls back to the 30-day default) -- 9 stays above that floor
    # while still excluding the 10-day-old incident.
    SystemParameterService().set("MOBILE_INCIDENT_HISTORY_DAYS", "9")
    db.session.commit()
    # mobile_incident_history_days() caches on flask.g, which this
    # test's `app` fixture keeps alive for the whole test (one shared
    # app_context across both client.get() calls, unlike a real
    # per-request deployment) -- clear it so the second call re-reads
    # the parameter instead of replaying the first call's answer.
    from flask import g
    g.pop("_fms_mobile_incident_days", None)

    after = {i["id"] for i in client.get(
        "/api/v1/incidents",
        headers=_native_hdr(client, "officer")).get_json()["items"]}
    assert almost_old.id not in after


def test_summary_counts_by_status(client, env):
    _report(client, env)
    body = client.get("/api/v1/incidents/summary",
                      headers=_hdr(client, "officer")).get_json()
    assert body["total"] == 1
    assert body["by_status"]["SUBMITTED"] == 1


def test_form_options_offer_the_configured_types(client, env):
    body = client.get("/api/v1/incidents/form-options",
                      headers=_hdr(client, "driver")).get_json()
    codes = [t["code"] for t in body["incident_types"]]
    assert {"ACCIDENT", "BREAKDOWN", "VEHICLE_DAMAGE", "OTHER"} <= set(codes)


# ── Status tracking ─────────────────────────────────────────────────

def test_the_full_investigation_path(client, env):
    iid = _report(client, env).get_json()["id"]
    assert _status(client, "officer", iid, "UNDER_INVESTIGATION",
                   remarks="Assessing damage").status_code == 200
    assert _status(client, "officer", iid, "ACTION_REQUIRED").status_code == 400
    assert _status(client, "officer", iid, "ACTION_REQUIRED",
                   remarks="Bumper repair needed").status_code == 200
    assert _status(client, "officer", iid, "RESOLVED").status_code == 400
    r = _status(client, "officer", iid, "RESOLVED",
                remarks="Bumper replaced under WO.")
    assert r.status_code == 200
    assert r.get_json()["resolution"] == "Bumper replaced under WO."
    assert r.get_json()["resolved_at"] is not None
    r = _status(client, "officer", iid, "CLOSED")
    assert r.status_code == 200
    hist = r.get_json()["history"]
    assert [h["to_status"] for h in hist] == [
        "SUBMITTED", "UNDER_INVESTIGATION", "ACTION_REQUIRED", "RESOLVED",
        "CLOSED"]
    assert hist[1]["remarks"] == "Assessing damage"
    assert hist[1]["changed_by"] == "officer"


def test_an_illegal_jump_is_refused(client, env):
    iid = _report(client, env).get_json()["id"]
    r = _status(client, "officer", iid, "CLOSED")
    assert r.status_code == 409
    assert "SUBMITTED" in r.get_json()["message"]


def test_a_closed_incident_is_final(client, env):
    iid = _report(client, env).get_json()["id"]
    for s, rem in [("UNDER_INVESTIGATION", None), ("RESOLVED", "fixed"),
                   ("CLOSED", None)]:
        assert _status(client, "officer", iid, s, remarks=rem).status_code == 200
    assert _status(client, "officer", iid, "UNDER_INVESTIGATION").status_code == 409


def test_resolved_can_be_reopened(client, env):
    iid = _report(client, env).get_json()["id"]
    _status(client, "officer", iid, "UNDER_INVESTIGATION")
    _status(client, "officer", iid, "RESOLVED", remarks="fixed")
    assert _status(client, "officer", iid, "UNDER_INVESTIGATION",
                   remarks="Came back").status_code == 200


def test_the_reporter_may_only_cancel_their_own_new_report(client, env):
    iid = _report(client, env).get_json()["id"]
    assert _status(client, "driver", iid, "UNDER_INVESTIGATION").status_code == 403
    assert _status(client, "driver", iid, "CANCELLED",
                   remarks="Reported twice").status_code == 200
    # Kept, not deleted.
    assert Incident.query.get(iid).status == "CANCELLED"


def test_the_reporter_cannot_cancel_once_investigation_started(client, env):
    iid = _report(client, env).get_json()["id"]
    _status(client, "officer", iid, "UNDER_INVESTIGATION")
    assert _status(client, "driver", iid, "CANCELLED").status_code == 403


def test_detail_lists_the_actions_this_user_may_take(client, env):
    iid = _report(client, env).get_json()["id"]
    officer = client.get(f"/api/v1/incidents/{iid}",
                         headers=_hdr(client, "officer")).get_json()
    assert set(officer["allowed_transitions"]) == {"UNDER_INVESTIGATION",
                                                   "CANCELLED"}
    assert officer["can_edit"] is True and officer["can_link_mo"] is True
    driver = client.get(f"/api/v1/incidents/{iid}",
                        headers=_hdr(client, "driver")).get_json()
    assert driver["allowed_transitions"] == ["CANCELLED"]
    assert driver["can_link_mo"] is False


# ── Editing ─────────────────────────────────────────────────────────

def test_the_reporter_edits_while_submitted_only(client, env):
    iid = _report(client, env).get_json()["id"]
    hdr = _hdr(client, "driver")
    r = client.put(f"/api/v1/incidents/{iid}", headers=hdr,
                   json={"description": "Corrected description"})
    assert r.status_code == 200
    assert r.get_json()["description"] == "Corrected description"
    _status(client, "officer", iid, "UNDER_INVESTIGATION")
    assert client.put(f"/api/v1/incidents/{iid}", headers=hdr,
                      json={"description": "again"}).status_code == 403


def test_findings_are_for_investigators(client, env):
    iid = _report(client, env).get_json()["id"]
    r = client.put(f"/api/v1/incidents/{iid}", headers=_hdr(client, "driver"),
                   json={"findings": "my own verdict"})
    assert r.status_code == 403
    r = client.put(f"/api/v1/incidents/{iid}", headers=_hdr(client, "officer"),
                   json={"findings": "Driver not at fault."})
    assert r.status_code == 200
    assert r.get_json()["findings"] == "Driver not at fault."


# ── Work Order / Maintenance Order link ─────────────────────────────

def _mo(db, vehicle, number):
    from datetime import date
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder)
    mo = MaintenanceOrder(vehicle_id=vehicle.id, document_number=number,
                          scheduled_date=date.today(), status="DRAFT")
    db.session.add(mo)
    db.session.commit()
    return mo


def test_linking_a_work_order(client, env, db):
    iid = _report(client, env).get_json()["id"]
    mo = _mo(db, env["east_van"], "MO-2026-000134")
    hdr = _hdr(client, "officer")
    cands = client.get(f"/api/v1/incidents/{iid}/mo-candidates",
                       headers=hdr).get_json()["items"]
    assert [c["id"] for c in cands] == [mo.id]
    r = client.post(f"/api/v1/incidents/{iid}/link-mo", headers=hdr,
                    json={"maintenance_order_id": mo.id})
    assert r.status_code == 200
    assert r.get_json()["maintenance_order"]["document_number"] == "MO-2026-000134"
    r = client.post(f"/api/v1/incidents/{iid}/link-mo", headers=hdr,
                    json={"maintenance_order_id": None})
    assert r.get_json()["maintenance_order"] is None


def test_a_work_order_for_another_vehicle_is_refused(client, env, db):
    iid = _report(client, env).get_json()["id"]
    other = _mo(db, env["hq_van"], "MO-2026-000999")
    r = client.post(f"/api/v1/incidents/{iid}/link-mo",
                    headers=_hdr(client, "officer"),
                    json={"maintenance_order_id": other.id})
    assert r.status_code == 400


def test_linking_needs_the_update_permission(client, env, db):
    iid = _report(client, env).get_json()["id"]
    mo = _mo(db, env["east_van"], "MO-2026-000135")
    r = client.post(f"/api/v1/incidents/{iid}/link-mo",
                    headers=_hdr(client, "driver"),
                    json={"maintenance_order_id": mo.id})
    assert r.status_code == 403


# ── Photos (attachments) ────────────────────────────────────────────

def _jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 30, 30)).save(buf, "JPEG")
    buf.seek(0)
    return buf


def _upload(client, who, iid):
    return client.post(f"/api/v1/incidents/{iid}/attachments",
                       headers=_hdr(client, who),
                       data={"file": (_jpeg(), "front.jpg")},
                       content_type="multipart/form-data")


def test_the_reporter_attaches_photos(client, env):
    iid = _report(client, env).get_json()["id"]
    r = _upload(client, "driver", iid)
    assert r.status_code == 201, r.get_json()
    att = r.get_json()["id"]
    items = client.get(f"/api/v1/incidents/{iid}/attachments",
                       headers=_hdr(client, "officer")).get_json()["items"]
    assert [a["id"] for a in items] == [att]
    dl = client.get(f"/api/v1/attachments/{att}/download",
                    headers=_hdr(client, "driver"))
    assert dl.status_code == 200


def test_someone_out_of_scope_cannot_attach_or_download(client, env):
    iid = _report(client, env).get_json()["id"]
    att = _upload(client, "driver", iid).get_json()["id"]
    assert _upload(client, "otherdriver", iid).status_code == 404
    assert client.get(f"/api/v1/attachments/{att}/download",
                      headers=_hdr(client, "otherdriver")).status_code == 404


# ── Notifications (configurable rules) ──────────────────────────────

def test_reporting_and_status_changes_notify_by_rule(client, env, db):
    db.session.add_all([
        NotificationRule(event_code="incident_reported", channel="IN_APP",
                         recipient_type="ROLE",
                         role_id=env["roles"]["officer"].id, is_active=True),
        NotificationRule(event_code="incident_status_changed",
                         channel="IN_APP", recipient_type="SUBMITTER",
                         is_active=True),
    ])
    db.session.commit()
    iid = _report(client, env).get_json()["id"]
    to_officer = InAppNotification.query.filter_by(
        user_id=env["officer"].id, event_code="incident_reported").all()
    assert len(to_officer) == 1
    assert to_officer[0].reference_table == "incidents"
    assert to_officer[0].reference_id == iid
    assert "INC-" in to_officer[0].message

    _status(client, "officer", iid, "UNDER_INVESTIGATION")
    to_reporter = InAppNotification.query.filter_by(
        user_id=env["driver_user"].id,
        event_code="incident_status_changed").all()
    assert len(to_reporter) == 1


# ── Feature flag ────────────────────────────────────────────────────

def test_everything_is_refused_when_disabled_and_nothing_is_lost(app, client, env):
    iid = _report(client, env).get_json()["id"]
    att = _upload(client, "driver", iid).get_json()["id"]
    hdr = _hdr(client, "officer")
    app.config["FMS_FEATURES"] = {"incident": False, "vehicle_qr": True}
    for r in (client.get("/api/v1/incidents", headers=hdr),
              client.get(f"/api/v1/incidents/{iid}", headers=hdr),
              client.post("/api/v1/incidents", headers=hdr, json={}),
              client.post(f"/api/v1/incidents/{iid}/status", headers=hdr,
                          json={"status": "UNDER_INVESTIGATION"}),
              client.get(f"/api/v1/incidents/{iid}/attachments", headers=hdr)):
        assert r.status_code == 404
        assert r.get_json()["code"] == "FEATURE_DISABLED"
    # Incident photos are not reachable around the switch either.
    assert client.get(f"/api/v1/attachments/{att}/download",
                      headers=hdr).status_code == 404
    assert Incident.query.count() == 1
    assert IncidentStatusHistory.query.count() == 1

    app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": True}
    assert client.get(f"/api/v1/incidents/{iid}", headers=hdr).status_code == 200
    assert client.get(f"/api/v1/attachments/{att}/download",
                      headers=hdr).status_code == 200
