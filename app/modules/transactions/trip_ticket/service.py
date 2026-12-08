"""Trip Ticket service: creation (with driver-from-master toggle) plus
the shared submit/approve/reject/return/cancel lifecycle, plus the
release/complete physical-lifecycle actions specific to Trip Tickets."""
from app.extensions import db
from app.core.numbering.numbering_service import AutoNumberingService
from app.modules.system_admin.services.system_parameter_service import (
    SystemParameterService)
from app.modules.transactions.base_service import BaseTransactionService
from app.modules.transactions.trip_ticket.models import TripTicket


class DriverRequiredError(Exception):
    pass


class InvalidTripStateError(Exception):
    pass


class TripTicketService(BaseTransactionService):
    model = TripTicket
    document_type_code = "TT"
    reference_table = "trip_tickets"
    # Edit policy (BaseTransactionService).
    update_permission = "tripticket.update"
    #: Released: the trip is under way -- still open, like an In-Progress MO.
    EDITABLE_STATUSES = ("DRAFT", "RELEASED")
    EDIT_FIELDS = {
        "vehicle_id": ("Vehicle", "id"),
        "driver_id": ("Driver", "id"),
        "driver_name_manual": ("Driver (not in master)", "text"),
        "destination": ("Destination", "text"),
        "purpose": ("Purpose", "text"),
        "departure_datetime": ("Departure", "datetime"),
        "odometer_out": ("Odometer out", "int"),
        "passengers": ("Passengers", "text"),
    }
    date_fields = (("departure_datetime", "Departure Date"),
                   ("return_datetime", "Return Date"),
                   ("created_at", "Created Date"))

    def _validate_edit(self, record, fields):
        """Same driver rule as create(): with REQUIRE_DRIVER_FROM_MASTER
        on, an edit may not leave the trip without a master driver.

        And, once the trip is RELEASED (the vehicle is on the road), a
        change of vehicle or driver must still be covered by a live ATD
        for the new pair -- the same check release() made. Without it a
        released trip could be edited onto a vehicle the driver was never
        authorised to drive (UAT gap review G2a, 2026-12-08). A DRAFT is
        not checked here: release() checks it."""
        from app.modules.transactions.base_service import DocumentFieldError
        if "driver_id" in fields:
            require_master = str(SystemParameterService().get(
                "REQUIRE_DRIVER_FROM_MASTER", default="YES")).upper() in (
                "YES", "TRUE", "1")
            if require_master and not fields["driver_id"]:
                raise DocumentFieldError(
                    "Driver must be selected from Driver Master "
                    "(REQUIRE_DRIVER_FROM_MASTER=YES).", "driver_id")

        if record.status != "RELEASED":
            return
        vehicle_id = fields.get("vehicle_id", record.vehicle_id)
        driver_id = fields.get("driver_id", record.driver_id)
        vehicle_changed = vehicle_id != record.vehicle_id
        driver_changed = driver_id != record.driver_id
        if not (vehicle_changed or driver_changed) or not driver_id:
            return
        if not self._atd_covers(driver_id, vehicle_id):
            field = "driver_id" if driver_changed else "vehicle_id"
            raise DocumentFieldError(
                "This trip is already released. No approved, active, "
                "in-date ATD authorizes this driver to use the selected "
                "vehicle.", field)

    @staticmethod
    def _atd_covers(driver_id, vehicle_id) -> bool:
        """Is there a live ATD authorising this driver for this vehicle?
        One rule for release() and for a released trip's edit."""
        from app.modules.transactions.atd.models import AuthorityToDrive
        from app.modules.transactions.atd.service import ATDService
        from app.modules.master_data.vehicle.models import Vehicle
        vehicle = db.session.get(Vehicle, vehicle_id) if vehicle_id else None
        if vehicle is None or not driver_id:
            return False
        return any(
            ATDService.authorizes_vehicle(atd, vehicle)
            for atd in AuthorityToDrive.query.filter_by(
                driver_id=driver_id, status="ACTIVE").all())

    def _requires_approval(self) -> bool:
        from app.modules.document_config.models import DocumentType
        dt = DocumentType.query.filter_by(
            code=self.document_type_code).first()
        return bool(dt and dt.requires_approval)

    def create(self, *, vehicle_id, destination, purpose, departure_datetime,
               odometer_out, user, driver_id=None, driver_name_manual=None,
               passengers=None):
        require_master = SystemParameterService().get(
            "REQUIRE_DRIVER_FROM_MASTER", default="YES")
        require_master = str(require_master).upper() in ("YES", "TRUE", "1")

        if require_master and not driver_id:
            raise DriverRequiredError(
                "Driver must be selected from Driver Master "
                "(REQUIRE_DRIVER_FROM_MASTER=YES).")
        if not require_master and not driver_id:
            driver_id = None  # manual mode: no master record used/created
        elif not require_master and driver_id:
            pass  # still allowed to pick a master driver even in manual mode

        numbering = AutoNumberingService()
        try:
            doc_number = numbering.generate(self.document_type_code)
        except Exception:
            doc_number = None

        trip = TripTicket(
            document_number=doc_number, vehicle_id=vehicle_id,
            driver_id=driver_id,
            driver_name_manual=None if driver_id else driver_name_manual,
            destination=destination, purpose=purpose,
            departure_datetime=departure_datetime,
            odometer_out=odometer_out, passengers=passengers,
            status="DRAFT", requested_by=user.id if user else None)
        db.session.add(trip)
        db.session.commit()
        return trip

    def release(self, trip_id: int):
        """Send the vehicle out.

        Gates, in order (UAT gap review G2c + SC-11, 2026-12-08):
          1. Only a DRAFT trip can be released -- a released, completed
             or cancelled one cannot be released again.
          2. Approval: a decided approval must be APPROVED; and when the
             Trip Ticket document type requires approval, a trip that was
             never submitted has no approval at all and is refused. (The
             old check only looked at an approval that already existed,
             so an un-submitted trip skipped it.)
          3. Driver: a master driver needs a live ATD for this vehicle.
             A typed-in driver (REQUIRE_DRIVER_FROM_MASTER = NO) has no
             master record and so no ATD to check -- client decision
             2026-12-08: such trips are released on their approval
             alone. A trip with no driver at all is refused.
        """
        trip = db.session.get(TripTicket, trip_id)
        if trip is None:
            raise InvalidTripStateError("That trip ticket does not exist.")
        if trip.status != "DRAFT":
            raise InvalidTripStateError(
                f"A {trip.status} trip ticket cannot be released.")
        instance = self._latest_instance(trip)
        if instance is not None and instance.status != "APPROVED":
            raise InvalidTripStateError(
                "Trip Ticket must be APPROVED before release.")
        if instance is None and self._requires_approval():
            raise InvalidTripStateError(
                "Trip Ticket must be submitted and APPROVED before release.")
        if trip.driver_id:
            if not self._atd_covers(trip.driver_id, trip.vehicle_id):
                raise InvalidTripStateError(
                    "No approved, active, in-date ATD authorizes this driver "
                    "to use the selected vehicle.")
        elif not (trip.driver_name_manual or "").strip():
            raise InvalidTripStateError(
                "A driver is required before release.")
        trip.status = "RELEASED"
        db.session.commit()
        return trip

    def complete(self, trip_id: int, odometer_in: int, return_datetime):
        """Record the vehicle's return. Only a RELEASED trip can be
        completed, and the reading in cannot be below the reading out
        (UAT gap review G2b, 2026-12-08: complete() used to accept any
        status, including a DRAFT that never left, and any reading)."""
        trip = db.session.get(TripTicket, trip_id)
        if trip is None:
            raise InvalidTripStateError("That trip ticket does not exist.")
        if trip.status != "RELEASED":
            raise InvalidTripStateError(
                f"Only a released trip can be completed; this one is "
                f"{trip.status}.")
        if (odometer_in is not None and trip.odometer_out is not None
                and odometer_in < trip.odometer_out):
            raise InvalidTripStateError(
                f"Odometer In ({odometer_in:,}) cannot be lower than "
                f"Odometer Out ({trip.odometer_out:,}).")
        trip.odometer_in = odometer_in
        trip.return_datetime = return_datetime
        trip.status = "COMPLETED"
        # Vehicle Master's Current Odometer priority (per the Vehicle
        # Module enhancement spec): Latest Completed Trip Ticket first —
        # same non-regressing safety check Maintenance Order already uses.
        if trip.vehicle and (trip.vehicle.current_odometer is None or
                             odometer_in > trip.vehicle.current_odometer):
            trip.vehicle.current_odometer = odometer_in
        db.session.commit()
        return trip
