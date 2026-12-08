"""Company-level access (UAT gap review G4; client decision 2026-12-08).

The rule: a user restricted by Branch is restricted to that Branch's
COMPANY (a Branch is linked to one Company row) -- nobody needs
reassigning. Admins can also grant a Company, Region or Area/District
directly. Before this, transaction lists and Fuel honoured Branch scopes
only, so:
  * a vehicle filed under a Company with no Branch (every vehicle since
    2026-10-30) was invisible to a branch-scoped user, and
  * a user holding only an ORG_COMPANY scope saw just their own
    transactions and no fuel at all.
"""
import json
from datetime import datetime

import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.extensions import db as _db
from app.modules.master_data.org.service import (
    AreaDistrictService, BranchService, OrgCompanyService, RegionService)
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.vehicle.models import Vehicle
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.transactions.fuel.models import FuelTransaction
from app.modules.transactions.trip_ticket.models import TripTicket
from app.modules.transactions.trip_ticket.service import TripTicketService
from app.modules.user_management.models import Permission, Role, User
from app.modules.user_management.org_scope_service import UserOrgScopeService


def _company(tag):
    region = RegionService().create(code=f"RG-CA{tag}", name=f"Region {tag}")
    area = AreaDistrictService().create(code=f"AD-CA{tag}",
                                        name=f"Area {tag}",
                                        region_id=region.id)
    return OrgCompanyService().create(short_name="Excellence",
                                      region_id=region.id,
                                      area_district_id=area.id)


def _vehicle(vt, tag, *, branch=None, company=None):
    v = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Vios", year=2024,
        branch_id=branch.id if branch else None,
        conduction_number=f"CA-{tag}", plate_number=f"CA{tag}")
    if company is not None:
        v.company_id = company.id
    _db.session.commit()
    return v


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


@pytest.fixture()
def env(db):
    sync_permissions()
    co_a, co_b = _company("A"), _company("B")
    branch_a = BranchService().create(code="BR-CA-A", name="Branch A",
                                      company_id=co_a.id)
    vt = VehicleTypeService().create(code="LV-CA", name="Light",
                                     category="LIGHT")
    v_branch = _vehicle(vt, "1", branch=branch_a)              # via branch
    v_co_a = _vehicle(vt, "2", company=co_a)                   # Company A, no branch
    v_co_b = _vehicle(vt, "3", company=co_b)                   # Company B, no branch
    owner = _user("tripowner", ["tripticket.view"])
    trips = {}
    for key, v in (("branch", v_branch), ("co_a", v_co_a), ("co_b", v_co_b)):
        t = TripTicket(vehicle_id=v.id, destination="X", purpose="Y",
                       departure_datetime=datetime(2026, 12, 1, 8),
                       requested_by=owner.id, status="DRAFT")
        _db.session.add(t)
        _db.session.add(FuelTransaction(
            vehicle_id=v.id, transaction_date=datetime(2026, 12, 1),
            litres=10, total_amount=500, reference_number=f"CA-{key}"))
        trips[key] = t
    _db.session.commit()
    return dict(co_a=co_a, co_b=co_b, branch_a=branch_a, trips=trips,
                v_branch=v_branch, v_co_a=v_co_a, v_co_b=v_co_b)


def _visible_trips(user):
    q = TripTicketService()._apply_visibility_filter(TripTicket.query, user)
    return {t.vehicle_id for t in q.all()}


# ── the scope service ─────────────────────────────────────────────────────

def test_a_branch_scope_covers_its_company(db, env):
    u = _user("brscoped", ["tripticket.view"])
    UserOrgScopeService().assign(u.id, scope_type="BRANCH",
                                 branch_id=env["branch_a"].id)
    svc = UserOrgScopeService()
    assert svc.covers(u.id, company_id=env["co_a"].id) is True
    assert svc.covers(u.id, company_id=env["co_b"].id) is False
    assert svc.allowed_company_ids(u.id) == {env["co_a"].id}


def test_unrestricted_users_have_no_company_list(db, env):
    u = _user("free", ["tripticket.view"])
    assert UserOrgScopeService().allowed_company_ids(u.id) is None
    UserOrgScopeService().assign(u.id, scope_type="GLOBAL")
    assert UserOrgScopeService().allowed_company_ids(u.id) is None


def test_region_scope_lists_every_company_in_the_region(db, env):
    u = _user("regional", ["tripticket.view"])
    UserOrgScopeService().assign(u.id, scope_type="ORG_REGION",
                                 region_id=env["co_b"].region_id)
    assert UserOrgScopeService().allowed_company_ids(u.id) == {env["co_b"].id}


def test_assigning_an_unknown_company_is_refused(db, env):
    from app.modules.user_management.org_scope_service import (
        InvalidScopeError)
    u = _user("bad", ["tripticket.view"])
    with pytest.raises(InvalidScopeError):
        UserOrgScopeService().assign(u.id, scope_type="ORG_COMPANY",
                                     company_id=999999)


def test_vehicle_master_follows_a_branch_scope_to_its_company(db, env):
    u = _user("vehbr", ["vehicle.view"])
    UserOrgScopeService().assign(u.id, scope_type="BRANCH",
                                 branch_id=env["branch_a"].id)
    clause = UserOrgScopeService().sql_visibility_clause(u.id, Vehicle)
    ids = {v.id for v in Vehicle.query.filter(clause).all()}
    assert env["v_branch"].id in ids and env["v_co_a"].id in ids
    assert env["v_co_b"].id not in ids


# ── transaction lists ─────────────────────────────────────────────────────

def test_company_scoped_user_sees_their_companys_documents(db, env):
    u = _user("coscoped", ["tripticket.view"])
    UserOrgScopeService().assign(u.id, scope_type="ORG_COMPANY",
                                 company_id=env["co_a"].id)
    seen = _visible_trips(u)
    assert env["v_co_a"].id in seen
    assert env["v_branch"].id in seen          # Branch A belongs to Company A
    assert env["v_co_b"].id not in seen


def test_branch_scoped_user_sees_company_vehicles_without_a_branch(db, env):
    u = _user("brscoped2", ["tripticket.view"])
    UserOrgScopeService().assign(u.id, scope_type="BRANCH",
                                 branch_id=env["branch_a"].id)
    seen = _visible_trips(u)
    assert seen == {env["v_branch"].id, env["v_co_a"].id}


def test_single_document_check_matches_the_list(db, env):
    u = _user("coscoped2", ["tripticket.view"])
    UserOrgScopeService().assign(u.id, scope_type="ORG_COMPANY",
                                 company_id=env["co_a"].id)
    svc = TripTicketService()
    assert svc._visible_to(env["trips"]["co_a"], u) is True
    assert svc._visible_to(env["trips"]["branch"], u) is True
    assert svc._visible_to(env["trips"]["co_b"], u) is False


def test_area_scope_reaches_companies_in_that_area(db, env):
    u = _user("areascoped", ["tripticket.view"])
    UserOrgScopeService().assign(
        u.id, scope_type="ORG_AREA_DISTRICT",
        area_district_id=env["co_b"].area_district_id)
    assert _visible_trips(u) == {env["v_co_b"].id}


# ── fuel ──────────────────────────────────────────────────────────────────

def _fuel_list(client, username):
    tok = json.loads(client.post(
        "/api/v1/auth/token",
        json={"username": username, "password": "secret123"}
    ).get_data(as_text=True))["access_token"]
    r = client.get("/api/v1/fuel?view=all&date_from=2026-11-01",
                   headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200, r.get_data(as_text=True)
    return {i["reference_number"] for i in
            json.loads(r.get_data(as_text=True))["items"]}


def test_company_scoped_user_sees_their_companys_fuel(db, client, env):
    u = _user("fuelco", ["fuel.view"])
    UserOrgScopeService().assign(u.id, scope_type="ORG_COMPANY",
                                 company_id=env["co_a"].id)
    assert _fuel_list(client, "fuelco") == {"CA-branch", "CA-co_a"}


def test_branch_scoped_user_sees_fuel_of_company_vehicles_without_branch(
        db, client, env):
    u = _user("fuelbr", ["fuel.view"])
    UserOrgScopeService().assign(u.id, scope_type="BRANCH",
                                 branch_id=env["branch_a"].id)
    assert _fuel_list(client, "fuelbr") == {"CA-branch", "CA-co_a"}


def test_fuel_single_record_check_follows_the_company(db, env):
    from app.modules.api.object_scope import _fuel_visible
    u = _user("fuelco2", ["fuel.view"])
    UserOrgScopeService().assign(u.id, scope_type="ORG_COMPANY",
                                 company_id=env["co_a"].id)
    by_ref = {t.reference_number: t.id for t in FuelTransaction.query.all()}
    assert _fuel_visible(u, by_ref["CA-co_a"]) is True
    assert _fuel_visible(u, by_ref["CA-co_b"]) is False


def test_monthly_fuel_analysis_follows_the_company(db, env):
    from app.modules.transactions.fuel.monthly_analysis import (
        FuelMonthlyAnalysisService)
    u = _user("fuelco3", ["fuel.view"])
    UserOrgScopeService().assign(u.id, scope_type="ORG_COMPANY",
                                 company_id=env["co_a"].id)
    q = FuelMonthlyAnalysisService()._filtered_vehicle_query(user=u)
    ids = {v.id for v in q.all()}
    assert env["v_co_a"].id in ids and env["v_co_b"].id not in ids


# ── the admin API the scope screen uses ───────────────────────────────────

def _admin_token(client, db):
    from app.modules.user_management.models import Permission, Role
    _user("scopeadmin", ["user.view", "user.update"])
    return json.loads(client.post(
        "/api/v1/auth/token",
        json={"username": "scopeadmin", "password": "secret123"}
    ).get_data(as_text=True))["access_token"]


def test_admin_can_grant_a_company_scope_and_sees_its_full_label(
        db, client, env):
    tok = _admin_token(client, db)
    target = _user("target1", ["tripticket.view"])
    r = client.post(f"/api/v1/admin/users/{target.id}/org-scopes",
                    json={"scope_type": "ORG_COMPANY",
                          "company_id": env["co_a"].id},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = json.loads(r.get_data(as_text=True))
    assert body["company_name"] == "Excellence (Region A / Area A)"


def test_a_branch_scope_reports_the_company_it_reaches(db, client, env):
    tok = _admin_token(client, db)
    target = _user("target2", ["tripticket.view"])
    r = client.post(f"/api/v1/admin/users/{target.id}/org-scopes",
                    json={"scope_type": "BRANCH",
                          "branch_id": env["branch_a"].id},
                    headers={"Authorization": f"Bearer {tok}"})
    body = json.loads(r.get_data(as_text=True))
    assert body["branch_company_name"] == "Excellence (Region A / Area A)"


def test_admin_api_refuses_an_unknown_company(db, client, env):
    tok = _admin_token(client, db)
    target = _user("target3", ["tripticket.view"])
    r = client.post(f"/api/v1/admin/users/{target.id}/org-scopes",
                    json={"scope_type": "ORG_COMPANY", "company_id": 999999},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 400
