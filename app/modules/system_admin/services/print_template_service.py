"""Print templates: storage, editing, and token resolution.

The body of a printed document (currently the Oath of Undertaking that
accompanies a Vehicle Assignment Memo) is company policy text, so it is
stored and edited rather than compiled in. Tokens let one stored body
serve every vehicle and assignee.

Token behaviour is deliberately forgiving in one direction and strict in
the other:

  * An UNKNOWN token is left exactly as written. A typo in a hand-edited
    clause then shows up as `{ASIGNEE_NAME}` on the paper, which someone
    will notice and fix. Silently deleting it would leave a blank in a
    signed undertaking -- a far worse failure, because nobody can see
    that anything is missing.
  * A KNOWN token with no value renders as an em dash, never the word
    "None", which would read as a deliberate statement on a legal form.
"""
import html

from app.extensions import db
from app.modules.system_admin.models import PrintTemplate

DASH = "\u2014"

#: Built-in defaults, used to seed the table AND as a fallback when the
#: row is absent -- a fresh install, or a database seeded before this
#: feature existed, must still be able to print the undertaking. The
#: same pattern LookupService uses for its module-level registry.
PRINT_TEMPLATE_DEFAULTS = {
    # The CODE stays OATH_OF_UNDERTAKING even though the document is
    # now titled "Vehicle Use Agreement": it is the key every existing
    # deployment's stored row is filed under, and renaming it would
    # orphan the wording a fleet manager has already edited. Only what
    # people read changed.
    "OATH_OF_UNDERTAKING": (
        "Vehicle Use Agreement",
        "Signed by the assignee and issued with every Vehicle "
        "Assignment Memo.",
        # Replaced on 2026-12-05 with the client's own Appendix A
        # (EDL Group of Companies Vehicle Use Agreement), transcribed
        # from the signed policy as issued -- wording left exactly as
        # the client wrote it, grammar and all, because this is the
        # text an assignee signs. Only the company blank is tokenised.
        # The VAM's own approver footer and CONFORME page are untouched.
        """<p>I hereby acknowledge that I have been granted permission to operate a
company-owned vehicle for the purpose of conducting business transactions for
<strong>{COMPANY_NAME}</strong>.</p>

<p>I fully understand that the assigned vehicle to me should be regularly maintained
and serviced. Further, it is agreed that I will operate the company vehicles in a safe
and proper manner.</p>

<p>I fully understand I am required to maintain a valid driver&#39;s license. Further, I
herewith grant EDL Group of Companies via its insurer the right to investigate my motor
vehicle driving record any time. My current driver&#39;s license was issued on
____________ with expiry date on {LICENSE_EXPIRY} and my license ID No. is {LICENSE_NO}.</p>

<p><strong><u>Note:</u></strong> Attached is an enlarged clear copy of my valid
driver&#39;s license</p>

<blockquote><p><strong><u>Note:</u></strong> Every time your driver&#39;s license number
changes, is renewed, or you relocate to a different area, you will need to resubmit a
Vehicle Use Agreement and attach a copy of your ____________.</p></blockquote>

<p><strong>All employees operating a company owned vehicle agree to operate the vehicle
according to the following guidelines. Failure to adhere to these guidelines may result
in revocation of an employee&#39;s privilege to operate company vehicles, suspension or
termination under some circumstances.</strong></p>

<ul>
<li>Employee should comply and adhere to the company&#39;s Corporate Fleet Maintenance Policy and Fleet Card Policy.</li>
<li>Employee must maintain a proper and current driver&#39;s license for the type of company vehicle that they are operating and notify management immediately if they no longer have a valid license. At any given time, employee is not allowed to drive company vehicle if they are not authorized to operate/drive such vehicle or if an authorized personnel&#39;s driver&#39;s license is already expired.</li>
<li>Employee will notify the company of any citations received while operating a company vehicle.</li>
<li>Employee is responsible for maintaining a Motor Vehicle Record within established company guidelines.</li>
<li>Employee must follow generally accepted safe driving practices and obey traffic regulations. Employee will ensure that all occupants of a company owned vehicle are properly wearing safety belts while the vehicle is in motion.</li>
<li>All company vehicle is provided to authorized employee as part of his/her duties &amp; responsibilities, privilege/benefits and as a means to efficiently serve his customer or his department. Company issued vehicles must be used for <strong>official business</strong> transactions only.</li>
<li>Unauthorized use and allowing unauthorized passenger/s not connected to the company is a direct violation of this vehicle use agreement and employee concerned will be sanctioned according to the provisions of the code of excellence.</li>
<li><strong>Authorized</strong> or <strong>Unauthorized personal use of company vehicle</strong> will be the responsibility and to the account of the concerned employee, this will includes gasoline, parking fees, violation fees, toll fees, etc. In case of any accident that resulted to damages to life and properties, will be the responsibility and accountability of the employee.</li>
<li>In some cases, prior approval from direct department head or direct superior must be secured citing the purpose of use.</li>
<li>Personal use of company assigned vehicle is only allowed to an authorized employee by first securing the approval and authorization from his/her respective department head/direct superior. All expenses incurred such as gasoline, parking fees, violation fees, toll fees, etc. will be to the account of the employee. (Note: Authorization will be granted if it is an issue of emergency requirement and compelling or justifiable reason of using company vehicle).</li>
<li>Employee is responsible for ensuring that the vehicle is properly maintained. This includes having the vehicle serviced at regular service intervals by a qualified mechanic duly approved by the Corporate Fleet and Maintenance Manager. In the event that an employee used his personal fund for the repair and maintenance with prior approval from his department head, the company will reimburse the employee for the cost of vehicle repair and maintenance.</li>
<li>For vehicle turnover or transfer, a &quot;<strong>Turnover Checklist Form</strong>&quot; and &quot;<strong>Asset Transfer Form</strong>&quot; must be completed by the Fleet Maintenance Department and to be concurred by the receiver/user of the company vehicle during turnover of new or existing company vehicle or transfer of company vehicle to a new assignee. Vehicle transfer should always be coordinated and duly approved by the department head and concurrent approval by the Fleet Maintenance Manager.</li>
<li>Traffic and parking violations incurred by an employee while operating a company owned vehicle, will be charged accordingly to the concerned employee.</li>
<li>Employee must report any form of accidents within 12 hours of the occurrence to their respective department head and the fleet maintenance manager. Employee will be responsible to pay any deductible every payroll in the event an accident is deemed avoidable. Any employee who is found to be negligent of the vehicle assigned to him/her must be held accountable and liable.</li>
<li>Participation fee for any incident of vehicle accidents will be charged right away to the employee involved and will be applied to every scheduled payroll by signing an &quot;authority to deduct&quot; instruction with finance department citing the term of payment.</li>
<li>Employee is not allowed to make any modification or install equipment or accessories (ex. CD player, stereos, speakers, cellular phones, etc.) to any company owned vehicles without prior approval from his/her department head/direct superior. Any approved modification or installation of equipment or accessories must be properly documented and presented to the department head and fleet maintenance manager for confirmation.</li>
<li>Any modification or installation of equipment and accessories without the prior knowledge and approval of management is deemed as violation of the vehicle use policy.</li>
<li>Vehicles are not to be loaned to any employees not allowed to operate company vehicles. No non-employees are allowed to operate company vehicles. Unauthorized use of company vehicle other than an authorized employee is not allowed. Only authorized employees of EDL Group of companies are only allowed to operate company owned vehicles.</li>
<li>Towing of mobile homes, travel trailers, or any type of recreational or utility trailer is prohibited, unless cleared and approved by management.</li>
<li>Employee is responsible for parking cars in safe, secured and legal areas off-public ways. It is the responsibility of the authorized employee to ensure that his assigned vehicle is parked safely and in designated parking areas only.</li>
<li>Cost of repair and maintenance incurred due to negligence such as engine overheat, running on flat tire, lack of engine oil, etc. will be charged to the employee and be subjected to company policy on the use of vehicle and will be sanctioned according to the provisions of the code of excellence.</li>
<li>The use of alcohol and controlled substances prior to and during operation of any company vehicle is prohibited. Any employee found or proven to be driving company vehicles under the influence of drugs/liquor will be sanctioned indefinitely and can cause separation from the company.</li>
<li>Unauthorized loading of any hazardous substances, chemicals or dangerous goods or drugs (as defined by law) are prohibited from being carried in a company vehicle. Any employee found to be performing this act will be sanctioned according to the provisions of the code of excellence.</li>
<li>Employee who are assigned in their respective area are expected to be within their area of responsibility or territorial coverage at all times. Travelling outside their designated territory must be justified and approved by their respective department head. At any given time, employee must be within their assigned territory.</li>
<li><strong><u>Surrender of Company Property</u></strong>. Promptly upon termination of contract, resignation, suspension or under investigation by the Company for any reason or as instructed by management, employee shall return to the Company (a) all keys, fleet card, <strong>vehicles</strong>, and other properties (b) all other records, accountable forms, receipts, invoices, business plans, financial statements, manuals, memoranda, customer lists, correspondence, reports, records, charts, advertising materials, and other data or property that pertains to the business of the Company, whether in paper, electronic, or other forms; and (c) all Confidential Information and documents of the company. Employee shall not retain or cause to be retained any copies of the foregoing. Employee hereby agrees that all of the foregoing shall be and remain the property of the Company and be subject at all times to its discretion and control. If any reason for surrendering the assigned vehicle, it is expected that the unit will be returned to its original estate.</li>
</ul>

<p>I fully understand and read the articles of this agreement and company fleet
maintenance policy. I agree to comply with all the provisions that is embodied in this
vehicle use agreement.</p>""",
        "A4",
    ),
}

#: Every body_html each PRINT_TEMPLATE_DEFAULTS code has EVER held,
#: oldest first, not counting the current one in PRINT_TEMPLATE_DEFAULTS
#: itself -- used only by `flask templates reset` to tell "this row
#: still matches something this tool seeded at some point" (safe to
#: overwrite) apart from "someone has since hand-edited this in
#: System Administration" (leave alone unless --force). Not consulted
#: by `get` or `render`; this is history, not a fallback.
PRINT_TEMPLATE_PREVIOUS_DEFAULTS = {
    # OATH_OF_UNDERTAKING: the original generic text, then the
    # client's Appendix A (EDL Group Vehicle Use Agreement) as
    # first transcribed 2026-12-05 -- superseded the same day by a
    # second pass that tokenises the licence number/expiry blanks
    # instead of leaving all three as literal underscores.
    "OATH_OF_UNDERTAKING": (
        "<p>As an assignee of a company vehicle with VAM no. <strong>{VAM_NO}</strong> for\n<strong>{VEHICLE_MODEL} / {VEHICLE_YEAR}</strong>, with Plate No.\n<strong>{PLATE_NO}</strong>, I hereby agree to abide with the following company\nregulations:</p>\n\n<ol>\n<li>The company vehicle is assigned to me, <strong>{ASSIGNEE_NAME}</strong>.</li>\n<li>Responsible for the daily check-up and upkeep of the vehicle to ensure that it is roadworthy and projects a good image of the company.</li>\n<li>Responsible for the PM service &amp; corrective repair scheduling, implementation and pull-out of the vehicle from the authorized auto shop, in coordination with the Fleet Services representative, covered by a Work Order and an approved Purchase Request. All replaced parts must be turned over to Fleet Services for proper disposal.</li>\n<li>For a vehicle with a gasoline engine, the assignee must only use unleaded fuel with RON 91 or higher.</li>\n<li>Must not lease, sell, transfer, mortgage, pledge or loan the vehicle.</li>\n<li>Assigned tools such as jack and tire wrench must not be removed from the vehicle. Any tool lost or unaccounted for must be replaced by the assignee or charged to their account.</li>\n<li>Replacement of high-value items such as radiator, starter, alternator, compressor or shock absorber not included in the approved Purchase Request must have prior approval from the Fleet Manager.</li>\n<li>Must obtain a copy of the invoice or receipt for any servicing or repair performed and forward it to Fleet Services for recording of activities and expenses, and for payment processing. Invoices must be addressed to {COMPANY_NAME}.</li>\n<li>Must ensure that no part, accessory or logo is removed, changed or modified, and that the body colour is not altered in any way affecting its standard design, performance or original colour.</li>\n<li>Installation of accessories that are not original parts and that may damage or alter related parts requires the approval of Fleet Services.</li>\n<li>Delegated use of the vehicle is allowed only for official use by a company-authorized driver and must be covered by a Vehicle Trip Ticket signed by the assignee. Lending the vehicle to any other person is prohibited.</li>\n<li>Must read and be aware of the Vehicular Accident Policy and its implementing guidelines and procedures.</li>\n<li>Any accident or damage involving the vehicle, or loss of any part, accessory or regulated safety item, must be reported within 48 hours to the Fleet Manager, HR Manager and the immediate superior. Failure to report is subject to disciplinary action.</li>\n<li>The company reserves the right to charge the assignee in whole or in part for repair costs arising from an accident caused by their negligence, or where the unit was driven by an unauthorized person. No repair work may be done without prior approval of Fleet Services.</li>\n<li>A PM service vehicle will only be used for PM servicing of assigned company-owned vehicles.</li>\n<li>Car washing of the assigned unit is allowed during its PM servicing; washing done between PM services is for the assignee's account.</li>\n<li>An assignee resigning from the company must provide a copy of the resignation letter to Fleet Services and personally surrender the vehicle at the end of their last working day. The unit will be inspected prior to clearance.</li>\n<li>The company reserves the right to reassign this vehicle to any eligible employee during its serviceable life.</li>\n<li>Must hold a valid driver's licence with the correct restriction code and strictly observe all traffic rules and government requirements when operating the company vehicle.</li>\n<li>Must ensure photocopies of the Certificate of Registration (CR No. {CR_NO}) and Official Receipt (OR No. {OR_NO}) of the updated vehicle registration are kept inside the vehicle at all times.</li>\n<li>Responsible for the installation of LTO stickers on the upper right portion of the windshield and on the licence plates, or as otherwise required by law.</li>\n<li>Must read the Owner's Manual and Warranty Booklet and follow all instructions therein regarding proper operation and maintenance of the vehicle.</li>\n</ol>",
        '<p>I hereby acknowledge that I have been granted permission to operate a\ncompany-owned vehicle for the purpose of conducting business transactions for\n<strong>{COMPANY_NAME}</strong>.</p>\n\n<p>I fully understand that the assigned vehicle to me should be regularly maintained\nand serviced. Further, it is agreed that I will operate the company vehicles in a safe\nand proper manner.</p>\n\n<p>I fully understand I am required to maintain a valid driver&#39;s license. Further, I\nherewith grant EDL Group of Companies via its insurer the right to investigate my motor\nvehicle driving record any time. My current driver&#39;s license was issued on\n____________ with expiry date on ____________ and my license ID No. is ____________.</p>\n\n<p><strong><u>Note:</u></strong> Attached is an enlarged clear copy of my valid\ndriver&#39;s license</p>\n\n<blockquote><p><strong><u>Note:</u></strong> Every time your driver&#39;s license number\nchanges, is renewed, or you relocate to a different area, you will need to resubmit a\nVehicle Use Agreement and attach a copy of your ____________.</p></blockquote>\n\n<p><strong>All employees operating a company owned vehicle agree to operate the vehicle\naccording to the following guidelines. Failure to adhere to these guidelines may result\nin revocation of an employee&#39;s privilege to operate company vehicles, suspension or\ntermination under some circumstances.</strong></p>\n\n<ul>\n<li>Employee should comply and adhere to the company&#39;s Corporate Fleet Maintenance Policy and Fleet Card Policy.</li>\n<li>Employee must maintain a proper and current driver&#39;s license for the type of company vehicle that they are operating and notify management immediately if they no longer have a valid license. At any given time, employee is not allowed to drive company vehicle if they are not authorized to operate/drive such vehicle or if an authorized personnel&#39;s driver&#39;s license is already expired.</li>\n<li>Employee will notify the company of any citations received while operating a company vehicle.</li>\n<li>Employee is responsible for maintaining a Motor Vehicle Record within established company guidelines.</li>\n<li>Employee must follow generally accepted safe driving practices and obey traffic regulations. Employee will ensure that all occupants of a company owned vehicle are properly wearing safety belts while the vehicle is in motion.</li>\n<li>All company vehicle is provided to authorized employee as part of his/her duties &amp; responsibilities, privilege/benefits and as a means to efficiently serve his customer or his department. Company issued vehicles must be used for <strong>official business</strong> transactions only.</li>\n<li>Unauthorized use and allowing unauthorized passenger/s not connected to the company is a direct violation of this vehicle use agreement and employee concerned will be sanctioned according to the provisions of the code of excellence.</li>\n<li><strong>Authorized</strong> or <strong>Unauthorized personal use of company vehicle</strong> will be the responsibility and to the account of the concerned employee, this will includes gasoline, parking fees, violation fees, toll fees, etc. In case of any accident that resulted to damages to life and properties, will be the responsibility and accountability of the employee.</li>\n<li>In some cases, prior approval from direct department head or direct superior must be secured citing the purpose of use.</li>\n<li>Personal use of company assigned vehicle is only allowed to an authorized employee by first securing the approval and authorization from his/her respective department head/direct superior. All expenses incurred such as gasoline, parking fees, violation fees, toll fees, etc. will be to the account of the employee. (Note: Authorization will be granted if it is an issue of emergency requirement and compelling or justifiable reason of using company vehicle).</li>\n<li>Employee is responsible for ensuring that the vehicle is properly maintained. This includes having the vehicle serviced at regular service intervals by a qualified mechanic duly approved by the Corporate Fleet and Maintenance Manager. In the event that an employee used his personal fund for the repair and maintenance with prior approval from his department head, the company will reimburse the employee for the cost of vehicle repair and maintenance.</li>\n<li>For vehicle turnover or transfer, a &quot;<strong>Turnover Checklist Form</strong>&quot; and &quot;<strong>Asset Transfer Form</strong>&quot; must be completed by the Fleet Maintenance Department and to be concurred by the receiver/user of the company vehicle during turnover of new or existing company vehicle or transfer of company vehicle to a new assignee. Vehicle transfer should always be coordinated and duly approved by the department head and concurrent approval by the Fleet Maintenance Manager.</li>\n<li>Traffic and parking violations incurred by an employee while operating a company owned vehicle, will be charged accordingly to the concerned employee.</li>\n<li>Employee must report any form of accidents within 12 hours of the occurrence to their respective department head and the fleet maintenance manager. Employee will be responsible to pay any deductible every payroll in the event an accident is deemed avoidable. Any employee who is found to be negligent of the vehicle assigned to him/her must be held accountable and liable.</li>\n<li>Participation fee for any incident of vehicle accidents will be charged right away to the employee involved and will be applied to every scheduled payroll by signing an &quot;authority to deduct&quot; instruction with finance department citing the term of payment.</li>\n<li>Employee is not allowed to make any modification or install equipment or accessories (ex. CD player, stereos, speakers, cellular phones, etc.) to any company owned vehicles without prior approval from his/her department head/direct superior. Any approved modification or installation of equipment or accessories must be properly documented and presented to the department head and fleet maintenance manager for confirmation.</li>\n<li>Any modification or installation of equipment and accessories without the prior knowledge and approval of management is deemed as violation of the vehicle use policy.</li>\n<li>Vehicles are not to be loaned to any employees not allowed to operate company vehicles. No non-employees are allowed to operate company vehicles. Unauthorized use of company vehicle other than an authorized employee is not allowed. Only authorized employees of EDL Group of companies are only allowed to operate company owned vehicles.</li>\n<li>Towing of mobile homes, travel trailers, or any type of recreational or utility trailer is prohibited, unless cleared and approved by management.</li>\n<li>Employee is responsible for parking cars in safe, secured and legal areas off-public ways. It is the responsibility of the authorized employee to ensure that his assigned vehicle is parked safely and in designated parking areas only.</li>\n<li>Cost of repair and maintenance incurred due to negligence such as engine overheat, running on flat tire, lack of engine oil, etc. will be charged to the employee and be subjected to company policy on the use of vehicle and will be sanctioned according to the provisions of the code of excellence.</li>\n<li>The use of alcohol and controlled substances prior to and during operation of any company vehicle is prohibited. Any employee found or proven to be driving company vehicles under the influence of drugs/liquor will be sanctioned indefinitely and can cause separation from the company.</li>\n<li>Unauthorized loading of any hazardous substances, chemicals or dangerous goods or drugs (as defined by law) are prohibited from being carried in a company vehicle. Any employee found to be performing this act will be sanctioned according to the provisions of the code of excellence.</li>\n<li>Employee who are assigned in their respective area are expected to be within their area of responsibility or territorial coverage at all times. Travelling outside their designated territory must be justified and approved by their respective department head. At any given time, employee must be within their assigned territory.</li>\n<li><strong><u>Surrender of Company Property</u></strong>. Promptly upon termination of contract, resignation, suspension or under investigation by the Company for any reason or as instructed by management, employee shall return to the Company (a) all keys, fleet card, <strong>vehicles</strong>, and other properties (b) all other records, accountable forms, receipts, invoices, business plans, financial statements, manuals, memoranda, customer lists, correspondence, reports, records, charts, advertising materials, and other data or property that pertains to the business of the Company, whether in paper, electronic, or other forms; and (c) all Confidential Information and documents of the company. Employee shall not retain or cause to be retained any copies of the foregoing. Employee hereby agrees that all of the foregoing shall be and remain the property of the Company and be subject at all times to its discretion and control. If any reason for surrendering the assigned vehicle, it is expected that the unit will be returned to its original estate.</li>\n</ul>\n\n<p>I fully understand and read the articles of this agreement and company fleet\nmaintenance policy. I agree to comply with all the provisions that is embodied in this\nvehicle use agreement.</p>',
    ),
}


class InvalidPaperSizeError(ValueError):
    """Raised when a save would store a paper size the print CSS has no
    @page rule for -- caught at the service rather than producing a
    document that silently prints at the wrong size."""


def _v(value):
    """A token's rendered value: never None, never the literal 'None'."""
    if value is None:
        return DASH
    text = str(value).strip()
    return text if text else DASH


class PrintTemplateService:

    #: token -> what it means, published for the edit screen so the
    #: fleet manager is not guessing at names.
    TOKENS = (
        ("{ASSIGNEE_NAME}", "Full name of the person the vehicle is assigned to"),
        ("{ASSIGNEE_POSITION}", "Assignee's position / job title"),
        ("{EMPLOYEE_NO}", "Assignee's employee number"),
        ("{ASSIGNEE_ADDRESS}", "Assignee's complete address"),
        ("{ASSIGNEE_PHONE}", "Assignee's contact number"),
        ("{VEHICLE_MODEL}", "Brand and model, e.g. Toyota Avanza"),
        ("{VEHICLE_YEAR}", "Model year"),
        ("{PLATE_NO}", "Plate number (falls back to conduction number)"),
        ("{CONDUCTION_NO}", "Conduction number"),
        ("{BODY_COLOR}", "Body colour"),
        ("{ENGINE_NO}", "Engine number"),
        ("{CHASSIS_NO}", "Chassis number"),
        ("{FAR_NO}", "FAR number"),
        ("{KM_READING}", "Odometer reading at assignment"),
        ("{BRANCH}", "Branch / plant the vehicle belongs to"),
        ("{VAM_NO}", "Document number of this assignment memo"),
        ("{WO_NO}", "Work order number"),
        ("{CR_NO}", "Certificate of Registration number (latest registration)"),
        ("{OR_NO}", "Official Receipt number (latest registration)"),
        ("{DATE_ISSUED}", "Date the vehicle was issued"),
        ("{LICENSE_NO}", "Assignee driver's licence number"),
        ("{LICENSE_EXPIRY}", "Assignee driver's licence expiry date"),
        ("{COMPANY_NAME}", "Company name from the Company Profile"),
    )

    def available_tokens(self):
        return list(self.TOKENS)

    # ── storage ─────────────────────────────────────────────────────

    def get(self, code):
        """The stored template, or a transient default, or None.

        Falls back to PRINT_TEMPLATE_DEFAULTS so a printout works before
        anyone has run the seeder -- the object returned in that case is
        NOT attached to the session, so nothing is written to the
        database as a side effect of printing. An unrecognised code
        still returns None.

        Never raises: a printout is a live operational document and must
        not 500 because a row was deleted.
        """
        try:
            row = PrintTemplate.query.filter_by(code=code,
                                               is_active=True).first()
            if row is not None:
                return row
        except Exception:
            pass
        default = PRINT_TEMPLATE_DEFAULTS.get(code)
        if default is None:
            return None
        name, desc, body, paper = default
        return PrintTemplate(code=code, name=name, description=desc,
                            body_html=body, paper_size=paper,
                            orientation="PORTRAIT")

    def list(self):
        return (PrintTemplate.query.filter_by(is_active=True)
                .order_by(PrintTemplate.name).all())

    def update(self, template_id, body_html=None, paper_size=None,
               orientation=None, name=None):
        tpl = db.session.get(PrintTemplate, template_id)
        if tpl is None:
            return None
        if tpl not in db.session:
            db.session.add(tpl)
        if paper_size is not None:
            paper_size = str(paper_size).strip().upper()
            if paper_size not in PrintTemplate.PAPER_SIZES:
                raise InvalidPaperSizeError(
                    f"{paper_size!r} is not a paper size this system can "
                    f"print. Choose one of: "
                    f"{', '.join(PrintTemplate.PAPER_SIZES)}.")
            tpl.paper_size = paper_size
        if orientation is not None:
            orientation = str(orientation).strip().upper()
            tpl.orientation = ("LANDSCAPE" if orientation == "LANDSCAPE"
                              else "PORTRAIT")
        if body_html is not None:
            tpl.body_html = body_html
        if name:
            tpl.name = name
        db.session.commit()
        return tpl

    # ── rendering ───────────────────────────────────────────────────

    def context_for(self, order):
        """Token values for a Maintenance Order being printed.

        Every lookup is guarded: this runs against real records where a
        driver, vehicle or registration may legitimately be absent, and
        the printout has to degrade to a dash rather than fail.
        """
        v = getattr(order, "vehicle", None)
        d = getattr(order, "driver", None)

        reg = None
        try:
            from app.modules.transactions.vehicle_registration.models import (
                VehicleRegistration)
            if v is not None:
                reg = (VehicleRegistration.query
                      .filter_by(vehicle_id=v.id, status="COMPLETED")
                      .filter(VehicleRegistration.expiry_date.isnot(None))
                      .order_by(VehicleRegistration.expiry_date.desc())
                      .first())
        except Exception:
            reg = None

        company_name = None
        try:
            from app.modules.system_admin.services.company_service import (
                CompanyProfileService)
            profile = CompanyProfileService().get()
            company_name = getattr(profile, "company_name", None)
        except Exception:
            pass

        model = None
        if v is not None:
            model = " ".join(x for x in (v.brand, v.model) if x) or None

        km = getattr(order, "odometer_at_service", None)
        if km is None and v is not None:
            km = v.current_odometer
        if km is not None:
            try:
                km = f"{int(km):,}"
            except (TypeError, ValueError):
                pass

        return {
            "{ASSIGNEE_NAME}": _v(getattr(d, "full_name", None)),
            "{ASSIGNEE_POSITION}": _v(getattr(d, "position", None)
                                     or getattr(d, "job_title", None)),
            "{EMPLOYEE_NO}": _v(getattr(d, "employee_number", None)),
            "{ASSIGNEE_ADDRESS}": _v(getattr(d, "complete_address", None)),
            "{ASSIGNEE_PHONE}": _v(getattr(d, "phone", None)),
            "{VEHICLE_MODEL}": _v(model),
            "{VEHICLE_YEAR}": _v(getattr(v, "year", None)),
            # Plate falls back to conduction: a brand-new unit carries a
            # conduction number before LTO issues a plate, and the
            # undertaking still has to identify the vehicle.
            "{PLATE_NO}": _v(getattr(v, "plate_number", None)
                            or getattr(v, "conduction_number", None)),
            "{CONDUCTION_NO}": _v(getattr(v, "conduction_number", None)),
            "{BODY_COLOR}": _v(getattr(v, "color", None)),
            "{ENGINE_NO}": _v(getattr(v, "engine_number", None)),
            "{CHASSIS_NO}": _v(getattr(v, "chassis_number", None)),
            "{FAR_NO}": _v(getattr(v, "far_number", None)),
            "{KM_READING}": _v(km),
            "{BRANCH}": _v(getattr(getattr(v, "branch", None), "name", None)),
            "{VAM_NO}": _v(getattr(order, "document_number", None)),
            "{WO_NO}": _v(getattr(order, "document_number", None)),
            "{CR_NO}": _v(getattr(reg, "cr_number", None)
                         or getattr(v, "cr_number", None)),
            "{OR_NO}": _v(getattr(reg, "or_number", None)),
            "{DATE_ISSUED}": _v(getattr(order, "completed_date", None)
                               or getattr(order, "scheduled_date", None)),
            "{COMPANY_NAME}": _v(company_name),
            # Added 2026-12-05 alongside the Appendix A body: the only
            # two of its three license blanks a stored record can fill.
            # There is no "license issued on" date on Driver, so that
            # one stays a literal blank for the assignee to write in by
            # hand -- see the body text itself.
            "{LICENSE_NO}": _v(getattr(d, "license_number", None)),
            "{LICENSE_EXPIRY}": _v(getattr(d, "license_expiry", None)),
        }

    def render(self, body_html, order=None, context=None):
        """Substitute known tokens. Unknown ones are left untouched --
        see the module docstring for why that is the safer direction."""
        if not body_html:
            return ""
        values = context if context is not None else self.context_for(order)
        out = body_html
        for token, value in values.items():
            # HTML-escaped (v316 audit, SEC-02). The template body is
            # administrator-authored HTML, but every VALUE comes from
            # ordinary master data -- a driver's name, a vehicle's model,
            # a branch -- that anyone with vehicle/driver edit rights can
            # type. The React print page renders the result with
            # dangerouslySetInnerHTML, so an unescaped
            # `<img src=x onerror=...>` in an assignee name ran script in
            # the session of every approver who printed the VAM. Escaping
            # changes nothing visible for normal text; it only stops
            # "<", "&" and quotes from becoming markup.
            out = out.replace(token, html.escape(str(value), quote=True))
        return out

    def render_template(self, code, order=None):
        tpl = self.get(code)
        if tpl is None:
            return None
        return self.render(tpl.body_html, order=order)
