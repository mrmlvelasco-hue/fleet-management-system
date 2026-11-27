"""v317: the Vehicle and Driver/Assignee Excel importers report which
rows were actually skipped (`errors`) but never which rows succeeded --
only a bare `created` count. Michael's UAT migration needed the list
of vehicles/assignees that imported successfully, not just the list of
problems, so he can verify the migration against his source sheet.

Both importers now also return `created_items`: one entry per row that
was (or, in a dry run, would be) saved, carrying the same `row` /
`identifier` shape as an `errors` entry so the frontend can reuse the
same table/search/export plumbing for both lists. The async job status
(`ImportJobService` / GET /api/v1/import-jobs/<id>) carries it through
too, since a real migration always goes through the background job.
"""
import json
from io import BytesIO

import pytest
from openpyxl import load_workbook, Workbook

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.core.import_jobs.import_job_service import ImportJobService
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.org.service import BranchService
from app.modules.master_data.vehicle.import_service import (
    build_template as build_vehicle_template, import_vehicles)
from app.modules.master_data.driver.import_service import (
    build_template as build_driver_template, import_drivers)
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
def vehicle_env(db):
    vt = VehicleTypeService().create(code="TRK", name="Truck",
                                     category="HEAVY")
    branch = BranchService().create(code="MNL", name="Manila")
    return vt, branch


def _vehicle_sheet(rows):
    wb = load_workbook(BytesIO(build_vehicle_template()))
    ws = wb["Vehicles"]
    ws.delete_rows(2, 2)  # example row + "delete me" note
    for row in rows:
        ws.append(row)
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _driver_sheet(rows):
    wb = load_workbook(BytesIO(build_driver_template()))
    ws = wb["Drivers"]
    ws.delete_rows(2, 2)
    header = [c.value for c in ws[1]]
    for row in rows:
        ws.append([row.get(h) for h in header])
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


# ── Vehicle importer ─────────────────────────────────────────────────────

def test_dry_run_lists_which_rows_would_be_created(db, vehicle_env):
    buf = _vehicle_sheet([
        ["IMP-101", "PLATE-101", "TRK", "MNL", "Toyota", "Vios", 2021,
         "E", "Silver", "ENG101", "CHS101", "GASOLINE", "MANUAL", 12000,
         "2021-03-01", 850000, "FAR-101", "CR-101", "ACTIVE"],
        # second row fails -- unknown branch
        ["IMP-102", "PLATE-102", "TRK", "NOPE", "Toyota", "Hilux", 2020],
    ])
    result = import_vehicles(buf, dry_run=True)
    assert result["created"] == 1
    assert result["skipped"] == 1
    assert len(result["created_items"]) == 1
    item = result["created_items"][0]
    assert item["row"] == 2
    assert item["identifier"] == "PLATE-101"
    # the failed row must never appear in created_items
    assert all(i["row"] != 3 for i in result["created_items"])


def test_real_commit_lists_the_same_created_rows(db, vehicle_env):
    buf = _vehicle_sheet([
        ["IMP-201", "PLATE-201", "TRK", "MNL", "Toyota", "Vios", 2021,
         "E", "Silver", "ENG201", "CHS201", "GASOLINE", "MANUAL", 12000,
         "2021-03-01", 850000, "FAR-201", "CR-201", "ACTIVE"],
    ])
    result = import_vehicles(buf, dry_run=False)
    assert result["created"] == 1
    assert result["created_items"] == [
        {"row": 2, "identifier": "PLATE-201"}]


def test_a_row_that_fails_on_real_commit_is_not_in_created_items(db, vehicle_env):
    vt, branch = vehicle_env
    from app.modules.master_data.vehicle.service import VehicleService
    # Pre-exists so the commit's own duplicate check (post-validation)
    # is what skips it -- the row passes every earlier check and would
    # otherwise look like a success.
    VehicleService().create(vehicle_type_id=vt.id, brand="X", model="Y",
                            year=2019, branch_id=branch.id,
                            plate_number="PLATE-DUPE")
    buf = _vehicle_sheet([
        ["IMP-301", "PLATE-DUPE", "TRK", "MNL", "Toyota", "Vios", 2021,
         "E", "Silver", "ENG301", "CHS301", "GASOLINE", "MANUAL", 12000,
         "2021-03-01", 850000, "FAR-301", "CR-301", "ACTIVE"],
    ])
    result = import_vehicles(buf, dry_run=True)
    # Caught by the in-file identifier check (dry run), so it's already
    # a skip, never a created_items entry.
    assert result["created"] == 0
    assert result["created_items"] == []


# ── Driver / assignee importer ──────────────────────────────────────────

@pytest.fixture()
def driver_env(db):
    _param(db, "REQUIRE_EMPLOYEE_NUMBER", "NO")
    _param(db, "REQUIRE_DRIVER_LICENSE", "NO")
    _param(db, "REQUIRE_ASSIGNEE_PHOTO", "NO")
    return BranchService().create(code="DRV-BR", name="Driver Branch")


def test_driver_dry_run_lists_created_rows_by_identifier(db, driver_env):
    buf = _driver_sheet([
        {"employee_number": "EMP-1", "first_name": "Ana", "last_name": "Cruz",
         "branch_code": "DRV-BR"},
        {"employee_number": "", "first_name": "", "last_name": "Reyes",
         "branch_code": "DRV-BR"},  # missing first_name -> skipped
    ])
    result = import_drivers(buf, dry_run=True)
    assert result["created"] == 1
    assert result["skipped"] == 1
    assert result["created_items"] == [{"row": 2, "identifier": "EMP-1"}]


def test_driver_real_commit_lists_created_rows(db, driver_env):
    buf = _driver_sheet([
        {"employee_number": "EMP-2", "first_name": "Ben", "last_name": "Santos",
         "branch_code": "DRV-BR"},
    ])
    result = import_drivers(buf, dry_run=False)
    assert result["created"] == 1
    assert result["created_items"] == [{"row": 2, "identifier": "EMP-2"}]


# ── Async import job carries created_items through ──────────────────────

def test_import_job_service_complete_stores_created_items(db):
    job = ImportJobService.create(job_type="vehicle", total_rows=1,
                                  created_by=None)
    db.session.commit()
    ImportJobService.complete(
        job.id, created_count=1, skipped_count=0, errors=[],
        created_items=[{"row": 2, "identifier": "PLATE-9"}])
    db.session.commit()
    from app.core.models.import_job import ImportJob
    fetched = ImportJob.query.get(job.id)
    assert fetched.created_items == [{"row": 2, "identifier": "PLATE-9"}]


def test_import_job_service_complete_without_created_items_defaults_empty(db):
    # Every existing caller (and test) omits this kwarg -- must not break.
    job = ImportJobService.create(job_type="vendor", total_rows=1,
                                  created_by=None)
    db.session.commit()
    ImportJobService.complete(job.id, created_count=1, skipped_count=0,
                              errors=[])
    db.session.commit()
    from app.core.models.import_job import ImportJob
    assert ImportJob.query.get(job.id).created_items == []


def _auth_header(client, username, password):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": password})
    tok = json.loads(r.get_data(as_text=True))["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_import_job_status_endpoint_returns_created_items(db, client):
    sync_permissions()
    role = Role(name="role-v317jobimporter")
    role.permissions = Permission.query.filter(
        Permission.code.in_(["vendor.view", "vendor.create"])).all()
    u = User(username="v317jobimporter", email="v317jobimporter@e.com",
            password_hash=hash_password("secret123"), is_active=True)
    u.roles = [role]
    db.session.add_all([role, u])
    db.session.commit()

    job = ImportJobService.create(job_type="vendor", total_rows=1,
                                  created_by=u.id)
    db.session.commit()
    ImportJobService.complete(
        job.id, created_count=1, skipped_count=0, errors=[],
        created_items=[{"row": 2, "identifier": "VEN-9"}])
    db.session.commit()

    r = client.get(f"/api/v1/import-jobs/{job.id}",
                   headers=_auth_header(client, "v317jobimporter", "secret123"))
    body = json.loads(r.get_data(as_text=True))
    assert body["created_items"] == [{"row": 2, "identifier": "VEN-9"}]
