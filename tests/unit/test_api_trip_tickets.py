"""Trip Ticket API.

Phase 1 scope in the project's own master prompt, with zero API
coverage before this. Built against Flask's real model, service and
templates rather than a mockup.

The module's defining rule, straight from the master prompt and
implemented in TripTicketService.create: the system parameter
REQUIRE_DRIVER_FROM_MASTER decides whether the driver must come from
Driver Master (YES) or may be typed free-hand (NO, creating no master
record). Both paths are exercised here, because a configurable rule
that is only ever tested in its default state is a rule nobody has
actually verified is configurable.
"""
import json
from datetime import datetime, timedelta

import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.document_config.service import (
    DocumentTypeService, NumberingSchemeService)
from app.modules.master_data.org.service import BranchService
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.user_management.models import Permission, Role, User


def _ensure_doc_type(code):
    from app.modules.document_config.models import DocumentType
    if DocumentType.query.filter_by(code=code).first() is None:
        DocumentTypeService().create(code=code, name=code,
                                     requires_approval=False,
                                     auto_numbering=True,
                                     # attachment_allowed defaults to
                                     # False, and is now genuinely
                                     # enforced -- these fixtures test
                                     # attachment behaviour, so they
                                     # must configure the document type
                                     # to permit it, exactly as a real
                                     # deployment would.
                                     attachment_allowed=True)
        dt = DocumentType.query.filter_by(code=code).first()
        NumberingSchemeService().create(document_type_id=dt.id, prefix=code,
                                        include_year=True, digit_count=6,
                                        reset_policy="YEARLY")


def _set_param(db, code, value):
    from app.modules.system_admin.models import SystemParameter
    row = SystemParameter.query.filter_by(code=code).first()
    if row is None:
        row = SystemParameter(code=code, value=value, data_type="STRING")
        db.session.add(row)
    else:
        row.value = value
    db.session.commit()


@pytest.fixture()
def tt_env(db):
    sync_permissions()
    db.session.commit()

    role = Role(name="Trip Clerk")
    role.permissions = Permission.query.filter(Permission.code.in_([
        "tripticket.view", "tripticket.create", "tripticket.update",
        "tripticket.print"])).all()
    user = User(username="tripclerk", email="tc@e.com",
                password_hash=hash_password("secret123"), is_active=True)
    user.roles = [role]

    viewer_role = Role(name="Trip Viewer")
    viewer_role.permissions = Permission.query.filter(
        Permission.code == "tripticket.view").all()
    viewer = User(username="tripviewer", email="tv@e.com",
                  password_hash=hash_password("secret123"), is_active=True)
    viewer.roles = [viewer_role]
    db.session.add_all([role, user, viewer_role, viewer])

    branch = BranchService().create(code="BR-TT", name="TT Branch")
    vt = VehicleTypeService().create(code="LV-TT", name="Light",
                                     category="LIGHT")
    vehicle = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Hiace", year=2024,
        branch_id=branch.id, conduction_number="TT-000",
        current_odometer=5000)
    _ensure_doc_type("TT")
    db.session.commit()
    return {"user": user, "branch": branch, "vt": vt, "vehicle": vehicle}


def _token(client, username="tripclerk"):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": "secret123"})
    return json.loads(r.get_data(as_text=True)).get("access_token")


def _get(client, url, token):
    r = client.get(url, headers={"Authorization": f"Bearer {token}"})
    return r.status_code, json.loads(r.get_data(as_text=True))


def _post(client, path, token, payload=None):
    r = client.post(path, json=payload or {},
                    headers={"Authorization": f"Bearer {token}"})
    body = r.get_data(as_text=True)
    return r.status_code, (json.loads(body) if body else {})


def _payload(tt_env, **overrides):
    p = {
        "vehicle_id": tt_env["vehicle"].id,
        "destination": "Carmona Plant",
        "purpose": "Feed delivery",
        "departure_datetime": (datetime.now() + timedelta(hours=1))
            .replace(microsecond=0).isoformat(),
        "odometer_out": 5000,
        "passengers": "J. Cruz, M. Santos",
    }
    p.update(overrides)
    return p


def _make_driver(db, tt_env, name="Juan Driver"):
    from app.modules.master_data.driver.models import Driver
    first, last = name.split(" ", 1)
    d = Driver(first_name=first, last_name=last, employee_number=f"E-{name}",
               branch_id=tt_env["branch"].id, assignee_type="DRIVER",
               is_active=True)
    db.session.add(d)
    db.session.commit()
    return d


# ── Auth ────────────────────────────────────────────────────────────────────

def test_list_rejects_anonymous(db, client, tt_env):
    assert client.get("/api/v1/trip-tickets").status_code == 401


def test_create_requires_the_create_permission(db, client, tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    status, _ = _post(client, "/api/v1/trip-tickets",
                      _token(client, "tripviewer"),
                      _payload(tt_env, driver_name_manual="Ad Hoc"))
    assert status == 403


def test_submit_succeeds_on_a_fresh_draft(db, client, tt_env):
    """Regression: the shared _lifecycle dispatcher forwarded remarks
    to every action including submit(), which only ever accepted
    (record_id, user). Raised "submit() got an unexpected keyword
    argument 'remarks'" on every submit call unconditionally -- the
    client sends an empty body -- masked as an ordinary 409 by the
    dispatcher's generic except Exception -> _conflict(str(exc)). No
    submit test existed for this module before this."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, body = _post(client, "/api/v1/trip-tickets",
                          _token(client),
                          _payload(tt_env, driver_name_manual="Ad Hoc"))
    status, resp = _post(
        client, f"/api/v1/trip-tickets/{body['id']}/submit", _token(client))
    assert status == 200, resp


# ── REQUIRE_DRIVER_FROM_MASTER: the module's defining rule ─────────────────

def test_driver_must_come_from_master_when_the_parameter_is_yes(db, client,
                                                                 tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "YES")
    status, body = _post(client, "/api/v1/trip-tickets", _token(client),
                         _payload(tt_env, driver_name_manual="Typed Name"))
    assert status == 400, body
    assert "driver" in json.dumps(body).lower()


def test_master_driver_is_accepted_when_the_parameter_is_yes(db, client,
                                                              tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "YES")
    driver = _make_driver(db, tt_env)
    status, body = _post(client, "/api/v1/trip-tickets", _token(client),
                         _payload(tt_env, driver_id=driver.id))
    assert status == 201, body
    assert body["driver"] is not None


def test_manual_driver_name_is_accepted_when_the_parameter_is_no(db, client,
                                                                  tt_env):
    """The master prompt's own words: "The Driver is manually entered.
    No master record shall be created." Asserts the second half too --
    a manual entry that quietly created a Driver row would defeat the
    entire point of the setting."""
    from app.modules.master_data.driver.models import Driver

    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    before = Driver.query.count()
    status, body = _post(client, "/api/v1/trip-tickets", _token(client),
                         _payload(tt_env, driver_name_manual="Ad Hoc Driver"))
    assert status == 201, body
    assert body["driver"] == "Ad Hoc Driver"
    assert Driver.query.count() == before


def test_a_manual_name_is_still_required_when_no_master_driver_is_given(
        db, client, tt_env):
    """Manual mode means typed, not absent -- a trip ticket with no
    driver at all names nobody accountable for the vehicle."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    status, body = _post(client, "/api/v1/trip-tickets", _token(client),
                         _payload(tt_env))
    assert status == 400, body


# ── Create validation ───────────────────────────────────────────────────────

def test_destination_and_purpose_are_required(db, client, tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    status, body = _post(client, "/api/v1/trip-tickets", _token(client),
                         _payload(tt_env, destination="",
                                  driver_name_manual="X"))
    assert status == 400, body


def test_odometer_out_is_coerced_from_a_string(db, client, tt_env):
    """The client sends every value as text. odometer_out is an Integer
    column -- the same coercion gap that produced a 500 on invoices'
    vat_percentage before the shared Coercer covered it."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    status, body = _post(client, "/api/v1/trip-tickets", _token(client),
                         _payload(tt_env, odometer_out="5200",
                                  driver_name_manual="X"))
    assert status == 201, body
    assert body["odometer_out"] == 5200


def test_a_non_numeric_odometer_is_a_field_error_not_a_500(db, client,
                                                            tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    status, _ = _post(client, "/api/v1/trip-tickets", _token(client),
                      _payload(tt_env, odometer_out="five thousand",
                               driver_name_manual="X"))
    assert status == 400


# ── Detail / list ───────────────────────────────────────────────────────────

def test_detail_404s_for_a_missing_trip(db, client, tt_env):
    status, _ = _get(client, "/api/v1/trip-tickets/999999", _token(client))
    assert status == 404


def test_detail_includes_created_at(db, client, tt_env):
    """UAT finding (2026-11-27): the print page's electronic-approval
    footer needs the request date to show under 'Requested By' (in
    place of the old 'Electronically Approved' line), but this
    endpoint never serialized created_at at all -- every other
    transaction module (MO, Purchase Request) already does."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, body = _post(client, "/api/v1/trip-tickets",
                          _token(client),
                          _payload(tt_env, driver_name_manual="Ad Hoc"))
    status, detail = _get(
        client, f"/api/v1/trip-tickets/{body['id']}", _token(client))
    assert status == 200, detail
    assert detail.get("created_at"), detail


def test_list_shows_created_trips(db, client, tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _post(client, "/api/v1/trip-tickets", _token(client),
          _payload(tt_env, driver_name_manual="X"))
    status, body = _get(client, "/api/v1/trip-tickets", _token(client))
    assert status == 200
    assert body["items"][0]["destination"] == "Carmona Plant"


# ── Lifecycle: release and complete ────────────────────────────────────────

def test_release_and_complete_are_routed(db, client, tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, trip = _post(client, "/api/v1/trip-tickets", _token(client),
                          _payload(tt_env, driver_name_manual="X"))
    for action in ("submit", "release", "cancel"):
        status, _ = _post(client, f"/api/v1/trip-tickets/{trip['id']}/{action}",
                          _token(client))
        assert status != 404, f"/{action} is not routed"


def test_complete_records_the_return_and_advances_the_odometer(db, client,
                                                                tt_env):
    """TripTicketService.complete pushes odometer_in onto Vehicle
    Master's current odometer, but only when it moves FORWARD -- the
    same non-regressing guard Maintenance Order uses. A completed trip
    must never wind a vehicle's odometer backwards."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, trip = _post(client, "/api/v1/trip-tickets", _token(client),
                          _payload(tt_env, driver_name_manual="X"))
    # Only a released trip can be completed (2026-12-08). A typed-in
    # driver is released on its approval alone (SC-11).
    rel_status, rel = _post(
        client, f"/api/v1/trip-tickets/{trip['id']}/release", _token(client))
    assert rel_status == 200, rel
    status, body = _post(
        client, f"/api/v1/trip-tickets/{trip['id']}/complete", _token(client),
        {"odometer_in": 5400,
         "return_datetime": datetime.now().replace(microsecond=0).isoformat()})
    assert status == 200, body
    assert body["odometer_in"] == 5400
    assert body["status"] == "COMPLETED"

    from app.modules.master_data.vehicle.models import Vehicle
    fresh = Vehicle.query.filter_by(id=tt_env["vehicle"].id).first()
    assert fresh.current_odometer == 5400


def test_complete_never_winds_the_vehicle_odometer_backwards(db, client,
                                                             tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    # The trip's own reading is stale (50) while Vehicle Master is
    # already at 5000: the trip may complete at 100 (not below its own
    # Odometer Out) but must not wind the vehicle back to 100.
    _status, trip = _post(client, "/api/v1/trip-tickets", _token(client),
                          _payload(tt_env, driver_name_manual="X",
                                   odometer_out=50))
    _post(client, f"/api/v1/trip-tickets/{trip['id']}/release", _token(client))
    done_status, done = _post(
          client, f"/api/v1/trip-tickets/{trip['id']}/complete", _token(client),
          {"odometer_in": 100,
           "return_datetime": datetime.now().replace(microsecond=0).isoformat()})

    assert done_status == 200, done
    assert done["status"] == "COMPLETED"
    from app.modules.master_data.vehicle.models import Vehicle
    fresh = Vehicle.query.filter_by(id=tt_env["vehicle"].id).first()
    assert fresh.current_odometer == 5000


def test_complete_requires_an_odometer_reading(db, client, tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, trip = _post(client, "/api/v1/trip-tickets", _token(client),
                          _payload(tt_env, driver_name_manual="X"))
    status, _ = _post(client, f"/api/v1/trip-tickets/{trip['id']}/complete",
                      _token(client), {})
    assert status == 400


def test_driver_reference_is_reachable_without_vehicle_permissions(db, client,
                                                                    tt_env):
    """The Trip Ticket form's driver picker calls /reference/drivers.
    It was gated on vehicle.view -- an accident of the Vehicle
    Assignment screen having needed it first. A trip clerk with no
    vehicle permissions could not populate the driver field on their
    own form, which has nothing to do with vehicle master data. Same
    fault already fixed once on /reference/departments."""
    _make_driver(db, tt_env, name="Ref Driver")
    status, body = _get(client, "/api/v1/reference/drivers", _token(client))
    assert status == 200, body
    assert "items" in body


def test_form_options_report_the_driver_mode(db, client, tt_env):
    """The create form must know whether to render a Driver Master
    picker or a free-text name field. That decision lives in
    REQUIRE_DRIVER_FROM_MASTER, readable only via /admin/parameters --
    an administration endpoint an ordinary trip clerk has no reason to
    hold. Exposed on this module's own endpoint instead, the same way
    the print letterhead is, so the form can render correctly without
    granting admin rights."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "YES")
    status, body = _get(client, "/api/v1/trip-tickets/form-options",
                        _token(client))
    assert status == 200, body
    assert body["require_driver_from_master"] is True

    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, body2 = _get(client, "/api/v1/trip-tickets/form-options",
                          _token(client))
    assert body2["require_driver_from_master"] is False


def test_trip_ticket_attachments_upload_and_list(db, client, tt_env):
    """Extends the same generic attachment pattern MO/PR/vehicles use,
    rather than a fourth mechanism."""
    import io

    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    t = _token(client)
    _status, trip = _post(client, "/api/v1/trip-tickets", t,
                          _payload(tt_env, driver_name_manual="X"))
    r = client.post(f"/api/v1/trip-tickets/{trip['id']}/attachments",
                    data={"file": (io.BytesIO(b"%PDF-1.4"), "gate_pass.pdf")},
                    content_type="multipart/form-data",
                    headers={"Authorization": f"Bearer {t}"})
    assert r.status_code == 201, r.get_data(as_text=True)

    status, body = _get(
        client, f"/api/v1/trip-tickets/{trip['id']}/attachments", t)
    assert status == 200
    assert body["items"][0]["original_filename"] == "gate_pass.pdf"


def test_trip_ticket_attachment_upload_requires_update(db, client, tt_env):
    import io

    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, trip = _post(client, "/api/v1/trip-tickets", _token(client),
                          _payload(tt_env, driver_name_manual="X"))
    r = client.post(f"/api/v1/trip-tickets/{trip['id']}/attachments",
                    data={"file": (io.BytesIO(b"%PDF-1.4"), "x.pdf")},
                    content_type="multipart/form-data",
                    headers={"Authorization": f"Bearer {_token(client, 'tripviewer')}"})
    assert r.status_code == 403


# ── Approval wiring: reported live as "cannot resubmit" ─────────────────────
#
# Traced to something bigger than a missing route. React's detail screen
# already reads approval_chain / approval_instance_status / can_act via
# the SAME shared components (ApprovalWorkflow, MoDecisionPanel)
# Maintenance Orders and Purchase Requests use -- but _trip_json never
# populated any of them, so the approval panel always rendered as "not
# yet submitted" and no approve/reject/return/resubmit action was ever
# offered, regardless of the trip ticket's actual state. Separately,
# /resubmit had no route at all. Both are fixed together because
# fixing only the route would still have left the button impossible to
# reach: MoDecisionPanel's resubmit gate depends on
# approval_instance_status === "RETURNED", which needed the detail
# wiring to ever be true in the first place.

@pytest.fixture()
def tt_approval_env(db):
    sync_permissions()
    db.session.commit()

    requester_role = Role(name="TT Requester")
    requester_role.permissions = Permission.query.filter(
        Permission.code.in_(["tripticket.view", "tripticket.create",
                             "tripticket.update"])).all()
    approver_role = Role(name="TT Approver")
    approver_role.permissions = Permission.query.filter(
        Permission.code == "tripticket.view").all()

    requester = User(username="tt_requester", email="ttr@e.com",
                     password_hash=hash_password("secret123"), is_active=True)
    requester.roles = [requester_role]
    approver = User(username="tt_approver", email="tta@e.com",
                    password_hash=hash_password("secret123"), is_active=True)
    approver.roles = [approver_role]
    db.session.add_all([requester_role, approver_role, requester, approver])

    branch = BranchService().create(code="BR-TTA", name="TTA Branch")
    vt = VehicleTypeService().create(code="LV-TTA", name="Light",
                                     category="LIGHT")
    vehicle = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Hiace", year=2024,
        branch_id=branch.id, conduction_number="TTA-000",
        current_odometer=5000)

    from app.modules.approval_config.service import (
        ApprovalMatrixService, ApprovalPathService)
    from app.modules.document_config.models import DocumentType
    from app.modules.document_config.service import (
        DocumentTypeService, NumberingSchemeService)

    dt = DocumentType.query.filter_by(code="TT").first()
    if dt is None:
        DocumentTypeService().create(code="TT", name="Trip Ticket",
                                     requires_approval=True,
                                     auto_numbering=True)
        dt = DocumentType.query.filter_by(code="TT").first()
        NumberingSchemeService().create(document_type_id=dt.id, prefix="TT",
                                        include_year=True, digit_count=6,
                                        reset_policy="YEARLY")
    else:
        dt.requires_approval = True

    path = ApprovalPathService().create(name="TT One-Step", levels=[
        {"level_number": 1, "approver_type": "ROLE", "role_id": approver_role.id},
    ])
    ApprovalMatrixService().create(dt.id, path.id)
    db.session.commit()
    return {"requester": requester, "approver": approver, "branch": branch,
            "vt": vt, "vehicle": vehicle}


def _tt_approval_payload(env, **overrides):
    payload = {
        "vehicle_id": env["vehicle"].id,
        "driver_name_manual": "Ad Hoc Driver",
        "destination": "Laguna branches",
        "purpose": "Visit sites",
        "departure_datetime": "2026-09-02T15:32:00",
    }
    payload.update(overrides)
    return payload


def test_resubmit_route_exists(db, client, tt_approval_env):
    """The narrow regression check: this route 404'd before anything
    else in this section was fixed."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, trip = _post(client, "/api/v1/trip-tickets",
                          _token(client, "tt_requester"),
                          _tt_approval_payload(tt_approval_env))
    status, _ = _post(
        client, f"/api/v1/trip-tickets/{trip['id']}/resubmit",
        _token(client, "tt_requester"))
    assert status != 404


def test_full_return_and_resubmit_cycle(db, client, tt_approval_env):
    """The real bug, end to end through the REST layer (not the engine
    directly): submit, have it returned, confirm the detail response
    now actually says so, resubmit, confirm it is back in the
    approver's queue. Every one of these assertions was false before
    this fix -- the fields did not exist on the response at all."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    req_token = _token(client, "tt_requester")
    appr_token = _token(client, "tt_approver")

    _status, trip = _post(client, "/api/v1/trip-tickets", req_token,
                          _tt_approval_payload(tt_approval_env))
    tid = trip["id"]

    status, body = _post(
        client, f"/api/v1/trip-tickets/{tid}/submit", req_token)
    assert status == 200, body
    assert body["approval_instance_status"] == "PENDING"
    assert body["has_approval_instance"] is True
    assert body["is_requester"] is True

    # The approver can see the pending decision.
    _status, appr_view = _get(
        client, f"/api/v1/trip-tickets/{tid}", appr_token)
    assert appr_view["can_act"] is True

    status, body = _post(
        client, f"/api/v1/trip-tickets/{tid}/return", appr_token,
        {"remarks": "Please confirm the return date."})
    assert status == 200, body
    assert body["approval_instance_status"] == "RETURNED"
    assert any(c["remarks"] == "Please confirm the return date."
              for c in body["approval_chain"])

    # This is the exact condition MoDecisionPanel/React checks before
    # showing "Resubmit for Approval" at all.
    _status, req_view = _get(
        client, f"/api/v1/trip-tickets/{tid}", req_token)
    assert req_view["approval_instance_status"] == "RETURNED"

    status, body = _post(
        client, f"/api/v1/trip-tickets/{tid}/resubmit", req_token)
    assert status == 200, body
    assert body["approval_instance_status"] == "PENDING"
    assert body["approval_current_level"] == 1


def test_resubmit_requires_the_update_permission(db, client, tt_approval_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    req_token = _token(client, "tt_requester")
    appr_token = _token(client, "tt_approver")

    _status, trip = _post(client, "/api/v1/trip-tickets", req_token,
                          _tt_approval_payload(tt_approval_env))
    tid = trip["id"]
    _post(client, f"/api/v1/trip-tickets/{tid}/submit", req_token)
    _post(client, f"/api/v1/trip-tickets/{tid}/return", appr_token,
          {"remarks": "fix"})

    # tt_approver holds only tripticket.view -- viewing a RETURNED
    # ticket must not also mean being allowed to resubmit someone
    # else's document.
    status, _ = _post(
        client, f"/api/v1/trip-tickets/{tid}/resubmit", appr_token)
    assert status == 403


def test_a_non_requester_is_not_offered_the_decision(db, client, tt_approval_env):
    """can_act must reflect eligibility to act on THIS instance at its
    CURRENT level, not merely holding some approval-adjacent
    permission -- the requester viewing their own pending request must
    not be told they can act on it."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    req_token = _token(client, "tt_requester")
    _status, trip = _post(client, "/api/v1/trip-tickets", req_token,
                          _tt_approval_payload(tt_approval_env))
    _post(client, f"/api/v1/trip-tickets/{trip['id']}/submit", req_token)

    _status, req_view = _get(
        client, f"/api/v1/trip-tickets/{trip['id']}", req_token)
    assert req_view["can_act"] is False


# ── display_status ──────────────────────────────────────────────────────────

def test_display_status_is_draft_before_submission(db, client, tt_env):
    """The stored `status` stays "DRAFT" from creation all the way
    through approval -- only release() ever moves it. The shared
    display_status resolver is what tells these apart."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    cstatus, trip = _post(client, "/api/v1/trip-tickets", _token(client),
                          _payload(tt_env, driver_name_manual="Ad Hoc Driver"))
    assert cstatus == 201, trip

    _status, body = _get(
        client, f"/api/v1/trip-tickets/{trip['id']}", _token(client))

    assert body["status"] == "DRAFT"
    assert body["display_status"] == "Draft"


def test_display_status_shows_approved_not_draft_before_release(
        db, client, tt_approval_env):
    """An approved trip ticket not yet released for the trip must not
    read as indistinguishable from one nobody has submitted."""
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    req_token = _token(client, "tt_requester")
    appr_token = _token(client, "tt_approver")

    _status, trip = _post(client, "/api/v1/trip-tickets", req_token,
                          _tt_approval_payload(tt_approval_env))
    tid = trip["id"]

    status, body = _post(
        client, f"/api/v1/trip-tickets/{tid}/submit", req_token)
    assert status == 200, body

    status, body = _post(
        client, f"/api/v1/trip-tickets/{tid}/approve", appr_token)
    assert status == 200, body

    _status, detail = _get(
        client, f"/api/v1/trip-tickets/{tid}", req_token)
    assert detail["status"] == "DRAFT"
    assert detail["display_status"] == "Approved"


def test_complete_refuses_an_unreleased_trip_with_409(db, client, tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, trip = _post(client, "/api/v1/trip-tickets", _token(client),
                          _payload(tt_env, driver_name_manual="X"))
    status, body = _post(
        client, f"/api/v1/trip-tickets/{trip['id']}/complete", _token(client),
        {"odometer_in": 5400,
         "return_datetime": datetime.now().replace(microsecond=0).isoformat()})
    assert status == 409, body


def test_typed_name_trip_releases_through_the_api(db, client, tt_env):
    _set_param(db, "REQUIRE_DRIVER_FROM_MASTER", "NO")
    _status, trip = _post(client, "/api/v1/trip-tickets", _token(client),
                          _payload(tt_env, driver_name_manual="Typed Driver"))
    status, body = _post(
        client, f"/api/v1/trip-tickets/{trip['id']}/release", _token(client))
    assert status == 200, body
    assert body["status"] == "RELEASED"
