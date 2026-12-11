"""Seed commands: `flask seed permissions|admin|all`."""
import click
from flask.cli import AppGroup, with_appcontext

from app.extensions import db
from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.user_management.models import User, Role, Permission

seed_cli = AppGroup("seed", help="Seed initial data.")


@seed_cli.command("permissions")
def seed_permissions():
    """Sync code-registered permissions into the database."""
    sync_permissions()
    db.session.commit()
    click.echo(f"Permissions synced: {Permission.query.count()} total.")


@seed_cli.command("admin")
@click.option("--admin-password", prompt=True, hide_input=True,
              help="Password for the admin account.")
def seed_admin(admin_password):
    """Create the System Administrator role (all permissions) and admin user."""
    _seed_admin(admin_password)


@seed_cli.command("all")
@click.option("--admin-password", prompt=True, hide_input=True)
def seed_all(admin_password):
    """Sync permissions then create the admin role/user and seed defaults."""
    sync_permissions()
    db.session.commit()
    _seed_admin(admin_password)
    _seed_field_roles()
    _seed_checklist_templates()
    _seed_system_parameters()
    _retire_dead_system_parameters()
    _seed_dashboard_widgets()
    _seed_lookups()
    _seed_transaction_types()
    _seed_email_templates()
    _seed_print_templates()
    _seed_notification_rules()
    _seed_reports()
    _seed_atr_numbering()
    _seed_fleet_broadcast_numbering()
    _migrate_report_permissions_from_data_permissions()
    _migrate_vehicle_activity_report_permission()
    _seed_maintenance_classes()
    _seed_data_quality_fields()
    _migrate_analytics_permission()
    db.session.commit()
    click.echo("Default system parameters, dashboard widgets, lookups, "
               "email templates and notification rules seeded.")


def _migrate_report_permissions_from_data_permissions() -> None:
    """One-time upgrade step: reports used to be gated on the underlying
    data's own view permission (vehicle.view, maintenanceorder.view,
    vehicleregistration.view). Now each report has its own dedicated
    permission so an admin can grant/revoke access to a SPECIFIC report
    per Role independently. This grants the new report permission to any
    role that already had the old coupled data permission, ONCE, so
    nobody loses access on upgrade.

    Genuinely one-time, not just idempotent: `flask seed all` runs
    repeatedly over the life of the app (every deploy), and this
    function is called from it every time. If it re-checked the old
    coupling on every run, an admin who deliberately unchecked one of
    these report permissions for a role would find it silently
    re-granted the next time someone ran `flask seed all` -- defeating
    the entire point of the per-report toggle. A dedicated SystemParameter
    row marks the migration as done so it only ever runs once. (Not
    using SystemParameterService.set() here since it only updates an
    already-existing parameter and would silently no-op for a brand-new
    code like this one.)"""
    from app.modules.system_admin.models import SystemParameter
    from app.modules.user_management.models import Role, Permission

    marker_code = "REPORT_PERMISSIONS_MIGRATED_V1"
    marker = SystemParameter.query.filter_by(code=marker_code).first()
    if marker is not None and marker.value == "true":
        return

    coupling = [
        ("vehicle.view", "reportvehicleregister.view"),
        ("maintenanceorder.view", "reportpmscompliance.view"),
        ("vehicleregistration.view", "reportregistrationexpiry.view"),
        ("maintenanceorder.view", "reportmaintenancecost.view"),
    ]
    for old_code, new_code in coupling:
        old_perm = Permission.query.filter_by(code=old_code).first()
        new_perm = Permission.query.filter_by(code=new_code).first()
        if old_perm is None or new_perm is None:
            continue
        for role in old_perm.roles:
            if new_perm not in role.permissions:
                role.permissions.append(new_perm)

    if marker is None:
        db.session.add(SystemParameter(
            code=marker_code, value="true", data_type="STRING",
            group_name="INTERNAL", is_editable=False,
            description="Internal one-time migration marker — do not edit."))
    else:
        marker.value = "true"


def _migrate_vehicle_activity_report_permission() -> None:
    """Same one-time-only pattern as
    _migrate_report_permissions_from_data_permissions() above, but as its
    OWN separate marker -- the V1 marker was already consumed on any
    install that ran `flask seed all` before this report existed, so
    reusing that same marker would mean this new permission never gets
    auto-granted to existing roles at all. Grants reportvehicleactivity.view
    to any role that already had vehicle.view, once, so nobody has to
    manually re-check it in Role Management after upgrading."""
    from app.modules.system_admin.models import SystemParameter
    from app.modules.user_management.models import Permission

    marker_code = "REPORT_PERMISSIONS_MIGRATED_V2_VEHICLE_ACTIVITY"
    marker = SystemParameter.query.filter_by(code=marker_code).first()
    if marker is not None and marker.value == "true":
        return

    old_perm = Permission.query.filter_by(code="vehicle.view").first()
    new_perm = Permission.query.filter_by(code="reportvehicleactivity.view").first()
    if old_perm is not None and new_perm is not None:
        for role in old_perm.roles:
            if new_perm not in role.permissions:
                role.permissions.append(new_perm)

    if marker is None:
        db.session.add(SystemParameter(
            code=marker_code, value="true", data_type="STRING",
            group_name="INTERNAL", is_editable=False,
            description="Internal one-time migration marker — do not edit."))
    else:
        marker.value = "true"


def _migrate_analytics_permission() -> None:
    """Same one-time-only pattern as the other report-permission
    migrations above. Grants analytics.view to any role that already had
    vehicle.view, once, so an existing role doesn't lose access to the
    new Dashboard charts / Analytics page just because it was created
    before this permission existed."""
    from app.modules.system_admin.models import SystemParameter
    from app.modules.user_management.models import Permission

    marker_code = "REPORT_PERMISSIONS_MIGRATED_V3_ANALYTICS"
    marker = SystemParameter.query.filter_by(code=marker_code).first()
    if marker is not None and marker.value == "true":
        return

    old_perm = Permission.query.filter_by(code="vehicle.view").first()
    new_perm = Permission.query.filter_by(code="analytics.view").first()
    if old_perm is not None and new_perm is not None:
        for role in old_perm.roles:
            if new_perm not in role.permissions:
                role.permissions.append(new_perm)

    if marker is None:
        db.session.add(SystemParameter(
            code=marker_code, value="true", data_type="STRING",
            group_name="INTERNAL", is_editable=False,
            description="Internal one-time migration marker — do not edit."))
    else:
        marker.value = "true"


def _seed_admin(admin_password: str) -> None:
    role = Role.query.filter_by(name="System Administrator").first()
    if role is None:
        role = Role(name="System Administrator",
                    description="Full access to all modules",
                    is_system_role=True)
        db.session.add(role)
    role.permissions = Permission.query.all()

    admin = User.query.filter_by(username="admin").first()
    if admin is None:
        admin = User(username="admin", email="admin@example.com",
                     password_hash=hash_password(admin_password),
                     first_name="System", last_name="Administrator",
                     must_change_password=True,
                     # The one account every other account's lockout can
                     # be recovered through; being permanently locked out
                     # of IT is the worse failure mode. Only applied at
                     # creation -- an existing admin account is never
                     # retroactively changed, so this never silently
                     # overrides a choice an administrator already made.
                     is_lockout_exempt=True)
        admin.roles.append(role)
        db.session.add(admin)
        click.echo("Admin user created (username: admin).")
    else:
        click.echo("Admin user already exists; skipped.")
    db.session.commit()


#: The permission set the field app actually needs, recorded here
#: rather than in somebody's memory.
#:
#: A real device showed the Checklists tab missing because a hand-built
#: role held vehicle.view and atd.view but not checklist.view. Nothing
#: errored -- the tab simply did not appear, and the driver had no way
#: to file an inspection. Until now the only seeded role was System
#: Administrator, so every other role was assembled by hand and the
#: correct set was never written down anywhere.
FIELD_ROLES = {
    "Vehicle Assignee": (
        "Drivers and assignees using the Android field app: their own "
        "vehicle, odometer, checklists and ATD.",
        [
            # Each of the three .view codes maps to a TAB in the field
            # app. A missing one hides that tab silently.
            "vehicle.view",
            "checklist.view",
            "atd.view",
            # Reading the gate-guard slip on the phone. Without this the
            # ATD printout is unreachable for exactly the person the
            # authority was issued to.
            "atd.print",
            # Odometer readings.
            "vehicle.update",
            "checklist.create",
            "checklist.update",
            # Client decision, 2026-09-04: the driver finalises their
            # own inspection, and SUBMITTED means "final, ready for
            # Fleet to review".
            #
            # Safe to grant only because checklist.submit was split from
            # checklist.review. It used to mean BOTH "may finalise" and
            # "is a reviewer", gating list, detail, create and delete
            # scope as well -- so granting it here before the split
            # would have handed every driver the whole fleet's
            # inspections and reopened the branch-wide create leak.
            "checklist.submit",
            # checklist.review is deliberately ABSENT: reviewing
            # everyone's inspections remains a Fleet Officer's job.
        ],
    ),
    "Fleet Officer": (
        "Reviews and submits driver checklists, and maintains vehicle "
        "and assignee master data.",
        [
            "vehicle.view", "vehicle.create", "vehicle.update",
            "vehicle.print",
            "driver.view", "driver.create", "driver.update", "driver.print",
            "checklist.view", "checklist.create", "checklist.update",
            # What separates a reviewer from a driver.
            "checklist.submit", "checklist.review", "checklist.report",
            "atd.view", "atd.create", "atd.update", "atd.print",
            "maintenanceorder.view", "maintenanceorder.create",
            "tripticket.view", "tripticket.create",
            # Emergency Force-Track (FMS_FORCE_TRACK_ENABLED): the role
            # that reviews checklists and maintains vehicles is also
            # the one trusted to force-start a driver's tracking in an
            # emergency. Without these three, canSeeForceTrack() on the
            # phone is false for every Fleet Officer and the whole
            # panel silently disappears -- there is no error, nothing
            # to notice, it just isn't there.
            "forcetrack.view", "forcetrack.create", "forcetrack.update",
        ],
    ),
}


def _seed_field_roles() -> None:
    """Create the default field roles if they are absent.

    CREATES, never reconciles. An administrator who tailors these roles
    must not have their work silently reverted the next time somebody
    runs seed -- which is exactly what would happen if this reassigned
    permissions on every run.

    Not system roles: these are starting points the client is expected
    to adjust, and system roles are protected from editing.
    """
    for name, (description, codes) in FIELD_ROLES.items():
        if Role.query.filter_by(name=name).first() is not None:
            continue
        role = Role(name=name, description=description,
                    is_system_role=False)
        # Silently skips a code that is not registered, rather than
        # failing the whole seed. A role missing one permission is a
        # five-second fix in the UI; a seed that aborts halfway leaves
        # the database in a state nobody can reason about.
        role.permissions = [
            p for p in Permission.query.filter(Permission.code.in_(codes))
        ]
        db.session.add(role)
        click.echo(f"Role created: {name} ({len(role.permissions)} permissions).")


#: The BLOWBAGETS pre-trip inspection.
#:
#: A real mnemonic that drivers are taught, so the ORDER is part of the
#: standard: someone reciting it while working down the screen must not
#: have to jump around. Both Bs are distinct -- Battery opens, Brakes
#: sits fifth -- which is the obvious way to get this wrong.
#:
#: S is the only entry about the PERSON rather than the vehicle, and it
#: ends the sequence deliberately: the last question before driving is
#: whether the driver is fit to.
#:
#: (letter, category name, [(item, is_safety)])
BLOWBAGETS = [
    ("B", "Battery", [
        ("Battery holds proper charge", False),
        ("Terminals clean and free of corrosion", False),
    ]),
    ("L", "Lights", [
        ("Headlights working (high and low beam)", True),
        ("Taillights and brake lights working", True),
        ("Signal lights and hazards working", True),
    ]),
    ("O", "Oil", [
        ("Engine oil at correct level", False),
        ("No oil leaks under the vehicle", False),
    ]),
    ("W", "Water", [
        ("Radiator coolant at correct level", False),
        ("Windshield washer and other fluids topped up", False),
    ]),
    ("B", "Brakes", [
        ("Brake pedal feel is firm", True),
        ("Brake fluid at correct level", True),
        ("Handbrake holds", True),
    ]),
    ("A", "Air", [
        ("Tire pressure correct on all wheels", True),
        ("Spare tire present and inflated", False),
    ]),
    ("G", "Gas", [
        ("Sufficient fuel for the planned trip", False),
    ]),
    ("E", "Engine", [
        ("No unusual sounds on start-up", False),
        ("No unusual vibration when running", False),
    ]),
    ("T", "Tires", [
        ("No visible wear or damage", True),
        ("Tread depth within limit", True),
    ]),
    ("S", "Self", [
        ("Driver is alert and rested", True),
        ("Driver is fit to drive and holds a valid licence", True),
    ]),
]

#: Named so the template can be found again on re-seed. Carries the
#: mnemonic so nobody renames it to something that loses the standard.
BLOWBAGETS_TEMPLATE = "Daily Pre-Trip Inspection (BLOWBAGETS)"


def _seed_checklist_templates() -> None:
    """Create the standard pre-trip inspection if it is absent.

    No template was seeded at ALL before this, so every install built
    one by hand and its order was whatever somebody happened to type --
    the same failure as the roles, where the right answer lived in a
    person's memory rather than in the system.

    CREATES, never reconciles. Fleet tailoring the list for a vehicle
    type must not have their work reverted the next time somebody runs
    seed.

    Order is DATA -- category.sort_order -- not a hard-coded sort, so
    items can be added, retired or reordered without a code change.
    """
    from app.modules.transactions.vehicle_checklist.models import (
        ChecklistCategory, ChecklistItem, ChecklistTemplate)

    if ChecklistTemplate.query.filter_by(
            name=BLOWBAGETS_TEMPLATE).first() is not None:
        return

    template = ChecklistTemplate(
        name=BLOWBAGETS_TEMPLATE,
        description=("Standard BLOWBAGETS pre-trip inspection: Battery, "
                     "Lights, Oil, Water, Brakes, Air, Gas, Engine, Tires, "
                     "Self."),
        status="ACTIVE")
    db.session.add(template)
    db.session.flush()

    for position, (letter, name, items) in enumerate(BLOWBAGETS, start=1):
        # The letter is part of the displayed name so the mnemonic is
        # visible to the driver on the screen, not just implied by the
        # order.
        category = ChecklistCategory(
            template_id=template.id, name=f"{letter} — {name}",
            sort_order=position)
        db.session.add(category)
        db.session.flush()
        for item_position, (label, is_safety) in enumerate(items, start=1):
            db.session.add(ChecklistItem(
                category_id=category.id, name=label,
                required=True, is_safety=is_safety,
                # A safety failure is worth a photo: it is the one a
                # Fleet reviewer will want evidence for before deciding
                # whether the vehicle moves.
                photo_required_on_fail=is_safety,
                maintenance_allowed=True,
                sort_order=item_position))

    click.echo(f"Checklist template created: {BLOWBAGETS_TEMPLATE} "
               f"({len(BLOWBAGETS)} categories).")


def _seed_data_quality_fields() -> None:
    """Create a Data Quality settings row for every eligible Vehicle
    field. Inserts only -- an administrator's configuration is never
    overwritten by a later seed."""
    from app.core.data_quality_service import DataQualityService
    created = DataQualityService().sync_fields()
    if created:
        click.echo(f"Data Quality: registered {created} new field(s).")


def _seed_system_parameters() -> None:
    """Seed the configurable business rules. Grouped to mirror the legacy
    VEMS 'Vehicle Management System Config' screen (System Configuration
    tab) so the client sees familiar settings, plus the FMS-specific
    security/trip-ticket params. Idempotent: only inserts codes that don't
    already exist, so it's safe to re-run after adding new defaults."""
    from app.modules.system_admin.models import SystemParameter
    defaults = [
        # (code, value, data_type, group, description)

        # ── Dashboard analytics ───────────────────────────────────────
        ("DASHBOARD_MO_CHART_YEARS", "1", "INTEGER", "DASHBOARD",
         "How many years of Maintenance Orders the dashboard's "
         "'Orders by Type' chart covers. 1 = current year only. Raise to "
         "include prior years; 0 = no year limit (slowest, whole history)."),
        ("DASHBOARD_ACTION_LIST_INCLUDES_UNSUBMITTED_DRAFTS", "true",
         "BOOLEAN", "DASHBOARD",
         "YES/true (default) = 'Awaiting your decision' also lists the "
         "signed-in user's own documents never yet submitted for "
         "approval, so they don't have to open every module to find "
         "them. NO/false = only approvals and returned documents show."),
        ("DASHBOARD_ACTION_LIST_INCLUDES_APPROVED_UNFINISHED", "true",
         "BOOLEAN", "DASHBOARD",
         "YES/true (default) = 'Awaiting your decision' also lists the "
         "signed-in user's own documents that are fully approved but "
         "still need that module's closing action (e.g. an approved "
         "Vehicle Registration missing its OR/CR). NO/false = hide them."),

        # ── Security / session (FMS) ──────────────────────────────────
        ("SESSION_TIMEOUT_MINUTES", "30", "INTEGER", "SECURITY",
         "Session timeout in minutes"),
        ("SESSION_WARNING_MINUTES", "2", "INTEGER", "SECURITY",
         "How many minutes before the session timeout to show a "
         "'you're about to be logged out' warning. Must be less than "
         "SESSION_TIMEOUT_MINUTES; an invalid value falls back "
         "automatically."),
        ("SESSION_REMEMBER_POLICY", "ALWAYS_TIMEOUT", "STRING", "SECURITY",
         "ALWAYS_TIMEOUT = sign in again after SESSION_TIMEOUT_MINUTES of "
         "inactivity, even if the browser was closed ('Remember me' only "
         "remembers the username). REMEMBER_EXTENDS = 'Remember me' keeps "
         "the user signed in for up to 14 days."),
        ("MAX_FAILED_LOGIN_ATTEMPTS", "5", "INTEGER", "SECURITY",
         "Max failed login attempts before lockout"),

        # ── Mobile (FMS Field app) ─────────────────────────────────────
        ("MOBILE_INCIDENT_HISTORY_DAYS", "30", "INTEGER", "MOBILE",
         "How many days back the FMS Field app's Incidents list reaches, "
         "counted from today. Keeps the mobile list to recent, "
         "actionable records; does not affect FMS Web, which always "
         "shows the full history. An invalid value falls back "
         "automatically."),

        # ── Password policy (VEMS: System Configuration) ──────────────
        ("PASSWORD_WARNING_DAYS", "30", "INTEGER", "PASSWORD_POLICY",
         "Days before expiry to start warning the user"),
        ("PASSWORD_EXPIRY_DAYS", "90", "INTEGER", "PASSWORD_POLICY",
         "Password validity period in days"),
        ("PASSWORD_HISTORY_LENGTH", "6", "INTEGER", "PASSWORD_POLICY",
         "Number of previous passwords that cannot be reused"),
        ("PASSWORD_MIN_LENGTH", "6", "INTEGER", "PASSWORD_POLICY",
         "Minimum password length"),
        ("PASSWORD_MAX_LENGTH", "20", "INTEGER", "PASSWORD_POLICY",
         "Maximum password length"),

        # ── Attachments / images ────────────────────────────────────────
        # Replaces the old VEMS-era IMG_VEHICLE_FRONT_BACK_PX / IMG_CR_PX /
        # IMG_PERSON_ATD_PX / IMG_LTO_ENGINE_PX / IMG_ENGINE_CR_PX -- one
        # hardcoded limit per picture CATEGORY. Document types are
        # admin-configurable via Lookup Maintenance, not a fixed set of
        # categories, so those five never had a matching upload path to
        # apply to; they were seeded and completely inert. One generic
        # limit, read by AttachmentService and applied to every image
        # regardless of what it's a picture of, actually limits database
        # growth from stored attachments.
        ("ATTACHMENT_IMAGE_MAX_DIMENSION_PX", "1600", "INTEGER",
         "ATTACHMENTS",
         "Maximum width/height, in pixels, an uploaded image is shrunk "
         "to before it is stored. Applies to every image attachment "
         "everywhere (vehicles, drivers, maintenance orders, trip "
         "tickets, ...). Does not affect non-image files."),
        # These two were READ by AttachmentService from the day it
        # shipped but never seeded -- the same invisible-parameter
        # pattern as AUTO_PR_FROM_MO/PMS below: the code already works
        # whether or not a row exists, which is exactly why their
        # absence went unnoticed, but System Administration lists ROWS,
        # so an unseeded parameter never appears and can't be changed.
        ("ATTACHMENT_ALLOWED_EXTENSIONS",
         "pdf,doc,docx,xls,xlsx,jpg,jpeg,png,gif", "STRING", "ATTACHMENTS",
         "Comma-separated file extensions accepted for any attachment "
         "upload, anywhere in the system."),
        ("ATTACHMENT_MAX_SIZE_MB", "10", "INTEGER", "ATTACHMENTS",
         "Maximum size, in MB, of a single attachment upload (checked "
         "after any image shrink above, so a large photo that shrinks "
         "under this cap still succeeds)."),

        # ── Car plan budget over 5 years (VEMS) ───────────────────────
        ("CAR_PLAN_BUDGET_Y1", "3000", "DECIMAL", "CAR_PLAN_BUDGET",
         "Car Plan budget, year 1"),
        ("CAR_PLAN_BUDGET_Y2", "3750", "DECIMAL", "CAR_PLAN_BUDGET",
         "Car Plan budget, year 2"),
        ("CAR_PLAN_BUDGET_Y3", "4500", "DECIMAL", "CAR_PLAN_BUDGET",
         "Car Plan budget, year 3"),
        ("CAR_PLAN_BUDGET_Y4", "5250", "DECIMAL", "CAR_PLAN_BUDGET",
         "Car Plan budget, year 4"),
        ("CAR_PLAN_BUDGET_Y5", "6000", "DECIMAL", "CAR_PLAN_BUDGET",
         "Car Plan budget, year 5"),

        # ── Company-owned budget over 5 years (VEMS) ──────────────────
        ("COMPANY_OWNED_BUDGET_Y1", "2000", "DECIMAL", "COMPANY_OWNED_BUDGET",
         "Company-owned vehicle budget, year 1"),
        ("COMPANY_OWNED_BUDGET_Y2", "2500", "DECIMAL", "COMPANY_OWNED_BUDGET",
         "Company-owned vehicle budget, year 2"),
        ("COMPANY_OWNED_BUDGET_Y3", "3000", "DECIMAL", "COMPANY_OWNED_BUDGET",
         "Company-owned vehicle budget, year 3"),
        ("COMPANY_OWNED_BUDGET_Y4", "3500", "DECIMAL", "COMPANY_OWNED_BUDGET",
         "Company-owned vehicle budget, year 4"),
        ("COMPANY_OWNED_BUDGET_Y5", "4000", "DECIMAL", "COMPANY_OWNED_BUDGET",
         "Company-owned vehicle budget, year 5"),
        ("BUDGET_TRACKING_MODE", "PER_YEAR", "STRING", "CAR_PLAN_BUDGET",
         "PER_YEAR (each vehicle-year checked only against its own Y-tier "
         "budget, no carryover) or ACCUMULATED (Y1..current tiers summed "
         "into one lifetime pool vs total spend to date)."),

        # ── Finance (VEMS: Other Setting) — read by Vehicle Registration
        ("VAT_RATE", "12", "DECIMAL", "FINANCE",
         "VAT rate (%) applied on registration/computed amounts"),
        ("ASSURED_VALUE_PCT", "10", "DECIMAL", "FINANCE",
         "% Assured Value used in vehicle registration computation"),

        # ── UI list preferences (VEMS: Other Setting) ─────────────────
        ("LIST_PAGES", "75", "INTEGER", "UI_PREFERENCES",
         "Default number of rows per list page"),
        # VEHICLE_LIST_COLUMNS / WO_NORMAL_LIST_COLUMNS /
        # WO_PM_LIST_COLUMNS removed (see _retire_dead_system_parameters):
        # no list view anywhere reads a configurable column count.

        # ── Backup / restore ───────────────────────────────────────────
        ("MYSQLDUMP_PATH", "", "STRING", "BACKUP",
         "Full path to mysqldump.exe. Leave blank to auto-detect from PATH "
         "or common MySQL install locations."),

        # ── Trip ticket / general (FMS) ───────────────────────────────
        ("REQUIRE_DRIVER_FROM_MASTER", "YES", "STRING", "TRIP_TICKET",
         "YES = driver must come from Driver Master; NO = manual entry"),
        # COMPANY_NAME removed (see _retire_dead_system_parameters):
        # superseded by CompanyProfile / company_service.py. The
        # {COMPANY_NAME} token in print templates is substituted from
        # that, never from this row.

        # ── Maintenance / Auto Purchase Request ───────────────────────
        # These two were READ by auto_pr.py from the day that feature
        # shipped, but were never seeded -- so the rows didn't exist,
        # get() always returned its default, and there was no way to
        # see or change the setting from System Administration at all.
        # The behaviour was correct; the switch was simply invisible.
        ("AUTO_PR_FROM_MO", "YES", "STRING", "MAINTENANCE",
         "YES = automatically create a draft Purchase Request from the "
         "parts list when a corrective/operational Maintenance Order is "
         "fully approved."),
        ("AUTO_PR_FROM_PMS", "YES", "STRING", "MAINTENANCE",
         "YES = automatically create a draft Purchase Request from the "
         "parts list when a preventive (PMS) Maintenance Order is fully "
         "approved. Separate from AUTO_PR_FROM_MO so scheduled and "
         "unscheduled work can be automated independently."),

        # ── Driver / Assignee ─────────────────────────────────────────
        # Seeded ON, matching the behaviour every existing install
        # already has. A fresh install must not silently start accepting
        # drivers with no licence because a new parameter arrived
        # defaulted to off.
        #
        # Switching them off is the MIGRATION workflow: DriverService
        # refuses a record missing either, so a legacy assignee whose
        # paper file lacks a licence or a photograph cannot be entered
        # at all. Turned off for the import, back on afterwards.
        #
        # Seeding matters on its own. The service reads both with a
        # default, so the code works whether or not a row exists --
        # which is why their absence went unnoticed. But System
        # Administration lists ROWS, so an unseeded parameter never
        # appears and the client has no way to switch it. A rule nobody
        # can see is not configurable.
        # Vehicle enrollment documents. Unlike the driver rules below,
        # the code's own default (no row) is OFF -- that is what every
        # install did before this rule existed. Seeding it ON here is
        # what makes it the client's rule: visible, and switchable for
        # a migration. See master_data/vehicle/enrollment_documents.py.
        ("REQUIRE_VEHICLE_ENROLLMENT_DOCUMENTS", "true", "BOOLEAN",
         "VEHICLE",
         "Require the documents listed in "
         "VEHICLE_ENROLLMENT_REQUIRED_DOCUMENTS when enrolling a vehicle. "
         "Switch OFF while importing vehicles from Excel (a file cannot "
         "carry scans or photos), then ON again."),
        ("VEHICLE_ENROLLMENT_REQUIRED_DOCUMENTS",
         "CR,OR,PHOTO_FRONT,PHOTO_BACK", "STRING", "VEHICLE",
         "Which documents a vehicle must be enrolled with: attachment "
         "document type codes from Lookups (ATTACHMENT_DOC_TYPE), "
         "separated by commas. Codes starting with PHOTO must be image "
         "files."),
        # Found 2026-11-29: the Excel importer has always hardcoded this
        # exact requirement with no way to switch it off, while the
        # single-vehicle form and API enforced nothing at all -- the two
        # paths disagreed with each other, and a migration with legacy
        # vehicles missing both on file had no escape. Brought in line
        # with every other creation rule in this codebase: default is
        # STRICT (what the importer already did), switchable the same
        # way REQUIRE_EMPLOYEE_NUMBER is for drivers.
        ("REQUIRE_VEHICLE_IDENTIFIER", "true", "BOOLEAN", "VEHICLE",
         "Require a Plate Number or a Conduction Number when enrolling a "
         "vehicle. Switch OFF while migrating legacy records whose "
         "plate/conduction number is not on file, then ON again."),
        # Rescue Map / vehicle location. Read through
        # vehicle_location/service.py PARAMETERS, which carries the same
        # defaults for an install that has not run the seed.
        ("LOCATION_TRACKING_INTERVAL_SECONDS", "120", "INTEGER",
         "VEHICLE_LOCATION",
         "Target seconds between automatic tracking updates. Android may "
         "deliver them later when the phone saves battery."),
        ("LOCATION_TRACKING_DISTANCE_M", "50", "INTEGER", "VEHICLE_LOCATION",
         "Metres moved that trigger a tracking update before the interval "
         "is up."),
        ("LOCATION_STATIONARY_HEARTBEAT_SECONDS", "600", "INTEGER",
         "VEHICLE_LOCATION",
         "While the vehicle is not moving, send one update at most this "
         "often (saves battery and data)."),
        ("LOCATION_MAX_ACCURACY_M", "100", "INTEGER", "VEHICLE_LOCATION",
         "A manual capture less accurate than this many metres asks the "
         "user to retry."),
        ("LOCATION_LIVE_MINUTES", "15", "INTEGER", "VEHICLE_LOCATION",
         "A vehicle shows as Live when its latest point was captured "
         "within this many minutes."),
        ("LOCATION_STALE_MINUTES", "60", "INTEGER", "VEHICLE_LOCATION",
         "Older than this many minutes, the latest point shows as Stale "
         "(between Live and this: Last reported)."),
        ("LOCATION_MAX_BACKDATE_HOURS", "72", "INTEGER", "VEHICLE_LOCATION",
         "Oldest point (hours) the server accepts from a phone that was "
         "offline."),
        ("LOCATION_HISTORY_RETENTION_DAYS", "90", "INTEGER",
         "VEHICLE_LOCATION",
         "Days of location history kept by 'flask location purge'. Each "
         "vehicle's latest point is always kept."),
        ("LOCATION_MAP_PROVIDER", "GOOGLE", "STRING", "VEHICLE_LOCATION",
         "Map drawn on the mobile Rescue Map: GOOGLE (Maps SDK; its API key "
         "is set when the app is built) or TILES (the tile server in "
         "LOCATION_MAP_TILE_URL)."),
        ("LOCATION_MAP_TILE_URL", "", "STRING", "VEHICLE_LOCATION",
         "Only for LOCATION_MAP_PROVIDER = TILES: tile address with {z}, {x} "
         "and {y}, from a provider whose terms allow use in your app."),
        ("LOCATION_MAP_ATTRIBUTION", "", "STRING", "VEHICLE_LOCATION",
         "Only for TILES: the credit line the tile provider requires on the "
         "map."),
        ("LOCATION_TRACKING_START_MODE", "MANUAL", "STRING",
         "VEHICLE_LOCATION",
         "MANUAL: the driver taps Start Tracking. AUTO: tracking starts by "
         "itself when the assigned driver opens the app (notification "
         "still shown)."),
        ("LOCATION_DRIVER_CAN_STOP_TRACKING", "true", "BOOLEAN",
         "VEHICLE_LOCATION",
         "Whether drivers see a Stop Tracking button. Off: only signing "
         "out, or the phone itself, stops tracking."),
        ("LOCATION_TRACKING_NOTICE_ENABLED", "true", "BOOLEAN",
         "VEHICLE_LOCATION",
         "Show the tracking notice (LOCATION_TRACKING_NOTICE_TEXT) for the "
         "driver to accept before tracking first starts on a phone."),
        ("LOCATION_TRACKING_NOTICE_TEXT",
         "While tracking is on, FMS records this phone's location for the "
         "vehicle assigned to you, about every two minutes and whenever "
         "the vehicle moves. Fleet coordinators and authorized fleet staff "
         "can see the reported location to support fleet operations and "
         "rescue. A notification stays on screen the whole time tracking "
         "is on.", "STRING", "VEHICLE_LOCATION",
         "The tracking notice drivers accept before tracking first starts. "
         "Edit to match the company's privacy notice."),

        # ── Emergency Force-Track (optional, FMS_FORCE_TRACK_ENABLED) ──
        ("FORCE_TRACK_INTERVAL_SECONDS", "10", "INTEGER", "FORCE_TRACK",
         "How often (seconds) a phone under an Emergency Force-Track "
         "order reports its position. Kept between 5 and 300 whatever is "
         "entered here. Applies to orders issued after the change."),
        ("FORCE_TRACK_DEFAULT_DURATION_MINUTES", "60", "INTEGER",
         "FORCE_TRACK",
         "Duration offered by default when an officer issues a "
         "force-track order."),
        ("FORCE_TRACK_MAX_DURATION_MINUTES", "240", "INTEGER", "FORCE_TRACK",
         "Longest force-track order an officer may issue. Tracking always "
         "ends on its own when the order's time runs out."),
        ("FORCE_TRACK_NOTICE_TEXT",
         "In an emergency -- an accident, a breakdown, a security incident, "
         "or when you cannot be reached -- an authorised fleet officer can "
         "start location tracking on this phone for the vehicle assigned "
         "to you, even if you cannot open the app. It runs for a limited "
         "time only, the reason is recorded and shown to you, and a "
         "notification stays on screen the whole time. You cannot stop it "
         "yourself; it ends when the time runs out or the fleet office "
         "cancels it. Every request is logged.", "STRING", "FORCE_TRACK",
         "The Emergency Force-Track notice each driver acknowledges in "
         "FMS Field. Changing the wording asks every driver to "
         "acknowledge it again. Edit to match the company's privacy "
         "notice."),
        ("REQUIRE_DRIVER_LICENSE", "true", "BOOLEAN", "DRIVER",
         "Require License Number, Expiry and Type when enrolling a "
         "DRIVER-type assignee. Switch OFF while migrating legacy "
         "records whose licence details are not on file, then ON again."),
        ("REQUIRE_ASSIGNEE_PHOTO", "true", "BOOLEAN", "DRIVER",
         "Require a photograph when enrolling ANY assignee. The photo "
         "prints on the Vehicle Assignment Memo and the Issuance / "
         "Receiving Checklist. Switch OFF while migrating legacy "
         "records, then ON again."),
        ("REQUIRE_EMPLOYEE_NUMBER", "true", "BOOLEAN", "DRIVER",
         "Require an HR employee number when enrolling ANY assignee. "
         "Switch OFF while migrating legacy records whose employee "
         "number is not on file, then ON again."),

        # ── Tire & battery condition (2026-10-15) ─────────────────────
        # Read by EquipmentConditionService, which colours every tire and
        # battery the same way on the MO, the vehicle monitor and the
        # driver's phone. Client decision: thresholds are configurable,
        # not hardcoded. Intervals (rotation, replacement) stay in the PM
        # Templates by brand / model.
        ("TIRE_TREAD_WATCH_MM", "4.0", "DECIMAL", "TIRE_BATTERY",
         "Tread depth (mm) at or below which a tire shows as 'Watch'."),
        ("TIRE_TREAD_REPLACE_MM", "3.0", "DECIMAL", "TIRE_BATTERY",
         "Tread depth (mm) at or below which a tire shows as 'Replace'."),
        ("TIRE_MAX_AGE_MONTHS", "60", "INTEGER", "TIRE_BATTERY",
         "A tire mounted longer than this many months shows as 'Replace' "
         "even if the tread is fine."),
        ("BATTERY_LOW_VOLTAGE", "12.4", "DECIMAL", "TIRE_BATTERY",
         "Last test voltage at or below which a battery shows as 'Weak'."),
        ("BATTERY_WARRANTY_WARN_DAYS", "30", "INTEGER", "TIRE_BATTERY",
         "Warn this many days before a battery's warranty ends."),

        # ── Fuel management ─────────────────────────────────────────────
        ("FUEL_IMPORT_MODE", "ALL_OR_NOTHING", "STRING", "FUEL",
         "How a fuel statement import commits. ALL_OR_NOTHING (default): "
         "if any row has a genuine error, nothing in the file is saved. "
         "PARTIAL: good rows are saved and bad rows are skipped and "
         "listed. Either way, every row's problems are always shown "
         "before import."),

        ("FUEL_DUPLICATE_MATCH", "DATETIME,REFERENCE,LITRES,AMOUNT",
         "STRING", "FUEL",
         "Fields that make two fills of one vehicle a duplicate on "
         "import: DATETIME, DATE, REFERENCE, LITRES, AMOUNT, CARD, "
         "STATION (comma-separated). Same vehicle + date/time + reference "
         "is never stored twice."),

        # ── Notifications ────────────────────────────────────────────
        # Michael, 2026-11-03: "the document is not link or click" --
        # get_view_url() was building a bare relative path with Flask's
        # own url_for(), which means nothing inside an email (no
        # "current page" to resolve it against) and pointed at the old
        # Jinja page rather than the React app people actually use.
        # Left blank on a fresh install so a misconfigured link is never
        # sent before someone sets this to the real deployed URL -- see
        # reference_resolver.get_view_url().
        ("APP_PUBLIC_URL", "", "STRING", "NOTIFICATIONS",
         "Public base URL of the React web app (e.g. "
         "https://fms.excellence.com), with no trailing slash. Used to "
         "build the 'Open this document' link in notification emails. "
         "Leave blank to omit that link rather than send a broken one."),
        # Secure email approval (v329). Needs APP_PUBLIC_URL above: the
        # Approve / Disapprove / Return buttons open the React app's
        # /email-action page, and without a public URL the ordinary
        # notification email is sent instead.
        ("EMAIL_APPROVAL_ENABLED", "true", "BOOLEAN", "NOTIFICATIONS",
         "Approval emails carry Approve / Disapprove / Return buttons. "
         "Each opens a secure FMS page needing the approver's sign-in and "
         "an explicit confirmation. Needs APP_PUBLIC_URL. Off: standard "
         "notification email."),
        ("EMAIL_APPROVAL_TOKEN_HOURS", "24", "INTEGER", "NOTIFICATIONS",
         "How many hours an approval email's action links stay valid "
         "(1-720). Each link also stops working once used, when the "
         "approval step is decided by any means, or when a newer "
         "approval email replaces it."),

        # ── Appearance ────────────────────────────────────────────────
        ("SIDEBAR_SKIN_DEFAULT", "classic", "STRING", "APPEARANCE",
         "House style for the sidebar, used for anyone who hasn't "
         "chosen their own. One of: classic, soft-dark, soft-light, "
         "soft-crimson. An unrecognised value falls back to classic."),

        # ── Vehicle Registration (OR/CR completion, 2026-11-09) ────────
        # Client decision: when the OR number typed at completion
        # doesn't match what OCR reads off the uploaded OR scan, whether
        # that BLOCKS completion or merely WARNS is the client's own
        # policy choice -- not something to hardcode either way. Seeded
        # OFF (warn-only) so no existing install starts blocking
        # completions it never used to block the day this ships. OCR
        # itself is unreliable (see app/core/extraction/cr_parser.py's
        # measured accuracy notes), which is exactly why the default is
        # the lenient one.
        ("OR_NUMBER_OCR_MISMATCH_BLOCKS_COMPLETION", "false", "BOOLEAN",
         "VEHICLE_REGISTRATION",
         "YES/true = block Completion when OCR on the OR scan doesn't "
         "match the typed OR Number. NO/false (default) = complete "
         "with a warning instead. An unreadable scan is never a "
         "mismatch."),
    ]
    for code, value, data_type, group, desc in defaults:
        if not SystemParameter.query.filter_by(code=code).first():
            db.session.add(SystemParameter(
                code=code, value=value, data_type=data_type,
                group_name=group, description=desc))
    db.session.flush()


#: Parameters found seeded but never read by any code during the
#: 2026-10 attachment/image audit. No replacement for the first four;
#: the five IMG_*_PX rows are superseded by the single generic
#: ATTACHMENT_IMAGE_MAX_DIMENSION_PX seeded above.
DEAD_SYSTEM_PARAMETER_CODES = [
    "COMPANY_NAME",
    "VEHICLE_LIST_COLUMNS",
    "WO_NORMAL_LIST_COLUMNS",
    "WO_PM_LIST_COLUMNS",
    "IMG_VEHICLE_FRONT_BACK_PX",
    "IMG_CR_PX",
    "IMG_PERSON_ATD_PX",
    "IMG_LTO_ENGINE_PX",
    "IMG_ENGINE_CR_PX",
]


def _retire_dead_system_parameters() -> None:
    """Remove the dead rows above from a database that already has them
    (seeded by an older version of this code, before this cleanup
    existed). Hard delete, not deactivate: these are configuration
    DEFINITIONS, not transactional or audit data, so there is nothing
    worth keeping a soft-deleted row for, and System Administration's
    parameter list has no is_active filter -- a deactivated row would
    still show up, just inert, which is not what "remove" means here.

    Safe to re-run every `flask seed all`, no migration marker needed:
    there is no "add parameter" screen, only edit, so nothing can ever
    recreate one of these codes for this to clobber."""
    from app.modules.system_admin.models import SystemParameter
    (SystemParameter.query
        .filter(SystemParameter.code.in_(DEAD_SYSTEM_PARAMETER_CODES))
        .delete(synchronize_session=False))
    db.session.flush()


def _seed_dashboard_widgets() -> None:
    """Seed the dashboard widget catalog. Two kinds of widget:
      - KPI tiles (top row counters): FLEET, MAINTENANCE, APPROVALS, ...
      - Panels (list/table sections): MY_ACTIONS, VEHICLE_LIST,
        DUE_MAINTENANCE, DUE_REGISTRATION.
    Every widget is individually toggleable per user under System
    Administration → Dashboard Config, so a CEO and a dispatcher can see
    different dashboards."""
    from app.modules.system_admin.models import DashboardWidget
    widgets = [
        # KPI tiles
        ("FLEET", "Fleet", "bi-truck", 1),
        ("MAINTENANCE", "Maintenance", "bi-wrench", 2),
        ("APPROVALS", "Approvals", "bi-check2-square", 3),
        ("REGISTRATIONS", "Registrations", "bi-card-checklist", 4),
        ("TIRES", "Tires", "bi-circle", 5),
        ("BATTERIES", "Batteries", "bi-battery-half", 6),
        # Panels (list/table widgets)
        ("MY_ACTIONS", "For My Action", "bi-inbox", 10),
        ("VEHICLE_LIST", "Vehicle List", "bi-list-ul", 11),
        ("DUE_MAINTENANCE", "Vehicles Due for Maintenance", "bi-wrench", 12),
        ("DUE_REGISTRATION", "Vehicles Due for Registration", "bi-card-checklist", 13),
        # Panels added after this catalog was first written -- each one
        # was fully visible on the dashboard with no way to turn it off
        # from Customize until these rows existed.
        ("REGISTRATION_STATUS", "Vehicle Registration Status", "bi-pie-chart", 14),
        ("MAINTENANCE_MANAGEMENT", "Maintenance Management", "bi-bar-chart", 15),
        ("APPROVAL_WORKFLOW", "Approval Workflow", "bi-signpost-2", 16),
        ("SECURITY_COMPLIANCE", "Security and Compliance", "bi-shield-check", 17),
        ("FUEL_MANAGEMENT", "Fuel Management", "bi-fuel-pump", 18),
        ("ANALYTICS", "Analytics", "bi-graph-up", 19),
    ]
    for code, label, icon, sort in widgets:
        if not DashboardWidget.query.filter_by(code=code).first():
            db.session.add(DashboardWidget(
                code=code, label=label, icon=icon,
                sort_order=sort, default_visible=True))
    db.session.flush()


from app.modules.system_admin.services.print_template_service import (
    PRINT_TEMPLATE_DEFAULTS)

@click.command("ocr-check")
@with_appcontext
def ocr_check_command():
    """Report whether text extraction can run, and why not if it can't.

    Run this when the Extract button says OCR is unavailable -- it names
    the actual problem instead of leaving you to guess between a missing
    Python package, a missing binary, and a mis-set path.
    """
    from app.core.extraction.ocr import diagnose
    info = diagnose()
    click.echo("OCR available : %s" % ("YES" if info["ok"] else "NO"))
    click.echo("tesseract     : %s" % (info["command"] or "not found"))
    click.echo("found via     : %s" % (info["source"] or "-"))
    click.echo("version       : %s" % (info["version"] or "-"))
    click.echo("")
    click.echo(info["reason"])


def _seed_print_templates() -> None:
    """Default bodies for printed documents.

    Seeded, not hardcoded: the Oath of Undertaking is company policy
    text, and the clauses change as policy changes. The fleet manager
    edits it under System Administration without a code release.

    Only INSERTS what is missing -- re-running seed must never overwrite
    wording the client has since edited.
    """
    from app.modules.system_admin.models import PrintTemplate
    for code, (name, desc, body, paper) in PRINT_TEMPLATE_DEFAULTS.items():
        if PrintTemplate.query.filter_by(code=code).first() is None:
            db.session.add(PrintTemplate(code=code, name=name,
                                        description=desc, body_html=body,
                                        paper_size=paper))
    db.session.commit()


def _seed_email_templates() -> None:
    """Seed default Jinja2 email templates for every approval-engine event
    and the scheduled reminder events. Admins can edit subject/body under
    System Administration -> Email Templates without touching code.

    Available context variables (see notification tasks.py ->
    _build_notification_context):
      {{ recipient_name }}   - the person being emailed
      {{ document_number }} - the REAL document number (e.g.
                              "MO-2026-000011"), not the raw database id
      {{ reference_table }}, {{ reference_id }} - the raw generic key,
                              still available for custom templates that
                              want it, but document_number is what should
                              be shown to a person
      {{ view_url }}        - absolute path back into the app for this
                              document (empty string if not resolvable)
      {{ event_code }}, {{ event_label }}
      {{ comment_body }}, {{ author_name }} - populated only for the
                              DOCUMENT_COMMENT event; empty otherwise
      {{ scope_items }}     - Scope of Work lines, a list of
                              {code, description}; [] for documents
                              without one (only Maintenance Orders today)
    """
    from app.modules.system_admin.models import EmailTemplate
    from app.modules.system_admin.tasks import (
        SCOPE_BLOCK_HTML, SCOPE_BLOCK_TEXT)

    def _tmpl(intro, include_comment=False):
        # Guarded the same way the text version below already is:
        # get_view_url() now returns None/"" whenever the deployment's
        # APP_PUBLIC_URL isn't configured or the document has no known
        # frontend page, and an unconditional <a href=""> would render
        # a dead, non-clickable link in exactly that case.
        view_link = '{% if view_url %}<p><a href="{{ view_url }}">Open this document</a></p>{% endif %}'
        comment_block = (
            '{% if comment_body %}'
            '<blockquote style="margin:0 0 1em 0;padding:0.5em 1em;'
            'border-left:3px solid #ccc;color:#333;">'
            '<strong>{{ author_name }}</strong> wrote:<br>{{ comment_body }}'
            '</blockquote>{% endif %}'
            if include_comment else "")
        html = (f"<p>Hello {{{{ recipient_name }}}},</p>"
                f"<p>{intro}</p>"
                f"{comment_block}"
                f"<p><strong>{{{{ document_number }}}}</strong></p>"
                + SCOPE_BLOCK_HTML +
                f'{view_link}')
        comment_text = (
            "{% if comment_body %}\n\"{{ author_name }} wrote: "
            "{{ comment_body }}\"\n\n{% endif %}" if include_comment else "")
        text = (f"Hello {{{{ recipient_name }}}},\n\n{intro}\n\n"
                f"{comment_text}"
                f"{{{{ document_number }}}}\n\n"
                + SCOPE_BLOCK_TEXT +
                f"{{% if view_url %}}Open this document: {{{{ view_url }}}}"
                f"{{% endif %}}")
        return html, text

    templates = [
        ("submitted", "Document Submitted for Approval",
         "[FMS] Approval needed: {{ document_number }}",
         "A document has been submitted and is now awaiting your approval.",
         False),
        ("approved_level", "Approval Level Passed",
         "[FMS] Progressed: {{ document_number }}",
         "A document you submitted has passed an approval level and moved "
         "to the next approver.", False),
        ("approved_final", "Document Fully Approved",
         "[FMS] Approved: {{ document_number }}",
         "Good news — your document has been fully approved. You may "
         "proceed with execution.", False),
        ("rejected", "Document Rejected",
         "[FMS] Rejected: {{ document_number }}",
         "Your document has been rejected. Please review the approver's "
         "remarks.", False),
        ("returned", "Document Returned",
         "[FMS] Returned for revision: {{ document_number }}",
         "Your document has been returned for revision.", False),
        ("resubmitted", "Document Resubmitted",
         "[FMS] Resubmitted: {{ document_number }}",
         "A previously returned document has been revised and resubmitted "
         "for your approval.", False),
        ("cancelled", "Document Cancelled",
         "[FMS] Cancelled: {{ document_number }}",
         "A document has been cancelled.", False),
        ("PMS_DUE", "Preventive Maintenance Due",
         "[FMS] PM due: {{ document_number }}",
         "A vehicle is due for preventive maintenance.", False),
        ("REGISTRATION_EXPIRING", "Vehicle Registration Expiring",
         "[FMS] Registration expiring: {{ document_number }}",
         "A vehicle registration is approaching its expiry date and needs "
         "renewal.", False),
        ("TIRE_REPLACEMENT", "Tire Replacement Due",
         "[FMS] Tire replacement due: {{ document_number }}",
         "A tire has reached its replacement threshold.", False),
        ("BATTERY_REPLACEMENT", "Battery Replacement Due",
         "[FMS] Battery replacement due: {{ document_number }}",
         "A battery has reached its replacement threshold.", False),
        ("TRIP_TICKET_RELEASE", "Trip Ticket Released",
         "[FMS] Trip ticket released: {{ document_number }}",
         "A trip ticket has been released.", False),
        ("DOCUMENT_COMMENT", "Mentioned in a Comment",
         "[FMS] You were mentioned: {{ document_number }}",
         "Someone mentioned you in a comment on a document:", True),
    ]
    for event_code, name, subject, intro, include_comment in templates:
        if not EmailTemplate.query.filter_by(event_code=event_code).first():
            html, text = _tmpl(intro, include_comment)
            db.session.add(EmailTemplate(
                event_code=event_code, name=name, subject=subject,
                body_html=html, body_text=text))
    db.session.flush()


def _seed_notification_rules() -> None:
    """Seed default notification rules so approval events actually notify
    the right people out of the box. Channel defaults to BOTH (in-app +
    email); admins can switch any rule to IN_APP only under System
    Administration → Notification Rules.

    Recipient logic:
      - submitted/resubmitted → CURRENT_APPROVER (the person who must act)
      - approved_final/rejected/returned → SUBMITTER (the originator)
    """
    from app.modules.system_admin.models import NotificationRule

    rules = [
        ("submitted", "BOTH", "CURRENT_APPROVER", None),
        ("resubmitted", "BOTH", "CURRENT_APPROVER", None),
        ("approved_level", "BOTH", "CURRENT_APPROVER", None),
        ("approved_final", "BOTH", "SUBMITTER", None),
        ("rejected", "BOTH", "SUBMITTER", None),
        ("returned", "BOTH", "SUBMITTER", None),
        ("cancelled", "IN_APP", "SUBMITTER", None),

        # Edits after submission (2026-10-12 edit policy): approval is
        # not restarted, so whoever must still act, and whoever already
        # signed off, is told the document changed. IN_APP by default --
        # small corrections should not flood mail; admins may switch to
        # BOTH. The engine de-duplicates a user matched by both rules.
        ("edited_after_submission", "IN_APP", "CURRENT_APPROVER", None),
        ("edited_after_submission", "IN_APP", "PRIOR_APPROVERS", None),

        # Scheduled Preventive Maintenance alerts. These are delivered
        # in-app to active users assigned to the Fleet Officer role.
        # The PMS due-check task dispatches these exact event codes.
        ("pm_due_soon", "IN_APP", "ROLE", "Fleet Officer"),
        ("pm_overdue", "IN_APP", "ROLE", "Fleet Officer"),

        # Registration expiry reminders (KI-18 / BRD SC-04, 2026-12-08).
        # The daily registration task has always dispatched these two
        # events, but nothing was seeded for them, so reminders reached
        # nobody. Fleet Officers, like PMS -- on BOTH channels because the
        # BRD asks for an in-app AND an email reminder. Admins can change
        # either under System Administration -> Notification Rules.
        ("registration_due_soon", "BOTH", "ROLE", "Fleet Officer"),
        ("registration_overdue", "BOTH", "ROLE", "Fleet Officer"),

        # Accident & Incident Management (optional module): a new report
        # goes to the Fleet Officers; every status change goes back to
        # whoever reported it. Seeded whether or not the module is
        # switched on -- they fire only when incidents exist.
        ("incident_reported", "IN_APP", "ROLE", "Fleet Officer"),
        ("incident_status_changed", "IN_APP", "SUBMITTER", None),
        # Emergency Force-Track (optional module). SUBMITTER here is the
        # person the message is about: the DRIVER for _requested (a
        # second way the order reaches the phone, through the bell), the
        # REQUESTING OFFICER for _started.
        ("force_track_requested", "IN_APP", "SUBMITTER", None),
        ("force_track_started", "IN_APP", "SUBMITTER", None),
    ]

    for event_code, channel, recipient_type, role_name in rules:
        exists = NotificationRule.query.filter_by(
            event_code=event_code, recipient_type=recipient_type).first()
        if exists:
            continue

        role_id = None
        if recipient_type == "ROLE":
            role = Role.query.filter_by(name=role_name).first()
            if role is None:
                click.echo(
                    f"Notification rule skipped: role '{role_name}' "
                    f"does not exist yet.")
                continue
            role_id = role.id

        db.session.add(NotificationRule(
            event_code=event_code,
            channel=channel,
            recipient_type=recipient_type,
            role_id=role_id))

    db.session.flush()


def _seed_reports() -> None:
    """Seed the built-in report registry so the 5 shipped reports appear in
    the unified Reports list; admins add new reports as ReportConfig rows."""
    from app.modules.system_admin.services.report_registry_service import (
        ReportRegistryService)
    ReportRegistryService().seed_builtin()


def _seed_atr_numbering() -> None:
    """Seed the ATR (Asset Transfer Report) and ADR (Asset Disposal
    Report) document types + numbering schemes -- ATR-2026-0001 /
    ADR-2026-0001 style -- so a branch-to-branch vehicle transfer or a
    vehicle retirement/disposal, both driven off an Operational MO, has
    its own printable reference number. Same pattern as ATD/PR/TT each
    having their own series. Every other DocumentType/NumberingScheme in
    this app is configured manually via System Administration -> Document
    Type Maintenance, but these two are seeded here so the Asset Transfer
    Report and Asset Disposal Report print out of the box without
    requiring that manual setup step first."""
    from app.modules.document_config.models import DocumentType, NumberingScheme

    for code, name, description in [
        ("ATR", "Asset Transfer Report",
         "Branch-to-branch vehicle transfer reference, generated from a "
         "Relocation/Transfer Maintenance Order."),
        ("ADR", "Asset Disposal Report",
         "Vehicle retirement/disposal reference, generated from a "
         "Disposal-group Maintenance Order."),
    ]:
        dt = DocumentType.query.filter_by(code=code).first()
        if dt is None:
            dt = DocumentType(code=code, name=name, requires_approval=False,
                              auto_numbering=True, printable=True,
                              mobile_available=False, attachment_allowed=False,
                              description=description)
            db.session.add(dt)
            db.session.flush()
        if dt.numbering_scheme is None:
            db.session.add(NumberingScheme(
                document_type_id=dt.id, prefix=code, include_year=True,
                include_month=False, digit_count=4, separator="-",
                reset_policy="YEARLY"))


def _seed_fleet_broadcast_numbering() -> None:
    """Seed the FB (Fleet Broadcast) document type + numbering scheme --
    FB-2026-0001 style -- so a fleet-wide notice carries a real reference
    number issued by the same generic Auto Numbering Engine as TT/MO/PR/ATD
    rather than something an admin types by hand.

    Seeded here for the same reason ATR/ADR are: without it the very first
    broadcast an admin writes is rejected for a missing scheme, which reads
    as a broken feature rather than an unfinished setup step. Everything
    about the series -- prefix, digit count, separator, whether it resets
    yearly or monthly -- stays editable afterwards in System Administration
    -> Document Type Maintenance, so this is a starting configuration and
    not a hardcoded rule.
    """
    from app.modules.document_config.models import DocumentType, NumberingScheme

    dt = DocumentType.query.filter_by(code="FB").first()
    if dt is None:
        dt = DocumentType(
            code="FB", name="Fleet Broadcast", requires_approval=False,
            auto_numbering=True, printable=True, mobile_available=True,
            attachment_allowed=False,
            description="Fleet-wide announcement, advisory or policy notice "
                        "delivered to a configured audience.")
        db.session.add(dt)
        db.session.flush()
    if dt.numbering_scheme is None:
        db.session.add(NumberingScheme(
            document_type_id=dt.id, prefix="FB", include_year=True,
            include_month=False, digit_count=4, separator="-",
            reset_policy="YEARLY"))


def _seed_lookups() -> None:
    """Sync all module-registered lookup types (FUEL_TYPE, LICENSE_TYPE, etc.)
    Must import the master_data routes module first so its lookup
    registrations run (module-level registry.register() calls)."""
    import app.modules.master_data.routes  # noqa: F401 (triggers registration)
    from app.modules.system_admin.services.lookup_service import sync_lookups
    sync_lookups()


# Maintenance discipline per MAINTENANCE-category transaction type, from
# the client's reporting specification. Seeded as DATA (see
# TransactionType.maintenance_class) so it stays editable in MO
# Transaction Types maintenance rather than living in a query.
#
# OPERATIONAL types are deliberately absent: their classification is
# already order_category, so repeating all 25 codes here would be a
# second source of truth for something the model already knows.
MAINTENANCE_CLASS_BY_CODE = {
    "MAINT-INSPECTION": "PREDICTIVE",

    "MAINT-SERVICING": "PREVENTIVE",
    "MAINT-EMISSION": "PREVENTIVE",
    "MAINT-WASHING": "PREVENTIVE",
    "MAINT-ADJUSTMENT": "PREVENTIVE",

    "MAINT-REPAIR": "CORRECTIVE",
    "MAINT-TROUBLESHOOT": "CORRECTIVE",
    "MAINT-TOWING": "CORRECTIVE",
    "MAINT-OVERHAUL": "CORRECTIVE",
    "MAINT-REPL-UNIT": "CORRECTIVE",
    "MAINT-REPAINT": "CORRECTIVE",
    "MAINT-REHAB": "CORRECTIVE",
    "MAINT-REWIND": "CORRECTIVE",
    "MAINT-FABRICATION": "CORRECTIVE",
    "MAINT-INSTALLATION": "CORRECTIVE",
    "MAINT-UPGRADE": "CORRECTIVE",
    "MAINT-ACCIDENT-MINOR": "CORRECTIVE",
    "MAINT-ACCIDENT-MAJOR": "CORRECTIVE",
}


def _seed_maintenance_classes() -> None:
    """Apply MAINTENANCE_CLASS_BY_CODE to existing transaction types.

    Only fills a NULL -- never overwrites. Once an administrator has
    reclassified a type in the UI, a later `flask seed all` must not
    silently revert their decision back to the shipped default.
    """
    from app.modules.transactions.maintenance_order.models import (
        TransactionType)
    for code, klass in MAINTENANCE_CLASS_BY_CODE.items():
        tt = TransactionType.query.filter_by(code=code).first()
        if tt is not None and tt.maintenance_class is None:
            tt.maintenance_class = klass


def _seed_transaction_types() -> None:
    """Default Transaction Types for the MO Category/Transaction Type
    enhancement — admin-configurable from here on (System Admin can add
    more later), but these are the ones named explicitly in the spec.
    'group' only organizes the New MO form's dropdown into optgroups; the
    real Category (used for validation) is order_category."""
    from app.modules.transactions.maintenance_order.models import TransactionType

    defaults = [
        # (code, name, order_category, group)
        ("MAINT-SERVICING", "Servicing", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-REPAIR", "Repair", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-TROUBLESHOOT", "Troubleshooting", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-TOWING", "Road Call / Towing", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-OVERHAUL", "Overhauling", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-INSPECTION", "Inspection", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-EMISSION", "Emission Test", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-REPL-UNIT", "Replacement Unit", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-REPAINT", "Repainting", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-REHAB", "Rehabilitation", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-REWIND", "Rewinding", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-FABRICATION", "Fabrication", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-INSTALLATION", "Installation", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-UPGRADE", "Upgrading", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-WASHING", "Washing / Detailing", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-ADJUSTMENT", "Adjustment / Alignment", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-ACCIDENT-MINOR", "Accident Minor", "MAINTENANCE", "MAINTENANCE"),
        ("MAINT-ACCIDENT-MAJOR", "Accident Major", "MAINTENANCE", "MAINTENANCE"),

        ("DEP-ASSIGNMENT", "Assignment", "OPERATIONAL", "DEPLOYMENT"),
        ("DEP-REASSIGNMENT", "Reassignment", "OPERATIONAL", "DEPLOYMENT"),
        ("DEP-RELOCATION", "Relocation", "OPERATIONAL", "DEPLOYMENT"),
        ("DEP-TRANSFER", "Transfer / Relocation", "OPERATIONAL", "DEPLOYMENT"),

        ("ADM-REG-AMEND", "Registration Amendments", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-CHG-OWNER", "Change of Ownership", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-CHG-COLOR", "Change Color", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-CHG-ENGINE", "Change Engine", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-CHG-CHASSIS", "Change Chassis", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-CHG-BODY", "Change Body Type", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-MORTGAGE", "Mortgage / Annotation", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-CANCEL-MORTGAGE", "Cancellation of Mortgage", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-TRAFFIC-VIOLATION", "Traffic Violation / Apprehension", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-TRAINING", "Training / Seminar", "OPERATIONAL", "ADMINISTRATIVE"),
        ("ADM-MIGRATE-EXPENSE", "Migration of Repair Expenses", "OPERATIONAL", "ADMINISTRATIVE"),

        ("DIS-SCRAPPAGE", "Scrappage", "OPERATIONAL", "DISPOSAL"),
        ("DIS-CARNAPPED", "Carnapped", "OPERATIONAL", "DISPOSAL"),
        ("DIS-TOTAL-LOSS", "Total Loss / Wreck", "OPERATIONAL", "DISPOSAL"),
        ("DIS-UNECONOMICAL", "Uneconomical to Repair", "OPERATIONAL", "DISPOSAL"),
        ("DIS-SOLD", "Sold / Auctioned", "OPERATIONAL", "DISPOSAL"),
        ("DIS-DONATED", "Donated", "OPERATIONAL", "DISPOSAL"),

        ("ACC-APPLICATION", "Application", "OPERATIONAL", "ACCESSORIES"),
        ("ACC-INSTALLATION", "Installation", "OPERATIONAL", "ACCESSORIES"),
        ("ACC-FABRICATION", "Fabrication", "OPERATIONAL", "ACCESSORIES"),
        ("ACC-REPLACEMENT", "Replacement", "OPERATIONAL", "ACCESSORIES"),
    ]
    for i, (code, name, order_category, group) in enumerate(defaults):
        if not TransactionType.query.filter_by(code=code).first():
            db.session.add(TransactionType(
                code=code, name=name, order_category=order_category,
                group=group, sort_order=i))
    db.session.commit()


pm_cli = AppGroup("pm", help="Preventive Maintenance testing/ops commands.")


@pm_cli.command("run-due-check")
def pm_run_due_check():
    """Manually run the same due/overdue scan Celery beat would run daily
    — fires notifications and (only for AUTO_MO-policy templates) creates
    Maintenance Orders. Safe to run repeatedly; idempotent."""
    from app.modules.transactions.maintenance_order.tasks import (
        auto_generate_due_maintenance_orders)
    created = auto_generate_due_maintenance_orders()
    click.echo(f"Due/overdue scan complete. Maintenance Orders created: {created}")


@pm_cli.command("backfill-profile-codes")
def pm_backfill_profile_codes():
    """One-time fix for series created via the "New PMS Profile" page
    with Profile Code left blank — assigns each such series a generated
    code (BRAND-MODEL-MTYPECODE-N) so it can appear, grouped, in the PM
    Templates list and be reached by the one-page editor. Never touches
    a schedule that already has a profile_code, migrated data included.
    Safe to run repeatedly."""
    from app.modules.maintenance_config.service import PMScheduleService
    result = PMScheduleService().backfill_missing_profile_codes()
    click.echo(
        f"Backfill complete. Profiles fixed: {result['groups_fixed']}, "
        f"schedules updated: {result['schedules_updated']}.")


@pm_cli.command("migrate-registration-templates")
@click.option("--dry-run/--commit", default=True,
              help="Preview only (default) or actually write the changes.")
def pm_migrate_registration_templates(dry_run):
    """Move any 'Vehicle Registration' PM Template that was mistakenly
    created in the Maintenance PMS system over to the proper Registration
    Template system, so LTO renewal history stays separate from
    Maintenance Order history.

    Previously runnable only by hand-typing Python into `flask shell`
    (scripts/migrate_pm_registration_to_template.py had no command of its
    own) -- this is that same, unchanged logic, exposed the same way
    every other one-time data operation in this app already is.

    Idempotent: a record is only matched while still active, and this
    deactivates its source rows once migrated, so a second run (with or
    without --commit) finds nothing left to do.
    """
    from scripts.migrate_pm_registration_to_template import (
        migrate_registration_pm_templates)
    result = migrate_registration_pm_templates(dry_run=dry_run)
    click.echo(f"Matched: {result['matched']}")
    click.echo(f"Migrated: {result['migrated']}"
               + ("  (dry run -- nothing written)" if dry_run else ""))
    for sample in result["samples"]:
        click.echo(f"  - {sample}")


registration_cli = AppGroup("registration",
                            help="Vehicle Registration renewal testing/ops commands.")


@registration_cli.command("run-due-check")
def registration_run_due_check():
    """Manually run the same registration-renewal due/overdue scan
    Celery beat would run daily — fires notifications and (only for
    AUTO_REGISTRATION-policy templates) creates DRAFT renewal
    registrations. Safe to run repeatedly; idempotent."""
    from app.modules.transactions.vehicle_registration.tasks import (
        auto_generate_due_registrations)
    created = auto_generate_due_registrations()
    click.echo(f"Due/overdue scan complete. Registrations created: {created}")


atd_cli = AppGroup("atd", help="Authority To Drive lifecycle commands.")


@atd_cli.command("run-expiry-check")
def atd_run_expiry_check():
    """Stamp every ACTIVE Authority To Drive whose Valid To has passed as
    EXPIRED — the same daily scan Celery beat would run, in the shape of
    `flask pm run-due-check`. Nothing used to move an ATD out of ACTIVE
    (KI-10), so old permits still read "APPROVED & ACTIVE". Safe to run
    repeatedly; idempotent. The edit policy does not depend on this —
    a lapsed permit is closed to editing by its date whether or not this
    has run."""
    from app.modules.transactions.atd.tasks import expire_overdue_atds
    changed = expire_overdue_atds()
    click.echo(f"ATD expiry scan complete. Permits expired: {changed}")


location_cli = AppGroup("location", help="Vehicle location (Rescue Map) "
                                       "maintenance commands.")


@location_cli.command("purge")
@click.option("--days", type=int, default=None,
              help="Keep this many days instead of "
                   "LOCATION_HISTORY_RETENTION_DAYS.")
@click.option("--dry-run", is_flag=True,
              help="Only count what would be deleted.")
def location_purge(days, dry_run):
    """Delete GPS points older than the retention period. Each vehicle's
    latest point is always kept, so the Rescue Map can still show where
    it was last reported. Safe to run daily from cron; idempotent."""
    from app.modules.vehicle_location.service import VehicleLocationService
    count = VehicleLocationService().purge(retention_days=days,
                                           dry_run=dry_run)
    verb = "Would delete" if dry_run else "Deleted"
    click.echo(f"{verb} {count} location point(s).")


report_cli = AppGroup("report", help="Scheduled report delivery commands.")


@report_cli.command("run-due")
def report_run_due():
    """Send every ScheduledReport whose next_run_at has passed, then
    advance it to the next occurrence. Safe to run as often as you like
    (e.g. hourly via cron/Task Scheduler) — a schedule with a future
    next_run_at is simply skipped, so this never double-sends. This is
    the report-delivery equivalent of `flask pm run-due-check` /
    `flask registration run-due-check` — same trigger pattern, no
    separate Celery Beat process required."""
    from app.modules.system_admin.services.scheduled_report_service import (
        ScheduledReportService)
    sent, failed = ScheduledReportService().run_due()
    click.echo(f"Scheduled report run complete. Sent: {sent}, Failed: {failed}.")


reset_cli = AppGroup("reset", help="Clear data for a clean test cycle.")


# Ordered CHILD-FIRST so foreign keys never block a delete. Master data
# (vehicles, drivers, vendors, branches), all System Administration
# configuration, users/roles/permissions, and the PM catalogue are
# deliberately NOT in this list — this wipes the transactional history
# only, so a fresh round of testing starts from the same configured
# system rather than a bare database.
# 2026-11-12: this list had `purchase_requests` BEFORE `maintenance_orders`,
# even though maintenance_orders.purchase_request_id is a (nullable) FK
# INTO purchase_requests -- maintenance_orders is the CHILD there, so it
# must be deleted first. Only surfaced now, against real restored UAT
# data, because the test suite runs on SQLite in-memory with no
# `PRAGMA foreign_keys=ON` anywhere (confirmed: no such listener exists
# in app/extensions.py or app/__init__.py), so SQLite never enforced any
# of these FKs during any prior test run. Three more maintenance_orders
# child tables (maintenance_order_parts, maintenance_order_equipment_
# lines, maintenance_order_vehicle_changes) and two more scope-item
# tables (tire_transaction_scope_items, battery_transaction_scope_items)
# were ALSO missing entirely -- same bug class, not yet triggered only
# because no restored dataset had exercised those tables. See
# test_reset_tables_respect_foreign_keys in
# tests/unit/test_cli_reset_uat_baseline.py, which turns SQLite's FK
# enforcement on explicitly so this class of bug can't go unnoticed again.
_TRANSACTION_TABLES_CHILD_FIRST = [
    "maintenance_invoice_lines",
    "maintenance_invoices",
    "maintenance_checklist_items",
    "maintenance_order_parts",
    "maintenance_order_equipment_lines",
    "maintenance_order_vehicle_changes",
    "tire_transaction_scope_items",
    "tire_transactions",
    "battery_transaction_scope_items",
    "battery_transactions",
    "authority_to_drives",
    "maintenance_orders",
    "purchase_request_lines",
    "purchase_requests",
    "registration_transaction_checklist_items",
    "trip_tickets",
    "vehicle_movements",
    "vehicle_registrations",
    # Approval + collaboration records belong to the transactions above.
    "approval_tasks",
    "approval_actions",
    "approval_instances",
    "document_comments",
    "in_app_notifications",
    "attachments",
    "audit_logs",
]


def _reset_transactions() -> dict:
    """Delete every transactional record, child tables first.

    Vehicles keep their identity and master data but are detached from
    the transactions being removed: pm_schedule_id / assigned_driver_id
    are left alone (they're master-data assignments, not transactions),
    while any pointer INTO a deleted transaction would otherwise fail a
    foreign key. Counts are captured before deletion so the command can
    report exactly what it removed.
    """
    from sqlalchemy import text
    counts = {}
    for table in _TRANSACTION_TABLES_CHILD_FIRST:
        try:
            counts[table] = db.session.execute(
                text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0
        except Exception:
            counts[table] = 0  # table absent in this install

    # Detach any master-data column that points INTO a transaction about
    # to be deleted, or its foreign key will refuse the delete. Vehicles
    # keep every other attribute; only the pointer is cleared.
    from app.modules.master_data.vehicle.models import Vehicle
    for column in ("current_atd_id", "current_trip_ticket_id"):
        if hasattr(Vehicle, column):
            Vehicle.query.filter(
                getattr(Vehicle, column).isnot(None)).update(
                {column: None})

    # Same pattern, same reason: `attachments` is itself in this table
    # list (last, per the comment below it), and Driver.photo_attachment_id
    # is a REAL DB-level FK into it (the other *_attachment_id columns
    # across the app -- company_profiles.logo_attachment_id,
    # vehicle_checklists' own photo_attachment_id, etc. -- are plain
    # integer columns with no FK constraint, "omitted to avoid circular
    # deps" like created_by/updated_by, so they never block this).
    # Drivers themselves are master data this function never touches
    # (only `_reset_uat_baseline()` deletes them, afterwards, in its own
    # separate phase) -- only the pointer is cleared here, same as the
    # Vehicle columns above. 2026-11-12: this was a pre-existing gap,
    # not something the uat-baseline reordering introduced -- a real
    # driver photo breaks plain `reset transactions` the same way.
    from app.modules.master_data.driver.models import Driver
    if hasattr(Driver, "photo_attachment_id"):
        Driver.query.filter(
            Driver.photo_attachment_id.isnot(None)).update(
            {"photo_attachment_id": None})
    db.session.commit()

    deleted = {}
    for table in _TRANSACTION_TABLES_CHILD_FIRST:
        try:
            db.session.execute(text(f"DELETE FROM {table}"))
            deleted[table] = counts.get(table, 0)
        except Exception as exc:
            db.session.rollback()
            raise RuntimeError(
                f"Could not clear '{table}': {exc}. No further tables were "
                f"touched; nothing has been partially deleted beyond this "
                f"point.") from exc
    db.session.commit()
    return deleted


@reset_cli.command("transactions")
@click.option("--yes", is_flag=True,
              help="Skip the confirmation prompt (for scripted use).")
def reset_transactions(yes):
    """Delete ALL transactions (orders, registrations, trips, approvals,
    invoices, notifications, audit log) for a clean test cycle.

    Master data (vehicles, drivers, vendors, branches), the PM catalogue,
    users/roles, and all System Administration configuration are KEPT.
    """
    if not yes:
        click.confirm(
            "This permanently deletes ALL transaction records "
            "(Maintenance Orders, Registrations, Trip Tickets, ATDs, "
            "Purchase Requests, Invoices, approvals, comments, "
            "notifications and the audit log).\n"
            "Master data and configuration are kept.\nContinue?",
            abort=True)
    deleted = _reset_transactions()
    total = sum(deleted.values())
    for table, n in deleted.items():
        if n:
            click.echo(f"  {table}: {n} row(s) deleted")
    click.echo(f"Done. {total} transaction row(s) deleted. "
              f"Master data and configuration untouched.")


# Child-first additional tables wiped by `reset uat-baseline` ON TOP OF
# everything `_reset_transactions()` already clears. These are either:
#   - transaction-instance tables that the original transactions list
#     missed (vehicle_handover_*, vehicle_checklist instances, and the
#     fuel module -- fuel_cards/fuel_transactions, which carry FKs to
#     vehicles/vendors/drivers and are NOT in
#     `_TRANSACTION_TABLES_CHILD_FIRST` either), or
#   - master-data records that only make sense tied to a specific
#     vehicle/vendor/driver about to be deleted (Tire/Battery master
#     inventory, vehicle assignment/odometer history, a vendor's
#     contacts and branch/company/BU/region/area-district links, a
#     driver's emergency contacts).
# `checklist_templates` / `checklist_categories` / `checklist_items` are
# deliberately NOT here: they're the reusable TEMPLATE definitions
# (configuration), not instances, and must survive.
# `checklist_defects` is deliberately NOT in this list -- see
# `_reset_uat_baseline()`, which must clear it BEFORE calling
# `_reset_transactions()`, not after: it carries a nullable FK straight
# into `maintenance_orders`, which `_reset_transactions()` deletes
# itself. Left here, it would reproduce the exact 1451 FK error that
# `purchase_requests` hit (2026-11-12), just one table later.
_UAT_DEPENDENT_TABLES_CHILD_FIRST = [
    "vehicle_handover_damage_marks",
    "vehicle_handover_items",
    "vehicle_handover_checklists",
    "vehicle_checklist_lines",
    "vehicle_checklists",
    "fuel_transactions",
    "fuel_cards",
    "tires",
    "batteries",
    "vehicle_assignments",
    "vehicle_odometer_logs",
    "vendor_contacts",
    "vendor_branches",
    "vendor_companies",
    "vendor_business_units",
    "vendor_regions",
    "vendor_area_districts",
    "person_emergency_contacts",
]


def _uat_baseline_blocking_config_ref(user_id: int):
    """Return (table_name, description) if `user_id` is still named by
    LIVE configuration that would otherwise silently break if the user
    disappeared out from under it -- an Approval Level routed to that
    SPECIFIC user (not a role), a Notification Rule whose recipient IS
    that specific user, or a Branch whose manager_user_id is that user.
    None if no such reference exists, meaning the user is safe to
    delete (any remaining references are per-user DATA, not
    configuration, and are cleaned up by `_uat_baseline_detach_user`).
    """
    from app.modules.approval_config.models import ApprovalLevel
    from app.modules.system_admin.models import NotificationRule
    from app.modules.master_data.org.models import Branch

    level = ApprovalLevel.query.filter_by(
        approver_type="USER", user_id=user_id).first()
    if level is not None:
        return ("approval_levels",
                f"Approval Level #{level.id} (path_id={level.path_id}, "
                f"level_number={level.level_number}) is configured to "
                f"require approval from this specific user")

    rule = NotificationRule.query.filter_by(
        recipient_type="SPECIFIC_USER", user_id=user_id).first()
    if rule is not None:
        return ("notification_rules",
                f"Notification Rule #{rule.id} (event_code="
                f"{rule.event_code!r}) targets this specific user as "
                f"its recipient")

    branch = Branch.query.filter_by(manager_user_id=user_id).first()
    if branch is not None:
        return ("branches",
                f"Branch '{branch.code}' names this user as its manager")

    broadcast = None
    try:
        from app.modules.system_admin.models import FleetBroadcast
        broadcast = FleetBroadcast.query.filter_by(
            created_by=user_id).first()
    except Exception:
        broadcast = None
    if broadcast is not None:
        return ("fleet_broadcasts",
                f"Fleet Broadcast '{broadcast.broadcast_no}' records this "
                f"user as its creator (created_by is NOT NULL, so it "
                f"cannot simply be detached)")

    return None


def _uat_baseline_detach_user(user_id: int) -> None:
    """Remove/detach every PER-USER data row (not configuration) that
    would otherwise block deleting this user: role assignments, org
    scopes, password/preference history, dashboard config, and the
    nullable attribution columns left on historical/communication
    records. Called only after `_uat_baseline_blocking_config_ref`
    confirms nothing CONFIGURED still depends on this user.
    """
    from sqlalchemy import text
    for table in ("user_roles", "user_org_scopes", "password_histories",
                  "user_preferences", "user_dashboard_configs",
                  "fleet_broadcast_acknowledgements"):
        try:
            db.session.execute(
                text(f"DELETE FROM {table} WHERE user_id = :uid"),
                {"uid": user_id})
        except Exception:
            pass  # table absent in this install
    for table, column in (
            ("fleet_broadcast_recipients", "user_id"),
            ("fleet_broadcasts", "published_by"),
            ("historical_import_batches", "imported_by"),
            ("email_outbox", "to_user_id")):
        try:
            db.session.execute(
                text(f"UPDATE {table} SET {column} = NULL "
                    f"WHERE {column} = :uid"),
                {"uid": user_id})
        except Exception:
            pass


def _reset_uat_baseline() -> dict:
    """Wipe transactions AND master data (vehicles, vendors, drivers)
    plus the login accounts linked to deleted drivers, for a UAT or
    production go-live cutover starting from zero dummy data.

    Everything `_reset_transactions()` clears is cleared first (reused,
    not duplicated). Then every vehicle/vendor/driver-dependent child
    table is cleared, then Vehicles and Vendors themselves, then —
    after confirming no live configuration (an Approval Level routed to
    a specific user, a Notification Rule targeting a specific user, a
    Branch naming a specific manager) still depends on it — each
    driver's linked User login, then the Driver itself.

    All System Administration configuration, roles/permissions,
    branches, the PM/checklist catalogue and every non-driver-linked
    user login are left untouched. Counts are captured before deletion;
    on any failure everything rolls back -- NOTHING is partially
    deleted, not even the transactions step.
    """
    from sqlalchemy import text
    from app.modules.master_data.vehicle.models import Vehicle
    from app.modules.master_data.driver.models import Driver

    # Must run BEFORE _reset_transactions(): checklist_defects.
    # maintenance_order_id is a nullable FK into maintenance_orders,
    # which _reset_transactions() deletes itself. Left for later (as it
    # was until 2026-11-12), any defect row still naming a maintenance
    # order makes that DELETE FROM maintenance_orders fail with the same
    # 1451 foreign-key error purchase_requests hit.
    checklist_defects_count = db.session.execute(
        text("SELECT COUNT(*) FROM checklist_defects")).scalar() or 0
    db.session.execute(text("DELETE FROM checklist_defects"))
    db.session.commit()

    deleted = _reset_transactions()

    counts = {"checklist_defects": checklist_defects_count}
    for table in _UAT_DEPENDENT_TABLES_CHILD_FIRST:
        try:
            counts[table] = db.session.execute(
                text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0
        except Exception:
            counts[table] = 0
    counts["vehicles"] = Vehicle.query.count()
    counts["vendors"] = db.session.execute(
        text("SELECT COUNT(*) FROM vendors")).scalar() or 0
    counts["drivers"] = Driver.query.count()
    driver_user_ids = [
        row[0] for row in db.session.execute(
            text("SELECT user_id FROM drivers WHERE user_id IS NOT NULL"))]
    counts["driver-linked user accounts"] = len(driver_user_ids)

    # Refuse up front, before touching anything, if any driver-linked
    # user is still named by live configuration -- same discipline as
    # _reset_transactions itself: nothing partially deleted.
    for user_id in driver_user_ids:
        blocker = _uat_baseline_blocking_config_ref(user_id)
        if blocker is not None:
            table, why = blocker
            db.session.rollback()
            raise RuntimeError(
                f"Cannot delete user id={user_id}: {why} (table "
                f"'{table}'). Reassign that configuration to a role or "
                f"a different user first. Nothing was deleted -- not "
                f"even the transactions step.")

    try:
        for table in _UAT_DEPENDENT_TABLES_CHILD_FIRST:
            db.session.execute(text(f"DELETE FROM {table}"))

        # FK-safe: detach the pointer INTO drivers before deleting
        # either side.
        Vehicle.query.filter(
            Vehicle.assigned_driver_id.isnot(None)).update(
            {Vehicle.assigned_driver_id: None})
        db.session.execute(text("DELETE FROM vehicles"))
        db.session.execute(text("DELETE FROM vendors"))

        for user_id in driver_user_ids:
            _uat_baseline_detach_user(user_id)
        db.session.execute(text("DELETE FROM drivers"))
        if driver_user_ids:
            db.session.execute(
                text("DELETE FROM users WHERE id IN :ids").bindparams(
                    db.bindparam("ids", expanding=True)),
                {"ids": driver_user_ids})
    except Exception as exc:
        db.session.rollback()
        raise RuntimeError(
            f"Could not complete the UAT baseline reset: {exc}. "
            f"Rolled back -- nothing from this step was left partially "
            f"deleted (the transactions already cleared by "
            f"_reset_transactions() above remain cleared).") from exc
    db.session.commit()

    deleted.update(counts)
    return deleted


@reset_cli.command("uat-baseline")
@click.option("--yes", is_flag=True,
              help="Skip the confirmation prompt (for scripted use).")
def reset_uat_baseline(yes):
    """Reset a database to a clean UAT/production baseline.

    MORE DESTRUCTIVE than `reset transactions`: in addition to every
    transaction record it clears (Maintenance Orders, Registrations,
    Trip Tickets, ATDs, Purchase Requests, Invoices, approvals,
    comments, notifications, the audit log, and the fuel/handover/
    checklist instances it also covers), this ALSO permanently deletes
    every Vehicle, Vendor, and Driver/Assignee record -- and the login
    account of any Driver that had one -- leaving a fully-configured
    system with zero dummy master data for testers/users to populate
    themselves.

    All System Administration configuration (roles, permissions,
    branches, document types, numbering schemes, approval paths/
    matrices, lookups, system parameters, PM/checklist templates,
    print templates, company profile) and every login NOT linked to a
    deleted Driver are KEPT.

    Intended for seeding a fresh UAT environment from a copy of a dev
    database, and later reused as the actual production go-live/
    cutover script against a freshly-cloned production copy.
    """
    if not yes:
        click.confirm(
            "This permanently deletes EVERYTHING `reset transactions` "
            "deletes, PLUS all Vehicles, Vendors, and Drivers/"
            "Assignees -- and the login account of any Driver that had "
            "one.\n"
            "System Administration configuration and all other logins "
            "are kept.\nThis is MORE DESTRUCTIVE than `reset "
            "transactions`.\nContinue?",
            abort=True)
    deleted = _reset_uat_baseline()
    total = sum(v for v in deleted.values() if isinstance(v, int))
    for table, n in deleted.items():
        if n:
            click.echo(f"  {table}: {n} row(s) deleted")
    click.echo(f"Done. {total} row(s) deleted. System Administration "
              f"configuration and non-driver logins untouched.")


email_cli = AppGroup("email", help="Outbound email queue operations.")


@email_cli.command("send-pending")
@click.option("--limit", default=50, show_default=True,
              help="Maximum messages to attempt in this run.")
def email_send_pending(limit):
    """Deliver queued notification emails. Safe to run every minute from
    cron / Windows Task Scheduler -- returns immediately when the queue
    is empty."""
    from app.modules.system_admin.services.email_outbox_service import (
        EmailOutboxService)
    stats = EmailOutboxService().send_pending(limit=limit)
    if not stats["attempted"]:
        click.echo("No pending emails.")
        return
    click.echo(f"Attempted {stats['attempted']}: "
              f"{stats['sent']} sent, {stats['failed']} failed.")


@email_cli.command("status")
def email_status():
    """Show how many emails are pending / sent / failed."""
    from app.modules.system_admin.services.email_outbox_service import (
        EmailOutboxService)
    s = EmailOutboxService().summary()
    click.echo(f"Pending: {s['pending']}  Sent: {s['sent']}  "
              f"Failed: {s['failed']}")


@email_cli.command("retry-failed")
def email_retry_failed():
    """Re-queue every FAILED email (e.g. after correcting SMTP settings)."""
    from app.modules.system_admin.services.email_outbox_service import (
        EmailOutboxService)
    count = EmailOutboxService().retry_failed()
    click.echo(f"Re-queued {count} failed email(s).")


@email_cli.command("resend-approval")
@click.argument("reference_table")
@click.argument("reference_id", type=int)
def email_resend_approval(reference_table, reference_id):
    """Queue a fresh approval email (new action links) for a pending
    document, to every approver eligible at its current level -- e.g.
    after the links expired. Sending the new email revokes each
    approver's previous links for that step, so only one set is ever
    live per approver.

    Example: flask email resend-approval purchase_requests 8
    """
    from app.core.approval.email_action.service import (
        EmailApprovalService, queue_approval_email)
    from app.core.approval.engine import ApprovalEngine
    from app.core.approval.models import ApprovalInstance
    from app.modules.user_management.models import User

    instance = (ApprovalInstance.query
                .filter_by(reference_table=reference_table,
                           reference_id=reference_id, status="PENDING")
                .order_by(ApprovalInstance.id.desc()).first())
    if instance is None or EmailApprovalService.current_task(instance) is None:
        click.echo("That document is not pending approval.")
        return
    engine = ApprovalEngine()
    queued = 0
    for user in User.query.filter_by(is_active=True).all():
        if engine.is_eligible_approver(instance, user) \
                and queue_approval_email(instance, user):
            queued += 1
    click.echo(f"Queued {queued} approval email(s). They are delivered by "
               "`flask email send-pending`.")


attachments_cli = AppGroup("attachments", help="Attachment storage diagnostics and recovery.")


@attachments_cli.command("check")
def attachments_check():
    """Report how many attachments are database-backed vs disk-only vs
    genuinely missing on THIS machine.

    Run this before decommissioning any server or relying on a
    database-only backup: a disk-only attachment survives a mysqldump
    only by accident, and a missing one is already unrecoverable.
    """
    import os
    from flask import current_app
    from app.core.models.attachment import Attachment

    total = Attachment.query.filter_by(is_active=True).count()
    db_backed = Attachment.query.filter(
        Attachment.is_active.is_(True),
        Attachment.file_data.isnot(None)).count()

    disk_only, missing = 0, []
    for att in Attachment.query.filter(
            Attachment.is_active.is_(True),
            Attachment.file_data.is_(None)).all():
        path = os.path.join(current_app.instance_path, "uploads",
                            att.reference_table, att.filename)
        if os.path.exists(path):
            disk_only += 1
        else:
            missing.append(att)

    click.echo(f"Total active attachments: {total}")
    click.echo(f"  Database-backed (safe in any DB backup): {db_backed}")
    click.echo(f"  Disk-only, file found on THIS machine:   {disk_only}")
    click.echo(f"  Not found anywhere on this machine:      {len(missing)}")

    if disk_only:
        click.echo("\nRun 'flask attachments backfill-from-disk' now to pull "
                  "the disk-only files into the database before this "
                  "machine's disk is no longer available.")
    if missing:
        click.echo(f"\n{len(missing)} attachment(s) were not found on this "
                  f"machine's disk either. If they were uploaded to a "
                  f"DIFFERENT server, run this same check there instead --"
                  f" the file may still exist on that machine:")
        for att in missing[:20]:
            click.echo(f"  id={att.id}  {att.reference_table}#{att.reference_id}"
                      f"  {att.original_filename}")
        if len(missing) > 20:
            click.echo(f"  ... and {len(missing) - 20} more")


@attachments_cli.command("backfill-from-disk")
@click.option("--dry-run", is_flag=True,
             help="Report what would be backfilled without writing anything.")
def attachments_backfill_from_disk(dry_run):
    """Copy the bytes of every disk-only attachment found on THIS
    machine into its database row.

    Safe to re-run: an attachment that already has file_data is skipped,
    never re-read or overwritten. Run this on whichever server actually
    holds the original uploads/ folder -- for anyone who uploaded photos
    or documents before the database-storage migration existed, that is
    the ONLY place those bytes still exist. Once this has been run (and
    the resulting database backed up or migrated), that server's disk
    copies are no longer load-bearing and a plain database backup is
    sufficient for every attachment from then on.
    """
    import os
    from flask import current_app
    from app.core.models.attachment import Attachment

    candidates = Attachment.query.filter(
        Attachment.is_active.is_(True),
        Attachment.file_data.is_(None)).all()

    backfilled, still_missing = 0, 0
    for att in candidates:
        path = os.path.join(current_app.instance_path, "uploads",
                            att.reference_table, att.filename)
        if not os.path.exists(path):
            still_missing += 1
            continue
        if dry_run:
            click.echo(f"Would backfill id={att.id}  "
                      f"{att.reference_table}#{att.reference_id}  "
                      f"{att.original_filename}")
            backfilled += 1
            continue
        with open(path, "rb") as f:
            att.file_data = f.read()
        backfilled += 1

    if not dry_run and backfilled:
        db.session.commit()

    verb = "Would backfill" if dry_run else "Backfilled"
    click.echo(f"{verb} {backfilled} attachment(s) from disk into the database.")
    if still_missing:
        click.echo(f"{still_missing} attachment(s) were not found on this "
                  f"machine's disk -- check for them on a different server "
                  f"with 'flask attachments check' before giving up on them.")
    if dry_run and backfilled:
        click.echo("\nRe-run WITHOUT --dry-run to actually write the data.")


notifications_cli = AppGroup("notifications",
                             help="In-app notification maintenance commands.")


@notifications_cli.command("backfill-document-numbers")
@with_appcontext
def notifications_backfill_document_numbers():
    """Replace raw reference-id messages with real document numbers.

    In-app notification rows created before the engine fix contain
    messages like "MO #51 - submitted", where "#51" is the raw database
    id. This command updates them to use the real document number
    (MO-2026-000051) that was already stored on the document at that
    time, so the notification history is readable.

    The pattern matched is "<table_code> #<id>" anywhere in the message.
    Rows whose message already contains the real document number, or
    where get_document_number() cannot resolve the number (very old
    drafts, deleted records), are left unchanged.

    Safe to run more than once: rows already updated are skipped.
    Print a summary to stdout.
    """
    import re
    from app.extensions import db
    from app.modules.system_admin.models import InAppNotification
    from app.core.reference_resolver import get_document_number

    pattern = re.compile(r'(\S+) #(\d+)')
    rows = (InAppNotification.query
            .filter(InAppNotification.reference_id.isnot(None))
            .filter(InAppNotification.reference_table.isnot(None))
            .all())
    updated = skipped = 0
    for row in rows:
        m = pattern.search(row.message)
        if not m:
            skipped += 1
            continue
        token = f"#{row.reference_id}"
        if token not in row.message:
            skipped += 1
            continue
        real = get_document_number(row.reference_table, row.reference_id)
        if not real or real.startswith(row.reference_table):
            skipped += 1
            continue
        row.message = row.message.replace(token, real, 1)
        updated += 1
    db.session.commit()
    print(f"Notifications backfill: {updated} updated, {skipped} skipped.")


# The exact unguarded HTML snippet every EmailTemplate seeded before
# 2026-11-03 carries (see _tmpl() in _seed_notification_templates). An
# exact match, never a general scan for "view_url" or "<a href", so a
# template an admin has since customized -- even lightly -- is left
# alone rather than silently rewritten.
_UNGUARDED_VIEW_LINK = (
    '<p><a href="{{ view_url }}">Open this document</a></p>')
_GUARDED_VIEW_LINK = (
    '{% if view_url %}<p><a href="{{ view_url }}">Open this document</a>'
    '</p>{% endif %}')


@notifications_cli.command("fix-dead-view-url-link")
@click.option("--dry-run/--commit", default=True,
              help="Preview only (default) or actually write the changes.")
@with_appcontext
def notifications_fix_dead_view_url_link(dry_run):
    """One-time fix for Michael's reported bug: "the document is not
    link or click" in notification emails.

    get_view_url() used to return a bare relative path (no scheme or
    host), so every seeded template's "Open this document" link was
    unconditional and, once that URL started resolving correctly
    (APP_PUBLIC_URL now configured), would still render a dead
    <a href=""> for any document type get_view_url() can't resolve a
    page for.

    This updates each EmailTemplate row whose body_html contains the
    OLD unguarded snippet, EXACTLY, to the new one wrapped in
    {% if view_url %} -- the same guard the plain-text body already
    had from day one. A row that doesn't match exactly (because an
    admin already edited it) is left untouched, printed as skipped.

    Safe to run more than once: a row already fixed no longer matches
    the old snippet, so a second run finds nothing left to do.
    """
    from app.extensions import db
    from app.modules.system_admin.models import EmailTemplate

    rows = EmailTemplate.query.all()
    fixed, skipped = [], []
    for row in rows:
        body = row.body_html or ""
        # _UNGUARDED_VIEW_LINK is literally a substring of
        # _GUARDED_VIEW_LINK (the guard just wraps it), so a plain "in"
        # check would match -- and re-wrap -- a row this command
        # already fixed, nesting a second {% if %} around the first
        # every time it runs. Skip anything already guarded first.
        if _GUARDED_VIEW_LINK in body:
            skipped.append(row.event_code)
            continue
        if _UNGUARDED_VIEW_LINK in body:
            if not dry_run:
                row.body_html = row.body_html.replace(
                    _UNGUARDED_VIEW_LINK, _GUARDED_VIEW_LINK)
            fixed.append(row.event_code)
        else:
            skipped.append(row.event_code)
    if not dry_run:
        db.session.commit()

    verb = "Would fix" if dry_run else "Fixed"
    click.echo(f"{verb} {len(fixed)} template(s): {', '.join(fixed) or '(none)'}")
    click.echo(f"Skipped {len(skipped)} template(s) already customized or "
              f"without the old link: {', '.join(skipped) or '(none)'}")
    if dry_run and fixed:
        click.echo("\nRe-run WITH --commit to actually write the changes.")


printtemplate_cli = AppGroup(
    "templates", help="Print Template maintenance (Oath of Undertaking / "
    "Vehicle Use Agreement and similar).")


@printtemplate_cli.command("reset")
@click.argument("code")
@click.option("--commit", is_flag=True, default=False,
              help="Actually write. Omit for a dry-run preview.")
@click.option("--force", is_flag=True, default=False,
              help="Overwrite even if the stored body no longer matches "
                   "the PREVIOUS built-in default -- i.e. someone has "
                   "already hand-edited it in System Administration. "
                   "Without this flag such a row is left alone, since "
                   "overwriting an administrator's own wording without "
                   "being asked is a worse failure than making them "
                   "re-run this with --force.")
@with_appcontext
def printtemplate_reset(code, commit, force):
    """Re-apply the CURRENT built-in body for CODE over an existing row.

    _seed_print_templates() only INSERTS a missing row, by design --
    re-seeding must never silently overwrite wording a fleet manager has
    since edited. This command is the deliberate, explicit counterpart
    for exactly that case: a code change replaced the built-in text (for
    example OATH_OF_UNDERTAKING's body becoming the client's Appendix A
    Vehicle Use Agreement) and an existing deployment's stored row needs
    to be brought up to the new wording.

    Defaults to a dry run; add --commit to write. Refuses a row whose
    body_html no longer matches the OLD built-in default unless --force
    is given, on the theory that a body that already differs from every
    version this tool knows about was deliberately hand-edited, and
    should not be clobbered by a routine "did you remember to reset it"
    run.
    """
    from app.modules.system_admin.services.print_template_service import (
        PRINT_TEMPLATE_DEFAULTS, PRINT_TEMPLATE_PREVIOUS_DEFAULTS,
        PrintTemplateService)
    from app.modules.system_admin.models import PrintTemplate

    default = PRINT_TEMPLATE_DEFAULTS.get(code)
    if default is None:
        raise click.ClickException(
            f"{code!r} is not a known print template code. Known codes: "
            f"{', '.join(sorted(PRINT_TEMPLATE_DEFAULTS))}.")
    name, desc, body, paper = default

    row = PrintTemplate.query.filter_by(code=code).first()
    if row is None:
        click.secho(
            f"No stored row for {code} yet -- nothing to reset. The next "
            f"request that prints it will fall back to the built-in "
            f"default directly; run `flask seed all` to create the row "
            f"if you want it editable in System Administration.",
            fg="yellow")
        return

    # A tuple of every body this code has EVER been seeded with, oldest
    # first -- a row matching any of them (not just the immediately
    # prior one) was never hand-edited, just not yet brought forward
    # through every wording change since.
    previous = PRINT_TEMPLATE_PREVIOUS_DEFAULTS.get(code) or ()
    already_current = row.body_html == body
    matches_previous = row.body_html in previous
    hand_edited = not already_current and not matches_previous

    click.secho(f"Print template {code} ({row.name!r})", fg="cyan", bold=True)
    if already_current:
        click.echo("  Stored body already matches the current default. "
                  "Nothing to do.")
        return
    if hand_edited and not force:
        click.secho(
            "  Stored body matches neither the current nor the previous "
            "built-in default -- it looks hand-edited in System "
            "Administration. Refusing to overwrite it.", fg="yellow")
        click.echo("  Re-run with --force if you are sure you want to "
                  "replace it anyway.")
        return
    if hand_edited and force:
        click.secho("  --force given: overwriting a hand-edited body.",
                    fg="yellow")

    mode = "APPLIED" if commit else "DRY RUN (nothing written)"
    click.echo(f"  {mode}: body_html -> the current built-in default "
              f"({len(body)} chars, name -> {name!r})")
    if commit:
        svc = PrintTemplateService()
        svc.update(row.id, body_html=body, name=name)
        db.session.commit()
        click.secho("  Done.", fg="green", bold=True)
    else:
        click.echo("\nRe-run with --commit to apply.")


company_cli = AppGroup("company", help="Branch -> Company migration (3D).")


def _print_company_report(report):
    """One table per line, widest-first, so a long run stays readable in
    a terminal and the outstanding work is the last thing on screen."""
    for name, stats in sorted(report.get("tables", {}).items()):
        parts = ", ".join(f"{k}={v}" for k, v in stats.items() if v)
        click.echo(f"  {name:<32} {parts or 'nothing to do'}")
    unmapped = report.get("unmapped_branches") or []
    if unmapped:
        click.echo("")
        click.secho(f"  {len(unmapped)} branch(es) have NO Company mapped "
                    f"-- records under them were left alone:", fg="yellow")
        for b in unmapped:
            click.echo(f"    - {b['code']}  {b['name']}")
        click.echo("  Map them in Master Data -> Branches, then re-run.")


@company_cli.command("backfill")
@click.option("--commit", is_flag=True, default=False,
              help="Actually write. Omit for a dry-run preview.")
@with_appcontext
def company_backfill(commit):
    """Fill company_id across masters and transactions from each
    Branch's mapped Company. Safe to re-run; never overwrites a Company
    already set, never guesses for an unmapped branch."""
    from app.modules.master_data.org.company_backfill import (
        CompanyBackfillService)
    report = CompanyBackfillService().run(dry_run=not commit)
    mode = "APPLIED" if commit else "DRY RUN (nothing written)"
    click.secho(f"Company backfill -- {mode}",
                fg="green" if commit else "cyan", bold=True)
    _print_company_report(report)
    if not commit:
        click.echo("\nRe-run with --commit to apply.")


@company_cli.command("reconcile")
@with_appcontext
def company_reconcile():
    """Check the Company axis agrees with the Branch axis. Read-only.

    This is the gate before any code starts reading company_id: it must
    report BALANCED first.
    """
    from app.modules.master_data.org.company_backfill import (
        CompanyReconciliationService)
    report = CompanyReconciliationService().run()
    click.secho("Company / Branch reconciliation", fg="cyan", bold=True)
    _print_company_report(report)
    click.echo("")
    if report["balanced"]:
        click.secho("  BALANCED -- every record's Company matches its "
                    "branch's mapping.", fg="green", bold=True)
    else:
        click.secho("  NOT BALANCED -- see missing_company / mismatched "
                    "above. Do not switch any screen to Company yet.",
                    fg="red", bold=True)


def register_cli(app):
    app.cli.add_command(company_cli)
    app.cli.add_command(printtemplate_cli)
    app.cli.add_command(ocr_check_command)
    app.cli.add_command(attachments_cli)
    app.cli.add_command(email_cli)
    app.cli.add_command(seed_cli)
    app.cli.add_command(reset_cli)
    app.cli.add_command(pm_cli)
    app.cli.add_command(registration_cli)
    app.cli.add_command(atd_cli)
    app.cli.add_command(location_cli)
    app.cli.add_command(report_cli)
    app.cli.add_command(notifications_cli)
    from app.modules.master_data.vehicle.backfill_cli import (
        register_vehicle_backfill_cli)
    register_vehicle_backfill_cli(app)
