"""System Administration blueprint: System Parameters, Lookups, Company
Profile, Email Templates, Notification Rules, Audit Trail Viewer,
Dashboard Config, Backup Config, Report Config, and the notification bell
API endpoints. Thin controllers only — business logic in services."""
import os
from datetime import datetime
from flask import (Blueprint, render_template, redirect, url_for, flash,
                   request, jsonify, current_app, abort)
from flask_login import login_required, current_user

from app.core.security.decorators import require_permission
from app.core.security.registry import registry
from app.core.models.audit_log import AuditLog
from app.modules.system_admin.models import (
    SystemParameter, Lookup, EmailTemplate,
    NotificationRule, BackupConfig, ReportConfig,
    DashboardWidget, UserDashboardConfig)
from app.modules.system_admin.services.system_parameter_service import (
    SystemParameterService)
from app.modules.system_admin.services.lookup_service import LookupService
from app.modules.system_admin.services.company_service import (
    CompanyProfileService)
from app.modules.system_admin.services.email_template_service import (
    EmailTemplateService)
from app.modules.system_admin.services.notification_engine import (
    InAppNotificationService)
from app.extensions import db

bp = Blueprint("system_admin", __name__, url_prefix="/admin",
               template_folder="templates")

# ── Register permissions ───────────────────────────────────────────────────
for _code, _desc in [
    ("sysparam.view", "View system parameters"),
    ("sysparam.update", "Edit system parameters"),
    ("lookup.view", "View lookups"),
    ("lookup.create", "Create lookups"),
    ("lookup.update", "Update lookups"),
    ("lookup.delete", "Deactivate lookups"),
    ("company.view", "View company profile"),
    ("company.update", "Edit company profile"),
    ("emailtemplate.view", "View email templates"),
    ("emailtemplate.create", "Create email templates"),
    ("emailtemplate.update", "Update email templates"),
    ("emailtemplate.delete", "Deactivate email templates"),
    ("notificationrule.view", "View notification rules"),
    ("notificationrule.create", "Create notification rules"),
    ("notificationrule.update", "Update notification rules"),
    ("notificationrule.delete", "Deactivate notification rules"),
    ("audittrail.view", "View audit trail"),
    ("dashboardconfig.view", "View dashboard config"),
    ("dashboardconfig.update", "Update dashboard config"),
    ("backupconfig.view", "View backup config"),
    ("backupconfig.update", "Update backup config"),
    ("reportconfig.view", "View report config"),
    ("reportconfig.update", "Update report config"),
    # Per-report permissions -- deliberately separate from the underlying
    # data's own view permission (vehicle.view, etc.) so an admin can
    # grant or revoke access to a SPECIFIC report per Role independently
    # of whether that role can see the underlying records themselves
    # (e.g. a role with vehicle.view doesn't automatically have to see
    # the Vehicle Register Details report). See Role Management ->
    # Permissions to check/uncheck these per role.
    ("reportvehicleregister.view", "View Vehicle Register Details report"),
    ("reportpmscompliance.view", "View PMS Compliance / Due report"),
    ("reportregistrationexpiry.view", "View Registration Expiry report"),
    ("reportmaintenancecost.view", "View Maintenance Cost Summary report"),
    ("reportvehicleactivity.view", "View Vehicle Activity History report"),
    ("customreport.view", "View and run custom reports"),
    ("customreport.manage", "Create, edit and delete custom reports"),
    ("analytics.view", "View the Analytics page (fleet, PM and cost charts)"),
    ("dataquality.view", "View the Fleet Data Quality Scorecard"),
    ("dataquality.manage", "Configure Data Quality fields, weights and thresholds"),
    ("fuel.view", "View fuel transactions and analytics"),
    ("fuel.create", "Record fuel transactions and import statements"),
    ("fuel.update", "Correct or confirm a flagged odometer reading"),
    ("fuel.delete", "Delete an entire fuel import batch (undo a wrong upload)"),
    ("historymigration.import", "Import historical vehicle maintenance and registration records from paper records"),
    # Its own family rather than folding into user.* or vehicle.*.
    # Publishing an executable that runs on company phones is its own
    # authority and should be grantable to exactly the people who do it.
    # ── Fleet Broadcasts ───────────────────────────────────────────────
    ("fleetbroadcast.view", "View Fleet Broadcasts"),
    ("fleetbroadcast.create", "Create Fleet Broadcasts"),
    ("fleetbroadcast.update", "Edit and publish Fleet Broadcasts"),
    ("fleetbroadcast.acknowledge", "Acknowledge Fleet Broadcasts"),

    ("mobileapp.view", "View mobile app releases"),
    ("mobileapp.create", "Upload a new mobile app release (APK)"),
    ("mobileapp.update", "Publish a release, or set the minimum supported version"),
]:
    _m, _a = _code.split(".")
    registry.register(_code, _m, _a, _desc)


# ── System Parameters ──────────────────────────────────────────────────────

@bp.route("/system-parameters")
@login_required
@require_permission("sysparam.view")
def sysparam_list():
    params = (SystemParameter.query.order_by(
        SystemParameter.group_name, SystemParameter.code).all())
    return render_template("system_admin/sysparam_list.html", params=params)


@bp.route("/system-parameters/<int:param_id>/edit", methods=["GET", "POST"])
@login_required
@require_permission("sysparam.update")
def sysparam_edit(param_id):
    param = db.session.get(SystemParameter, param_id)
    if param is None or not param.is_editable:
        flash("Parameter not found or not editable.", "warning")
        return redirect(url_for("system_admin.sysparam_list"))
    if request.method == "POST":
        SystemParameterService().set(param.code, request.form["value"])
        flash(f"Parameter '{param.code}' updated.", "success")
        return redirect(url_for("system_admin.sysparam_list"))
    return render_template("system_admin/sysparam_edit.html", param=param)


# ── Print Templates ────────────────────────────────────────────────────────

@bp.route("/print-templates")
@login_required
@require_permission("sysparam.view")
def printtemplate_list():
    """Editable bodies for printed documents (the Oath of Undertaking).

    Gated on the System Parameters permission rather than a new one:
    this is the same class of configuration, and inventing a permission
    nobody has been granted would leave the screen unreachable until an
    administrator noticed.
    """
    from app.modules.system_admin.services.print_template_service import (
        PrintTemplateService)
    return render_template("system_admin/printtemplate_list.html",
                           templates=PrintTemplateService().list())


@bp.route("/print-templates/<int:tpl_id>/edit", methods=["GET", "POST"])
@login_required
@require_permission("sysparam.update")
def printtemplate_edit(tpl_id):
    from app.modules.system_admin.services.print_template_service import (
        PrintTemplateService, InvalidPaperSizeError)
    from app.modules.system_admin.models import PrintTemplate
    svc = PrintTemplateService()
    tpl = db.session.get(PrintTemplate, tpl_id)
    if tpl is None:
        flash("Print template not found.", "warning")
        return redirect(url_for("system_admin.printtemplate_list"))
    if request.method == "POST":
        try:
            svc.update(tpl.id, body_html=request.form.get("body_html"),
                      paper_size=request.form.get("paper_size"),
                      orientation=request.form.get("orientation"))
        except InvalidPaperSizeError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("system_admin.printtemplate_edit",
                                   tpl_id=tpl.id))
        flash(f"'{tpl.name}' updated.", "success")
        return redirect(url_for("system_admin.printtemplate_list"))
    return render_template("system_admin/printtemplate_edit.html",
                           tpl=tpl, tokens=svc.available_tokens(),
                           paper_sizes=PrintTemplate.PAPER_SIZES)


# ── Lookup Maintenance ─────────────────────────────────────────────────────

@bp.route("/lookups")
@login_required
@require_permission("lookup.view")
def lookup_list():
    filter_type = request.args.get("type", "")
    query = Lookup.query.order_by(Lookup.lookup_type, Lookup.sort_order)
    if filter_type:
        query = query.filter_by(lookup_type=filter_type)
    items = query.all()
    types = db.session.query(Lookup.lookup_type).distinct().all()
    return render_template("system_admin/lookup_list.html", items=items,
                           types=[t[0] for t in types],
                           filter_type=filter_type)


@bp.route("/lookups/new", methods=["GET", "POST"])
@login_required
@require_permission("lookup.create")
def lookup_new():
    if request.method == "POST":
        LookupService().create(
            lookup_type=request.form["lookup_type"].strip().upper(),
            code=request.form["code"].strip().upper(),
            description=request.form["description"],
            sort_order=int(request.form.get("sort_order", 0)))
        flash("Lookup created.", "success")
        return redirect(url_for("system_admin.lookup_list"))
    return render_template("system_admin/lookup_form.html", item=None,
                           title="New Lookup")


@bp.route("/lookups/<int:lookup_id>/edit", methods=["GET", "POST"])
@login_required
@require_permission("lookup.update")
def lookup_edit(lookup_id):
    item = db.session.get(Lookup, lookup_id)
    if item is None:
        flash("Lookup not found.", "warning")
        return redirect(url_for("system_admin.lookup_list"))
    if request.method == "POST":
        LookupService().update(lookup_id,
                               description=request.form["description"],
                               sort_order=int(request.form.get("sort_order", 0)))
        flash("Lookup updated.", "success")
        return redirect(url_for("system_admin.lookup_list"))
    return render_template("system_admin/lookup_form.html", item=item,
                           title=f"Edit Lookup — {item.code}")


@bp.route("/lookups/<int:lookup_id>/deactivate", methods=["POST"])
@login_required
@require_permission("lookup.delete")
def lookup_deactivate(lookup_id):
    LookupService().deactivate(lookup_id)
    flash("Lookup deactivated.", "info")
    return redirect(url_for("system_admin.lookup_list"))


# ── Company Profile ────────────────────────────────────────────────────────

@bp.route("/company-profile", methods=["GET", "POST"])
@login_required
@require_permission("company.view")
def company_profile():
    svc = CompanyProfileService()
    profile = svc.get()
    if request.method == "POST":
        if not current_user.has_permission("company.update"):
            flash("You do not have permission to update the company profile.",
                  "danger")
            return redirect(url_for("system_admin.company_profile"))
        fields = ["company_name", "address_line1", "address_line2",
                  "city", "country", "phone", "email", "tin"]
        svc.save(**{f: request.form.get(f, "") for f in fields})
        flash("Company profile updated.", "success")
        return redirect(url_for("system_admin.company_profile"))
    return render_template("system_admin/company_profile.html",
                           profile=profile)


# ── Email Configuration (SMTP) ──────────────────────────────────────────────

@bp.route("/email-config", methods=["GET", "POST"])
@login_required
@require_permission("emailtemplate.view")
def email_config():
    from app.modules.system_admin.services.email_config_service import (
        EmailConfigService)
    svc = EmailConfigService()
    config = svc.get()
    if request.method == "POST":
        if not current_user.has_permission("emailtemplate.update"):
            flash("You do not have permission to update email configuration.",
                 "danger")
            return redirect(url_for("system_admin.email_config"))
        svc.update(
            smtp_host=request.form.get("smtp_host") or None,
            smtp_port=int(request.form["smtp_port"]) if request.form.get("smtp_port") else 587,
            smtp_username=request.form.get("smtp_username") or None,
            # Blank password field means "keep the existing one" — never
            # force re-entering a working password just to change another
            # field, and never round-trip the real secret back into the
            # form for display.
            smtp_password=(request.form.get("smtp_password") or config.smtp_password),
            use_tls=request.form.get("use_tls") == "on",
            from_email=request.form.get("from_email") or None,
            from_name=request.form.get("from_name") or None,
            is_enabled=request.form.get("is_enabled") == "on")
        flash("Email configuration updated.", "success")
        return redirect(url_for("system_admin.email_config"))
    return render_template("system_admin/email_config.html", config=config)


@bp.route("/email-config/send-test", methods=["POST"])
@login_required
@require_permission("emailtemplate.update")
def email_config_send_test():
    from app.modules.system_admin.services.email_config_service import (
        EmailSenderService, EmailNotConfiguredError)
    from app.modules.system_admin.tasks import send_test_email

    test_recipient = request.form.get("test_email") or current_user.email
    if not test_recipient:
        flash("Enter a recipient address to send the test to.", "warning")
        return redirect(url_for("system_admin.email_config"))

    # Prefer async delivery so the button returns immediately instead of
    # blocking the request thread on the SMTP handshake. If the broker
    # (Redis) is unavailable — typical in a plain dev run — fall back to a
    # synchronous send. The synchronous send is now timeout-bounded
    # (SMTP_TIMEOUT_SECONDS) so it can never hang the browser indefinitely,
    # which was the original "page just keeps loading" bug.
    try:
        send_test_email.delay(test_recipient)
        flash(f"Test email queued for {test_recipient}. Check the inbox "
              f"(and spam) in a moment; if nothing arrives, review the "
              f"worker log for the SMTP error.", "info")
        return redirect(url_for("system_admin.email_config"))
    except Exception:
        current_app.logger.info(
            "Celery broker unavailable — sending test email synchronously.")

    try:
        EmailSenderService().send(
            to_email=test_recipient,
            subject="Fleet Management System — Test Email",
            body_html=(
                "<p>This is a test email confirming your SMTP configuration "
                "is working correctly.</p>"
                f"<p>Delivery target: {test_recipient}</p>"),
            body_text="This is a test email confirming your SMTP "
                      "configuration is working correctly.")
        flash(f"Test email sent successfully to {test_recipient}.", "success")
    except EmailNotConfiguredError as e:
        flash(str(e), "warning")
    except Exception as e:
        current_app.logger.exception("Test email failed to send: %s", e)
        flash(f"Test email failed to send: {e}", "danger")
    return redirect(url_for("system_admin.email_config"))


# ── Email Templates ────────────────────────────────────────────────────────

@bp.route("/email-templates")
@login_required
@require_permission("emailtemplate.view")
def email_template_list():
    items = EmailTemplate.query.order_by(EmailTemplate.event_code).all()
    return render_template("system_admin/email_template_list.html", items=items)


@bp.route("/email-templates/new", methods=["GET", "POST"])
@login_required
@require_permission("emailtemplate.create")
def email_template_new():
    if request.method == "POST":
        EmailTemplateService().create(
            event_code=request.form["event_code"],
            name=request.form["name"],
            subject=request.form["subject"],
            body_html=request.form.get("body_html", ""),
            body_text=request.form.get("body_text", ""))
        flash("Email template created.", "success")
        return redirect(url_for("system_admin.email_template_list"))
    return render_template("system_admin/email_template_form.html",
                           item=None, title="New Email Template")


@bp.route("/email-templates/<int:tmpl_id>/edit", methods=["GET", "POST"])
@login_required
@require_permission("emailtemplate.update")
def email_template_edit(tmpl_id):
    item = db.session.get(EmailTemplate, tmpl_id)
    if item is None:
        flash("Template not found.", "warning")
        return redirect(url_for("system_admin.email_template_list"))
    if request.method == "POST":
        EmailTemplateService().update(
            tmpl_id, name=request.form["name"],
            subject=request.form["subject"],
            body_html=request.form.get("body_html", ""),
            body_text=request.form.get("body_text", ""))
        flash("Email template updated.", "success")
        return redirect(url_for("system_admin.email_template_list"))
    return render_template("system_admin/email_template_form.html",
                           item=item, title=f"Edit — {item.name}")


@bp.route("/email-templates/<int:tmpl_id>/send-test", methods=["POST"])
@login_required
@require_permission("emailtemplate.update")
def email_template_send_test(tmpl_id):
    """Render whatever is currently in the Subject/Body fields — including
    unsaved edits — with realistic sample data, and send it to an address
    the admin types in. Same "preview by actually receiving it" pattern as
    Email Configuration's Send Test Email, but reads from the submitted
    form so a change doesn't have to be saved first just to see how it
    looks rendered by a real mail client."""
    from app.core.security.template_sandbox import render_admin_template
    from app.modules.system_admin.services.email_config_service import (
        EmailSenderService, EmailNotConfiguredError)

    item = db.session.get(EmailTemplate, tmpl_id)
    if item is None:
        flash("Template not found.", "warning")
        return redirect(url_for("system_admin.email_template_list"))

    test_recipient = request.form.get("test_email") or current_user.email
    if not test_recipient:
        flash("Enter a recipient address to send the test to.", "warning")
        return redirect(url_for("system_admin.email_template_edit",
                                tmpl_id=tmpl_id))

    subject_src = request.form.get("subject") or item.subject
    body_html_src = request.form.get("body_html") or item.body_html or ""
    body_text_src = request.form.get("body_text") or item.body_text or ""
    event_code = request.form.get("event_code") or item.event_code

    # Same fields a real notification would have, but with sample values
    # so the admin can see realistic formatting without an actual pending
    # document.
    sample_context = {
        "recipient_name": current_user.full_name
                         if hasattr(current_user, "full_name")
                         else current_user.username,
        "reference_table": "maintenance_orders",
        "reference_id": 11,
        "document_number": "MO-2026-000011",
        "view_url": url_for("main.dashboard"),
        "event_code": event_code,
        "event_label": event_code.replace("_", " ").title(),
        "comment_body": "This is a sample comment shown so you can see "
                        "how a real comment mention will look in this "
                        "template.",
        "author_name": "Sample User",
    }

    try:
        subject = f"[TEST] {render_admin_template(subject_src, **sample_context)}"
        body_html = render_admin_template(body_html_src, **sample_context)
        body_text = render_admin_template(body_text_src, **sample_context)
        EmailSenderService().send(to_email=test_recipient, subject=subject,
                                  body_html=body_html, body_text=body_text)
        flash(f"Test email sent to {test_recipient} using sample data — "
              f"check that inbox to review formatting.", "success")
    except EmailNotConfiguredError as e:
        flash(str(e), "warning")
    except Exception as e:
        current_app.logger.exception("Template test email failed: %s", e)
        flash(f"Test email failed to send: {e}", "danger")
    return redirect(url_for("system_admin.email_template_edit",
                            tmpl_id=tmpl_id))


@bp.route("/email-templates/<int:tmpl_id>/deactivate", methods=["POST"])
@login_required
@require_permission("emailtemplate.delete")
def email_template_deactivate(tmpl_id):
    EmailTemplateService().deactivate(tmpl_id)
    flash("Email template deactivated.", "info")
    return redirect(url_for("system_admin.email_template_list"))


# ── Notification Rules ─────────────────────────────────────────────────────

@bp.route("/notification-rules")
@login_required
@require_permission("notificationrule.view")
def notification_rule_list():
    items = NotificationRule.query.order_by(
        NotificationRule.event_code).all()
    return render_template("system_admin/notification_rule_list.html",
                           items=items)


@bp.route("/notification-rules/new", methods=["GET", "POST"])
@login_required
@require_permission("notificationrule.create")
def notification_rule_new():
    from app.modules.user_management.repository import (
        RoleRepository, UserRepository)
    roles = RoleRepository().list()
    users = UserRepository().list()
    if request.method == "POST":
        rule = NotificationRule(
            event_code=request.form["event_code"],
            channel=request.form["channel"],
            recipient_type=request.form["recipient_type"],
            role_id=int(request.form["role_id"]) if request.form.get("role_id") else None,
            user_id=int(request.form["user_id"]) if request.form.get("user_id") else None)
        db.session.add(rule)
        db.session.commit()
        flash("Notification rule created.", "success")
        return redirect(url_for("system_admin.notification_rule_list"))
    return render_template("system_admin/notification_rule_form.html",
                           item=None, roles=roles, users=users,
                           title="New Notification Rule")


@bp.route("/notification-rules/<int:rule_id>/deactivate", methods=["POST"])
@login_required
@require_permission("notificationrule.delete")
def notification_rule_deactivate(rule_id):
    rule = db.session.get(NotificationRule, rule_id)
    if rule:
        rule.is_active = False
        db.session.commit()
    flash("Notification rule deactivated.", "info")
    return redirect(url_for("system_admin.notification_rule_list"))


# ── Audit Trail Viewer ─────────────────────────────────────────────────────

@bp.route("/audit-trail")
@login_required
@require_permission("audittrail.view")
def audit_trail():
    q = AuditLog.query
    if request.args.get("table"):
        q = q.filter(AuditLog.table_name == request.args["table"])
    if request.args.get("action"):
        q = q.filter(AuditLog.action == request.args["action"])
    if request.args.get("user_id"):
        q = q.filter(AuditLog.user_id == int(request.args["user_id"]))
    if request.args.get("date_from"):
        q = q.filter(AuditLog.timestamp >= request.args["date_from"])
    if request.args.get("date_to"):
        q = q.filter(AuditLog.timestamp <= request.args["date_to"] + " 23:59:59")
    logs = q.order_by(AuditLog.id.desc()).limit(500).all()
    tables = db.session.query(AuditLog.table_name).distinct().all()

    # Resolve actor names and permission IDs so the compact audit list is
    # understandable without exposing raw JSON in the table itself.
    from app.modules.user_management.models import User, Permission
    user_ids = {log.user_id for log in logs if log.user_id}
    users = {u.id: (getattr(u, "full_name", None) or u.username)
             for u in User.query.filter(User.id.in_(user_ids)).all()} if user_ids else {}
    permission_ids = set()
    for log in logs:
        for payload in (log.old_values or {}, log.new_values or {}):
            if isinstance(payload, dict) and isinstance(payload.get("permission_ids"), list):
                permission_ids.update(pid for pid in payload["permission_ids"] if isinstance(pid, int))
    permission_names = {p.id: p.code for p in Permission.query.filter(
        Permission.id.in_(permission_ids)).all()} if permission_ids else {}

    audit_rows = []
    for log in logs:
        old_values = log.old_values or {}
        new_values = log.new_values or {}
        changes = []
        if log.table_name == "role_permissions" and isinstance(old_values, dict) and isinstance(new_values, dict):
            old_ids = set(old_values.get("permission_ids") or [])
            new_ids = set(new_values.get("permission_ids") or [])
            added = [permission_names.get(pid, f"Permission #{pid}") for pid in sorted(new_ids - old_ids)]
            removed = [permission_names.get(pid, f"Permission #{pid}") for pid in sorted(old_ids - new_ids)]
            if added:
                changes.append({"field": "Permissions added", "from": "—", "to": ", ".join(added)})
            if removed:
                changes.append({"field": "Permissions removed", "from": "—", "to": ", ".join(removed)})
        elif isinstance(old_values, dict) and isinstance(new_values, dict):
            for key in sorted(set(old_values) | set(new_values)):
                before, after = old_values.get(key), new_values.get(key)
                if before != after:
                    changes.append({"field": key.replace("_", " ").title(),
                                    "from": before if before is not None else "—",
                                    "to": after if after is not None else "—"})
        summary = ("Permission access updated" if log.table_name == "role_permissions"
                   else "Role membership updated" if log.table_name == "role_users"
                   else f"{log.table_name.replace('_', ' ').title()} {log.action.lower()}")
        audit_rows.append({"log": log, "username": users.get(log.user_id, str(log.user_id) if log.user_id else "System"),
                           "summary": summary, "changes": changes})

    return render_template("system_admin/audit_trail.html", logs=logs,
                           audit_rows=audit_rows, tables=[t[0] for t in tables],
                           filters=request.args)


@bp.route("/audit-trail/export.xlsx")
@login_required
@require_permission("audittrail.view")
def audit_trail_export():
    from flask import send_file
    from io import BytesIO
    from app.core.reporting.generators import generate_audit_trail_xlsx
    filename, data = generate_audit_trail_xlsx(dict(request.args))
    return send_file(BytesIO(data), as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument"
                              ".spreadsheetml.sheet")


# ── Dashboard Config ───────────────────────────────────────────────────────

@bp.route("/dashboard-config", methods=["GET", "POST"])
@login_required
@require_permission("dashboardconfig.view")
def dashboard_config():
    widgets = DashboardWidget.query.order_by(
        DashboardWidget.sort_order).all()
    if request.method == "POST":
        if not current_user.has_permission("dashboardconfig.update"):
            flash("Permission denied.", "danger")
            return redirect(url_for("system_admin.dashboard_config"))
        for w in widgets:
            visible = w.code in request.form.getlist("visible_widgets")
            cfg = UserDashboardConfig.query.filter_by(
                user_id=current_user.id, widget_code=w.code).first()
            if cfg is None:
                db.session.add(UserDashboardConfig(
                    user_id=current_user.id,
                    widget_code=w.code, is_visible=visible))
            else:
                cfg.is_visible = visible
        db.session.commit()
        flash("Dashboard configuration saved.", "success")
        return redirect(url_for("system_admin.dashboard_config"))
    user_configs = {c.widget_code: c.is_visible
                   for c in UserDashboardConfig.query.filter_by(
                       user_id=current_user.id).all()}
    return render_template("system_admin/dashboard_config.html",
                           widgets=widgets, user_configs=user_configs)


# ── Backup Config ──────────────────────────────────────────────────────────

@bp.route("/backup-config", methods=["GET", "POST"])
@login_required
@require_permission("backupconfig.view")
def backup_config():
    from app.modules.system_admin.services.backup_service import BackupService
    from app.modules.system_admin.services.system_parameter_service import (
        SystemParameterService)
    cfg = BackupConfig.query.filter_by(is_active=True).first()
    if request.method == "POST":
        if not current_user.has_permission("backupconfig.update"):
            flash("Permission denied.", "danger")
            return redirect(url_for("system_admin.backup_config"))
        if cfg is None:
            cfg = BackupConfig()
            db.session.add(cfg)
        cfg.schedule = request.form.get("schedule", "MANUAL")
        cfg.retention_days = int(request.form.get("retention_days", 30))
        cfg.destination_path = request.form.get("destination_path", "")

        # mysqldump path lives in System Parameters (BACKUP group) rather
        # than a BackupConfig column, matching the app-wide "configurable
        # via System Parameters" convention. Upsert so this still works on
        # an install that hasn't re-run `flask seed all` since this field
        # was added.
        mysqldump_path = request.form.get("mysqldump_path", "").strip()
        param = SystemParameter.query.filter_by(code="MYSQLDUMP_PATH").first()
        if param is None:
            param = SystemParameter(code="MYSQLDUMP_PATH", value="",
                                    data_type="STRING", group_name="BACKUP",
                                    description="Full path to mysqldump.exe. "
                                    "Leave blank to auto-detect.")
            db.session.add(param)
        param.value = mysqldump_path

        db.session.commit()
        flash("Backup configuration saved.", "success")
        return redirect(url_for("system_admin.backup_config"))
    backups = BackupService().list_backups(
        cfg.destination_path if cfg else None)
    mysqldump_path = SystemParameterService().get("MYSQLDUMP_PATH", "") or ""
    return render_template("system_admin/backup_config.html", cfg=cfg,
                           backups=backups, mysqldump_path=mysqldump_path)


@bp.route("/backup-config/test", methods=["POST"])
@login_required
@require_permission("backupconfig.update")
def backup_config_test():
    """Non-destructive readiness check — confirms the backup will actually
    work (DB reachable, mysqldump present, destination writable) before the
    client relies on it."""
    from app.modules.system_admin.services.backup_service import BackupService
    dest = request.form.get("destination_path", "")
    mysqldump_path = request.form.get("mysqldump_path", "").strip() or None
    results = BackupService().test_configuration(dest, mysqldump_path)
    for r in results:
        flash(f"{'✓' if r['ok'] else '✗'} {r['check']}: {r['detail']}",
              "success" if r["ok"] else "danger")
    return redirect(url_for("system_admin.backup_config"))


@bp.route("/backup-config/run", methods=["POST"])
@login_required
@require_permission("backupconfig.update")
def backup_config_run():
    """Trigger a backup immediately (manual run). For scheduled runs this
    same service method is invoked by the Celery Beat task."""
    from app.modules.system_admin.services.backup_service import BackupService
    cfg = BackupConfig.query.filter_by(is_active=True).first()
    result = BackupService().run_backup(
        destination_path=cfg.destination_path if cfg else None,
        retention_days=cfg.retention_days if cfg else 30)
    if result["ok"]:
        kb = result["size_bytes"] / 1024
        flash(f"Backup created: {os.path.basename(result['file'])} "
              f"({kb:.1f} KB).", "success")
    else:
        flash(f"Backup failed: {result['error']}", "danger")
    return redirect(url_for("system_admin.backup_config"))


# ── Report Config ──────────────────────────────────────────────────────────

@bp.route("/report-config")
@login_required
@require_permission("reportconfig.view")
def report_config_list():
    from app.modules.system_admin.services.report_registry_service import (
        ReportRegistryService)
    items = ReportConfig.query.order_by(ReportConfig.report_code).all()
    available = ReportRegistryService().list_available(current_user)
    return render_template("system_admin/report_config_list.html",
                           items=items, available=available)


@bp.route("/report-config/new", methods=["GET", "POST"])
@login_required
@require_permission("reportconfig.update")
def report_config_new():
    """Register a new report definition — lets an admin add a report to the
    catalog without a code change (the definition drives the Reports menu)."""
    if request.method == "POST":
        code = request.form["report_code"].strip().upper()
        if ReportConfig.query.filter_by(report_code=code).first():
            flash(f"Report code '{code}' already exists.", "warning")
        else:
            db.session.add(ReportConfig(
                report_code=code,
                name=request.form["name"].strip(),
                description=request.form.get("description", "").strip(),
                template_path=request.form.get("template_path", "").strip()))
            db.session.commit()
            flash(f"Report '{code}' registered.", "success")
        return redirect(url_for("system_admin.report_config_list"))
    return render_template("system_admin/report_config_form.html")


# ── Analytical Reports (Phase 5) ────────────────────────────────────────────

def _report_filters_from_request():
    """Shared filter parsing for the analytical reports below —
    branch_id / vehicle_type_id / plate_number / date_from / date_to /
    status, all optional. plate_number is a case-insensitive substring
    match (typing 'AKA' finds AKA-7134) and also matches conduction
    numbers, since unregistered vehicles have no plate yet."""
    return {
        "branch_id": request.args.get("branch_id") or None,
        "vehicle_type_id": request.args.get("vehicle_type_id") or None,
        "plate_number": (request.args.get("plate_number") or "").strip() or None,
        "date_from": request.args.get("date_from") or None,
        "date_to": request.args.get("date_to") or None,
        "status": request.args.get("status") or None,
        "maintenance_type_id": request.args.get("maintenance_type_id") or None,
    }


def _vehicle_matches_filters(vehicle, filters) -> bool:
    """Shared per-vehicle filter check used by the due-based reports
    (which iterate vehicle rows rather than SQL-query them)."""
    if filters.get("branch_id"):
        if vehicle.branch_id != int(filters["branch_id"]):
            return False
    if filters.get("vehicle_type_id"):
        if vehicle.vehicle_type_id != int(filters["vehicle_type_id"]):
            return False
    if filters.get("plate_number"):
        needle = filters["plate_number"].lower()
        plate = (vehicle.plate_number or "").lower()
        conduction = (vehicle.conduction_number or "").lower()
        if needle not in plate and needle not in conduction:
            return False
    return True


def _branch_choices():
    from app.modules.master_data.org.models import Branch
    return Branch.query.filter_by(is_active=True).order_by(Branch.name).all()


def _vehicle_type_choices():
    from app.modules.master_data.reference.models import VehicleType
    return (VehicleType.query.filter_by(is_active=True)
           .order_by(VehicleType.name).all())


def _maintenance_type_choices():
    """Read from the MaintenanceType master rather than a hardcoded
    list, so a newly configured type (Tire Management, Battery
    Management, or anything the client adds later) appears in this
    filter automatically without a code change."""
    from app.modules.master_data.reference.models import MaintenanceType
    return (MaintenanceType.query.filter_by(is_active=True)
           .order_by(MaintenanceType.name).all())


@bp.route("/reports/pms-compliance")
@login_required
@require_permission("reportpmscompliance.view")
def report_pms_compliance():
    from app.core.maintenance.due_calculation_service import (
        PMDueCalculationService)
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)
    filters = _report_filters_from_request()
    # Do NOT run the report just because someone clicked the sidebar
    # link. This report evaluates the PM due status of EVERY active
    # vehicle against every applicable schedule, so on a large fleet with
    # a fully-imported PM catalogue it is one of the heaviest queries in
    # the system -- and opening the page by accident, or navigating back
    # to it, paid that cost every time for a result nobody asked for.
    #
    # The presence of `generate` marks a deliberate submission. Any
    # filter being set also counts, so an existing bookmarked/filtered
    # URL keeps working exactly as before rather than silently returning
    # nothing.
    has_filters = any(filters.get(k) for k in
                     ("branch_id", "vehicle_type_id", "status",
                      "maintenance_type_id"))
    should_run = request.args.get("generate") == "1" or has_filters

    rows = None
    if should_run:
        scope_svc = UserOrgScopeService()
        rows = [r for r in PMDueCalculationService().get_all_due_vehicles()
               if scope_svc.covers(current_user.id,
                                  branch_id=r["vehicle"].branch_id)
               and _vehicle_matches_filters(r["vehicle"], filters)]
        if filters["status"]:
            rows = [r for r in rows if r["status"] == filters["status"]]
        if filters["maintenance_type_id"]:
            # A row's maintenance type comes from the PM schedule that
            # made it due. A vehicle with no applicable schedule has no
            # maintenance type at all, so it can't match a specific
            # type filter and is correctly excluded rather than shown
            # under whichever type happened to be selected.
            want = int(filters["maintenance_type_id"])
            rows = [r for r in rows
                   if r.get("schedule") is not None
                   and r["schedule"].maintenance_type_id == want]
    return render_template("system_admin/report_pms_compliance.html",
                           rows=rows, filters=filters,
                           branches=_branch_choices(),
                           vehicle_types=_vehicle_type_choices(),
                           maintenance_types=_maintenance_type_choices(),
                           generated_at=datetime.now())


@bp.route("/reports/pms-compliance/export.xlsx")
@login_required
@require_permission("reportpmscompliance.view")
def report_pms_compliance_export():
    from flask import send_file
    from io import BytesIO
    from app.core.reporting.generators import generate_pms_compliance_xlsx
    filename, data = generate_pms_compliance_xlsx(
        _report_filters_from_request(), user=current_user)
    return send_file(BytesIO(data), as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument"
                              ".spreadsheetml.sheet")


@bp.route("/reports/registration-expiry")
@login_required
@require_permission("reportregistrationexpiry.view")
def report_registration_expiry():
    from app.modules.registration_config.service import (
        RegistrationDueCalculationService)
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)
    filters = _report_filters_from_request()
    scope_svc = UserOrgScopeService()
    # Fetch every status (not just DUE_SOON/OVERDUE) so the status filter
    # dropdown's other options (GOOD, NO_RECORD) actually have data to
    # show — previously this only ever fetched DUE_SOON/OVERDUE, so
    # selecting "OK" (which didn't even match the real "GOOD" status
    # string) or any future "No Record" filter silently returned nothing
    # regardless of what was actually in the fleet.
    all_statuses = ("OVERDUE", "DUE_SOON", "GOOD", "NO_RECORD")
    rows = [r for r in RegistrationDueCalculationService().get_all_due_vehicles(
                statuses=all_statuses)
           if scope_svc.covers(current_user.id, branch_id=r["vehicle"].branch_id)
           and _vehicle_matches_filters(r["vehicle"], filters)]
    if filters["status"]:
        rows = [r for r in rows if r["status"] == filters["status"]]
    return render_template("system_admin/report_registration_expiry.html",
                           rows=rows, filters=filters,
                           branches=_branch_choices(),
                           vehicle_types=_vehicle_type_choices(),
                           generated_at=datetime.now())


@bp.route("/reports/registration-expiry/export.xlsx")
@login_required
@require_permission("reportregistrationexpiry.view")
def report_registration_expiry_export():
    from flask import send_file
    from io import BytesIO
    from app.core.reporting.generators import generate_registration_expiry_xlsx
    filename, data = generate_registration_expiry_xlsx(
        _report_filters_from_request(), user=current_user)
    return send_file(BytesIO(data), as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument"
                              ".spreadsheetml.sheet")


@bp.route("/reports/maintenance-cost-summary")
@login_required
@require_permission("reportmaintenancecost.view")
def report_maintenance_cost_summary():
    from app.extensions import db
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder)
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)
    filters = _report_filters_from_request()

    query = MaintenanceOrder.query.filter_by(status="COMPLETED")
    if filters["branch_id"]:
        query = query.filter(MaintenanceOrder.vehicle.has(
            branch_id=int(filters["branch_id"])))
    if filters["vehicle_type_id"]:
        query = query.filter(MaintenanceOrder.vehicle.has(
            vehicle_type_id=int(filters["vehicle_type_id"])))
    if filters["date_from"]:
        query = query.filter(MaintenanceOrder.completed_date >= filters["date_from"])
    if filters["date_to"]:
        query = query.filter(MaintenanceOrder.completed_date <= filters["date_to"])
    orders = query.order_by(MaintenanceOrder.completed_date.desc()).all()

    if filters["plate_number"]:
        needle = filters["plate_number"].lower()
        orders = [o for o in orders
                 if needle in (o.vehicle.plate_number or "").lower()
                 or needle in (o.vehicle.conduction_number or "").lower()]

    scope_svc = UserOrgScopeService()
    orders = [o for o in orders
             if scope_svc.covers(current_user.id, branch_id=o.vehicle.branch_id)]
    total = sum(float(o.actual_cost or 0) for o in orders)

    # Budget Utilization by Vehicle -- one row per DISTINCT vehicle
    # appearing in the (filtered) line items above, not a separate
    # unfiltered query, so the summary always matches whatever the
    # filters narrowed the detail rows down to.
    from app.core.maintenance.budget_service import VehicleBudgetService
    budget_svc = VehicleBudgetService()
    seen_vehicle_ids = set()
    budget_rows = []
    for o in orders:
        if o.vehicle_id in seen_vehicle_ids:
            continue
        seen_vehicle_ids.add(o.vehicle_id)
        status = budget_svc.get_budget_status(o.vehicle)
        if status["applicable"]:
            budget_rows.append({"vehicle": o.vehicle, **status})

    return render_template("system_admin/report_maintenance_cost_summary.html",
                           orders=orders, total=total, filters=filters,
                           branches=_branch_choices(),
                           vehicle_types=_vehicle_type_choices(),
                           budget_rows=budget_rows,
                           generated_at=datetime.now())


@bp.route("/reports/maintenance-cost-summary/export.xlsx")
@login_required
@require_permission("reportmaintenancecost.view")
def report_maintenance_cost_summary_export():
    from flask import send_file
    from io import BytesIO
    from app.core.reporting.generators import (
        generate_maintenance_cost_summary_xlsx)
    filename, data = generate_maintenance_cost_summary_xlsx(
        _report_filters_from_request(), user=current_user)
    return send_file(BytesIO(data), as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument"
                              ".spreadsheetml.sheet")


@bp.route("/reports/scheduled")
@login_required
@require_permission("reportconfig.view")
def scheduled_report_list():
    from app.modules.system_admin.services.scheduled_report_service import (
        ScheduledReportService)
    from app.core.reporting.generators import REPORT_GENERATORS
    items = ScheduledReportService().list_all()
    return render_template("system_admin/scheduled_report_list.html",
                           items=items,
                           report_choices=sorted(REPORT_GENERATORS.keys()))


@bp.route("/reports/scheduled/new", methods=["POST"])
@login_required
@require_permission("reportconfig.update")
def scheduled_report_new():
    from app.modules.system_admin.services.scheduled_report_service import (
        ScheduledReportService)
    recipients = request.form.get("recipients", "").strip()
    filters = {}
    if request.form.get("branch_id"):
        filters["branch_id"] = request.form["branch_id"]
    if request.form.get("status"):
        filters["status"] = request.form["status"]
    try:
        ScheduledReportService().create(
            name=request.form["name"].strip(),
            report_code=request.form["report_code"],
            frequency=request.form.get("frequency", "WEEKLY"),
            recipients=recipients, filters=filters)
        flash("Scheduled report created.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("system_admin.scheduled_report_list"))


@bp.route("/reports/scheduled/<int:sched_id>/delete", methods=["POST"])
@login_required
@require_permission("reportconfig.update")
def scheduled_report_delete(sched_id):
    from app.modules.system_admin.services.scheduled_report_service import (
        ScheduledReportService)
    ScheduledReportService().delete(sched_id)
    flash("Scheduled report removed.", "success")
    return redirect(url_for("system_admin.scheduled_report_list"))


@bp.route("/reports/scheduled/<int:sched_id>/run-now", methods=["POST"])
@login_required
@require_permission("reportconfig.update")
def scheduled_report_run_now(sched_id):
    """Force this one schedule to run immediately, regardless of its
    next_run_at — lets an admin verify a new schedule actually works
    (correct recipients, generator succeeds) without waiting for the
    next real occurrence."""
    from datetime import datetime, timezone
    from app.extensions import db
    from app.modules.system_admin.models import ScheduledReport
    from app.modules.system_admin.services.scheduled_report_service import (
        ScheduledReportService)
    item = db.session.get(ScheduledReport, sched_id)
    if item is None:
        flash("Schedule not found.", "warning")
        return redirect(url_for("system_admin.scheduled_report_list"))
    item.next_run_at = datetime.now(timezone.utc)
    db.session.commit()
    sent, failed = ScheduledReportService().run_due(only_id=sched_id)
    if failed:
        flash(f"Run attempted — check the report's status; {failed} "
              f"schedule(s) failed. See server log for details.", "warning")
    else:
        flash(f"Sent successfully to {', '.join(item.recipient_list())}.",
              "success")
    return redirect(url_for("system_admin.scheduled_report_list"))


# ── Notification bell API ──────────────────────────────────────────────────

@bp.route("/notifications/unread-count")
@login_required
def notifications_unread_count():
    count = InAppNotificationService().unread_count(current_user)
    return jsonify(count=count)


@bp.route("/notifications/recent")
@login_required
def notifications_recent():
    items = InAppNotificationService().list_for_user(current_user, limit=5)
    return jsonify(notifications=[{
        "id": n.id, "title": n.title, "message": n.message,
        "is_read": n.is_read, "created_at": n.created_at.isoformat()
    } for n in items])


@bp.route("/notifications/<int:notif_id>/mark-read", methods=["POST"])
@login_required
def notification_mark_read(notif_id):
    InAppNotificationService().mark_read(notif_id, current_user)
    return jsonify(ok=True)


@bp.route("/notifications/mark-all-read", methods=["POST"])
@login_required
def notification_mark_all_read():
    InAppNotificationService().mark_all_read(current_user)
    return jsonify(ok=True)


# ── Custom Report Builder ───────────────────────────────────────────────────

def _parse_filters(form):
    """Filters arrive as parallel arrays (field/op/value) from the
    repeating filter rows. Rows with no field chosen are ignored so an
    empty spare row doesn't become a bogus condition."""
    fields = form.getlist("filter_field")
    ops = form.getlist("filter_op")
    values = form.getlist("filter_value")
    filters = []
    for idx, field in enumerate(fields):
        if not field:
            continue
        filters.append({
            "field": field,
            "op": ops[idx] if idx < len(ops) else "eq",
            "value": values[idx] if idx < len(values) else "",
        })
    return filters


@bp.route("/analytics")
@login_required
@require_permission("analytics.view")
def analytics():
    """Standalone, full-size version of the same charts row shown
    compact on the Dashboard -- both render the identical
    main/_charts.html partial against the identical /dashboard/charts
    endpoint, so the two can never disagree on a number."""
    return render_template("system_admin/analytics.html")


# ── Fleet Data Quality Scorecard ────────────────────────────────────────────

@bp.route("/data-quality")
@login_required
@require_permission("dataquality.view")
def data_quality():
    """Company scorecard, field completion analytics and the drill-down."""
    from app.core.data_quality_service import DataQualityService
    from app.modules.api.coercion import company_arg
    from app.modules.master_data.org.models import OrgCompany
    if request.args.get("branch_id") not in (None, ""):
        abort(400, description="branch_id has been replaced by company_id.")
    company_id, error = company_arg()
    if error:
        abort(400, description="company_id must be an integer.")
    svc = DataQualityService()
    companies = (OrgCompany.query.filter_by(is_active=True)
                 .order_by(OrgCompany.short_name).all())
    selected_company = next((c for c in companies if c.id == company_id), None)
    return render_template(
        "system_admin/data_quality.html",
        summary=svc.summary(user=current_user, company_id=company_id),
        companies=companies,
        scorecard=svc.company_scorecard(user=current_user,
                                        company_id=company_id),
        fields=svc.field_completion(user=current_user,
                                    company_id=company_id),
        gaps=(svc.vehicles_with_gaps(company_id=company_id,
                                     user=current_user)
              if company_id is not None else None),
        selected_company_id=company_id,
        selected_company=selected_company)


@bp.route("/data-quality/settings", methods=["GET", "POST"])
@login_required
@require_permission("dataquality.manage")
def data_quality_settings():
    """Which fields count, whether each is mandatory, and what it's worth.

    Every Vehicle field is listed -- the administrator switches off what
    doesn't apply rather than hunting for what to switch on.
    """
    from app.core.data_quality_service import (
        DataQualityField, DataQualityService, FIELD_GROUPS)

    if request.method == "POST":
        included = set(request.form.getlist("include_in_score"))
        required = set(request.form.getlist("is_required"))
        changed = 0
        for field in DataQualityField.query.all():
            key = str(field.id)
            new_included = key in included
            new_required = key in required
            raw_weight = request.form.get(f"weight_{field.id}")
            try:
                # Clamped rather than rejected: a weight outside 1-100 is
                # a slip, and failing the whole save over one field would
                # lose every other edit on a 65-row form.
                new_weight = max(1, min(100, int(raw_weight)))
            except (TypeError, ValueError):
                new_weight = field.weight
            if (new_included != field.include_in_score
                    or new_required != field.is_required
                    or new_weight != field.weight):
                field.include_in_score = new_included
                field.is_required = new_required
                field.weight = new_weight
                changed += 1
        db.session.commit()
        flash(f"Data Quality settings saved ({changed} field(s) changed).",
              "success")
        return redirect(url_for("system_admin.data_quality_settings"))

    DataQualityService().sync_fields()
    fields = (DataQualityField.query.filter_by(is_active=True)
             .order_by(DataQualityField.sort_order).all())
    grouped = {}
    for field in fields:
        grouped.setdefault(field.field_group, []).append(field)
    ordered = [(g, grouped.get(g, [])) for g in FIELD_GROUPS if g in grouped]
    for g, rows in grouped.items():
        if g not in FIELD_GROUPS:
            ordered.append((g, rows))
    return render_template("system_admin/data_quality_settings.html",
                           grouped=ordered,
                           total_weight=sum(f.weight for f in fields
                                           if f.include_in_score))


@bp.route("/custom-reports")
@login_required
@require_permission("customreport.view")
def customreport_list():
    from app.modules.system_admin.services.custom_report_service import (
        CustomReportService)
    from app.core.reporting.report_builder import DATA_SOURCES
    return render_template("system_admin/customreport_list.html",
                           items=CustomReportService().list(),
                           sources=DATA_SOURCES)


@bp.route("/custom-reports/new", methods=["GET", "POST"])
@bp.route("/custom-reports/<int:report_id>/edit", methods=["GET", "POST"])
@login_required
@require_permission("customreport.manage")
def customreport_edit(report_id=None):
    from app.modules.system_admin.services.custom_report_service import (
        CustomReportService)
    from app.core.reporting.report_builder import (
        DATA_SOURCES, OPERATORS, ReportBuilderError)
    svc = CustomReportService()
    item = svc.get_by_id(report_id) if report_id else None
    if report_id and item is None:
        flash("Report not found.", "warning")
        return redirect(url_for("system_admin.customreport_list"))

    if request.method == "POST":
        f = request.form
        try:
            kwargs = dict(
                name=f.get("name", ""), description=f.get("description"),
                data_source=f.get("data_source", ""),
                fields=f.getlist("fields"), filters=_parse_filters(f),
                sort_key=f.get("sort_key"), sort_dir=f.get("sort_dir", "asc"),
                row_limit=f.get("row_limit") or 1000,
                default_recipients=f.get("default_recipients"),
                user=current_user)
            if item:
                svc.update(item.id, **kwargs)
                flash("Report updated.", "success")
            else:
                item = svc.create(**kwargs)
                flash("Report created.", "success")
            return redirect(url_for("system_admin.customreport_run",
                                   report_id=item.id))
        except ReportBuilderError as exc:
            flash(str(exc), "danger")

    return render_template("system_admin/customreport_form.html",
                           item=item, sources=DATA_SOURCES,
                           operators=OPERATORS)


@bp.route("/custom-reports/preview", methods=["POST"])
@login_required
@require_permission("customreport.manage")
def customreport_preview():
    """Live preview while building -- runs the definition without saving
    it, so someone can see whether their columns and filters give what
    they expect before committing to a saved report."""
    from app.core.reporting.report_builder import run_report, ReportBuilderError
    f = request.form
    try:
        result = run_report(
            f.get("data_source", ""), f.getlist("fields"),
            filters=_parse_filters(f), sort_key=f.get("sort_key"),
            sort_dir=f.get("sort_dir", "asc"),
            limit=min(int(f.get("row_limit") or 50), 50),
            user=current_user)
    except ReportBuilderError as exc:
        return jsonify({"ok": False, "message": str(exc)})
    return jsonify({
        "ok": True,
        "columns": result["columns"],
        "rows": [[("" if v is None else str(v)) for v in row]
                for row in result["rows"]],
        "row_count": result["row_count"],
    })


@bp.route("/custom-reports/<int:report_id>")
@login_required
@require_permission("customreport.view")
def customreport_run(report_id):
    from app.modules.system_admin.services.custom_report_service import (
        CustomReportService)
    from app.core.reporting.report_builder import ReportBuilderError
    svc = CustomReportService()
    item = svc.get_by_id(report_id)
    if item is None:
        flash("Report not found.", "warning")
        return redirect(url_for("system_admin.customreport_list"))
    result, error = None, None
    try:
        result = svc.run(item, user=current_user)
    except ReportBuilderError as exc:
        error = str(exc)
    return render_template("system_admin/customreport_run.html",
                           item=item, result=result, error=error)


@bp.route("/custom-reports/<int:report_id>/export.xlsx")
@login_required
@require_permission("customreport.view")
def customreport_export(report_id):
    from io import BytesIO
    from flask import send_file
    from app.modules.system_admin.services.custom_report_service import (
        CustomReportService)
    from app.core.reporting.report_builder import ReportBuilderError
    svc = CustomReportService()
    item = svc.get_by_id(report_id)
    if item is None:
        flash("Report not found.", "warning")
        return redirect(url_for("system_admin.customreport_list"))
    try:
        filename, data = svc.to_excel(item, user=current_user)
    except ReportBuilderError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("system_admin.customreport_run",
                               report_id=report_id))
    return send_file(BytesIO(data), as_attachment=True,
                     download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument"
                              ".spreadsheetml.sheet")


@bp.route("/custom-reports/<int:report_id>/email", methods=["POST"])
@login_required
@require_permission("customreport.view")
def customreport_email(report_id):
    from app.modules.system_admin.services.custom_report_service import (
        CustomReportService)
    from app.core.reporting.report_builder import ReportBuilderError
    svc = CustomReportService()
    item = svc.get_by_id(report_id)
    if item is None:
        flash("Report not found.", "warning")
        return redirect(url_for("system_admin.customreport_list"))
    try:
        outcome = svc.email(item, recipients=request.form.get("recipients"),
                           user=current_user)
        flash(f"Queued for delivery to {outcome['queued']} recipient(s): "
             f"{', '.join(outcome['recipients'])}. It will be sent by the "
             f"next scheduled email run.", "success")
    except ReportBuilderError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("system_admin.customreport_run",
                           report_id=report_id))


@bp.route("/custom-reports/<int:report_id>/delete", methods=["POST"])
@login_required
@require_permission("customreport.manage")
def customreport_delete(report_id):
    from app.modules.system_admin.services.custom_report_service import (
        CustomReportService)
    CustomReportService().deactivate(report_id)
    flash("Report removed.", "success")
    return redirect(url_for("system_admin.customreport_list"))
