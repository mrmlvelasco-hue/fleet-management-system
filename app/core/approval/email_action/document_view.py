"""What an approver reads before deciding, for every approvable type.

ONE shape for every document type, built by ONE function, used by BOTH
the approval email and the secure confirmation page -- so what the
email promised and what the approver confirms can never disagree.

The generic part (type, number, status, requester, department, date
submitted, approval history, attachments) comes from the approval
engine's own records and is the same for every module. The type-
specific part reuses the label/value pairs already defined for the
mobile Approval Details card (app/modules/api/approvals.py REGISTRY),
and adds, per type, only what that card leaves out: the money figure,
the line-item table, and free-text remarks. A type registered in
REGISTRY but not in _EXTRAS below still renders fully -- it just has no
table -- so a new approvable module never produces a broken email.

Every value here is plain data. Escaping happens in exactly one place:
the autoescaping Jinja templates under app/templates/email/ (and React,
which escapes by default) -- never by hand-building HTML in Python.
"""
from decimal import Decimal, InvalidOperation

from app.extensions import db


def _money(value, currency="PHP"):
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    symbol = "₱" if (currency or "PHP").upper() == "PHP" else (
        f"{currency} ")
    return f"{symbol}{amount:,.2f}"


def _qty(value):
    if value is None:
        return ""
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    return f"{d:,.0f}" if d == d.to_integral() else f"{d:,.2f}"


def _date(value):
    if value is None:
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%d %b %Y")
    return str(value)


def _datetime(value):
    if value is None:
        return None
    if hasattr(value, "strftime"):
        # Stored as naive UTC; say so rather than let a Manila reader
        # take it for local time.
        return value.strftime("%d %b %Y %H:%M") + " UTC"
    return str(value)


def _name(obj, *attrs):
    for attr in attrs:
        value = getattr(obj, attr, None) if obj is not None else None
        if value:
            return value
    return None


def _user_name(user_id):
    if not user_id:
        return None
    from app.modules.user_management.models import User
    user = db.session.get(User, user_id)
    return user.full_name if user else None


# ---------------------------------------------------------------- extras
#
# Per type: (headline label, headline fn, extra fields fn, table fn,
# lists fn, remarks fn). Every fn takes the record and may return None.

def _mo_table(o):
    parts = list(getattr(o, "parts", None) or [])
    if not parts:
        return None
    rows = []
    for p in parts:
        unit = getattr(p, "estimated_unit_cost", None)
        total = getattr(p, "estimated_total", None)
        if total is None and unit is not None:
            total = Decimal(str(unit)) * Decimal(str(p.quantity or 0))
        rows.append([p.part_description, _qty(p.quantity),
                     p.uom or "", _money(unit) or "", _money(total) or ""])
    return {"title": "Parts and Labor",
            "columns": [{"label": "Item", "align": "left"},
                        {"label": "Qty", "align": "center"},
                        {"label": "UOM", "align": "center"},
                        {"label": "Unit Cost", "align": "right"},
                        {"label": "Estimated Amount", "align": "right"}],
            "rows": rows}


def _mo_lists(o):
    items = [
        (f"{i.activity_code} – " if getattr(i, "activity_code", None)
         else "") + (i.activity_description or "")
        for i in (getattr(o, "checklist_items", None) or [])]
    return [{"title": "Work Scope", "items": items}] if items else []


def _mo_fields(o):
    return [("Supplier", _name(getattr(o, "vendor", None), "name")),
            ("Assigned Mechanic", getattr(o, "assigned_mechanic", None))]


def _pr_table(p):
    lines = list(getattr(p, "lines", None) or [])
    if not lines:
        return None
    return {"title": "Item Summary",
            "columns": [{"label": "Item", "align": "left"},
                        {"label": "Qty", "align": "center"},
                        {"label": "Estimated Amount", "align": "right"}],
            "rows": [[ln.item_description, _qty(ln.quantity),
                      _money(ln.line_total) or ""] for ln in lines]}


def _pr_fields(p):
    return [("Purpose", getattr(p, "description", None)),
            ("Justification", getattr(p, "justification", None))]


def _inv_table(i):
    lines = list(getattr(i, "line_items", None) or [])
    if not lines:
        return None
    cur = getattr(i, "currency", "PHP")
    return {"title": "Invoice Lines",
            "columns": [{"label": "Item", "align": "left"},
                        {"label": "Qty", "align": "center"},
                        {"label": "Unit Cost", "align": "right"},
                        {"label": "Amount", "align": "right"}],
            "rows": [[ln.part_description, _qty(ln.quantity),
                      _money(ln.unit_cost, cur) or "",
                      _money(ln.total_amount, cur) or ""]
                     for ln in lines]}


def _inv_fields(i):
    cur = getattr(i, "currency", "PHP")
    return [("Parts Cost", _money(getattr(i, "total_parts_cost", None), cur)),
            ("Labor Cost", _money(getattr(i, "total_labor_cost", None), cur)),
            ("VAT", _money(getattr(i, "total_vat", None), cur)),
            ("Discount", _money(getattr(i, "total_discount", None), cur))]


def _asset_total(t):
    cost = getattr(t, "cost", None)
    labor = getattr(t, "labor_cost", None)
    if cost is None and labor is None:
        return None
    return Decimal(str(cost or 0)) + Decimal(str(labor or 0))


def _asset_lists(t):
    items = [s.activity_description
             for s in (getattr(t, "scope_items", None) or [])]
    return [{"title": "Work Scope", "items": items}] if items else []


def _asset_fields(t):
    return [("Supplier", _name(getattr(t, "vendor", None), "name")),
            ("Odometer", getattr(t, "odometer_at_service", None))]


_EXTRAS = {
    "maintenance_orders": {
        "headline": ("Estimated Cost",
                     lambda o: _money(getattr(o, "estimated_cost", None))),
        "fields": _mo_fields, "table": _mo_table, "lists": _mo_lists},
    "purchase_requests": {
        "headline": ("Estimated Total",
                     lambda p: _money(getattr(p, "amount", None))),
        "fields": _pr_fields, "table": _pr_table,
        # The mobile card's count; redundant beside the item table.
        "drop": {"Line Items"}},
    "maintenance_invoices": {
        "headline": ("Total Invoice Amount",
                     lambda i: _money(getattr(i, "total_invoice_amount",
                                              None),
                                      getattr(i, "currency", "PHP"))),
        "fields": _inv_fields, "table": _inv_table},
    "tire_transactions": {
        "headline": ("Total Cost", lambda t: _money(_asset_total(t))),
        "fields": _asset_fields, "lists": _asset_lists},
    "battery_transactions": {
        "headline": ("Total Cost", lambda t: _money(_asset_total(t))),
        "fields": _asset_fields, "lists": _asset_lists},
    "vehicle_registrations": {
        "headline": ("OR/CR Cost",
                     lambda r: _money(getattr(r, "or_cr_cost", None)))},
}

#: Free-text fields read as "Remarks", first non-empty wins.
_REMARK_ATTRS = ("remarks", "notes")


def _status_label(instance, record):
    if instance is not None and instance.status == "PENDING":
        return "Pending Approval"
    from app.core.approval.display_status import resolve_display_status
    return resolve_display_status(getattr(record, "status", None), instance)


def _level_label(instance):
    path = getattr(instance, "approval_path", None)
    if instance is None or path is None or not path.levels:
        return None
    total = max(lvl.level_number for lvl in path.levels)
    return f"Level {instance.current_level} of {total}"


def _date_submitted(instance):
    if instance is None:
        return None
    from app.core.approval.models import ApprovalAction
    first = (ApprovalAction.query
             .filter_by(instance_id=instance.id, action="SUBMIT")
             .order_by(ApprovalAction.id.asc()).first())
    return _date(first.acted_at if first else instance.created_at)


def _history(instance):
    from app.core.approval.engine import ApprovalEngine
    try:
        chain = ApprovalEngine().get_approval_chain(instance)
    except Exception:  # noqa: BLE001 -- history is informative only
        return []
    labels = {"APPROVED": "Approved", "REJECTED": "Disapproved",
              "RETURNED": "Returned", "CURRENT": "Awaiting decision",
              "WAITING": "Waiting"}
    return [{"level": c["level_number"],
             "approver": c["approver_label"],
             "status": labels.get(c["status"], c["status"].title()),
             "status_code": c["status"],
             "by": c.get("acted_by_name"),
             "at": _datetime(c.get("acted_at")),
             "remarks": c.get("remarks")} for c in chain]


def _attachments(reference_table, reference_id):
    try:
        from app.core.attachments.attachment_service import (
            AttachmentService)
        rows = AttachmentService().list_for(reference_table, reference_id)
    except Exception:  # noqa: BLE001
        return []
    # Names only. The files themselves are opened from the document's
    # FMS page, behind FMS sign-in and its permission checks -- never
    # through a link that works for whoever holds the email.
    return [a.original_filename for a in rows if a.original_filename]


def build_document_view(instance, *, include_internal=False) -> dict | None:
    """The approver-facing view of the document behind `instance`.

    Returns None when the document type is not one the approval registry
    can act on, or the record no longer exists.
    """
    from app.core.reference_resolver import get_view_url
    from app.modules.api.approvals import resolve_entry

    if instance is None:
        return None
    entry = resolve_entry(instance.reference_table)
    if entry is None:
        return None
    record = entry.model.query.filter_by(id=instance.reference_id).first()
    if record is None:
        return None

    extras = _EXTRAS.get(instance.reference_table, {})
    requester = getattr(record, "requester", None)
    requester_name = (_name(requester, "full_name")
                      or _user_name(getattr(record, "requested_by", None))
                      or _user_name(instance.submitted_by))
    department = (_name(getattr(record, "department", None), "name")
                  or _name(getattr(requester, "department", None), "name"))
    if department is None and getattr(instance, "submitted_by", None):
        from app.modules.user_management.models import User
        sub = db.session.get(User, instance.submitted_by)
        department = _name(getattr(sub, "department", None), "name")

    drop = extras.get("drop", set())
    fields = [f for f in entry.detail_fn(record) if f["label"] not in drop]
    seen = {f["label"] for f in fields}
    for label, value in (extras.get("fields", lambda r: [])(record) or []):
        if value in (None, "", []) or label in seen:
            continue
        fields.append({"label": label, "value": str(value)})
        seen.add(label)

    headline = None
    if "headline" in extras:
        label, fn = extras["headline"]
        value = fn(record)
        if value:
            headline = {"label": label, "value": value}

    remarks = None
    for attr in _REMARK_ATTRS:
        value = getattr(record, attr, None)
        if value:
            remarks = str(value)
            break

    doc_type = getattr(instance, "document_type", None)
    view = {
        "type_label": entry.label,
        "type_code": getattr(doc_type, "code", None),
        "document_number": getattr(record, "document_number", None)
                           or f"{entry.label} #{record.id}",
        "status_label": _status_label(instance, record),
        "level_label": _level_label(instance),
        "requested_by": requester_name,
        "department": department,
        "date_submitted": _date_submitted(instance),
        "headline": headline,
        "fields": fields,
        "table": (extras["table"](record) if "table" in extras else None),
        "lists": (extras["lists"](record) if "lists" in extras else []),
        "remarks": remarks,
        "attachments": _attachments(instance.reference_table,
                                    instance.reference_id),
        "history": _history(instance),
        "view_url": get_view_url(instance.reference_table,
                                 instance.reference_id),
    }
    if include_internal:
        view["permission"] = entry.permission
    return view
