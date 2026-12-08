"""Company access on the user form (client decision 2026-12-09).

User Administration no longer shows Branch (Branch lives in Master Data
only). A user is given access to one or more COMPANIES, picked from the
same list as the dashboard's Company filter -- one entry per company,
covering every Region / Area row of it. Blank = global.

The same access limits the Company FILTER on the module lists and the
dashboard: a user is only offered the companies they may see.

Stored as ORG_COMPANY_ALL scopes (company_id = any row of the company;
the scope reaches every row of it). The per-location ORG_COMPANY and
the Region / Area scopes stay for the Access screen.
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
from app.modules.transactions.trip_ticket.models import TripTicket
from app.modules.transactions.trip_ticket.service import TripTicketService
from app.modules.user_management.models import (
    Permission, Role, User, UserOrgScope)
from app.modules.user_management.org_scope_service import UserOrgScopeService


def _row(short, name, tag):
    region = RegionService().create(code=f"RG-UC{tag}", name=f"Region {tag}")
    area = AreaDistrictService().create(code=f"AD-UC{tag}", name=f"Area {tag}",
                                        region_id=region.id)
    return OrgCompanyService().create(short_name=short, company_name=name,
                                      region_id=region.id,
                                      area_district_id=area.id)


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


def _token(client, username):
    return json.loads(client.post(
        "/api/v1/auth/token",
        json={"username": username, "password": "secret123"}
    ).get_data(as_text=True))["access_token"]


@pytest.fixture()
def env(db):
    sync_permissions()
    exc_cav = _row("Excellence", "Excellence Poultry", "1")     # same company,
    exc_bat = _row("Excellence", "Excellence Poultry", "2")     # two locations
    east = _row("EastAsia", "East Asia Laboratories", "3")
    vt = VehicleTypeService().create(code="LV-UC", name="Light",
                                     category="LIGHT")
    vehicles = {}
    owner = _user("owner", ["tripticket.view"])
    for key, co in (("cav", exc_cav), ("bat", exc_bat), ("east", east)):
        v = VehicleService().create(vehicle_type_id=vt.id, brand="Toyota",
                                    model="Vios", year=2024,
                                    conduction_number=f"UC-{key}",
                                    plate_number=f"UC{key}")
        v.company_id = co.id
        _db.session.add(TripTicket(vehicle_id=v.id, destination="X",
                                   purpose="Y", requested_by=owner.id,
                                   departure_datetime=datetime(2026, 12, 1),
                                   status="DRAFT"))
        vehicles[key] = v
    _db.session.commit()
    return dict(exc_cav=exc_cav, exc_bat=exc_bat, east=east, v=vehicles)


# ── the scope ─────────────────────────────────────────────────────────────

def test_a_whole_company_scope_reaches_every_location_of_it(db, env):
    u = _user("wholeco", ["tripticket.view"])
    UserOrgScopeService().assign(u.id, scope_type="ORG_COMPANY_ALL",
                                 company_id=env["exc_bat"].id)
    svc = UserOrgScopeService()
    assert svc.allowed_company_ids(u.id) == {env["exc_cav"].id,
                                             env["exc_bat"].id}
    assert svc.covers(u.id, company_id=env["exc_cav"].id) is True
    assert svc.covers(u.id, company_id=env["east"].id) is False
    q = TripTicketService()._apply_visibility_filter(TripTicket.query, u)
    assert {t.vehicle_id for t in q.all()} == {env["v"]["cav"].id,
                                               env["v"]["bat"].id}


def test_set_company_access_replaces_and_blank_means_global(db, env):
    u = _user("setter", ["tripticket.view"])
    svc = UserOrgScopeService()
    svc.set_company_access(u.id, [env["exc_cav"].id, env["exc_bat"].id,
                                  env["east"].id])
    # Two rows of one company are ONE company.
    assert len(svc.company_access_ids(u)) == 2
    svc.set_company_access(u.id, [env["east"].id])
    assert svc.company_access_ids(u) == [env["east"].id]
    svc.set_company_access(u.id, [])
    assert svc.company_access_ids(u) == []
    assert svc.allowed_company_ids(u.id) is None        # global


def test_set_company_access_leaves_the_other_scopes_alone(db, env):
    u = _user("mixed", ["tripticket.view"])
    svc = UserOrgScopeService()
    svc.assign(u.id, scope_type="ORG_REGION",
               region_id=env["east"].region_id)
    svc.set_company_access(u.id, [env["exc_cav"].id])
    types = sorted(s.scope_type for s in svc.list_for_user(u.id))
    assert types == ["ORG_COMPANY_ALL", "ORG_REGION"]


# ── the user form API ─────────────────────────────────────────────────────

def _admin(client):
    _user("useradmin", ["user.view", "user.create", "user.update",
                        "tripticket.view"])
    return {"Authorization": f"Bearer {_token(client, 'useradmin')}"}


def test_create_user_with_companies(db, client, env):
    hdr = _admin(client)
    r = client.post("/api/v1/admin/users", headers=hdr, json={
        "username": "newbie", "email": "n@e.com", "password": "Secret123!x",
        "company_ids": [env["exc_bat"].id, env["east"].id]})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = json.loads(r.get_data(as_text=True))
    assert sorted(body["company_ids"]) == sorted(
        [env["exc_cav"].id, env["east"].id])            # lowest row id
    assert sorted(body["companies"]) == [
        "EastAsia - East Asia Laboratories",
        "Excellence - Excellence Poultry"]


def test_update_replaces_companies_and_empty_is_global(db, client, env):
    hdr = _admin(client)
    target = _user("target", ["tripticket.view"])
    url = f"/api/v1/admin/users/{target.id}"
    client.patch(url, headers=hdr, json={"company_ids": [env["east"].id]})
    body = json.loads(client.get(url, headers=hdr).get_data(as_text=True))
    assert body["company_ids"] == [env["east"].id]
    client.patch(url, headers=hdr, json={"company_ids": []})
    body = json.loads(client.get(url, headers=hdr).get_data(as_text=True))
    assert body["company_ids"] == [] and body["companies"] == []


def test_patch_without_company_ids_leaves_access_alone(db, client, env):
    hdr = _admin(client)
    target = _user("target2", ["tripticket.view"])
    UserOrgScopeService().set_company_access(target.id, [env["east"].id])
    client.patch(f"/api/v1/admin/users/{target.id}", headers=hdr,
                 json={"first_name": "Ana"})
    assert UserOrgScopeService().company_access_ids(target) == [env["east"].id]


def test_unknown_company_is_a_400(db, client, env):
    hdr = _admin(client)
    target = _user("target3", ["tripticket.view"])
    r = client.patch(f"/api/v1/admin/users/{target.id}", headers=hdr,
                     json={"company_ids": [999999]})
    assert r.status_code == 400


def test_saving_companies_retires_the_legacy_branch(db, client, env):
    """The form no longer shows Branch. A user still carrying the old
    single Branch is shown that Branch's company, and saving the form
    moves them onto Company access -- the Branch goes."""
    hdr = _admin(client)
    branch = BranchService().create(code="BR-UC", name="Old Branch",
                                    company_id=env["exc_bat"].id)
    target = _user("legacy", ["tripticket.view"])
    target.branch_id = branch.id
    _db.session.commit()
    url = f"/api/v1/admin/users/{target.id}"
    body = json.loads(client.get(url, headers=hdr).get_data(as_text=True))
    assert body["company_ids"] == [env["exc_cav"].id]   # its company
    client.patch(url, headers=hdr, json={"company_ids": body["company_ids"]})
    _db.session.expire_all()
    assert _db.session.get(User, target.id).branch_id is None
    assert UserOrgScopeService().company_access_ids(
        _db.session.get(User, target.id)) == [env["exc_cav"].id]


# ── the Company filter lists ──────────────────────────────────────────────

def _grouped(client, username, path="/api/v1/reference/org-companies?grouped=1"):
    r = client.get(path, headers={
        "Authorization": f"Bearer {_token(client, username)}"})
    assert r.status_code == 200, r.get_data(as_text=True)
    return [i["label"] for i in json.loads(r.get_data(as_text=True))["items"]]


def test_list_filter_offers_only_the_users_companies(db, client, env):
    u = _user("filterco", ["vehicle.view"])
    UserOrgScopeService().set_company_access(u.id, [env["exc_cav"].id])
    assert _grouped(client, "filterco") == ["Excellence - Excellence Poultry"]


def test_list_filter_offers_everything_to_a_global_user(db, client, env):
    _user("filterall", ["vehicle.view"])
    assert len(_grouped(client, "filterall")) == 2


def test_dashboard_company_filter_follows_the_same_access(db, client, env):
    u = _user("dashco", ["vehicle.view"])
    UserOrgScopeService().set_company_access(u.id, [env["east"].id])
    assert _grouped(client, "dashco", "/api/v1/dashboard/companies") == [
        "EastAsia - East Asia Laboratories"]


def test_dashboard_figures_stay_inside_the_users_companies(db, client, env):
    from app.core.dashboard_analytics_service import DashboardAnalyticsService
    u = _user("dashfig", ["vehicle.view"])
    UserOrgScopeService().set_company_access(u.id, [env["east"].id])
    data = DashboardAnalyticsService().fleet_by_status(user=u)
    assert sum(data["data"]) == 1


# ── opening one record by id agrees with the list ─────────────────────────

def test_vehicle_detail_follows_company_access(db, env):
    u = _user("vehdetail", ["vehicle.view"])
    UserOrgScopeService().set_company_access(u.id, [env["east"].id])
    svc = VehicleService()
    assert svc.get_visible(env["v"]["east"].id, u) is not None
    assert svc.get_visible(env["v"]["cav"].id, u) is None


def test_driver_detail_follows_company_access(db, env):
    from app.modules.master_data.driver.models import Driver
    from app.modules.master_data.driver.service import DriverService
    u = _user("drvdetail", ["driver.view"])
    UserOrgScopeService().set_company_access(u.id, [env["east"].id])
    inside = Driver(employee_number="UC-D1", first_name="A", last_name="B",
                    company_id=env["east"].id)
    outside = Driver(employee_number="UC-D2", first_name="C", last_name="D",
                     company_id=env["exc_cav"].id)
    _db.session.add_all([inside, outside])
    _db.session.commit()
    assert DriverService().get_visible(inside.id, u) is not None
    assert DriverService().get_visible(outside.id, u) is None
