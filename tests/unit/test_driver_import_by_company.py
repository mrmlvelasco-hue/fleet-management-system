"""Driver/Assignee import by Company (UAT gap review G8, 2026-12-08).

Branch is legacy and on its way out; the client files every person under
a Company. The importer used to REQUIRE branch_code and never set the
driver's own company_id. Now:

  * a `company_id` column takes the Company's unique ID (the Reference
    sheet lists each ID with its "Short (Region / Area)" label -- short
    names repeat, so the ID is what tells two apart, UAT-003);
  * the Company selected on the import screen (company_id argument)
    fills a blank cell;
  * branch_code becomes optional and still works -- a file made from an
    older template imports exactly as before, and its Company comes from
    the Branch's own link;
  * a Branch that belongs to another Company than the row's is refused;
  * department_code is looked up within the row's Company.
"""
from io import BytesIO

import pytest
from openpyxl import Workbook, load_workbook

from app.modules.master_data.driver.import_service import (
    REQUIRED_COLUMNS, TEMPLATE_COLUMNS, build_template, import_drivers)
from app.modules.master_data.driver.models import Driver
from app.modules.master_data.org.models import Department
from app.modules.master_data.org.service import BranchService

from tests.unit.test_driver_import_company_scope import (  # noqa: F401
    _company, _param, env)


def _sheet(rows, headers=None):
    wb = Workbook()
    ws = wb.active
    ws.title = "Drivers"
    headers = headers or [c for c, _r, _n in TEMPLATE_COLUMNS]
    ws.append(headers)
    for row in rows:
        ws.append([row.get(h) for h in headers])
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _row(emp, **kw):
    r = {"employee_number": emp, "first_name": "Ana", "last_name": "Cruz",
         "assignee_type": "EMPLOYEE", "status": "ACTIVE"}
    r.update(kw)
    return r


def test_branch_code_is_no_longer_a_required_column():
    assert "branch_code" not in REQUIRED_COLUMNS
    assert "company_id" in [c for c, _r, _n in TEMPLATE_COLUMNS]


def test_a_row_with_only_a_company_id_imports_under_that_company(
        app, db, env):
    co = env["company_a"]
    stats = import_drivers(_sheet([_row("C-1", company_id=co.id)]),
                           dry_run=False)
    assert stats["errors"] == [] and stats["created"] == 1
    d = Driver.query.filter_by(employee_number="C-1").one()
    assert d.company_id == co.id
    assert d.branch_id is None


def test_the_selected_company_fills_a_blank_cell(app, db, env):
    co = env["company_b"]
    stats = import_drivers(_sheet([_row("C-2")]), dry_run=False,
                           company_id=co.id)
    assert stats["errors"] == [] and stats["created"] == 1
    assert Driver.query.filter_by(employee_number="C-2").one().company_id \
        == co.id


def test_a_row_with_no_company_and_no_branch_is_refused(app, db, env):
    stats = import_drivers(_sheet([_row("C-3")]), dry_run=False)
    assert stats["created"] == 0
    assert "company_id is required" in stats["errors"][0]["problems"][0]


def test_an_unknown_company_id_is_refused(app, db, env):
    stats = import_drivers(_sheet([_row("C-4", company_id=999999)]),
                           dry_run=False)
    assert stats["created"] == 0
    assert "unknown company_id" in " ".join(stats["errors"][0]["problems"])


def test_a_non_numeric_company_id_is_refused(app, db, env):
    stats = import_drivers(_sheet([_row("C-5", company_id="Excellence")]),
                           dry_run=True)
    assert stats["created"] == 0
    assert "company_id" in " ".join(stats["errors"][0]["problems"])


def test_a_company_cell_outside_the_selected_company_is_refused(
        app, db, env):
    stats = import_drivers(
        _sheet([_row("C-6", company_id=env["company_b"].id)]),
        dry_run=False, company_id=env["company_a"].id)
    assert stats["created"] == 0
    assert "selected Company" in " ".join(stats["errors"][0]["problems"])


def test_an_old_branch_only_file_still_imports_and_gets_the_branch_company(
        app, db, env):
    old_headers = [c for c, _r, _n in TEMPLATE_COLUMNS if c != "company_id"]
    stats = import_drivers(
        _sheet([_row("C-7", branch_code="BR-DRV-A")], headers=old_headers),
        dry_run=False)
    assert stats["errors"] == [] and stats["created"] == 1
    d = Driver.query.filter_by(employee_number="C-7").one()
    assert d.branch_id == env["branch_in_a"].id
    assert d.company_id == env["company_a"].id


def test_a_branch_of_another_company_than_the_row_is_refused(app, db, env):
    stats = import_drivers(
        _sheet([_row("C-8", company_id=env["company_a"].id,
                     branch_code="BR-DRV-B")]),
        dry_run=False)
    assert stats["created"] == 0
    assert "belongs to a different Company" in \
        " ".join(stats["errors"][0]["problems"])


def test_department_is_found_within_the_rows_company(app, db, env):
    co = env["company_a"]
    dept = Department(code="LOG", name="Logistics",
                      branch_id=env["branch_in_a"].id, company_id=co.id)
    db.session.add(dept)
    db.session.commit()
    stats = import_drivers(
        _sheet([_row("C-9", company_id=co.id, department_code="log")]),
        dry_run=False)
    assert stats["errors"] == [] and stats["created"] == 1
    assert Driver.query.filter_by(employee_number="C-9").one() \
        .department_id == dept.id


def test_template_lists_each_company_with_its_unique_id(app, db, env):
    wb = load_workbook(BytesIO(build_template()))
    rows = [[c.value for c in r] for r in wb["Reference"].iter_rows()]
    ids = {r[0] for r in rows if r and r[0] is not None}
    assert env["company_a"].id in ids and env["company_b"].id in ids
    headers = [c.value for c in wb["Drivers"][1]]
    assert "company_id" in headers
