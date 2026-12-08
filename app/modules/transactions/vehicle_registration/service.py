"""Vehicle Registration service — Philippine LTO rules: 3-year validity
for NEW registrations, 1-year for RENEWAL, Conduction Number before Plate
Number (plate is assigned to the vehicle only on registration completion),
plus expiring-registration detection for renewal reminders."""
from dateutil.relativedelta import relativedelta

from app.extensions import db
from app.core.numbering.numbering_service import AutoNumberingService
from app.modules.transactions.base_service import (
    BaseTransactionService, DocumentFieldError)
from app.modules.transactions.vehicle_registration.models import (
    VehicleRegistration)
from app.modules.master_data.vehicle.service import VehicleService
from app.core.extraction.or_number_match import match_or_number

DEFAULT_VALIDITY_YEARS = {"NEW": 3, "RENEWAL": 1}


class DuplicateActiveRegistrationError(Exception):
    pass


class NoExistingRegistrationError(Exception):
    pass


class InvalidRegistrationStateError(Exception):
    pass


class RegistrationNotApprovedError(Exception):
    """Completion attempted before the registration was approved.

    Recording the OR/CR is the LAST step -- it happens after someone has
    authorised the spend. Completing a DRAFT skips that entirely, which
    is what the client hit: a draft that had never been submitted showed
    a Complete Registration button and completed.
    """


class RegistrationDateOrderError(Exception):
    pass


class DuplicateORNumberError(Exception):
    pass


class DuplicateCRNumberError(Exception):
    pass


class MissingORNumberError(Exception):
    """OR Number is required to complete ANY registration -- every LTO
    registration transaction (NEW or RENEWAL) issues an Official
    Receipt."""


class MissingCRNumberError(Exception):
    """CR Number is required only for a NEW registration. A RENEWAL
    re-issues the OR but, per LTO practice, does not normally reissue
    the Certificate of Registration -- the vehicle keeps its original
    CR number."""


class MissingORScanError(Exception):
    """At least one active attachment tagged as the OR document is
    required to complete a registration -- the typed number alone is
    not evidence the document was actually received."""


class MissingCRScanError(Exception):
    """At least one active attachment tagged as the CR document is
    required to complete a NEW registration, mirroring
    MissingCRNumberError's NEW-only scope."""


class ORNumberOCRMismatchError(Exception):
    """Raised only when OR_NUMBER_OCR_MISMATCH_BLOCKS_COMPLETION is on
    and the OR number read off the uploaded scan does not match what
    was typed. Off by default -- see app/cli.py's seeding comment for
    why OCR mismatches warn rather than block out of the box."""


class VehicleRegistrationService(BaseTransactionService):
    model = VehicleRegistration
    document_type_code = "VR"
    reference_table = "vehicle_registrations"
    # Edit policy (BaseTransactionService). The vehicle and NEW/RENEWAL
    # type are editable like the Maintenance Order's vehicle: a change
    # re-runs the duplicate / prior-registration rules create() applies
    # (_validate_edit), excluding this registration itself.
    update_permission = "vehicleregistration.update"
    EDIT_FIELDS = {
        "vehicle_id": ("Vehicle", "id"),
        "registration_type": ("Registration type", "text"),
        "registration_date": ("Registration date", "date"),
        "validity_years": ("Validity (years)", "int"),
        "or_cr_cost": ("OR/CR cost", "money"),
        "odometer_at_registration": ("Odometer", "int"),
    }
    date_fields = (("registration_date", "Registration Date"),
                   ("expiry_date", "Expiry Date"),
                   ("created_at", "Created Date"))

    def get_finance_params(self) -> dict:
        """VAT rate and % assured value for registration computations.

        These are read from System Parameters (FINANCE group) rather than
        hardcoded, matching the legacy VEMS 'Other Setting' config (VAT
        12%, % Assured Value 10). Admins change them under System
        Administration → System Parameters with no code change, satisfying
        the 'no values shall be hardcoded' requirement.
        """
        from decimal import Decimal
        from app.modules.system_admin.services.system_parameter_service import (
            SystemParameterService)
        svc = SystemParameterService()
        return {
            "vat_rate": svc.get("VAT_RATE", Decimal("12")),
            "assured_value_pct": svc.get("ASSURED_VALUE_PCT", Decimal("10")),
        }

    def compute_vat(self, base_amount) -> "Decimal":
        """Compute VAT on a base amount using the configured VAT rate."""
        from decimal import Decimal, ROUND_HALF_UP
        if base_amount is None:
            return Decimal("0.00")
        rate = self.get_finance_params()["vat_rate"]
        vat = (Decimal(str(base_amount)) * Decimal(str(rate)) / Decimal("100"))
        return vat.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    REGISTRATION_TYPES = ("NEW", "RENEWAL")

    def _check_registration_rules(self, vehicle_id, registration_type,
                                  registration_date, exclude_id=None):
        """The NEW / RENEWAL rules shared by create() and an edit."""
        query = (VehicleRegistration.query
                 .filter_by(vehicle_id=vehicle_id)
                 .filter(VehicleRegistration.status != "CANCELLED"))
        if exclude_id is not None:
            query = query.filter(VehicleRegistration.id != exclude_id)
        existing = query.order_by(VehicleRegistration.id.desc()).all()

        if registration_type == "NEW":
            active = [r for r in existing
                     if r.expiry_date is None or r.expiry_date >= registration_date]
            if active:
                raise DuplicateActiveRegistrationError(
                    "This vehicle already has an active or pending "
                    "registration; a second NEW registration is not allowed.")
        elif registration_type == "RENEWAL":
            if not existing:
                # A vehicle MIGRATED into the system has real registration
                # history -- it just isn't a VehicleRegistration row here,
                # because the import captures it as
                # Vehicle.last_known_registration_expiry. Blocking the
                # renewal in that case forces someone to invent a fake NEW
                # registration purely to satisfy this check, which then
                # corrupts the vehicle's history and its renewal dates.
                #
                # The migrated expiry IS the prior registration for this
                # purpose, so it's accepted as evidence. A vehicle with
                # neither a registration row nor a migrated expiry has
                # genuinely never been registered, and is still correctly
                # rejected.
                from app.modules.master_data.vehicle.models import Vehicle
                vehicle = db.session.get(Vehicle, vehicle_id)
                migrated_expiry = getattr(
                    vehicle, "last_known_registration_expiry", None)
                if migrated_expiry is None:
                    raise NoExistingRegistrationError(
                        "A RENEWAL requires an existing prior registration "
                        "for this vehicle. If this vehicle was migrated "
                        "into the system, set its Last Known Registration "
                        "Expiry on the vehicle record first, or raise this "
                        "as a NEW registration instead.")

    def _validate_edit(self, record, fields):
        """A changed vehicle, type or date re-runs the creation rules
        against the vehicle's OTHER registrations; the error is pinned to
        the field that moved (vehicle first, then type, then date)."""
        from app.modules.master_data.vehicle.models import Vehicle
        if "vehicle_id" in fields:
            if (fields["vehicle_id"] is None
                    or db.session.get(Vehicle, fields["vehicle_id"]) is None):
                raise DocumentFieldError("Select a vehicle.", "vehicle_id")
        if "registration_type" in fields:
            value = (fields["registration_type"] or "").strip().upper()
            if value not in self.REGISTRATION_TYPES:
                raise DocumentFieldError(
                    "Registration type must be NEW or RENEWAL.",
                    "registration_type")
            fields["registration_type"] = value
        if "registration_date" in fields and fields["registration_date"] is None:
            raise DocumentFieldError("Registration date is required.",
                                     "registration_date")
        moved = [k for k in ("vehicle_id", "registration_type",
                             "registration_date")
                 if k in fields and fields[k] != getattr(record, k)]
        if not moved:
            return
        new = lambda k: fields.get(k, getattr(record, k))  # noqa: E731
        try:
            self._check_registration_rules(
                new("vehicle_id"), new("registration_type"),
                new("registration_date"), exclude_id=record.id)
        except (DuplicateActiveRegistrationError,
                NoExistingRegistrationError) as exc:
            raise DocumentFieldError(str(exc), moved[0]) from exc

    def _after_edit(self, record, fields):
        """The expiry is derived, exactly as create() derives it."""
        if "registration_date" in fields or "validity_years" in fields:
            if not record.validity_years:
                record.validity_years = DEFAULT_VALIDITY_YEARS.get(
                    record.registration_type, 1)
            if record.registration_date:
                record.expiry_date = record.registration_date + relativedelta(
                    years=record.validity_years)

    def create(self, *, vehicle_id, registration_type, registration_date,
               user, validity_years=None, or_cr_cost=None,
               odometer_at_registration=None):
        self._check_registration_rules(vehicle_id, registration_type,
                                       registration_date)

        from app.modules.registration_config.service import (
            RegistrationTemplateService)
        from app.modules.transactions.vehicle_registration.models import (
            RegistrationTransactionChecklistItem)
        vehicle = VehicleService().get(vehicle_id)
        template = (RegistrationTemplateService().find_applicable(vehicle)
                   if vehicle else None)

        # KI-19: the matched template's "Interval (Years)" used to be
        # ignored entirely -- only an explicit validity_years argument
        # or the hardcoded DEFAULT_VALIDITY_YEARS ever took effect. An
        # explicit validity_years (the user overriding it on the form)
        # still wins; absent that, the template's own interval is the
        # next most specific source, falling back to the old default
        # only when neither applies.
        validity_years = (validity_years or (template.interval_years
                                             if template else None)
                          or DEFAULT_VALIDITY_YEARS.get(registration_type, 1))
        expiry_date = registration_date + relativedelta(years=validity_years)

        numbering = AutoNumberingService()
        try:
            doc_number = numbering.generate(self.document_type_code)
        except Exception:
            doc_number = None

        reg = VehicleRegistration(
            document_number=doc_number, vehicle_id=vehicle_id,
            registration_type=registration_type,
            registration_date=registration_date,
            validity_years=validity_years, expiry_date=expiry_date,
            or_cr_cost=or_cr_cost,
            odometer_at_registration=odometer_at_registration,
            status="DRAFT", requested_by=user.id if user else None)
        db.session.add(reg)
        db.session.flush()

        if template and template.checklist_items:
            for i in template.checklist_items:
                db.session.add(RegistrationTransactionChecklistItem(
                    registration_id=reg.id, activity_code=i.activity_code,
                    activity_description=i.activity_description,
                    sort_order=i.sort_order))

        db.session.commit()
        return reg

    def toggle_checklist_item(self, item_id: int, done: bool, user):
        from datetime import datetime, timezone
        from app.modules.transactions.vehicle_registration.models import (
            RegistrationTransactionChecklistItem)
        item = db.session.get(RegistrationTransactionChecklistItem, item_id)
        if item.registration.status == "COMPLETED":
            raise InvalidRegistrationStateError(
                "Checklist items can no longer be updated once the "
                "registration is completed.")
        item.is_done = done
        item.done_by = user.id if done and user else None
        item.done_at = datetime.now(timezone.utc) if done else None
        db.session.commit()
        return item

    def _requires_approval(self) -> bool:
        """Whether the Vehicle Registration document type needs approval.

        Read from Document Type rather than hardcoded, per "no values
        shall be hardcoded". A client who configures registration as
        needing no approval must still be able to complete a draft
        directly -- which is exactly how tire transactions already
        behave.

        Must look up the SAME code create()/submit() use
        (self.document_type_code, "VR"). It used to look up
        "VEHICLEREGISTRATION", which nothing in the system creates, so
        this always answered False and an unapproved draft could be
        completed (KI-03; the same mistake KI-04 fixed in Vehicle
        Movement).
        """
        from app.modules.document_config.models import DocumentType
        dt = DocumentType.query.filter_by(
            code=self.document_type_code).first()
        return bool(dt and dt.requires_approval)

    #: Lookup codes (ATTACHMENT_DOC_TYPE) identifying the OR and CR scans
    #: among a registration's attachments. The existing, already-seeded
    #: codes are reused rather than inventing a combined one -- client
    #: decision, 2026-11-09.
    OR_SCAN_DOCUMENT_TYPE = "OR"
    CR_SCAN_DOCUMENT_TYPE = "CR"

    def complete(self, registration_id: int, *, or_number, cr_number,
                plate_number=None):
        reg = db.session.get(VehicleRegistration, registration_id)

        # Approval gate.
        #
        # complete() previously set status = COMPLETED from ANY state,
        # so a DRAFT that had never been submitted could be completed --
        # an approval bypass on the one document where the approval is
        # the point. Found in the client's own walkthrough.
        #
        # Terminal states are refused regardless of approval: a
        # COMPLETED record re-completed would re-assign the plate and
        # overwrite issued document numbers, and a CANCELLED one should
        # not come back to life.
        if reg is None:
            raise RegistrationNotApprovedError(
                "That registration does not exist.")
        if reg.status in ("COMPLETED", "CANCELLED"):
            raise RegistrationNotApprovedError(
                f"This registration is already {reg.status.lower()} and "
                f"cannot be completed again.")
        # The approval is read from the approval instance, not from
        # reg.status: a registration's stored status stays DRAFT through
        # approval ("Approved" is resolved for display from the
        # instance), so comparing reg.status with "APPROVED" would refuse
        # every approved registration once the lookup above is right.
        instance = self._latest_instance(reg)
        if self._requires_approval() and (
                instance is None or instance.status != "APPROVED"):
            raise RegistrationNotApprovedError(
                "This registration has not been approved yet. Enter the "
                "estimated cost, submit it for approval, and record the "
                "OR/CR once it is approved.")

        # Rule: a COMPLETED record can never have its registration date
        # after its own expiry date — that would mean the certificate
        # expired before it was even issued, always a data-entry error.
        if (reg.registration_date and reg.expiry_date
                and reg.registration_date > reg.expiry_date):
            raise RegistrationDateOrderError(
                f"Registration date ({reg.registration_date}) cannot be "
                f"after the expiry date ({reg.expiry_date}).")

        # Rule: OR Number is required to complete ANY registration -- an
        # Official Receipt is always issued. CR Number is required only
        # for a NEW registration: LTO practice re-issues the OR on a
        # RENEWAL but does not normally re-issue the CR, so requiring it
        # on every renewal would block a legitimate completion (client
        # correction to the original spec, 2026-11-09).
        or_number = (or_number or "").strip() or None
        cr_number = (cr_number or "").strip() or None
        if not or_number:
            raise MissingORNumberError("OR Number is required to complete "
                                       "this registration.")
        if reg.registration_type == "NEW" and not cr_number:
            raise MissingCRNumberError("CR Number is required to complete "
                                       "a NEW registration.")

        # Rule: OR/CR numbers must be unique across all registrations —
        # each is a real, physically-issued government document number,
        # so a duplicate almost always means the same document was
        # entered twice or copy-pasted from another vehicle's record by
        # mistake.
        if or_number:
            dup = (VehicleRegistration.query
                  .filter(VehicleRegistration.or_number == or_number,
                         VehicleRegistration.id != registration_id)
                  .first())
            if dup is not None:
                raise DuplicateORNumberError(
                    f"OR Number '{or_number}' is already used by "
                    f"registration {dup.document_number or dup.id} "
                    f"(vehicle: {dup.vehicle.plate_number or dup.vehicle.conduction_number if dup.vehicle else '—'}).")
        if cr_number:
            dup = (VehicleRegistration.query
                  .filter(VehicleRegistration.cr_number == cr_number,
                         VehicleRegistration.id != registration_id)
                  .first())
            if dup is not None:
                raise DuplicateCRNumberError(
                    f"CR Number '{cr_number}' is already used by "
                    f"registration {dup.document_number or dup.id} "
                    f"(vehicle: {dup.vehicle.plate_number or dup.vehicle.conduction_number if dup.vehicle else '—'}).")

        # Rule: the typed number alone is not evidence the document was
        # actually received -- at least one active attachment tagged as
        # the OR scan is required (and the CR scan, only for NEW),
        # mirroring the number requirements above.
        from app.core.attachments.attachment_service import (
            AttachmentService)
        attachments = AttachmentService().list_for(
            self.reference_table, registration_id)
        or_scan = next((a for a in attachments
                       if a.document_type == self.OR_SCAN_DOCUMENT_TYPE),
                      None)
        if or_scan is None:
            raise MissingORScanError(
                "An uploaded OR scan is required to complete this "
                "registration. Attach it and tag it as 'OR'.")
        if reg.registration_type == "NEW" and not any(
                a.document_type == self.CR_SCAN_DOCUMENT_TYPE
                for a in attachments):
            raise MissingCRScanError(
                "An uploaded CR scan is required to complete a NEW "
                "registration. Attach it and tag it as 'CR'.")

        # OR-number OCR check (client request, 2026-11-09): does the
        # typed OR number appear anywhere on the uploaded OR scan?
        # Whether a mismatch BLOCKS completion or only WARNS is a client
        # policy choice, not hardcoded -- see app/cli.py's seeding of
        # OR_NUMBER_OCR_MISMATCH_BLOCKS_COMPLETION (default: warn only).
        # An unreadable scan (ORMatchResult.matched is None) is never
        # treated as a mismatch either way.
        or_number_ocr_warning = None
        content = AttachmentService().get_bytes(or_scan)
        if content:
            result = match_or_number(content, or_scan.mime_type, or_number)
            if result.matched is False:
                from app.modules.system_admin.services.system_parameter_service import (
                    SystemParameterService)
                blocks = SystemParameterService().get(
                    "OR_NUMBER_OCR_MISMATCH_BLOCKS_COMPLETION", False)
                if blocks:
                    raise ORNumberOCRMismatchError(result.note)
                or_number_ocr_warning = result.note

        reg.or_number = or_number
        reg.cr_number = cr_number
        if plate_number:
            reg.plate_number = plate_number
            VehicleService().assign_plate(reg.vehicle_id, plate_number)
        reg.status = "COMPLETED"

        # Reported from UAT 2026-10-20: OR/CR entered here, but "the
        # vehicle info are not updated". Vehicle.cr_number and
        # Vehicle.last_known_registration_expiry are read directly
        # elsewhere (MO prints' vehicle_cr_number; the Vehicle Detail
        # screen's Identification & Compliance panel) -- this
        # registration becoming the vehicle's newest completed one
        # must keep both current, the same as a manual data-migration
        # entry would.
        #
        # Only overwritten when the new value is non-blank -- found
        # alongside this feature: a RENEWAL legitimately has no new CR
        # number, and the old unconditional assignment wiped the
        # vehicle's real, previously-recorded CR number to blank on
        # every renewal.
        from app.modules.master_data.vehicle.models import Vehicle
        vehicle = db.session.get(Vehicle, reg.vehicle_id)
        if vehicle is not None:
            if or_number:
                vehicle.or_number = or_number
            if cr_number:
                vehicle.cr_number = cr_number
            vehicle.last_known_registration_expiry = reg.expiry_date

        db.session.commit()
        if or_number_ocr_warning:
            # Transient, not persisted -- same pattern as
            # Attachment.scan_quality in attachment_service.py. Read via
            # getattr(..., None) by callers, since it is absent whenever
            # there was nothing to warn about.
            reg.or_number_ocr_warning = or_number_ocr_warning
        return reg

    def get_expiring_registrations(self, days_ahead: int = 30,
                                   as_of_date=None) -> list:
        """Return {registration, vehicle, days_remaining} for the latest
        COMPLETED registration per vehicle that expires within the window
        (or has already expired)."""
        from datetime import date as _date
        as_of_date = as_of_date or _date.today()
        results = []
        completed = (VehicleRegistration.query
                    .filter_by(status="COMPLETED")
                    .filter(VehicleRegistration.expiry_date.isnot(None))
                    .order_by(VehicleRegistration.expiry_date.asc())
                    .all())
        latest_by_vehicle = {}
        for reg in completed:
            latest_by_vehicle[reg.vehicle_id] = reg  # keep the latest seen
        for reg in latest_by_vehicle.values():
            days_remaining = (reg.expiry_date - as_of_date).days
            if days_remaining <= days_ahead:
                results.append({
                    "registration": reg, "vehicle": reg.vehicle,
                    "days_remaining": days_remaining})
        return results
