"""v316 security audit -- regression tests for every fix applied.

One test (or a few) per finding ID in docs/audit/2026-11-27-v316-security-audit.md,
so a future change that re-opens a hole fails here by name.
"""
import json
from datetime import date, datetime, timedelta, timezone

import jwt
import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.document_config.service import (
    DocumentTypeService, NumberingSchemeService)
from app.modules.master_data.org.service import BranchService
from app.modules.master_data.reference.service import (
    MaintenanceTypeService, VehicleTypeService)
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.transactions.maintenance_order.service import (
    MaintenanceOrderService)
from app.modules.user_management.models import Permission, Role, User
from app.modules.user_management.org_scope_service import (
    UserOrgScopeService)

PASSWORD = "secret123"


def _ensure_doc_type(code):
    from app.modules.document_config.models import DocumentType
    if DocumentType.query.filter_by(code=code).first() is None:
        DocumentTypeService().create(code=code, name=code,
                                     requires_approval=False,
                                     auto_numbering=True,
                                     attachment_allowed=True)
        dt = DocumentType.query.filter_by(code=code).first()
        NumberingSchemeService().create(document_type_id=dt.id, prefix=code,
                                        include_year=True, digit_count=6,
                                        reset_policy="YEARLY")


def _user(db, username, codes, *, system_role=False):
    role = Role(name=f"role-{username}", is_system_role=system_role)
    role.permissions = Permission.query.filter(
        Permission.code.in_(codes)).all()
    u = User(username=username, email=f"{username}@e.com",
             password_hash=hash_password(PASSWORD), is_active=True)
    u.roles = [role]
    db.session.add_all([role, u])
    db.session.commit()
    return u


def _token(client, username):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": PASSWORD})
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()["access_token"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def two_branches(db):
    """One Maintenance Order in each of two branches, a user scoped to
    branch A, and an unscoped user."""
    sync_permissions()
    db.session.commit()
    a = BranchService().create(code="BR-A", name="Branch A")
    b = BranchService().create(code="BR-B", name="Branch B")
    vt = VehicleTypeService().create(code="LV-SA", name="Light",
                                     category="LIGHT")
    mt = MaintenanceTypeService().create(code="SA-MT", name="PMS",
                                         category="PM")
    va = VehicleService().create(vehicle_type_id=vt.id, brand="Toyota",
                                 model="Vios", year=2024, branch_id=a.id,
                                 conduction_number="SA-A")
    vb = VehicleService().create(vehicle_type_id=vt.id, brand="Toyota",
                                 model="Vios", year=2024, branch_id=b.id,
                                 conduction_number="SA-B")
    _ensure_doc_type("MO")
    mo_a = MaintenanceOrderService().create(
        vehicle_id=va.id, maintenance_type_id=mt.id,
        scheduled_date=date.today(), user=None)
    mo_b = MaintenanceOrderService().create(
        vehicle_id=vb.id, maintenance_type_id=mt.id,
        scheduled_date=date.today(), user=None)
    db.session.commit()

    codes = ["maintenanceorder.view", "maintenanceorder.update",
             "maintenanceorder.create"]
    scoped = _user(db, "scoped", codes)
    UserOrgScopeService().assign(scoped.id, scope_type="BRANCH",
                                 branch_id=a.id)
    unscoped = _user(db, "unscoped", codes)
    db.session.commit()
    return {"a": a, "b": b, "mo_a": mo_a, "mo_b": mo_b,
            "scoped": scoped, "unscoped": unscoped}


# ── SEC-03  Broken object-level authorization on transaction details ────────

def test_scoped_user_cannot_open_another_branchs_order(db, client,
                                                       two_branches):
    t = _token(client, "scoped")
    r = client.get(f"/api/v1/maintenance-orders/{two_branches['mo_b'].id}",
                   headers=_h(t))
    assert r.status_code == 404


def test_scoped_user_can_open_own_branchs_order(db, client, two_branches):
    t = _token(client, "scoped")
    r = client.get(f"/api/v1/maintenance-orders/{two_branches['mo_a'].id}",
                   headers=_h(t))
    assert r.status_code == 200


def test_scope_guard_covers_action_routes_too(db, client, two_branches):
    """Not only GET: any route under /maintenance-orders/<id>/... is
    checked, so a scoped user cannot act on the other branch's order."""
    t = _token(client, "scoped")
    r = client.get(
        f"/api/v1/maintenance-orders/{two_branches['mo_b'].id}/attachments",
        headers=_h(t))
    assert r.status_code == 404


def test_unscoped_user_still_sees_every_order(db, client, two_branches):
    """The existing rollout rule: no org-scope rows means global access."""
    t = _token(client, "unscoped")
    for key in ("mo_a", "mo_b"):
        r = client.get(f"/api/v1/maintenance-orders/{two_branches[key].id}",
                       headers=_h(t))
        assert r.status_code == 200


def test_assigned_approver_keeps_access_outside_their_scope(db, client,
                                                           two_branches):
    """An approver must still be able to open a document waiting on them,
    even if it sits outside their org scope -- otherwise the approval
    workflow breaks."""
    from app.core.approval.models import ApprovalInstance, ApprovalTask
    from app.modules.document_config.models import DocumentType
    dt = DocumentType.query.filter_by(code="MO").first()
    mo_b = two_branches["mo_b"]
    inst = ApprovalInstance(document_type_id=dt.id,
                            reference_table="maintenance_orders",
                            reference_id=mo_b.id, status="PENDING")
    db.session.add(inst)
    db.session.flush()
    db.session.add(ApprovalTask(
        approval_instance_id=inst.id, level_number=1,
        document_type_id=dt.id, reference_table="maintenance_orders",
        reference_id=mo_b.id, assigned_user_id=two_branches["scoped"].id,
        status="PENDING"))
    db.session.commit()
    t = _token(client, "scoped")
    r = client.get(f"/api/v1/maintenance-orders/{mo_b.id}", headers=_h(t))
    assert r.status_code == 200


def test_missing_record_is_still_the_routes_own_404(db, client,
                                                    two_branches):
    t = _token(client, "scoped")
    r = client.get("/api/v1/maintenance-orders/999999", headers=_h(t))
    assert r.status_code == 404


# ── SEC-06  Comment threads honour record visibility ────────────────────────

def test_scoped_user_cannot_read_comments_on_hidden_order(db, client,
                                                          two_branches):
    t = _token(client, "scoped")
    r = client.get(
        f"/api/v1/comments/maintenance_orders/{two_branches['mo_b'].id}",
        headers=_h(t))
    assert r.status_code == 403


def test_scoped_user_cannot_post_comment_on_hidden_order(db, client,
                                                         two_branches):
    t = _token(client, "scoped")
    r = client.post(
        f"/api/v1/comments/maintenance_orders/{two_branches['mo_b'].id}",
        json={"body": "hello"}, headers=_h(t))
    assert r.status_code == 403


def test_scoped_user_can_comment_on_visible_order(db, client, two_branches):
    t = _token(client, "scoped")
    r = client.post(
        f"/api/v1/comments/maintenance_orders/{two_branches['mo_a'].id}",
        json={"body": "hello"}, headers=_h(t))
    assert r.status_code == 201
    r = client.get(
        f"/api/v1/comments/maintenance_orders/{two_branches['mo_a'].id}",
        headers=_h(t))
    assert r.status_code == 200 and len(r.get_json()["items"]) == 1


# ── SEC-07  Approval summary honours record visibility ──────────────────────

def test_approval_summary_hidden_for_out_of_scope_document(db, client,
                                                           two_branches):
    t = _token(client, "scoped")
    r = client.get(
        f"/api/v1/approvals/maintenance_orders/"
        f"{two_branches['mo_b'].id}/summary", headers=_h(t))
    assert r.status_code == 404
    r = client.get(
        f"/api/v1/approvals/maintenance_orders/"
        f"{two_branches['mo_a'].id}/summary", headers=_h(t))
    assert r.status_code == 200


# ── SEC-08  Tokens issued before a password change stop working ────────────

def test_access_token_rejected_after_password_change(db, client):
    sync_permissions()
    u = _user(db, "pwuser", ["maintenanceorder.view"])
    old = _token(client, "pwuser")
    assert client.get("/api/v1/me", headers=_h(old)).status_code == 200

    # Simulate a reset that happened after the token was issued.
    u.password_changed_at = datetime.now(timezone.utc) + timedelta(seconds=5)
    db.session.commit()
    assert client.get("/api/v1/me", headers=_h(old)).status_code == 401


def test_refresh_token_rejected_after_password_change(db, client, app):
    from app.modules.api.auth import (issue_refresh_token,
                                      user_from_refresh_token)
    sync_permissions()
    u = _user(db, "pwuser2", ["maintenanceorder.view"])
    with app.test_request_context():
        token, _ = issue_refresh_token(u)
        assert user_from_refresh_token(token) is not None
        u.password_changed_at = (datetime.now(timezone.utc)
                                 + timedelta(seconds=5))
        db.session.commit()
        assert user_from_refresh_token(token) is None


def test_token_minted_right_after_password_change_is_accepted(db, client):
    """The normal sequence -- password set, then sign in within the same
    second -- must not be refused (MySQL rounds DATETIME to the second)."""
    sync_permissions()
    u = _user(db, "pwuser3", ["maintenanceorder.view"])
    u.password_changed_at = datetime.now(timezone.utc) + timedelta(
        milliseconds=900)
    db.session.commit()
    t = _token(client, "pwuser3")
    assert client.get("/api/v1/me", headers=_h(t)).status_code == 200


# ── SEC-05  Production refuses a publicly-known SECRET_KEY ──────────────────

@pytest.mark.parametrize("key", ["", "dev-secret-key",
                                 "change-me-to-a-long-random-string"])
def test_production_refuses_placeholder_secret_key(key):
    from app.config import check_secret_key
    with pytest.raises(RuntimeError):
        check_secret_key(key, production=True)


def test_development_only_warns_on_placeholder_secret_key():
    from app.config import check_secret_key
    assert check_secret_key("dev-secret-key", production=False)


def test_strong_secret_key_passes_in_production():
    from app.config import check_secret_key
    assert check_secret_key("x" * 48, production=True) is None


# ── SEC-09  Security headers ────────────────────────────────────────────────

def test_api_responses_carry_security_headers(db, client):
    r = client.get("/api/v1/branding")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "sandbox" in r.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_api_json_is_not_cached(db, client):
    r = client.get("/api/v1/branding")
    assert r.headers["Cache-Control"] == "no-store"


# ── SEC-11  Uploaded pictures are only served inline as raster images ─────

def test_logo_with_svg_type_is_downloaded_not_rendered(db, client, app):
    from app.core.models.attachment import Attachment
    from app.modules.system_admin.services.company_service import (
        CompanyProfileService)
    sync_permissions()
    _user(db, "logoviewer", ["maintenanceorder.view"])
    att = Attachment(reference_table="company_profiles", reference_id=1,
                     filename="x.png", original_filename="x.png",
                     mime_type="image/svg+xml", file_size=10,
                     file_data=b"<svg onload=alert(1)>", is_active=True)
    db.session.add(att)
    db.session.flush()
    svc = CompanyProfileService()
    company = svc.get()
    if company is None:
        from app.modules.system_admin.models import CompanyProfile
        company = CompanyProfile(company_name="ACME")
        db.session.add(company)
        db.session.flush()
    company.logo_attachment_id = att.id
    db.session.commit()
    r = client.get("/api/v1/company/logo",
                   headers=_h(_token(client, "logoviewer")))
    assert r.status_code == 200
    assert r.mimetype == "application/octet-stream"
    assert "attachment" in r.headers.get("Content-Disposition", "")


# ── SEC-02  Print-template values are HTML-escaped ──────────────────────────

def test_print_template_escapes_substituted_values(db):
    from app.modules.system_admin.services.print_template_service import (
        PrintTemplateService)
    out = PrintTemplateService().render(
        "<p>{ASSIGNEE_NAME}</p>",
        context={"{ASSIGNEE_NAME}": '<img src=x onerror="alert(1)">'})
    assert "<img" not in out
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in out
    assert out.startswith("<p>") and out.endswith("</p>")


# ── SEC-03b  Admin-editable email templates are sandboxed ──────────────────

def test_email_template_cannot_reach_python_internals():
    from jinja2.exceptions import SecurityError
    from app.core.security.template_sandbox import render_admin_template
    with pytest.raises(SecurityError):
        render_admin_template(
            "{{ cycler.__init__.__globals__.os.popen('id').read() }}",
            cycler=object())


def test_email_template_still_renders_normal_markup():
    from app.core.security.template_sandbox import render_admin_template
    out = render_admin_template(
        "Hi {{ name }}{% for x in items %}<li>{{ x|e }}</li>{% endfor %}",
        name="Ana", items=["<b>"])
    assert out == "Hi Ana<li>&lt;b&gt;</li>"


# ── SEC-04  Privilege escalation through user / role administration ────────

@pytest.fixture()
def rbac(db):
    sync_permissions()
    db.session.commit()
    clerk = _user(db, "clerk", ["user.view", "user.update", "user.create",
                                "role.view", "role.update", "role.create",
                                "maintenanceorder.view"])
    admin = _user(db, "sysadmin", [p.code for p in Permission.query.all()],
                  system_role=True)
    admin_role = admin.roles[0]
    big_role = Role(name="Big")
    big_role.permissions = Permission.query.filter(
        Permission.code.in_(["sysparam.update", "maintenanceorder.view"])
    ).all()
    small_role = Role(name="Small")
    small_role.permissions = Permission.query.filter(
        Permission.code.in_(["maintenanceorder.view"])).all()
    db.session.add_all([big_role, small_role])
    db.session.commit()
    return {"clerk": clerk, "admin": admin, "admin_role": admin_role,
            "big": big_role, "small": small_role}


def test_delegated_clerk_cannot_grant_self_system_role(db, client, rbac):
    t = _token(client, "clerk")
    r = client.put(f"/api/v1/admin/users/{rbac['clerk'].id}",
                   json={"role_ids": [rbac["admin_role"].id]},
                   headers=_h(t))
    assert r.status_code == 403


def test_delegated_clerk_cannot_grant_role_with_more_permissions(db, client,
                                                                rbac):
    t = _token(client, "clerk")
    r = client.post("/api/v1/admin/users", json={
        "username": "newbie", "email": "n@e.com", "password": "Passw0rd!x",
        "role_ids": [rbac["big"].id]}, headers=_h(t))
    assert r.status_code == 403


def test_delegated_clerk_can_grant_role_within_own_permissions(db, client,
                                                              rbac):
    t = _token(client, "clerk")
    r = client.post("/api/v1/admin/users", json={
        "username": "newbie2", "email": "n2@e.com", "password": "Passw0rd!x",
        "role_ids": [rbac["small"].id]}, headers=_h(t))
    assert r.status_code == 201, r.get_data(as_text=True)


def test_delegated_clerk_cannot_reset_admin_password(db, client, rbac):
    t = _token(client, "clerk")
    r = client.put(f"/api/v1/admin/users/{rbac['admin'].id}",
                   json={"password": "Hijacked1!"}, headers=_h(t))
    assert r.status_code == 403


def test_delegated_clerk_cannot_add_permissions_they_lack_to_a_role(
        db, client, rbac):
    t = _token(client, "clerk")
    perm = Permission.query.filter_by(code="sysparam.update").first()
    r = client.put(f"/api/v1/admin/roles/{rbac['small'].id}",
                   json={"permission_ids": [perm.id]}, headers=_h(t))
    assert r.status_code == 403


def test_system_admin_is_not_restricted(db, client, rbac):
    t = _token(client, "sysadmin")
    r = client.put(f"/api/v1/admin/users/{rbac['clerk'].id}",
                   json={"role_ids": [rbac["big"].id]}, headers=_h(t))
    assert r.status_code == 200, r.get_data(as_text=True)


# ── SEC-12  Admin-set passwords follow the password policy ─────────────────

def test_admin_create_user_enforces_password_policy(db, client, rbac):
    t = _token(client, "sysadmin")
    r = client.post("/api/v1/admin/users", json={
        "username": "weak", "email": "w@e.com", "password": "1"},
        headers=_h(t))
    assert r.status_code == 400
    assert "at least" in r.get_json()["message"]


# ── SEC-04b  Org-scope delete must belong to the user in the URL ───────────

def test_org_scope_delete_checks_owner(db, client, rbac, two_branches):
    t = _token(client, "sysadmin")
    other_scope = UserOrgScopeService().list_for_user(
        two_branches["scoped"].id)[0]
    r = client.delete(
        f"/api/v1/admin/users/{rbac['clerk'].id}/org-scopes/"
        f"{other_scope.id}", headers=_h(t))
    assert r.status_code == 404
    assert UserOrgScopeService().list_for_user(two_branches["scoped"].id)


# ── Forged-token sanity (documents the SEC-05 threat) ──────────────────────

def test_token_signed_with_wrong_key_is_rejected(db, client):
    sync_permissions()
    u = _user(db, "forge", ["maintenanceorder.view"])
    forged = jwt.encode({"sub": str(u.id), "typ": "access",
                         "iat": datetime.now(timezone.utc),
                         "exp": datetime.now(timezone.utc)
                         + timedelta(hours=1)},
                        "dev-secret-key-guess", algorithm="HS256")
    assert client.get("/api/v1/me", headers=_h(forged)).status_code == 401
