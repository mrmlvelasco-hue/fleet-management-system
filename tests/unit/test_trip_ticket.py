from datetime import datetime, date
from tests.conftest import tiny_jpeg_file

import pytest

from app.extensions import db as _db
from app.modules.transactions.trip_ticket.service import (
    TripTicketService, DriverRequiredError)
from app.modules.transactions.trip_ticket.models import TripTicket
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.org.service import BranchService
from app.modules.master_data.driver.service import DriverService
from app.modules.document_config.service import (
    DocumentTypeService, NumberingSchemeService)
from app.modules.system_admin.services.system_parameter_service import (
    SystemParameterService)
from app.modules.system_admin.models import SystemParameter
from app.modules.user_management.models import User


def _add_active_atd(vehicle, driver):
    """Release now requires an approved, active, in-date ATD for the
    driver/vehicle pair (test_tripticket_odometer_sync.py established
    this same fixture pattern for the same new rule)."""
    from app.core.approval.models import ApprovalInstance
    from app.modules.document_config.models import DocumentType
    from app.modules.transactions.atd.models import AuthorityToDrive
    dt = DocumentType.query.filter_by(code="ATD").first()
    if dt is None:
        dt = DocumentTypeService().create(
            code="ATD", name="Authority To Drive",
            requires_approval=False, auto_numbering=True)
    atd = AuthorityToDrive(
        vehicle_id=vehicle.id, driver_id=driver.id,
        purpose="Trip Ticket regression fixture", valid_from=date.today(),
        valid_to=date.today(), status="ACTIVE")
    _db.session.add(atd)
    _db.session.flush()
    approval = ApprovalInstance(
        document_type_id=dt.id, reference_table="authority_to_drives",
        reference_id=atd.id, status="APPROVED")
    _db.session.add(approval)
    _db.session.flush()
    atd.approval_instance_id = approval.id
    _db.session.commit()


@pytest.fixture()
def env(db):
    branch = BranchService().create(code="BR-TT", name="Trip Branch")
    vt = VehicleTypeService().create(code="LV-TT", name="Light", category="LIGHT")
    vehicle = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Hiace", year=2024,
        branch_id=branch.id, conduction_number="TT-000")
    driver = DriverService().create(
        employee_number="EMP-TT1", first_name="Juan", last_name="Cruz",
        license_number="LIC-TT1", license_expiry=date(2030, 1, 1),
        license_type="PROFESSIONAL", branch_id=branch.id, photo_file=tiny_jpeg_file())
    user = User(username="requester1", email="req1@x.com", password_hash="x")
    db.session.add(user)
    db.session.add(SystemParameter(code="REQUIRE_DRIVER_FROM_MASTER",
                                   value="YES", data_type="STRING",
                                   group_name="TRIP_TICKET"))
    db.session.commit()

    dt = DocumentTypeService().create(code="TT", name="Trip Ticket",
                                      requires_approval=False,
                                      auto_numbering=True)
    NumberingSchemeService().create(document_type_id=dt.id, prefix="TT",
                                    include_year=True, digit_count=6,
                                    reset_policy="YEARLY")
    return vehicle, driver, user


def test_create_with_driver_from_master(db, env):
    vehicle, driver, user = env
    svc = TripTicketService()
    tt = svc.create(
        vehicle_id=vehicle.id, driver_id=driver.id,
        destination="Batangas", purpose="Delivery",
        departure_datetime=datetime(2026, 7, 15, 8, 0),
        odometer_out=1000, user=user)
    assert tt.document_number.startswith("TT-")
    assert tt.driver_id == driver.id
    assert tt.status == "DRAFT"


def test_create_without_driver_when_required_raises(db, env):
    vehicle, driver, user = env
    with pytest.raises(DriverRequiredError):
        TripTicketService().create(
            vehicle_id=vehicle.id, driver_name_manual="Manual Driver",
            destination="Batangas", purpose="Delivery",
            departure_datetime=datetime(2026, 7, 15, 8, 0),
            odometer_out=1000, user=user)


def test_manual_driver_allowed_when_parameter_no(db, env):
    vehicle, driver, user = env
    SystemParameterService().set("REQUIRE_DRIVER_FROM_MASTER", "NO")
    tt = TripTicketService().create(
        vehicle_id=vehicle.id, driver_name_manual="Manual Driver",
        destination="Batangas", purpose="Delivery",
        departure_datetime=datetime(2026, 7, 15, 8, 0),
        odometer_out=1000, user=user)
    assert tt.driver_name_manual == "Manual Driver"
    assert tt.driver_id is None


def test_submit_without_approval_requirement_auto_approves(db, env):
    vehicle, driver, user = env
    svc = TripTicketService()
    tt = svc.create(
        vehicle_id=vehicle.id, driver_id=driver.id,
        destination="Batangas", purpose="Delivery",
        departure_datetime=datetime(2026, 7, 15, 8, 0),
        odometer_out=1000, user=user)
    svc.submit(tt.id, user=user)
    refreshed = db.session.get(TripTicket, tt.id)
    assert refreshed.approval_instance_id is not None
    assert refreshed.approval_instance.status == "APPROVED"


def test_release_and_complete_trip(db, env):
    vehicle, driver, user = env
    svc = TripTicketService()
    tt = svc.create(
        vehicle_id=vehicle.id, driver_id=driver.id,
        destination="Batangas", purpose="Delivery",
        departure_datetime=datetime(2026, 7, 15, 8, 0),
        odometer_out=1000, user=user)
    svc.submit(tt.id, user=user)
    _add_active_atd(vehicle, driver)
    svc.release(tt.id)
    assert db.session.get(TripTicket, tt.id).status == "RELEASED"
    svc.complete(tt.id, odometer_in=1150,
                return_datetime=datetime(2026, 7, 15, 17, 0))
    completed = db.session.get(TripTicket, tt.id)
    assert completed.status == "COMPLETED"
    assert completed.odometer_in == 1150


def test_cancel_trip(db, env):
    vehicle, driver, user = env
    svc = TripTicketService()
    tt = svc.create(
        vehicle_id=vehicle.id, driver_id=driver.id,
        destination="Batangas", purpose="Delivery",
        departure_datetime=datetime(2026, 7, 15, 8, 0),
        odometer_out=1000, user=user)
    svc.cancel(tt.id, user=user)
    assert db.session.get(TripTicket, tt.id).status == "CANCELLED"


# ── Release / complete / edit rules (UAT gap review G2 + SC-11, 2026-12-08) ─

from app.modules.transactions.trip_ticket.service import InvalidTripStateError
from app.modules.transactions.base_service import DocumentFieldError


def _trip(env, **kw):
    vehicle, driver, user = env
    args = dict(vehicle_id=vehicle.id, driver_id=driver.id,
                destination="Batangas", purpose="Delivery",
                departure_datetime=datetime(2026, 7, 15, 8, 0),
                odometer_out=1000, user=user)
    args.update(kw)
    return TripTicketService().create(**args)


def _require_tt_approval():
    from app.modules.document_config.models import DocumentType
    DocumentType.query.filter_by(code="TT").first().requires_approval = True
    _db.session.commit()


def _set_driver_mode(value):
    row = SystemParameter.query.filter_by(
        code="REQUIRE_DRIVER_FROM_MASTER").first()
    row.value = value
    _db.session.commit()


def test_release_refuses_a_never_submitted_trip_when_approval_is_required(
        db, env):
    vehicle, driver, _user = env
    _require_tt_approval()
    tt = _trip(env)
    _add_active_atd(vehicle, driver)
    with pytest.raises(InvalidTripStateError, match="(?i)approv"):
        TripTicketService().release(tt.id)
    assert _db.session.get(TripTicket, tt.id).status == "DRAFT"


def test_release_still_works_without_submit_when_no_approval_is_required(
        db, env):
    vehicle, driver, _user = env
    tt = _trip(env)
    _add_active_atd(vehicle, driver)
    TripTicketService().release(tt.id)
    assert _db.session.get(TripTicket, tt.id).status == "RELEASED"


def test_release_refuses_a_trip_that_is_not_a_draft(db, env):
    vehicle, driver, user = env
    tt = _trip(env)
    _add_active_atd(vehicle, driver)
    svc = TripTicketService()
    svc.release(tt.id)
    with pytest.raises(InvalidTripStateError):
        svc.release(tt.id)
    svc.complete(tt.id, odometer_in=1100,
                 return_datetime=datetime(2026, 7, 15, 17, 0))
    with pytest.raises(InvalidTripStateError):
        svc.release(tt.id)
    assert _db.session.get(TripTicket, tt.id).status == "COMPLETED"


def test_typed_name_trip_can_be_released_without_an_atd(db, env):
    """SC-11, client decision 2026-12-08: with REQUIRE_DRIVER_FROM_MASTER
    = NO a trip whose driver is typed in must be releasable. There is no
    master record, so there is no ATD to check against."""
    _set_driver_mode("NO")
    tt = _trip(env, driver_id=None, driver_name_manual="Pedro Typed")
    TripTicketService().release(tt.id)
    assert _db.session.get(TripTicket, tt.id).status == "RELEASED"


def test_typed_name_trip_still_needs_its_approval(db, env):
    _set_driver_mode("NO")
    _require_tt_approval()
    tt = _trip(env, driver_id=None, driver_name_manual="Pedro Typed")
    with pytest.raises(InvalidTripStateError, match="(?i)approv"):
        TripTicketService().release(tt.id)


def test_master_driver_trip_still_needs_a_valid_atd(db, env):
    _set_driver_mode("NO")
    tt = _trip(env)               # master driver chosen, no ATD
    with pytest.raises(InvalidTripStateError, match="ATD"):
        TripTicketService().release(tt.id)


def test_a_trip_with_no_driver_at_all_cannot_be_released(db, env):
    _set_driver_mode("NO")
    tt = _trip(env, driver_id=None, driver_name_manual=None)
    with pytest.raises(InvalidTripStateError, match="driver"):
        TripTicketService().release(tt.id)


def test_complete_refuses_a_trip_that_was_never_released(db, env):
    tt = _trip(env)
    with pytest.raises(InvalidTripStateError, match="released"):
        TripTicketService().complete(
            tt.id, odometer_in=1100,
            return_datetime=datetime(2026, 7, 15, 17, 0))
    rec = _db.session.get(TripTicket, tt.id)
    assert rec.status == "DRAFT" and rec.odometer_in is None


def test_complete_refuses_an_odometer_in_below_odometer_out(db, env):
    vehicle, driver, _user = env
    tt = _trip(env)
    _add_active_atd(vehicle, driver)
    svc = TripTicketService()
    svc.release(tt.id)
    with pytest.raises(InvalidTripStateError, match="Odometer In"):
        svc.complete(tt.id, odometer_in=999,
                     return_datetime=datetime(2026, 7, 15, 17, 0))
    rec = _db.session.get(TripTicket, tt.id)
    assert rec.status == "RELEASED" and rec.odometer_in is None
    svc.complete(tt.id, odometer_in=1000,          # zero-distance is fine
                 return_datetime=datetime(2026, 7, 15, 17, 0))
    assert _db.session.get(TripTicket, tt.id).status == "COMPLETED"


def test_released_trip_cannot_switch_to_a_vehicle_without_an_atd(db, env):
    vehicle, driver, _user = env
    other = VehicleService().create(
        vehicle_type_id=vehicle.vehicle_type_id, brand="Isuzu",
        model="NLR", year=2024, branch_id=vehicle.branch_id,
        conduction_number="TT-999")
    tt = _trip(env)
    _add_active_atd(vehicle, driver)
    svc = TripTicketService()
    svc.release(tt.id)
    with pytest.raises(DocumentFieldError) as exc:
        svc.update(tt.id, vehicle_id=other.id)
    assert exc.value.field == "vehicle_id"
    _db.session.expire_all()
    assert _db.session.get(TripTicket, tt.id).vehicle_id == vehicle.id


def test_released_trip_cannot_switch_to_a_driver_without_an_atd(db, env):
    vehicle, driver, _user = env
    other = DriverService().create(
        employee_number="EMP-TT2", first_name="Ben", last_name="Reyes",
        license_number="LIC-TT2", license_expiry=date(2030, 1, 1),
        license_type="PROFESSIONAL", branch_id=vehicle.branch_id,
        photo_file=tiny_jpeg_file())
    tt = _trip(env)
    _add_active_atd(vehicle, driver)
    svc = TripTicketService()
    svc.release(tt.id)
    with pytest.raises(DocumentFieldError) as exc:
        svc.update(tt.id, driver_id=other.id)
    assert exc.value.field == "driver_id"


def test_released_trip_can_switch_to_a_pair_that_has_an_atd(db, env):
    vehicle, driver, _user = env
    other = VehicleService().create(
        vehicle_type_id=vehicle.vehicle_type_id, brand="Isuzu",
        model="NLR", year=2024, branch_id=vehicle.branch_id,
        conduction_number="TT-998")
    tt = _trip(env)
    _add_active_atd(vehicle, driver)
    _add_active_atd(other, driver)
    svc = TripTicketService()
    svc.release(tt.id)
    svc.update(tt.id, vehicle_id=other.id)
    _db.session.expire_all()
    assert _db.session.get(TripTicket, tt.id).vehicle_id == other.id


def test_draft_trip_vehicle_change_is_not_atd_checked_until_release(db, env):
    vehicle, _driver, _user = env
    other = VehicleService().create(
        vehicle_type_id=vehicle.vehicle_type_id, brand="Isuzu",
        model="NLR", year=2024, branch_id=vehicle.branch_id,
        conduction_number="TT-997")
    tt = _trip(env)
    TripTicketService().update(tt.id, vehicle_id=other.id)
    _db.session.expire_all()
    assert _db.session.get(TripTicket, tt.id).vehicle_id == other.id
