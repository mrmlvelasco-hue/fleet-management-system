"""Object-level authorization for transaction documents (v316 audit, SEC-03).

THE GAP THIS CLOSES
-------------------
Every transaction LIST endpoint is org-scoped (BaseTransactionService.
list_filtered), but most DETAIL and ACTION endpoints were not:
`GET /trip-tickets/<id>` looked the row up by primary key and returned it
to anyone holding `tripticket.view`. A user restricted to one branch or
company could therefore read -- and, through PUT/submit/cancel/print, act
on -- any other company's document simply by changing the number in the
URL (OWASP API1:2023 Broken Object Level Authorization). Only ATD, the
checklists, handovers and a handful of MO routes checked visibility.

WHY ONE CENTRAL GUARD
---------------------
Roughly a hundred routes across nine modules were affected. Editing each
one is exactly how the gap appeared in the first place: a new route
forgets the check and nothing notices. The guard runs inside
api_auth_required -- after authentication and the permission check --
for any route whose URL is `/api/v1/<guarded-resource>/<int:...>/...`,
so a route added to a guarded resource later is covered automatically.

VISIBILITY RULE -- nothing new is invented here
-----------------------------------------------
* Transaction documents: BaseTransactionService.visible_by_id(), i.e.
  the SAME _visible_query() the list screen is built on. A user with no
  org-scope rows still sees everything (the existing rollout rule), so
  unscoped deployments behave exactly as before.
* Fuel: fuel_scope_ids(), the same rule the fuel list/export use.
* Approvers: someone with an approval task on the document (assigned to
  them or to one of their roles) or who has acted on it keeps access even
  if the document sits outside their org scope -- the approval inbox and
  approval card already show it to them, and blocking the detail page
  would break the workflow.

A document that is not visible answers 404, not 403, so sequential ids
cannot be used to learn which documents exist.
"""
from flask import jsonify, request

#: URL resource segment -> (service import path, class name).
_TRANSACTION_RESOURCES = {
    "maintenance-orders": (
        "app.modules.transactions.maintenance_order.service",
        "MaintenanceOrderService"),
    "purchase-requests": (
        "app.modules.transactions.purchase_request.service",
        "PurchaseRequestService"),
    "trip-tickets": (
        "app.modules.transactions.trip_ticket.service", "TripTicketService"),
    "vehicle-registrations": (
        "app.modules.transactions.vehicle_registration.service",
        "VehicleRegistrationService"),
    "vehicle-movements": (
        "app.modules.transactions.vehicle_movement.service",
        "VehicleMovementService"),
    "atd": ("app.modules.transactions.atd.service", "ATDService"),
    "tire-transactions": (
        "app.modules.transactions.tire_txn.service",
        "TireTransactionService"),
    "battery-transactions": (
        "app.modules.transactions.battery_txn.service",
        "BatteryTransactionService"),
    "invoices": (
        "app.modules.transactions.maintenance_invoice.service",
        "MaintenanceInvoiceService"),
}

_API_PREFIX = "/api/v1/"


def _guarded_target():
    """(resource, record_id) when the current route addresses one
    guarded document by id, else None."""
    rule = getattr(request, "url_rule", None)
    if rule is None or not rule.rule.startswith(_API_PREFIX):
        return None
    parts = rule.rule[len(_API_PREFIX):].split("/")
    if len(parts) < 2:
        return None
    resource, second = parts[0], parts[1]
    if resource not in _TRANSACTION_RESOURCES and resource != "fuel":
        return None
    if not (second.startswith("<int:") and second.endswith(">")):
        return None
    arg = second[len("<int:"):-1]
    record_id = (request.view_args or {}).get(arg)
    if record_id is None:
        return None
    return resource, record_id


def _service_for(resource):
    import importlib
    module_path, class_name = _TRANSACTION_RESOURCES[resource]
    return getattr(importlib.import_module(module_path), class_name)()


def _is_involved_approver(user, reference_table, record_id) -> bool:
    """An approver keeps access to a document they are (or were) asked to
    decide on, independent of org scope."""
    from app.extensions import db
    from app.core.approval.models import (
        ApprovalAction, ApprovalInstance, ApprovalTask)

    role_ids = [r.id for r in (user.roles or []) if r.is_active]
    task_q = ApprovalTask.query.filter(
        ApprovalTask.reference_table == reference_table,
        ApprovalTask.reference_id == record_id,
        db.or_(ApprovalTask.assigned_user_id == user.id,
               ApprovalTask.assigned_role_id.in_(role_ids)
               if role_ids else db.false()))
    if db.session.query(task_q.exists()).scalar():
        return True
    acted_q = (ApprovalAction.query
               .join(ApprovalInstance,
                     ApprovalInstance.id == ApprovalAction.instance_id)
               .filter(ApprovalInstance.reference_table == reference_table,
                       ApprovalInstance.reference_id == record_id,
                       ApprovalAction.acted_by == user.id))
    return bool(db.session.query(acted_q.exists()).scalar())


def _fuel_visible(user, record_id) -> bool:
    from app.extensions import db
    from app.modules.transactions.fuel.analytics import fuel_scope_ids
    from app.modules.transactions.fuel.models import FuelTransaction

    txn = db.session.get(FuelTransaction, record_id)
    if txn is None:
        # Let the route produce its own not-found answer.
        return True
    scope_ids = fuel_scope_ids(user, None)
    if scope_ids is None:
        return True
    vehicle = getattr(txn, "vehicle", None)
    if hasattr(scope_ids, "covers_vehicle"):
        # Branch OR the Company the scope reaches (2026-12-08).
        return scope_ids.covers_vehicle(vehicle)
    return vehicle is not None and vehicle.branch_id in scope_ids


def _unrestricted(user) -> bool:
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)
    scopes = UserOrgScopeService().list_for_user(user.id)
    return (not scopes) or any(sc.scope_type in ("GLOBAL", "COMPANY")
                               for sc in scopes)


def record_visible(resource, record_id, user) -> bool:
    """Whether `user` may address document `record_id` of `resource`.
    A record that does not exist is reported visible so the route's own
    404 (with its own wording) is what the caller sees."""
    if resource == "fuel":
        return _fuel_visible(user, record_id)
    if _unrestricted(user):
        # Fast path, no query: mirrors the two early returns at the top of
        # BaseTransactionService._apply_visibility_filter (no scope rows,
        # or a GLOBAL/COMPANY scope), which is every user on a deployment
        # that has not switched org-scoping on.
        return True
    svc = _service_for(resource)
    from app.extensions import db
    if db.session.get(svc.model, record_id) is None:
        return True
    if svc.visible_by_id(record_id, user) is not None:
        return True
    return _is_involved_approver(user, svc.reference_table, record_id)


def enforce_object_scope(user):
    """None when the request may proceed, else a 404 response tuple."""
    target = _guarded_target()
    if target is None:
        return None
    resource, record_id = target
    if record_visible(resource, record_id, user):
        return None
    return jsonify({"error": "not_found",
                    "message": "Record not found or not visible to this "
                               "account."}), 404


#: reference_table (as used by comments / approvals) -> URL resource.
_TABLE_TO_RESOURCE = {
    "maintenance_orders": "maintenance-orders",
    "purchase_requests": "purchase-requests",
    "trip_tickets": "trip-tickets",
    "vehicle_registrations": "vehicle-registrations",
    "vehicle_movements": "vehicle-movements",
    "authority_to_drives": "atd",
    "tire_transactions": "tire-transactions",
    "battery_transactions": "battery-transactions",
    "maintenance_invoices": "invoices",
    "fuel_transactions": "fuel",
}


def table_record_visible(reference_table, record_id, user) -> bool:
    """record_visible() keyed by table name, for the generic endpoints
    (comments, approval summary) that address a document as
    <reference_table>/<reference_id>. Unknown tables are NOT visible --
    fail closed."""
    if reference_table == "vehicle_checklists":
        from app.modules.transactions.vehicle_checklist.service import (
            VehicleChecklistService)
        return VehicleChecklistService().get_visible(record_id, user) \
            is not None
    resource = _TABLE_TO_RESOURCE.get(reference_table)
    if resource is None:
        return False
    return record_visible(resource, record_id, user)
