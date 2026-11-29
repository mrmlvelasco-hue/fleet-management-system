"""Configurable creation constraint for a vehicle's identifying number.

`VehicleService.create` previously let a vehicle through with NEITHER a
plate number NOR a conduction number -- both columns are nullable at the
DB level and nothing enforced one of them being present. The bulk Excel
importer, on the other hand, hardcoded exactly this requirement with no
way to switch it off ("needs a conduction_number or a plate_number"),
inconsistent with every other creation rule in this codebase, all of
which are configurable System Parameters so a migration importing
legacy vehicles that genuinely lack both on file is not locked out.

REQUIRE_VEHICLE_IDENTIFIER (group VEHICLE, default on) brings both paths
into line: the rule now lives once, in the service, and both the React
form/API and the importer inherit it -- same pattern as
REQUIRE_EMPLOYEE_NUMBER for Driver (test_driver_creation_parameters.py).

Enforced inside the SERVICE, not the API layer or the importer alone,
so every caller agrees.
"""
import pytest

from app.modules.master_data.org.service import BranchService
from app.modules.master_data.reference.service import VehicleTypeService
from app.modules.master_data.vehicle.service import (
    InvalidVehicleDataError, VehicleService)
from app.modules.system_admin.models import SystemParameter
from app.modules.system_admin.services.system_parameter_service import (
    SystemParameterService)


def _param(db, code, value, group="VEHICLE"):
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
    return row


@pytest.fixture()
def env(db):
    branch = BranchService().create(code="BR-VPARAM", name="Param Branch")
    vt = VehicleTypeService().create(code="LV-VPARAM", name="Light",
                                     category="LIGHT")
    return branch, vt


def test_identifier_is_required_by_default_when_the_parameter_is_on(db, env):
    branch, vt = env
    _param(db, "REQUIRE_VEHICLE_IDENTIFIER", "YES")
    with pytest.raises(InvalidVehicleDataError):
        VehicleService().create(
            vehicle_type_id=vt.id, brand="Toyota", model="Vios", year=2024,
            branch_id=branch.id)


def test_identifier_can_be_waived_for_migration(db, env):
    """The point of the parameter. A legacy vehicle whose paper record
    has neither a plate nor a conduction number on file must still be
    enterable, or the migration silently loses vehicles."""
    branch, vt = env
    _param(db, "REQUIRE_VEHICLE_IDENTIFIER", "NO")
    v = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Vios", year=2024,
        branch_id=branch.id)
    assert v.id is not None
    assert v.plate_number is None
    assert v.conduction_number is None


def test_either_one_alone_satisfies_the_requirement(db, env):
    branch, vt = env
    _param(db, "REQUIRE_VEHICLE_IDENTIFIER", "YES")
    v1 = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Vios", year=2024,
        branch_id=branch.id, plate_number="VPRM-001")
    v2 = VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Vios", year=2024,
        branch_id=branch.id, conduction_number="VPRM-002")
    assert v1.id is not None and v2.id is not None


def test_waiving_the_identifier_does_not_waive_duplicate_checks(db, env):
    """Relaxing the required-ness must not relax the duplicate check --
    that one protects data integrity, not a migration concern."""
    from app.modules.master_data.vehicle.service import DuplicateVehicleError

    branch, vt = env
    _param(db, "REQUIRE_VEHICLE_IDENTIFIER", "NO")
    VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Vios", year=2024,
        branch_id=branch.id, plate_number="VPRM-DUPE")
    with pytest.raises(DuplicateVehicleError):
        VehicleService().create(
            vehicle_type_id=vt.id, brand="Honda", model="City", year=2024,
            branch_id=branch.id, plate_number="VPRM-DUPE")


def test_the_parameter_is_read_per_call_not_cached(db, env):
    """Toggling it in System Administration must take effect
    immediately."""
    branch, vt = env
    _param(db, "REQUIRE_VEHICLE_IDENTIFIER", "NO")
    VehicleService().create(
        vehicle_type_id=vt.id, brand="Toyota", model="Vios", year=2024,
        branch_id=branch.id)

    SystemParameterService().set("REQUIRE_VEHICLE_IDENTIFIER", "YES")
    with pytest.raises(InvalidVehicleDataError):
        VehicleService().create(
            vehicle_type_id=vt.id, brand="Honda", model="City", year=2024,
            branch_id=branch.id)


def test_an_absent_parameter_keeps_the_original_behaviour(db, env):
    """An install predating this feature behaves exactly as the
    importer already did: strict by default, no row present."""
    branch, vt = env
    SystemParameter.query.filter_by(code="REQUIRE_VEHICLE_IDENTIFIER").delete()
    db.session.commit()
    with pytest.raises(InvalidVehicleDataError):
        VehicleService().create(
            vehicle_type_id=vt.id, brand="Toyota", model="Vios", year=2024,
            branch_id=branch.id)
