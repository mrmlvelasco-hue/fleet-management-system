from datetime import date

import pytest

from app.modules.transactions.tire_txn.service import TireTransactionService
from app.modules.transactions.tire_txn.models import TireTransaction
from app.modules.transactions.battery_txn.service import (
    BatteryTransactionService)
from app.modules.transactions.battery_txn.models import BatteryTransaction
from app.modules.master_data.tire.service import TireService
from app.modules.master_data.battery.service import BatteryService
from app.modules.master_data.vendor.service import VendorService
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.org.service import BranchService
from app.modules.document_config.service import (
    DocumentTypeService, NumberingSchemeService)
from app.modules.user_management.models import User


@pytest.fixture()
def env(db):
    branch = BranchService().create(code="BR-TX", name="TX Branch")
    vt = VehicleTypeService().create(code="LV-TX", name="Light", category="LIGHT")
    vehicle = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Innova", year=2024,
        branch_id=branch.id, conduction_number="TX-000")
    vendor = VendorService().create(code="VEN-TX", name="Tire Shop")
    tire = TireService().create(serial_number="TIRE-TX1", brand="Bridgestone",
                                size="265/65R17", tire_type="RADIAL",
                                vendor_id=vendor.id)
    battery = BatteryService().create(serial_number="BAT-TX1", brand="Motolite",
                                      vendor_id=vendor.id)
    user = User(username="tx_requester", email="tx@x.com", password_hash="x")
    db.session.add(user)
    db.session.commit()

    for code, name in [("TIR", "Tire Transaction"), ("BAT", "Battery Transaction")]:
        dt = DocumentTypeService().create(code=code, name=name,
                                          requires_approval=False,
                                          auto_numbering=True)
        NumberingSchemeService().create(document_type_id=dt.id, prefix=code,
                                        include_year=True, digit_count=6,
                                        reset_policy="YEARLY")
    return vehicle, tire, battery, user


def test_mount_tire_sets_status_and_vehicle_link(db, env):
    vehicle, tire, battery, user = env
    svc = TireTransactionService()
    txn = svc.create(tire_id=tire.id, vehicle_id=vehicle.id, action="MOUNT",
                     transaction_date=date(2026, 7, 15),
                     odometer_at_service=5000, user=user)
    assert txn.document_number.startswith("TIR-")
    refreshed_tire = TireService().get(tire.id)
    assert refreshed_tire.status == "MOUNTED"


def test_dismount_tire_frees_to_stock(db, env):
    vehicle, tire, battery, user = env
    svc = TireTransactionService()
    svc.create(tire_id=tire.id, vehicle_id=vehicle.id, action="MOUNT",
              transaction_date=date(2026, 7, 15), user=user)
    svc.create(tire_id=tire.id, vehicle_id=None, action="DISMOUNT",
              transaction_date=date(2026, 8, 1), user=user)
    refreshed_tire = TireService().get(tire.id)
    assert refreshed_tire.status == "IN_STOCK"


def test_dispose_tire_deactivates_record(db, env):
    vehicle, tire, battery, user = env
    svc = TireTransactionService()
    svc.create(tire_id=tire.id, vehicle_id=None, action="DISPOSE",
              transaction_date=date(2026, 8, 1), user=user)
    refreshed_tire = TireService().get(tire.id)
    assert refreshed_tire.status == "DISPOSED"


def test_mount_battery_sets_status_and_vehicle_link(db, env):
    vehicle, tire, battery, user = env
    svc = BatteryTransactionService()
    txn = svc.create(battery_id=battery.id, vehicle_id=vehicle.id,
                     action="MOUNT", transaction_date=date(2026, 7, 15),
                     user=user)
    assert txn.document_number.startswith("BAT-")
    refreshed_battery = BatteryService().get(battery.id)
    assert refreshed_battery.status == "MOUNTED"


def test_dismount_battery_frees_to_stock(db, env):
    vehicle, tire, battery, user = env
    svc = BatteryTransactionService()
    svc.create(battery_id=battery.id, vehicle_id=vehicle.id, action="MOUNT",
              transaction_date=date(2026, 7, 15), user=user)
    svc.create(battery_id=battery.id, vehicle_id=None, action="DISMOUNT",
              transaction_date=date(2026, 8, 1), user=user)
    refreshed_battery = BatteryService().get(battery.id)
    assert refreshed_battery.status == "IN_STOCK"


# ── Cost is editable, and the approval routes on cost + labor ──────────────
# Client report 2026-12-08 (KI-35): a tire transaction's cost could not be
# edited, and its approval ignored the money altogether -- tire and
# battery keep it in cost + labor_cost, which _approval_amount never read,
# so every one routed as P0 and an amount-banded path never applied.

from decimal import Decimal


def test_tire_approval_amount_is_cost_plus_labor(db, env):
    vehicle, tire, _battery, user = env
    svc = TireTransactionService()
    txn = svc.create(tire_id=tire.id, vehicle_id=vehicle.id, action="MOUNT",
                     transaction_date=date(2026, 7, 15), user=user,
                     cost=8500, labor_cost=1500)
    assert svc._approval_amount(txn) == Decimal("10000")


def test_tire_approval_amount_counts_a_missing_part_as_zero(db, env):
    vehicle, tire, _battery, user = env
    svc = TireTransactionService()
    txn = svc.create(tire_id=tire.id, vehicle_id=vehicle.id, action="MOUNT",
                     transaction_date=date(2026, 7, 15), user=user,
                     labor_cost=750)
    assert svc._approval_amount(txn) == Decimal("750")


def test_battery_approval_amount_is_cost_plus_labor(db, env):
    vehicle, _tire, battery, user = env
    svc = BatteryTransactionService()
    txn = svc.create(battery_id=battery.id, vehicle_id=vehicle.id,
                     action="MOUNT", transaction_date=date(2026, 7, 15),
                     user=user, cost=6200, labor_cost=300)
    assert svc._approval_amount(txn) == Decimal("6500")


@pytest.mark.parametrize("svc_cls,asset", [
    (TireTransactionService, "tire"), (BatteryTransactionService, "battery")])
def test_cost_and_labor_can_be_edited(db, env, svc_cls, asset):
    from app.modules.document_config.models import DocumentType
    vehicle, tire, battery, user = env
    # Under approval, so the document stays open for editing (with no
    # approval a transaction completes the moment it is saved).
    DocumentType.query.filter_by(
        code="TIR" if asset == "tire" else "BAT").one().requires_approval = True
    db.session.commit()
    svc = svc_cls()
    asset_kw = ({"tire_id": tire.id} if asset == "tire"
                else {"battery_id": battery.id})
    txn = svc.create(vehicle_id=vehicle.id, action="INSPECT",
                     transaction_date=date(2026, 7, 15), user=user,
                     cost=1000, labor_cost=100, **asset_kw)
    calls = []
    svc.engine.reroute_if_unapproved = (
        lambda instance, amount, user=None: calls.append(amount))
    svc.update(txn.id, cost=Decimal("12000.50"), labor_cost=Decimal("2500"))
    db.session.expire_all()
    rec = db.session.get(svc.model, txn.id)
    assert rec.cost == Decimal("12000.50")
    assert rec.labor_cost == Decimal("2500")
    assert svc._approval_amount(rec) == Decimal("14500.50")
    # A cost edit re-routes a not-yet-approved approval on the new total,
    # the way a Purchase Request does.
    assert calls == [Decimal("14500.50")]
