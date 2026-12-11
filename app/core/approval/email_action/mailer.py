"""The approval-request email: HTML (per the FMS mockup) + plain text.

Rendered with Flask's own Jinja environment, which autoescapes .html
templates -- every value that came from a user (remarks, item names,
names) is escaped by the template engine, not by hand. The plain-text
part is rendered from a .txt template (no HTML involved).

Called from the notification email path at SEND time, which is what
makes the links safe to mint: a document that moved on while the email
sat in the outbox is not pending for this person any more, issue()
returns None, and the ordinary notification goes out instead -- never a
set of buttons for a step that is no longer theirs.
"""
from flask import render_template

from app.core.approval.email_action.document_view import (
    build_document_view)
from app.core.approval.email_action.service import (
    ACTION_LABELS, EmailApprovalService)


def render_approval_email(instance, user) -> dict | None:
    """{subject, html, text, token_ids} for this approver, or None when
    no approval email applies (feature off, not pending, not eligible,
    document type not actionable). Caller commits after sending, or
    revokes token_ids if the send fails."""
    svc = EmailApprovalService()
    if not svc.enabled():
        return None
    view = build_document_view(instance)
    if view is None:
        return None
    issued = svc.issue(instance, user)
    if issued is None:
        return None
    raw = issued["raw"]
    actions = [
        {"code": "APPROVE", "label": ACTION_LABELS["APPROVE"],
         "url": svc.action_url(raw["APPROVE"]), "color": "#1e7e34"},
        {"code": "REJECT", "label": ACTION_LABELS["REJECT"],
         "url": svc.action_url(raw["REJECT"]), "color": "#c62828"},
        {"code": "RETURN", "label": ACTION_LABELS["RETURN"],
         "url": svc.action_url(raw["RETURN"]), "color": "#c77700"},
    ]
    context = {
        "doc": view,
        "recipient_name": user.full_name,
        "actions": actions,
        "ttl_hours": svc.ttl_hours(),
    }
    subject = f"[FMS] Approval needed: {view['document_number']}"
    try:
        html = render_template("email/approval_request.html", **context)
        text = render_template("email/approval_request.txt", **context)
    except Exception:
        # Links that never reach anyone must not stay live.
        svc.revoke_ids(issued["ids"], "SEND_FAILED")
        raise
    return {"subject": subject[:255], "html": html, "text": text,
            "token_ids": issued["ids"]}
