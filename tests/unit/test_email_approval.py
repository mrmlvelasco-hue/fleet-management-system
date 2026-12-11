"""Secure email-based approval (v329) -- UAT scenarios EA-001..EA-026.

The approval email carries one single-use link per action. These tests
drive the REAL chain end to end: a module service submits, the approval
engine emits its event, the Notification Engine queues an outbox row,
the outbox drain renders the approval email (minting the links), and the
links are then exercised through the HTTP API exactly as the React
confirmation page calls it. Only the SMTP hand-off is replaced, so the
sent HTML/text can be inspected.
"""
import json
import logging
import re
from datetime import timedelta

import pytest

from app.core.approval.models import (
    ApprovalAction, ApprovalInstance, EmailActionToken)
from app.core.models.audit_log import AuditLog
from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.extensions import db as _db
from app.modules.approval_config.service import (
    ApprovalMatrixService, ApprovalPathService)
from app.modules.document_config.service import (
    DocumentTypeService, NumberingSchemeService)
from app.modules.system_admin.models import EmailOutbox, SystemParameter
from app.modules.system_admin.services.email_outbox_service import (
    EmailOutboxService)
from app.modules.transactions.purchase_request.service import (
    PurchaseRequestService)
from app.modules.user_management.models import Permission, Role, User

BASE = "https://fms.example.com"
LINK = re.compile(re.escape(BASE) + r"/email-action#t=([A-Za-z0-9_\-]+)")


# ------------------------------------------------------------------ setup

def _user(username, roles, first=None, last=None):
    u = User(username=username, email=f"{username}@example.com",
             password_hash=hash_password("secret123"), is_active=True)
    if first:
        u.first_name, u.last_name = first, last or ""
    u.roles = roles
    _db.session.add(u)
    return u


def _param(code, value, data_type="STRING"):
    row = SystemParameter.query.filter_by(code=code).first()
    if row is None:
        _db.session.add(SystemParameter(code=code, value=value,
                                        data_type=data_type,
                                        group_name="NOTIFICATIONS"))
    else:
        row.value = value
    _db.session.commit()


@pytest.fixture()
def sent(monkeypatch):
    """Every email handed to SMTP, in order."""
    from app.modules.system_admin.services import email_config_service
    box = []

    def fake_send(self, *, to_email, subject, body_html, body_text=None,
                  attach_files=None):
        box.append({"to": to_email, "subject": subject, "html": body_html,
                    "text": body_text or ""})

    monkeypatch.setattr(email_config_service.EmailSenderService, "send",
                        fake_send)
    return box


@pytest.fixture()
def env(db, sent):
    from app.modules.master_data.org.models import Department
    from app.cli import _seed_notification_rules
    sync_permissions()
    _db.session.commit()
    view = Permission.query.filter(
        Permission.code.in_(["purchaserequest.view",
                             "maintenanceorder.view"])).all()
    r1, r2 = Role(name="PR Supervisor"), Role(name="PR Manager")
    other = Role(name="PR Viewer")
    for r in (r1, r2, other):
        r.permissions = list(view)
    _db.session.add_all([r1, r2, other])
    dept = Department(code="OPS", name="Operations")
    _db.session.add(dept)
    l1a = _user("ea_l1a", [r1], "Fleet", "Supervisor")
    l1b = _user("ea_l1b", [r1], "Second", "Supervisor")
    l2 = _user("ea_l2", [r2], "Fleet", "Manager")
    outsider = _user("ea_out", [other], "Out", "Sider")
    requester = _user("ea_req", [other], "Juan", "Dela Cruz")
    _db.session.commit()

    dt = DocumentTypeService().create(code="PR", name="Purchase Request",
                                      requires_approval=True,
                                      auto_numbering=True)
    NumberingSchemeService().create(document_type_id=dt.id, prefix="PR",
                                    include_year=True, digit_count=6,
                                    reset_policy="YEARLY")
    path = ApprovalPathService().create(name="PR Two Level", levels=[
        {"level_number": 1, "approver_type": "ROLE", "role_id": r1.id},
        {"level_number": 2, "approver_type": "ROLE", "role_id": r2.id}])
    ApprovalMatrixService().create(dt.id, path.id, min_amount=None,
                                   max_amount=None)
    _seed_notification_rules()
    _param("APP_PUBLIC_URL", BASE)
    _db.session.commit()
    return {"l1a": l1a, "l1b": l1b, "l2": l2, "outsider": outsider,
            "requester": requester, "r1": r1, "dept": dept}


def _submit_pr(env, *, item="Engine oil", remarks=None):
    svc = PurchaseRequestService()
    pr = svc.create(description="Preventive maintenance supplies",
                    justification=remarks, user=env["requester"],
                    department_id=env["dept"].id,
                    lines=[{"item_description": item, "quantity": 20,
                            "unit_cost": 1200},
                           {"item_description": "Oil filter", "quantity": 20,
                            "unit_cost": 625}])
    svc.submit(pr.id, user=env["requester"])
    _db.session.commit()
    EmailOutboxService().send_pending()
    return pr


def _links(mail):
    """{action: raw token} from an email, in button order."""
    found = LINK.findall(mail["html"])
    assert len(found) == 3, mail["html"][:500]
    return dict(zip(("APPROVE", "REJECT", "RETURN"), found))


def _mail_for(sent, user):
    mails = [m for m in sent if m["to"] == user.email
             and m["subject"].startswith("[FMS] Approval needed")]
    assert mails, [m["subject"] for m in sent]
    return mails[-1]


def _bearer(client, username):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": "secret123"})
    return {"Authorization": "Bearer "
            + json.loads(r.get_data(as_text=True))["access_token"]}


def _status(client, raw):
    r = client.get("/api/v1/email-actions/status",
                   headers={"X-FMS-Action-Token": raw})
    return r.status_code, r.get_json()


def _preview(client, raw, username):
    headers = {"X-FMS-Action-Token": raw}
    if username:
        headers.update(_bearer(client, username))
    r = client.get("/api/v1/email-actions/preview", headers=headers)
    return r.status_code, r.get_json()


def _execute(client, raw, username, **body):
    payload = {"token": raw, "confirm": True}
    payload.update(body)
    r = client.post("/api/v1/email-actions/execute", json=payload,
                    headers=_bearer(client, username))
    return r.status_code, r.get_json()


def _instance(pr):
    _db.session.expire_all()
    return ApprovalInstance.query.filter_by(
        reference_table="purchase_requests", reference_id=pr.id).one()


def _token_row(raw):
    from app.core.approval.email_action.service import hash_token
    _db.session.expire_all()
    return EmailActionToken.query.filter_by(token_hash=hash_token(raw)).one()


# ---------------------------------------------------------- EA-001 / 002

def test_ea001_each_eligible_approver_gets_their_own_action_email(
        db, client, env, sent):
    pr = _submit_pr(env)
    a, b = _mail_for(sent, env["l1a"]), _mail_for(sent, env["l1b"])
    assert a["subject"] == f"[FMS] Approval needed: {pr.document_number}"
    # Separate links per approver: one approver's link is not another's.
    assert set(_links(a).values()).isdisjoint(_links(b).values())
    # Level 2 is not asked yet; the requester is not an approver.
    assert not [m for m in sent if m["to"] in (env["l2"].email,
                                               env["requester"].email)
                and "Approval needed" in m["subject"]]
    # Plain-text fallback carries the same three links.
    assert set(LINK.findall(a["text"])) == set(_links(a).values())


def test_ea002_email_shows_the_transaction_like_the_mockup(
        db, client, env, sent):
    pr = _submit_pr(env)
    html = _mail_for(sent, env["l1a"])["html"]
    for expected in ("Purchase Request (PR)", pr.document_number,
                     "Pending Approval", "Juan Dela Cruz", "Operations",
                     "Preventive maintenance supplies", "Item Summary",
                     "Engine oil", "Oil filter", "₱36,500.00",
                     "₱24,000.00", "Approve", "Disapprove",
                     "Return to Initiator", "Approval History",
                     "Opening this email link will not approve"):
        assert expected in html, expected
    assert "<script" not in html.lower()


def test_ea022_user_text_is_escaped_in_html(db, client, env, sent):
    _submit_pr(env, item="<script>alert(1)</script>",
               remarks='<img src=x onerror="alert(2)">')
    mail = _mail_for(sent, env["l1a"])
    assert "<script>alert(1)" not in mail["html"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in mail["html"]
    assert "<img src=x" not in mail["html"]


# ------------------------------------------------- EA-003..007, EA-013

def test_ea003_005_links_require_fms_sign_in(db, client, env, sent):
    pr = _submit_pr(env)
    for raw in _links(_mail_for(sent, env["l1a"])).values():
        code, body = _status(client, raw)
        assert code == 200 and body["state"] == "LOGIN_REQUIRED"
        # Nothing about the document before sign-in.
        assert "document" not in body
        assert client.get("/api/v1/email-actions/preview", headers={
            "X-FMS-Action-Token": raw}).status_code == 401
    assert _instance(pr).status == "PENDING"


def test_ea006_assigned_approver_sees_the_confirmation(db, client, env,
                                                       sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["REJECT"]
    code, body = _preview(client, raw, "ea_l1a")
    assert code == 200 and body["state"] == "VALID"
    assert body["action"] == "REJECT"
    assert body["action_label"] == "Disapprove"
    assert body["requires_comment"] is True
    assert body["document"]["document_number"] == pr.document_number
    assert body["approver"]["name"] == "Fleet Supervisor"


@pytest.mark.parametrize("intruder", ["ea_l1b", "ea_out", "ea_l2"])
def test_ea007_another_fms_user_is_denied_and_learns_nothing(
        db, client, env, sent, intruder):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    code, body = _preview(client, raw, intruder)
    assert code == 403 and body["state"] == "NOT_YOURS"
    assert "document" not in body and "action" not in body
    code, body = _execute(client, raw, intruder)
    assert code == 403 and body["state"] == "NOT_YOURS"
    assert _instance(pr).current_level == 1
    assert _token_row(raw).status == "ACTIVE"


def test_ea013_opening_links_never_acts_or_spends_them(db, client, env,
                                                       sent):
    pr = _submit_pr(env)
    links = _links(_mail_for(sent, env["l1a"]))
    for _ in range(3):
        for raw in links.values():
            _status(client, raw)
            _preview(client, raw, "ea_l1a")
            client.get("/api/v1/email-actions/execute",
                       headers={"X-FMS-Action-Token": raw})
    inst = _instance(pr)
    assert inst.status == "PENDING" and inst.current_level == 1
    assert {_token_row(r).status for r in links.values()} == {"ACTIVE"}
    assert not ApprovalAction.query.filter(
        ApprovalAction.action.in_(["APPROVE", "REJECT", "RETURN"])).count()


def test_post_without_explicit_confirmation_does_nothing(db, client, env,
                                                         sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    code, body = _execute(client, raw, "ea_l1a", confirm=False)
    assert code == 400 and body["state"] == "NOT_CONFIRMED"
    code, body = _execute(client, raw, "ea_l1a", confirm="true")
    assert code == 400 and body["state"] == "NOT_CONFIRMED"
    assert _instance(pr).current_level == 1
    assert _token_row(raw).status == "ACTIVE"


# ------------------------------------------------------- EA-008..012

def test_ea008_approve_runs_the_existing_workflow(db, client, env, sent):
    pr = _submit_pr(env)
    links_a = _links(_mail_for(sent, env["l1a"]))
    links_b = _links(_mail_for(sent, env["l1b"]))
    code, body = _execute(client, links_a["APPROVE"], "ea_l1a",
                          remarks="Looks fine")
    assert code == 200 and body["state"] == "SUCCESS", body
    inst = _instance(pr)
    assert inst.status == "PENDING" and inst.current_level == 2
    act = ApprovalAction.query.filter_by(instance_id=inst.id,
                                         action="APPROVE").one()
    assert act.source == "EMAIL" and act.acted_by == env["l1a"].id
    assert act.remarks == "Looks fine" and act.level_number == 1
    used = _token_row(links_a["APPROVE"])
    assert used.status == "USED" and used.approval_action_id == act.id
    # Every other link for that step is dead: own and the other approver's.
    for raw in [links_a["REJECT"], links_a["RETURN"], *links_b.values()]:
        row = _token_row(raw)
        assert row.status == "REVOKED" and row.revoke_reason == "SIBLING_USED"
    # Routed to level 2 under existing rules -> level 2 gets ITS email.
    EmailOutboxService().send_pending()
    level2 = _links(_mail_for(sent, env["l2"]))
    code, body = _execute(client, level2["APPROVE"], "ea_l2")
    assert code == 200 and _instance(pr).status == "APPROVED"
    # Audit row for the decision, with email as the source.
    audit = AuditLog.query.filter_by(table_name="email_approvals",
                                     action="APPROVE").all()
    assert len(audit) == 2
    assert audit[0].new_values["source"] == "EMAIL"
    assert audit[0].new_values["document_number"] == pr.document_number


def test_ea009_disapprove_with_reason(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["REJECT"]
    code, body = _execute(client, raw, "ea_l1a", remarks="Over budget")
    assert code == 200 and body["state"] == "SUCCESS"
    inst = _instance(pr)
    assert inst.status == "REJECTED"
    act = ApprovalAction.query.filter_by(instance_id=inst.id,
                                         action="REJECT").one()
    assert act.remarks == "Over budget" and act.source == "EMAIL"
    # Initiator notified under the existing rules.
    EmailOutboxService().send_pending()
    assert [m for m in sent if m["to"] == env["requester"].email]


def test_ea010_disapprove_without_reason_is_blocked(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["REJECT"]
    for remarks in (None, "", "   "):
        code, body = _execute(client, raw, "ea_l1a", remarks=remarks)
        assert code == 400 and body["state"] == "MISSING_REASON"
    assert _instance(pr).status == "PENDING"
    assert _token_row(raw).status == "ACTIVE"


def test_ea011_return_to_initiator_is_not_a_rejection(db, client, env,
                                                      sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["RETURN"]
    code, body = _execute(client, raw, "ea_l1a",
                          remarks="Attach the supplier quotation")
    assert code == 200 and body["state"] == "SUCCESS"
    inst = _instance(pr)
    assert inst.status == "RETURNED"
    assert ApprovalAction.query.filter_by(
        instance_id=inst.id, action="RETURN").one().remarks == \
        "Attach the supplier quotation"
    assert not ApprovalAction.query.filter_by(instance_id=inst.id,
                                              action="REJECT").count()


def test_ea012_return_without_comment_is_blocked(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["RETURN"]
    code, body = _execute(client, raw, "ea_l1a", remarks=" ")
    assert code == 400 and body["state"] == "MISSING_COMMENT"
    assert _instance(pr).status == "PENDING"


def test_overlong_comment_is_refused_not_truncated(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["RETURN"]
    code, body = _execute(client, raw, "ea_l1a", remarks="x" * 501)
    assert code == 409 and body["state"] == "REFUSED"
    assert _instance(pr).status == "PENDING"


# ------------------------------------------------------- EA-014..020

def test_ea014_expired_link_is_rejected(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    row = _token_row(raw)
    row.expires_at = row.expires_at - timedelta(days=2)
    _db.session.commit()
    assert _status(client, raw)[1]["state"] == "EXPIRED"
    assert _preview(client, raw, "ea_l1a")[1]["state"] == "EXPIRED"
    code, body = _execute(client, raw, "ea_l1a")
    assert code == 410 and body["state"] == "EXPIRED"
    assert _instance(pr).current_level == 1


def test_ea015_used_link_cannot_be_reused(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    assert _execute(client, raw, "ea_l1a")[1]["state"] == "SUCCESS"
    code, body = _execute(client, raw, "ea_l1a")
    assert code == 409 and body["state"] == "USED"
    assert _preview(client, raw, "ea_l1a")[1]["state"] == "USED"
    assert _instance(pr).current_level == 2


def test_ea016_link_dies_when_the_step_is_reassigned(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    user = _db.session.get(User, env["l1a"].id)
    user.roles = [Role.query.filter_by(name="PR Viewer").one()]
    _db.session.commit()
    code, body = _preview(client, raw, "ea_l1a")
    assert code == 403 and body["state"] == "REASSIGNED"
    assert "document" not in body
    code, body = _execute(client, raw, "ea_l1a")
    assert code == 403 and body["state"] == "REASSIGNED"
    assert _instance(pr).current_level == 1


def test_ea017_link_dies_when_the_step_is_decided_elsewhere(
        db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    # l1b approves on the FMS screen (existing generic API).
    r = client.post(f"/api/v1/approvals/purchase_requests/{pr.id}/approve",
                    json={}, headers=_bearer(client, "ea_l1b"))
    assert r.status_code == 200
    code, body = _execute(client, raw, "ea_l1a")
    assert code == 409 and body["state"] == "PROCESSED"
    assert ApprovalAction.query.filter_by(action="APPROVE").count() == 1


def test_ea018_double_submit_records_one_decision(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    results = [_execute(client, raw, "ea_l1a")[1]["state"]
               for _ in range(3)]
    assert results == ["SUCCESS", "USED", "USED"]
    inst = _instance(pr)
    assert ApprovalAction.query.filter_by(instance_id=inst.id,
                                          action="APPROVE").count() == 1
    assert inst.current_level == 2


def test_ea019_two_approvers_only_the_first_decision_stands(
        db, client, env, sent):
    pr = _submit_pr(env)
    a = _links(_mail_for(sent, env["l1a"]))
    b = _links(_mail_for(sent, env["l1b"]))
    assert _execute(client, a["APPROVE"], "ea_l1a")[1]["state"] == "SUCCESS"
    code, body = _execute(client, b["REJECT"], "ea_l1b", remarks="No")
    assert code == 409 and body["state"] == "PROCESSED"
    inst = _instance(pr)
    assert inst.status == "PENDING" and inst.current_level == 2
    assert not ApprovalAction.query.filter_by(action="REJECT").count()


def test_engine_refuses_a_second_decision_on_a_stale_instance(
        db, client, env, sent):
    """The row lock + re-check in ApprovalEngine: a decision made on a
    snapshot taken before another decision committed is refused."""
    from app.core.approval.engine import ApprovalEngine, InvalidStateError
    pr = _submit_pr(env)
    inst = _instance(pr)
    ApprovalEngine().reject(inst, _db.session.get(User, env["l1b"].id),
                            remarks="no")
    # Simulate a second request whose snapshot was read (PENDING) before
    # that commit: a stale, NOT dirty, value -- as another session holds.
    from sqlalchemy.orm.attributes import set_committed_value
    set_committed_value(inst, "status", "PENDING")
    assert inst.status == "PENDING"
    with pytest.raises(InvalidStateError):
        ApprovalEngine().approve(inst, _db.session.get(User, env["l1a"].id))


def test_ea020_the_action_always_comes_from_the_link(db, client, env, sent):
    """Body fields naming another action, user, document or status are
    ignored -- only the token row decides."""
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    code, body = _execute(client, raw, "ea_l1a", action="REJECT",
                          user_id=env["l1b"].id, reference_id=999,
                          status="APPROVED", remarks="ok")
    assert code == 200 and body["action"] == "APPROVE"
    inst = _instance(pr)
    assert inst.status == "PENDING" and inst.current_level == 2
    assert ApprovalAction.query.filter_by(
        action="APPROVE").one().acted_by == env["l1a"].id


def test_tampered_or_unknown_token_is_invalid(db, client, env, sent):
    _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    for bad in (raw[:-1] + ("A" if raw[-1] != "A" else "B"), "x", ""):
        code, body = _preview(client, bad, "ea_l1a")
        assert body["state"] == "INVALID" and code in (404,)


# ------------------------------------------------------------ EA-021

def test_ea021_delivery_failure_is_retried_with_fresh_links(
        db, client, env, sent, monkeypatch):
    from app.modules.system_admin.services import email_config_service
    calls = {"n": 0}
    real = email_config_service.EmailSenderService.send

    def flaky(self, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("SMTP down")
        return real(self, **kw)

    monkeypatch.setattr(email_config_service.EmailSenderService, "send",
                        flaky)
    svc = PurchaseRequestService()
    pr = svc.create(description="Retry", user=env["requester"],
                    lines=[{"item_description": "Wiper", "quantity": 1,
                            "unit_cost": 100}])
    svc.submit(pr.id, user=env["requester"])
    stats = EmailOutboxService().send_pending()
    assert stats["failed"] == 1
    failed_row = EmailOutbox.query.filter_by(last_error="SMTP down").one()
    assert failed_row.status == "PENDING" and failed_row.attempts == 1
    # Links minted for the email that never left are revoked.
    dead = EmailActionToken.query.filter_by(revoke_reason="SEND_FAILED").all()
    assert len(dead) == 3
    EmailOutboxService().send_pending()
    _db.session.expire_all()
    assert _db.session.get(EmailOutbox, failed_row.id).status == "SENT"
    assert EmailActionToken.query.filter_by(
        user_id=failed_row.to_user_id, status="ACTIVE").count() == 3


# --------------------------------------------------- EA-023 / EA-024

def test_ea023_dashboard_and_inbox_reflect_email_decisions(
        db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    _execute(client, raw, "ea_l1a")

    def inbox(username):
        r = client.get("/api/v1/approvals/inbox?filter=pending",
                       headers=_bearer(client, username))
        return [c["reference_id"] for c in r.get_json()["items"]]

    assert pr.id not in inbox("ea_l1a")
    assert pr.id not in inbox("ea_l1b")
    assert pr.id in inbox("ea_l2")
    card = client.get(f"/api/v1/approvals/purchase_requests/{pr.id}/card",
                      headers=_bearer(client, "ea_l2")).get_json()
    assert card["current_level"] == 2 and card["status"] == "PENDING"


def test_ea024_existing_screen_approval_still_works(db, client, env, sent):
    pr = _submit_pr(env)
    r = client.post(f"/api/v1/approvals/purchase_requests/{pr.id}/approve",
                    json={"remarks": "web"},
                    headers=_bearer(client, "ea_l1a"))
    assert r.status_code == 200
    act = ApprovalAction.query.filter_by(action="APPROVE").one()
    assert act.source is None and act.remarks == "web"


# ------------------------------------------------------------ EA-025

def test_ea025_every_approval_enabled_module_is_actionable_by_email():
    """Every module that routes documents through the ApprovalEngine
    (BaseTransactionService subclasses with a document type) must be in
    the approval registry, or its approvers would get no buttons."""
    import importlib
    import pkgutil

    import app.modules.transactions as tx
    from app.modules.api.approvals import REGISTRY, resolve_entry
    from app.modules.transactions.base_service import BaseTransactionService

    for mod in pkgutil.walk_packages(tx.__path__, tx.__name__ + "."):
        if mod.name.endswith(".service"):
            importlib.import_module(mod.name)

    def subclasses(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from subclasses(sub)

    tables = {c.reference_table for c in subclasses(BaseTransactionService)
              if c.reference_table and c.document_type_code}
    assert tables, "no approval-enabled modules discovered"
    assert tables <= set(REGISTRY), tables - set(REGISTRY)
    for table in tables:
        entry = resolve_entry(table)
        assert entry.model.__tablename__ == table
        assert hasattr(entry.service, "approve")


def test_ea025_maintenance_order_email(db, client, env, sent):
    from datetime import date
    from app.modules.master_data.org.service import BranchService
    from app.modules.master_data.reference.service import (
        MaintenanceTypeService, VehicleTypeService)
    from app.modules.master_data.vehicle.service import VehicleService
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    dt = DocumentTypeService().create(code="MO", name="Maintenance Order",
                                      requires_approval=True,
                                      auto_numbering=True)
    NumberingSchemeService().create(document_type_id=dt.id, prefix="MO",
                                    include_year=True, digit_count=6,
                                    reset_policy="YEARLY")
    path = ApprovalPathService().create(name="MO One", levels=[
        {"level_number": 1, "approver_type": "USER",
         "user_id": env["l1a"].id}])
    ApprovalMatrixService().create(dt.id, path.id, min_amount=None,
                                   max_amount=None)
    branch = BranchService().create(code="BR-EA", name="EA Branch")
    vt = VehicleTypeService().create(code="LV-EA", name="Light",
                                     category="LIGHT")
    mt = MaintenanceTypeService().create(code="EA-PMS", name="PMS",
                                         category="PM")
    v = VehicleService().create(vehicle_type_id=vt.id, brand="Toyota",
                                model="Hilux", year=2024, branch_id=branch.id,
                                conduction_number="EA-1",
                                plate_number="NAB-1234")
    svc = MaintenanceOrderService()
    o = svc.create(vehicle_id=v.id, maintenance_type_id=mt.id,
                   scheduled_date=date.today(), user=env["requester"],
                   description="10,000 km service", estimated_cost=7500,
                   odometer_at_service=10000)
    svc.submit(o.id, user=env["requester"])
    EmailOutboxService().send_pending()
    mail = _mail_for(sent, env["l1a"])
    for expected in ("Maintenance Order (MO)", o.document_number,
                     "NAB-1234", "10,000 km service", "Estimated Cost",
                     "₱7,500.00", "10000"):
        assert expected in mail["html"], expected
    raw = _links(mail)["APPROVE"]
    assert _execute(client, raw, "ea_l1a")[1]["state"] == "SUCCESS"
    _db.session.expire_all()
    assert ApprovalInstance.query.filter_by(
        reference_table="maintenance_orders").one().status == "APPROVED"


# ------------------------------------------------------------ EA-026

def test_ea026_no_raw_token_anywhere_but_the_email(db, client, env, sent,
                                                   caplog):
    caplog.set_level(logging.DEBUG)
    pr = _submit_pr(env)
    links = _links(_mail_for(sent, env["l1a"]))
    _preview(client, links["REJECT"], "ea_l1b")          # refused
    _execute(client, links["APPROVE"], "ea_l1a")         # succeeds
    raws = set(links.values())
    # Database: hashes only.
    for row in EmailActionToken.query.all():
        assert row.token_hash not in raws and len(row.token_hash) == 64
    for row in AuditLog.query.all():
        blob = json.dumps([row.old_values, row.new_values], default=str)
        assert not any(r in blob for r in raws)
        assert "token_hash" not in blob
    for row in EmailOutbox.query.all():
        blob = f"{row.subject} {row.body_html or ''}"
        assert not any(r in blob for r in raws)
    # Logs.
    assert not any(r in caplog.text for r in raws)
    assert "secret123" not in caplog.text


# --------------------------------------------- resend / config / users

def test_expired_link_can_request_a_fresh_email(db, client, env, sent):
    pr = _submit_pr(env)
    old = _links(_mail_for(sent, env["l1a"]))
    row = _token_row(old["APPROVE"])
    row.expires_at = row.expires_at - timedelta(days=2)
    _db.session.commit()
    r = client.post("/api/v1/email-actions/resend",
                    json={"token": old["APPROVE"]},
                    headers=_bearer(client, "ea_l1a"))
    assert r.status_code == 200 and r.get_json()["state"] == "SUCCESS"
    # Someone else cannot trigger it with this link.
    r = client.post("/api/v1/email-actions/resend",
                    json={"token": old["APPROVE"]},
                    headers=_bearer(client, "ea_l1b"))
    assert r.status_code == 403
    before = len(sent)
    EmailOutboxService().send_pending()
    new = _links(_mail_for(sent[before:], env["l1a"]))
    assert set(new.values()).isdisjoint(old.values())
    for raw in (old["REJECT"], old["RETURN"]):
        row = _token_row(raw)
        assert row.status == "REVOKED" and row.revoke_reason == "SUPERSEDED"
    assert _execute(client, new["APPROVE"], "ea_l1a")[1]["state"] == "SUCCESS"


def test_switched_off_sends_the_standard_notification(db, client, env,
                                                      sent):
    _param("EMAIL_APPROVAL_ENABLED", "false", "BOOLEAN")
    _submit_pr(env)
    to_l1 = [m for m in sent if m["to"] == env["l1a"].email]
    assert to_l1 and not LINK.findall(to_l1[-1]["html"])
    assert not EmailActionToken.query.count()


def test_no_public_url_means_no_links(db, client, env, sent):
    _param("APP_PUBLIC_URL", "")
    _submit_pr(env)
    assert not EmailActionToken.query.count()
    assert [m for m in sent if m["to"] == env["l1a"].email]


def test_inactive_account_cannot_use_its_link(db, client, env, sent):
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    headers = _bearer(client, "ea_l1a")
    user = _db.session.get(User, env["l1a"].id)
    user.is_active = False
    _db.session.commit()
    r = client.post("/api/v1/email-actions/execute",
                    json={"token": raw, "confirm": True}, headers=headers)
    assert r.status_code == 401
    assert _instance(pr).current_level == 1


def test_ttl_is_configurable(db, client, env, sent):
    from datetime import datetime
    _param("EMAIL_APPROVAL_TOKEN_HOURS", "2", "INTEGER")
    _submit_pr(env)
    row = EmailActionToken.query.first()
    remaining = row.expires_at - datetime.utcnow()
    assert timedelta(hours=1, minutes=55) < remaining <= timedelta(hours=2)


# ----------------------------------------- defence-in-depth (mutation)

def test_claim_is_compare_and_set_even_if_checks_were_raced(
        db, client, env, sent, monkeypatch):
    """Row locks serialise two confirmations on MySQL; this pins the
    second line of defence for any engine that does not: the token is
    claimed with UPDATE ... WHERE status='ACTIVE', so a request whose
    checks passed on a stale read still cannot spend it twice."""
    from app.core.approval.email_action import service as svc_mod
    pr = _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    assert _execute(client, raw, "ea_l1a")[1]["state"] == "SUCCESS"
    monkeypatch.setattr(svc_mod.EmailApprovalService, "evaluate",
                        lambda self, token, user: svc_mod.VALID)
    code, body = _execute(client, raw, "ea_l1a")
    assert body["state"] == "USED"
    assert ApprovalAction.query.filter_by(action="APPROVE").count() == 1


def test_link_is_bound_to_its_level(db, client, env, sent):
    """Even if the task row were left PENDING, a link minted for level 1
    must not act on the instance once it stands at another level."""
    from sqlalchemy.orm.attributes import set_committed_value
    from app.core.approval.email_action.service import (
        EmailApprovalService, PROCESSED)
    _submit_pr(env)
    raw = _links(_mail_for(sent, env["l1a"]))["APPROVE"]
    token = _token_row(raw)
    set_committed_value(token.instance, "current_level", 2)
    assert EmailApprovalService().evaluate(
        token, _db.session.get(User, env["l1a"].id)) == PROCESSED
