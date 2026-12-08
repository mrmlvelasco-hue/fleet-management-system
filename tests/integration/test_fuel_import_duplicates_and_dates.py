"""Fuel import: configurable duplicate rule, a Remove-duplicates option,
and day/month date-order detection (client decisions 2026-12-08, UAT
gap review G5/G6).

Duplicates
  * Which fields make two fills "the same" is System Parameter
    FUEL_DUPLICATE_MATCH (vehicle is always part of it). Default
    DATETIME,REFERENCE,LITRES,AMOUNT -- so two genuine fills on a
    date-only, reference-less statement are no longer collapsed into one,
    while a re-uploaded statement (identical in every field) still is.
  * The upload has a Remove-duplicates option, ON by default: duplicates
    are left out and listed. Unticked, they are imported anyway.

Dates
  * Text dates like 03/04/2026 can be read two ways. The file's order is
    taken from dates that can only be read one way (13/04 or 04/13). A
    file whose dates are ALL ambiguous needs the user to choose Day/Month
    or Month/Day: the preview says so, and a commit without a choice is
    refused rather than guessed. A file mixing both orders is refused.
  * An explicit date_order always wins.
"""
from datetime import date, datetime
from io import BytesIO

import openpyxl
import pytest

from app.modules.transactions.fuel.import_export import import_fuel
from app.modules.transactions.fuel.models import FuelTransaction


def _wb(rows, header=("transaction_date", "plate_number", "litres",
                      "total_amount", "reference_number")):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(list(header))
    for r in rows:
        ws.append(list(r))
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@pytest.fixture()
def vehicle(db):
    from app.modules.master_data.reference.service import VehicleTypeService
    from app.modules.master_data.org.service import BranchService
    from app.modules.master_data.vehicle.service import VehicleService
    vt = VehicleTypeService().create(code="LV-DUP", name="Light",
                                     category="LIGHT")
    branch = BranchService().create(code="BR-DUP", name="Branch DUP")
    v = VehicleService().create(vehicle_type_id=vt.id, brand="Toyota",
                                model="Vios", year=2022, branch_id=branch.id,
                                conduction_number="DUP-1",
                                plate_number="DUP-001")
    db.session.commit()
    return v


def _param(db, code, value):
    from app.modules.system_admin.models import SystemParameter
    row = SystemParameter.query.filter_by(code=code).first()
    if row is None:
        row = SystemParameter(code=code, value=value, data_type="STRING",
                              group_name="FUEL", description=code,
                              is_active=True)
        db.session.add(row)
    else:
        row.value = value
    db.session.commit()


# ── duplicates ────────────────────────────────────────────────────────────

def test_two_real_fills_on_a_date_only_statement_both_import(db, vehicle):
    stats = import_fuel(_wb([
        ("2026-11-03", "DUP-001", 40, 2400, None),
        ("2026-11-03", "DUP-001", 25, 1500, None),
    ]), dry_run=False)
    assert stats["created"] == 2, stats
    assert FuelTransaction.query.count() == 2


def test_a_reuploaded_statement_is_still_caught(db, vehicle):
    rows = [("2026-11-03", "DUP-001", 40, 2400, "R1")]
    import_fuel(_wb(rows), dry_run=False)
    stats = import_fuel(_wb(rows), dry_run=False)
    assert stats["created"] == 0
    assert stats["duplicates"] == 1
    assert FuelTransaction.query.count() == 1


def test_an_identical_row_twice_in_the_same_file_is_removed_by_default(
        db, vehicle):
    stats = import_fuel(_wb([
        ("2026-11-03 08:00", "DUP-001", 40, 2400, "R1"),
        ("2026-11-03 08:00", "DUP-001", 40, 2400, "R1"),
    ]), dry_run=False)
    assert stats["created"] == 1
    assert stats["duplicates"] == 1
    dup = [e for e in stats["errors"] if e["type"] == "duplicate"][0]
    assert dup["row"] == 3
    assert "row 2" in dup["problems"][0]


def test_unticking_remove_duplicates_imports_them_anyway(db, vehicle):
    rows = [("2026-11-03 08:00", "DUP-001", 40, 2400, None),
            ("2026-11-03 08:00", "DUP-001", 40, 2400, None)]
    stats = import_fuel(_wb(rows), dry_run=False, remove_duplicates=False)
    assert stats["created"] == 2
    assert stats["duplicates"] == 1            # still reported
    assert FuelTransaction.query.count() == 2


def test_the_database_never_stores_the_same_reference_twice(db, vehicle):
    """The floor under the configurable rule: the fuel table's unique
    key (vehicle, date/time, reference) has guarded re-imports since the
    module shipped. Unticking Remove duplicates cannot get past it, so
    such a row is reported, not attempted (an attempt would fail the
    whole commit)."""
    rows = [("2026-11-03 08:00", "DUP-001", 40, 2400, "R1"),
            ("2026-11-03 08:00", "DUP-001", 40, 2400, "R1")]
    stats = import_fuel(_wb(rows), dry_run=False, remove_duplicates=False)
    assert stats["created"] == 1
    assert FuelTransaction.query.count() == 1
    msg = [e for e in stats["errors"] if e["row"] == 3][0]["problems"][0]
    assert "cannot be stored twice" in msg


def test_the_duplicate_rule_is_a_system_parameter(db, vehicle):
    # Match on date (day only) + reference: a second fill with the same
    # reference on the same day counts as the same fill.
    _param(db, "FUEL_DUPLICATE_MATCH", "DATE,REFERENCE")
    stats = import_fuel(_wb([
        ("2026-11-03 08:00", "DUP-001", 40, 2400, "R1"),
        ("2026-11-03 17:30", "DUP-001", 35, 2100, "R1"),
    ]), dry_run=False)
    assert stats["created"] == 1 and stats["duplicates"] == 1


def test_an_unknown_field_in_the_rule_is_ignored_not_fatal(db, vehicle):
    _param(db, "FUEL_DUPLICATE_MATCH", "REFERENCE,COLOUR")
    stats = import_fuel(_wb([
        ("2026-11-03", "DUP-001", 40, 2400, "R1"),
        ("2026-11-04", "DUP-001", 41, 2460, "R1"),
    ]), dry_run=False)
    assert stats["duplicates"] == 1


def test_seed_registers_the_duplicate_parameter(db):
    from app.cli import _seed_system_parameters
    from app.modules.system_admin.models import SystemParameter
    _seed_system_parameters()
    db.session.commit()
    row = SystemParameter.query.filter_by(code="FUEL_DUPLICATE_MATCH").one()
    assert row.value == "DATETIME,REFERENCE,LITRES,AMOUNT"


# ── date order ────────────────────────────────────────────────────────────

def test_day_first_file_is_detected_from_an_unambiguous_date(db, vehicle):
    stats = import_fuel(_wb([
        ("03/04/2026", "DUP-001", 40, 2400, "R1"),
        ("25/04/2026", "DUP-001", 30, 1800, "R2"),
    ]), dry_run=False)
    assert stats["date_order"]["detected"] == "DMY"
    assert stats["created"] == 2
    dates = sorted(t.transaction_date.date()
                   for t in FuelTransaction.query.all())
    assert dates == [date(2026, 4, 3), date(2026, 4, 25)]


def test_month_first_file_is_detected(db, vehicle):
    stats = import_fuel(_wb([
        ("03/04/2026", "DUP-001", 40, 2400, "R1"),
        ("04/25/2026 1:46:08 PM", "DUP-001", 30, 1800, "R2"),
    ]), dry_run=False)
    assert stats["date_order"]["detected"] == "MDY"
    dates = sorted(t.transaction_date.date()
                   for t in FuelTransaction.query.all())
    assert dates == [date(2026, 3, 4), date(2026, 4, 25)]


def test_an_all_ambiguous_file_asks_on_the_preview(db, vehicle):
    stats = import_fuel(_wb([
        ("03/04/2026", "DUP-001", 40, 2400, "R1"),
        ("05/06/2026", "DUP-001", 30, 1800, "R2"),
    ]), dry_run=True)
    assert stats["date_order"]["needs_choice"] is True
    assert any(f["code"] == "DATE_ORDER_AMBIGUOUS"
               for f in stats["findings"])


def test_an_all_ambiguous_file_is_not_committed_on_a_guess(db, vehicle):
    with pytest.raises(ValueError, match="Day/Month"):
        import_fuel(_wb([("03/04/2026", "DUP-001", 40, 2400, "R1")]),
                    dry_run=False)
    assert FuelTransaction.query.count() == 0


def test_the_users_choice_is_used(db, vehicle):
    stats = import_fuel(_wb([("03/04/2026", "DUP-001", 40, 2400, "R1")]),
                        dry_run=False, date_order="DMY")
    assert stats["created"] == 1
    assert FuelTransaction.query.one().transaction_date.date() == \
        date(2026, 4, 3)


def test_a_file_mixing_both_orders_is_refused(db, vehicle):
    stats = import_fuel(_wb([
        ("25/04/2026", "DUP-001", 40, 2400, "R1"),
        ("04/26/2026", "DUP-001", 30, 1800, "R2"),
    ]), dry_run=True)
    assert any(f["code"] == "DATE_ORDER_MIXED" for f in stats["findings"])
    with pytest.raises(ValueError, match="both"):
        import_fuel(_wb([
            ("25/04/2026", "DUP-001", 40, 2400, "R1"),
            ("04/26/2026", "DUP-001", 30, 1800, "R2"),
        ]), dry_run=False)


def test_choosing_an_order_the_file_contradicts_flags_those_rows(
        db, vehicle):
    stats = import_fuel(_wb([("25/04/2026", "DUP-001", 40, 2400, "R1")]),
                        dry_run=True, date_order="MDY")
    assert stats["skipped"] == 1
    assert "Month/Day" in " ".join(stats["errors"][0]["problems"])


def test_iso_and_real_excel_dates_need_no_choice(db, vehicle):
    stats = import_fuel(_wb([
        ("2026-04-03", "DUP-001", 40, 2400, "R1"),
        (datetime(2026, 4, 5, 9, 0), "DUP-001", 30, 1800, "R2"),
    ]), dry_run=False)
    assert stats["date_order"]["needs_choice"] is False
    assert stats["created"] == 2


def test_mixed_excel_and_text_dates_raise_a_warning(db, vehicle):
    """Excel on a Day/Month PC turns 10/03/2026 (Oct 3) into a real date
    (10 March) but leaves 10/13/2026 as text -- the classic sign the
    column was partly converted with the wrong order."""
    stats = import_fuel(_wb([
        (datetime(2026, 3, 10), "DUP-001", 40, 2400, "R1"),
        ("10/13/2026", "DUP-001", 30, 1800, "R2"),
    ]), dry_run=True)
    assert any(f["code"] == "DATE_EXCEL_MIXED" for f in stats["findings"])


def test_same_reference_and_time_but_other_litres_is_reported_not_a_500(
        db, vehicle):
    """Not a duplicate under the default rule (litres differ), but the
    table's unique key still refuses it -- it must be a row message,
    not an IntegrityError that loses the whole commit."""
    stats = import_fuel(_wb([
        ("2026-11-03 08:00", "DUP-001", 40, 2400, "R1"),
        ("2026-11-03 08:00", "DUP-001", 41, 2460, "R1"),
    ]), dry_run=False)
    assert stats["created"] == 1
    assert FuelTransaction.query.count() == 1
    assert "cannot be stored twice" in " ".join(
        p for e in stats["errors"] for p in e["problems"])


# ── through the API the React upload screen calls ─────────────────────────

def _api_user(db):
    import json
    from app.core.security.password import hash_password
    from app.core.security.registry import sync_permissions
    from app.modules.user_management.models import Permission, Role, User
    sync_permissions()
    role = Role(name="Fuel Clerk")
    role.permissions = Permission.query.filter(Permission.code.in_(
        ["fuel.view", "fuel.create"])).all()
    user = User(username="fuelclerk", email="fc@e.com",
                password_hash=hash_password("secret123"), is_active=True)
    user.roles = [role]
    db.session.add_all([role, user])
    db.session.commit()


def _upload(client, rows, **form):
    import json
    tok = json.loads(client.post(
        "/api/v1/auth/token",
        json={"username": "fuelclerk", "password": "secret123"}
    ).get_data(as_text=True))["access_token"]
    data = {"file": (_wb(rows), "statement.xlsx")}
    data.update(form)
    r = client.post("/api/v1/fuel/import", data=data,
                    headers={"Authorization": f"Bearer {tok}"},
                    content_type="multipart/form-data")
    return r.status_code, json.loads(r.get_data(as_text=True))


def test_api_preview_reports_the_date_choice_and_typed_rows(
        db, client, vehicle):
    _api_user(db)
    status, body = _upload(client, [
        ("03/04/2026", "DUP-001", 40, 2400, None),
        ("03/04/2026", "DUP-001", 40, 2400, None)], commit="0")
    assert status == 200, body
    assert body["date_order"]["needs_choice"] is True
    assert body["duplicates"] == 1
    assert {e["type"] for e in body["errors"]} == {"duplicate"}


def test_api_commit_with_options(db, client, vehicle):
    _api_user(db)
    status, body = _upload(client, [
        ("03/04/2026", "DUP-001", 40, 2400, None),
        ("03/04/2026", "DUP-001", 40, 2400, None)],
        commit="1", date_order="DMY", remove_duplicates="0")
    assert status == 200, body
    assert body["created"] == 2
    assert FuelTransaction.query.count() == 2


def test_api_commit_without_a_choice_is_a_400_with_the_reason(
        db, client, vehicle):
    _api_user(db)
    status, body = _upload(client, [("03/04/2026", "DUP-001", 40, 2400,
                                     None)], commit="1")
    assert status == 400
    assert "Day/Month" in body["message"]


def test_api_rejects_an_unknown_date_order(db, client, vehicle):
    _api_user(db)
    status, body = _upload(client, [("2026-04-03", "DUP-001", 40, 2400,
                                     None)], commit="0", date_order="YMD")
    assert status == 400 and body["field"] == "date_order"
