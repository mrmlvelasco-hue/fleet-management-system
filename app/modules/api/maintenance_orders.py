"""Maintenance Order API for React — list, detail, create, lifecycle, checklist, parts."""
from app.modules.master_data.vendor.summary import vendor_summary
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from flask import jsonify, request

from app.core.reporting.token_resolver import resolve_pm_tokens
from app.modules.api.approval_eligibility import can_act_on
from app.modules.api.auth import api_auth_required
from app.modules.api.routes import bp



def _bad(message, code=400):
    return jsonify({"error": "bad_request", "message": message}), code


def _submit_gate(api_user, oid):
    """Submit / Resubmit: the initiator's own order, or
    maintenanceorder.update (see document_edit.submit_gate)."""
    from app.modules.api.document_edit import submit_gate
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    return submit_gate(MaintenanceOrderService(), oid, api_user, _not_found)


def _not_found(label="Maintenance Order"):
    return jsonify({"error": "not_found", "message": f"{label} not found."}), 404


def _validation(message, field="_"):
    return jsonify({"error": "validation", "message": message,
                    "fields": {field: message}}), 400


def _conflict(message):
    return jsonify({"error": "conflict", "message": message}), 409


def _forbidden(message):
    return jsonify({"error": "forbidden", "message": message}), 403


def _edit_gate(api_user, oid):
    """Shared gate for every endpoint that edits an order's contents
    (scope lines, parts). Returns an error response, or None to proceed.

    These endpoints are decorated with maintenanceorder.view, not
    .update, so the initiator can edit their own order; can_edit() is
    the real check. A closed order is left for the service to refuse
    with its own 409 message -- the permission answer only means
    something while the order is open."""
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    svc = MaintenanceOrderService()
    order = svc.get_visible(oid, api_user)
    if order is None:
        return _not_found()
    if svc.editable_scope(order) == "FULL" and not svc.can_edit(
            order, api_user):
        return _forbidden(
            "Only the person who raised this order, or a user with the "
            "Maintenance Order Update permission, can edit it.")
    return None


def _equipment_json(o):
    from app.modules.transactions.maintenance_order.equipment import (
        EquipmentWorkService)
    svc = EquipmentWorkService()
    return {
        "equipment_kind": svc.kind_for_type(o.maintenance_type)
        if o.order_category != "OPERATIONAL" else None,
        "equipment_lines": [svc.line_json(l)
                            for l in (o.equipment_lines or [])],
    }


def _equipment_error(e):
    """400 naming the field AND the line, so the form can put the message
    under the exact input."""
    body = {"error": "validation", "message": str(e),
            "fields": {"equipment_lines": str(e)},
            "field": e.field, "line": e.line}
    return jsonify(body), 400


def _iso(d):
    if d is None:
        return None
    if hasattr(d, "isoformat"):
        return d.isoformat()
    return str(d)


def _dec(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _attachment_count(order_id):
    from app.core.models.attachment import Attachment
    return Attachment.query.filter_by(
        reference_table="maintenance_orders", reference_id=order_id).count()



def _display_status(order):
    """User-facing status combining physical + approval state.

    Delegates to the shared resolver (app/core/approval/display_status.py,
    2026-11-10) -- this was the one module that already had the
    combination right; the others are being brought up to match, not
    the other way round. Kept as a thin wrapper rather than inlined at
    every call site: my_vehicles.py imports this exact name directly.
    """
    from app.core.approval.display_status import resolve_display_status
    return resolve_display_status(
        order.status, getattr(order, "approval_instance", None))


def _approval_audit(order):
    inst = getattr(order, "approval_instance", None)
    if inst is None:
        return []
    from app.modules.user_management.models import User
    rows = []
    for a in inst.actions or []:
        from app.extensions import db as _db
        actor = _db.session.get(User, a.acted_by) if a.acted_by else None
        rows.append({
            "action": a.action,
            "level_number": a.level_number,
            "acted_by_name": actor.full_name if actor else None,
            "acted_at": a.acted_at.isoformat() if a.acted_at else None,
            "remarks": a.remarks,
        })
    return rows


def _match_attachment(rows, *tokens):
    want = [t.lower().replace(" ", "_") for t in tokens]
    for a in rows:
        if not getattr(a, "is_active", True):
            continue
        code = (a.document_type or "").lower().replace(" ", "_")
        name = (a.original_filename or a.filename or "").lower()
        blob = f"{code} {name}"
        if any(tok in blob for tok in want):
            if "front" in want and "back" in blob and "front" not in blob:
                continue
            if "back" in want and "front" in blob and "back" not in blob:
                continue
            return a.id
    return None


def _list_attachments(table, rid):
    from app.core.models.attachment import Attachment
    return (Attachment.query
            .filter_by(reference_table=table, reference_id=rid)
            .order_by(Attachment.id.desc())
            .all())


def _vam_print_extras(o):
    """Photos, registration numbers and endorsement block for VAM print."""
    extras = {
        "driver_photo_attachment_id": None,
        "driver_position": None,
        "driver_address": None,
        "driver_phone": None,
        "vehicle_cr_number": None,
        "registration_cr_number": None,
        "registration_or_number": None,
        "photo_front_id": None,
        "photo_back_id": None,
        "endorsed_by": None,
        "approved_by": None,
        "vehicle_brand_new": None,
    }
    drv = getattr(o, "driver", None)
    if drv is not None:
        extras["driver_photo_attachment_id"] = getattr(drv, "photo_attachment_id", None)
        extras["driver_position"] = (
            getattr(drv, "position", None) or getattr(drv, "job_title", None))
        extras["driver_address"] = getattr(drv, "complete_address", None)
        extras["driver_phone"] = getattr(drv, "phone", None)
        if not extras["driver_photo_attachment_id"]:
            datts = _list_attachments("drivers", drv.id)
            extras["driver_photo_attachment_id"] = (
                _match_attachment(datts, "photograph", "photo", "portrait", "id_pic")
                or next((a.id for a in datts
                         if getattr(a, "is_active", True)
                         and (a.mime_type or "").startswith("image/")), None)
            )
    veh = getattr(o, "vehicle", None)
    if veh is not None:
        extras["vehicle_cr_number"] = getattr(veh, "cr_number", None)
        odo = getattr(veh, "current_odometer", None)
        extras["vehicle_brand_new"] = "Yes" if odo is not None and odo < 500 else "No"
        vatts = _list_attachments("vehicles", veh.id)
        extras["photo_front_id"] = _match_attachment(
            vatts, "photo_front", "front", "vehicle photo — front")
        extras["photo_back_id"] = _match_attachment(
            vatts, "photo_back", "back", "vehicle photo — back")
        if not extras["photo_front_id"] or not extras["photo_back_id"]:
            images = [a for a in vatts
                      if getattr(a, "is_active", True)
                      and (a.mime_type or "").startswith("image/")]
            if not extras["photo_front_id"] and images:
                extras["photo_front_id"] = images[0].id
            if not extras["photo_back_id"] and len(images) > 1:
                extras["photo_back_id"] = images[1].id
        try:
            from app.modules.transactions.vehicle_registration.models import (
                VehicleRegistration)
            latest = (VehicleRegistration.query
                      .filter_by(vehicle_id=veh.id, status="COMPLETED")
                      .order_by(VehicleRegistration.expiry_date.desc())
                      .first())
            if latest:
                extras["registration_cr_number"] = getattr(latest, "cr_number", None)
                extras["registration_or_number"] = getattr(latest, "or_number", None)
        except Exception:
            pass
    from app.modules.user_management.models import User
    from app.extensions import db

    requester = getattr(o, "requester", None)
    if requester is None and getattr(o, "requested_by", None):
        requester = db.session.get(User, o.requested_by)
    if requester is not None:
        role = requester.roles[0].name if getattr(requester, "roles", None) else ""
        created = getattr(o, "created_at", None)
        extras["endorsed_by"] = {
            "name": requester.full_name or requester.username,
            "title": role or "Requestor",
            "date": (created.date().isoformat() if created and hasattr(created, "date")
                     else (str(created)[:10] if created else None)),
        }
    inst = getattr(o, "approval_instance", None)
    if inst is not None:
        from app.core.approval.models import ApprovalTask, ApprovalAction
        approver = None
        approved_on = None
        title = ""
        task = (ApprovalTask.query
                .filter_by(approval_instance_id=inst.id, status="COMPLETED")
                .order_by(ApprovalTask.level_number.desc())
                .first())
        if task and task.completed_by:
            approver = db.session.get(User, task.completed_by)
            approved_on = task.completed_at
        if approver is None:
            action = (ApprovalAction.query
                      .filter_by(instance_id=inst.id, action="APPROVE")
                      .order_by(ApprovalAction.level_number.desc(),
                                ApprovalAction.id.desc())
                      .first())
            if action and action.acted_by:
                approver = db.session.get(User, action.acted_by)
                approved_on = action.acted_at
        if approver is not None:
            title = approver.roles[0].name if getattr(approver, "roles", None) else ""
            extras["approved_by"] = {
                "name": approver.full_name or approver.username,
                "title": title or "Approver",
                "date": (approved_on.date().isoformat()
                         if approved_on and hasattr(approved_on, "date")
                         else (str(approved_on)[:10] if approved_on else None)),
            }
    return extras

def _order_json(o, *, detail=False):
    plate = None
    if o.vehicle:
        plate = o.vehicle.plate_number or o.vehicle.conduction_number
    data = {
        "id": o.id,
        "document_number": o.document_number,
        "status": o.status,
        "display_status": _display_status(o),
        "approval_status": (
            o.approval_instance.status if getattr(o, "approval_instance", None) else None),
        "order_category": o.order_category,
        "vehicle_id": o.vehicle_id,
        "plate_number": plate,
        "vehicle_label": (
            f"{o.vehicle.brand or ''} {o.vehicle.model or ''}".strip()
            if o.vehicle else None),
        "maintenance_type_id": o.maintenance_type_id,
        "maintenance_type": (
            o.maintenance_type.name if o.maintenance_type else None),
        # category code from the MaintenanceType master (e.g. "PM", "CM",
        # "NOR") -- used by the React detail header to label the panel
        # title and sub-header body line correctly without hardcoding
        # "Preventive Maintenance Service Plan" on every non-operational MO.
        "maintenance_type_category": (
            o.maintenance_type.category if o.maintenance_type else None),
        "transaction_type_id": o.transaction_type_id,
        "transaction_type": (
            o.transaction_type.name if o.transaction_type else None),
        "transaction_type_code": (
            o.transaction_type.code if o.transaction_type else None),
        "transaction_type_group": (
            o.transaction_type.group if o.transaction_type else None),
        "print_template": __import__(
            "app.modules.transactions.maintenance_order.service",
            fromlist=["resolve_print_template"]
        ).resolve_print_template(o.transaction_type),
        "print_label": __import__(
            "app.modules.transactions.maintenance_order.service",
            fromlist=["PRINT_TEMPLATE_LABELS", "resolve_print_template"]
        ).PRINT_TEMPLATE_LABELS.get(
            __import__(
                "app.modules.transactions.maintenance_order.service",
                fromlist=["resolve_print_template"]
            ).resolve_print_template(o.transaction_type),
            "Work Order"),
        "maintenance_class_label": getattr(o, "maintenance_class_label", None),
        "scheduled_date": _iso(o.scheduled_date),
        "completed_date": _iso(o.completed_date),
        "odometer_at_service": o.odometer_at_service,
        # Feeds the New Invoice Header's Vehicle summary card. Cheap
        # additions from relations the Vehicle model already has -- no
        # new query, no schema change. None rather than a fabricated
        # placeholder: a vehicle with no branch or driver assigned
        # should say so, not show a made-up default.
        "vehicle_branch": (o.vehicle.branch.name
                           if o.vehicle and o.vehicle.branch else None),
        # Mirrors vehicles.py's own serialiser exactly (own company_id
        # only, no branch fallback) so this cannot disagree with how
        # the Vehicle detail screen shows the same vehicle's Company.
        "vehicle_company": (o.vehicle.company.short_name
                            if o.vehicle and o.vehicle.company else None),
        "vehicle_assigned_driver": (
            o.vehicle.assigned_driver.full_name
            if o.vehicle and o.vehicle.assigned_driver else None),
        "driver": (o.driver.full_name if getattr(o, "driver", None) else None),
        "assignment_classification": o.assignment_classification,
        "vehicle_current_odometer": (
            o.vehicle.current_odometer if o.vehicle else None),
        # PR / Invoice column. purchase_request_id already exists on
        # the model; invoices are already linked via backref. None
        # rather than a placeholder string -- most orders never
        # generate either, and deciding what "none" looks like (an em
        # dash, blank, etc.) is a presentation choice for the client,
        # not something the API should bake in.
        "pr_id": o.purchase_request_id,
        "pr_document_number": (
            o.purchase_request.document_number
            if getattr(o, "purchase_request", None) else None),
        "invoice_document_number": (
            sorted(o.invoices, key=lambda i: i.id)[-1].document_number
            if getattr(o, "invoices", None) else None),
        # Docs column. Attachment is the same generic reference-table /
        # reference-id model used everywhere else; no new mechanism.
        # Zero is the honest count when there are none -- a missing key
        # would make the client guess whether zero or "not loaded" is
        # meant.
        "attachment_count": _attachment_count(o.id),
        "requested_by": o.requester.username if o.requester else None,
        "estimated_cost": _dec(o.estimated_cost),
        "actual_cost": _dec(o.actual_cost),
        "assigned_mechanic": o.assigned_mechanic,
        "vendor_id": o.vendor_id,
        "vendor": o.vendor.name if getattr(o, "vendor", None) else None,
        "description": o.description,
        "created_at": _iso(getattr(o, "created_at", None)),
    }
    if detail:
        data.update({
            "scope_template_id": o.scope_template_id,
            # Vendor Information Summary (B23). Embedded rather than
            # fetched: approvers open the MO, not the vendor master, and
            # most lack vendor.view. A since-deactivated vendor still
            # shows (is_active False) -- the order's history must say
            # who did the work. Same builder as the New MO form's
            # /reference/vendors/<id>/summary, so both screens agree.
            "vendor_summary": vendor_summary(
                getattr(o, "vendor", None), o.vehicle),
            "pm_schedule_id": o.pm_schedule_id,
            "driver_id": o.driver_id,
            "driver": (
                o.driver.full_name if getattr(o, "driver", None) else None),
            "destination_branch_id": o.destination_branch_id,
            "origin_branch_id": o.origin_branch_id,
            "assignment_classification": o.assignment_classification,
            "driver_employee_number": (
                o.driver.employee_number if getattr(o, "driver", None) else None),
            "destination_branch": (
                o.destination_branch.name
                if getattr(o, "destination_branch", None) else None),
            "origin_branch": (
                o.origin_branch.name if getattr(o, "origin_branch", None)
                else (o.vehicle.branch.name
                      if o.vehicle and getattr(o.vehicle, "branch", None)
                      else None)),
            "vehicle_year": getattr(o.vehicle, "year", None) if o.vehicle else None,
            "vehicle_engine_number": (
                getattr(o.vehicle, "engine_number", None) if o.vehicle else None),
            "vehicle_chassis_number": (
                getattr(o.vehicle, "chassis_number", None) if o.vehicle else None),
            "vehicle_color": getattr(o.vehicle, "color", None) if o.vehicle else None,
            "vehicle_body_type": (getattr(o.vehicle, "vehicle_body_type", None)
                                  if o.vehicle else None),
            "vehicle_fuel_type": (getattr(o.vehicle, "fuel_type", None)
                                  if o.vehicle else None),
            "vehicle_department": (o.vehicle.department.name
                                   if o.vehicle and o.vehicle.department else None),
            "requester_name": (
                (o.requester.full_name or o.requester.username)
                if o.requester else None),
            "vehicle_far_number": (
                getattr(o.vehicle, "far_number", None) if o.vehicle else None),
            "vehicle_odometer": (
                getattr(o.vehicle, "current_odometer", None) if o.vehicle else None),
            "assignee_name": (
                o.driver.full_name if getattr(o, "driver", None)
                else (o.vehicle.assigned_driver.full_name
                      if o.vehicle and getattr(o.vehicle, "assigned_driver", None)
                      else None)),
            "disposal_value": _dec(o.disposal_value),
            "disposal_recipient": o.disposal_recipient,
            "disposal_reference_number": o.disposal_reference_number,
            "transfer_reference_number": o.transfer_reference_number,
            # Print-only, read-only. Flask's MO print resolves the pm2..pm9
            # tokens in both of these against the order's vehicle; the
            # React print only had the checklist resolved, so a literal
            # "pm2 pm3 with Plate no. pm4" could reach paper. `description`
            # above stays exactly as stored -- the edit form round-trips
            # it, and rewriting saved text on a read is not this
            # endpoint's job.
            #
            # maintenance_type_id is passed so pm8/pm9 ("last work order")
            # are scoped to THIS maintenance type, as the checklist lines
            # already do -- an unrelated completed order (a relocation, a
            # tire job) must never be printed as the PM reference order.
            "description_resolved": (
                resolve_pm_tokens(
                    o.description, vehicle=o.vehicle,
                    maintenance_type_id=o.maintenance_type_id)
                if o.description else o.description),
            "pm_work_description": (
                resolve_pm_tokens(
                    o.pm_schedule.work_description_template,
                    vehicle=o.vehicle,
                    maintenance_type_id=o.maintenance_type_id)
                if o.pm_schedule is not None
                and o.pm_schedule.work_description_template else None),
            "checklist_items": [
                {
                    "id": i.id,
                    "activity_code": i.activity_code,
                    "activity_description": (
                        resolve_pm_tokens(
                            i.activity_description,
                            vehicle=o.vehicle,
                            maintenance_type_id=o.maintenance_type_id)
                        if i.activity_description else i.activity_description),
                    "is_done": bool(i.is_done),
                    "sort_order": i.sort_order,
                    "done_at": _iso(i.done_at),
                    # TEMPLATE | MANUAL -- lets the Scope of Work editor
                    # mark lines that came from the template.
                    "origin": getattr(i, "origin", None) or "TEMPLATE",
                }
                for i in (o.checklist_items or [])
            ],
            "parts": [
                {
                    "id": p.id,
                    "part_number": p.part_number,
                    "part_description": p.part_description,
                    "specification": p.specification,
                    "uom": p.uom,
                    "quantity": _dec(p.quantity),
                    "estimated_unit_cost": _dec(p.estimated_unit_cost),
                    "estimated_total": _dec(p.estimated_total),
                    "remarks": p.remarks,
                }
                for p in (getattr(o, "parts", None) or [])
            ],
            # Tire & Battery Work (2026-10-15). equipment_kind says
            # whether the form shows the section (TIRE / BATTERY / None).
            **_equipment_json(o),
            # Vehicle Master Data Update Mapping (2026-11-02). Both the
            # config (what field, if any, this order's Transaction Type
            # maps to -- drives whether the form shows the panel at all
            # and its From/label) and the order's own proposed/applied
            # rows (drives the Details page status panel).
            "vehicle_mapping": _order_vehicle_mapping_json(o),
            "vehicle_changes": _vehicle_changes_json(o),
            "editable": None,  # filled by caller with service
        })
    return data


def _order_vehicle_mapping_json(o):
    """The active mapping, if any, for this order's Transaction Type --
    None for the overwhelming majority of orders whose type was never
    configured for this feature."""
    if not o.transaction_type_id:
        return None
    from app.modules.transactions.maintenance_order.service import (
        TransactionTypeService)
    mapping = TransactionTypeService().get_vehicle_mapping(
        o.transaction_type_id)
    if mapping is None:
        return None
    return {
        "target_field": mapping.target_field,
        "display_label": mapping.display_label,
        "input_type": mapping.input_type,
        "select_source": mapping.select_source,
        "is_required": bool(mapping.is_required),
        "validation_rule": mapping.validation_rule,
        # The vehicle's CURRENT value -- the "From" shown on a fresh
        # create/edit form, before any change row exists yet.
        "current_value": (getattr(o.vehicle, mapping.target_field, None)
                          if o.vehicle else None),
    }


def _vehicle_changes_json(o):
    rows = sorted(getattr(o, "vehicle_changes", None) or [],
                 key=lambda c: c.id)
    usernames = {}
    applied_by_ids = {c.applied_by for c in rows if c.applied_by}
    if applied_by_ids:
        from app.extensions import db
        from app.modules.user_management.models import User
        usernames = {u.id: u.username for u in
                    User.query.filter(User.id.in_(applied_by_ids)).all()}
    return [
        {
            "id": c.id,
            "target_field": c.target_field,
            "display_label": c.display_label,
            "old_value": c.old_value,
            "new_value": c.new_value,
            "status": c.status,
            "applied_by": usernames.get(c.applied_by),
            "applied_at": _iso(c.applied_at),
        }
        for c in rows
    ]


@bp.route("/maintenance-orders", methods=["GET"])
@api_auth_required("maintenanceorder.view")
def list_maintenance_orders_v2(api_user):

    def _inbox_keep(o, inbox):
        if not inbox:
            return True
        inst = getattr(o, "approval_instance", None)
        appr = inst.status if inst is not None else None
        uid = getattr(api_user, "id", None)
        if inbox in ("mine", "my-requests"):
            return getattr(o, "requested_by", None) == uid
        if inbox in ("returned", "returned-requests"):
            return appr == "RETURNED" and getattr(o, "requested_by", None) == uid
        if inbox in ("awaiting-action", "awaiting"):
            return appr == "RETURNED" and getattr(o, "requested_by", None) == uid
        if inbox in ("awaiting-approval",):
            return appr == "PENDING"
        return True

    """Paginated list. Replaces the thin results shape used by the dashboard
    widget with a full list payload for the React screen."""
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)

    try:
        page = int(request.args.get("page", 1))
        page_size = int(request.args.get("page_size", 25))
    except (TypeError, ValueError):
        return _bad("page and page_size must be integers.")
    page = max(1, page)
    page_size = max(1, min(page_size, 100))

    q = (request.args.get("q") or "").strip().lower()
    status = (request.args.get("status") or "").strip().upper() or None
    cls = (request.args.get("maintenance_class") or "").strip().upper() or None
    inbox = (request.args.get("inbox") or "").strip().lower() or None

    svc = MaintenanceOrderService()
    extra = []
    if cls:
        extra.append(svc.maintenance_class_clause(cls))

    # Prefer list_filtered when available
    if hasattr(svc, "list_filtered"):
        from app.modules.api.coercion import company_arg
        _company_id, _cerr = company_arg()
        if _cerr:
            return _cerr
        rows, pagination = svc.list_filtered(
            user=api_user, page=page, per_page=page_size,
            search=q or None, status=status,
            company_id=_company_id,
            extra_filters=extra or None)
        total = pagination.total
        items = [_order_json(o) for o in rows]
        return jsonify({
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, pagination.pages or 1),
            "count": total,
            "results": items,
        })

    orders = svc.list(user=api_user)
    if status:
        orders = [o for o in orders if o.status == status]
    if inbox:
        orders = [o for o in orders if _inbox_keep(o, inbox)]
    if q:
        def _blob(o):
            return " ".join(filter(None, [
                o.document_number,
                o.vehicle.plate_number if o.vehicle else None,
                o.vehicle.conduction_number if o.vehicle else None,
                o.maintenance_type.name if o.maintenance_type else None,
                o.transaction_type.name if o.transaction_type else None,
                o.status,
            ])).lower()
        orders = [o for o in orders if q in _blob(o)]
    if cls:
        # already filtered via clause if list_filtered; here filter property
        orders = [
            o for o in orders
            if (getattr(o, "maintenance_class", None) or "").upper() == cls
        ]
    total = len(orders)
    start = (page - 1) * page_size
    slice_ = orders[start:start + page_size]
    return jsonify({
        "items": [_order_json(o) for o in slice_],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
        # backward-compatible keys for older callers
        "count": total,
        "results": [_order_json(o) for o in slice_],
    })


@bp.route("/maintenance-orders/<int:oid>", methods=["GET"])
@api_auth_required("maintenanceorder.view")
def get_maintenance_order(api_user, oid):
    from app.modules.transactions.maintenance_order.models import MaintenanceOrder
    from app.core.reporting.token_resolver import resolve_pm_tokens
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    from app.extensions import db
    from sqlalchemy.orm import joinedload, selectinload

    o = (db.session.query(MaintenanceOrder)
         .options(
             joinedload(MaintenanceOrder.vehicle),
             joinedload(MaintenanceOrder.maintenance_type),
             joinedload(MaintenanceOrder.transaction_type),
             joinedload(MaintenanceOrder.vendor),
             joinedload(MaintenanceOrder.driver),
             joinedload(MaintenanceOrder.requester),
             joinedload(MaintenanceOrder.origin_branch),
             joinedload(MaintenanceOrder.destination_branch),
             selectinload(MaintenanceOrder.checklist_items),
             selectinload(MaintenanceOrder.parts),
         )
         .filter_by(id=oid)
         .first())
    if o is None:
        return _not_found()
    data = _order_json(o, detail=True)
    data.update(_vam_print_extras(o))
    # Letterhead for the print view -- from System Administration's
    # Company Profile, matching every one of Flask's print templates.
    from app.modules.api.company_letterhead import company_letterhead
    data["company"] = company_letterhead()
    data["editable"] = MaintenanceOrderService().editable_scope(o)
    data["can_edit"] = MaintenanceOrderService().can_edit(o, api_user)
    data["changes_since_submission"] = (
        MaintenanceOrderService().changes_since_submission(o))
    data["approval_audit"] = _approval_audit(o)
    data["oath_body"] = _oath_body_for(o)
    _attach_approval_chain(data, o, api_user)
    return jsonify(data)


@bp.route("/maintenance-orders/print-preview", methods=["POST"])
@api_auth_required("maintenanceorder.create")
def preview_maintenance_order_print(api_user):
    """Print payload for an order that has not been saved yet.

    Feeds the New Maintenance Order form's live print preview (the
    Vehicle Assignment Memo and the other operational prints). It goes
    through exactly the serialisers the saved order's detail and print
    use -- _order_json, _vam_print_extras, company_letterhead and
    _oath_body_for -- so the preview cannot show "COMPANY NAME" and
    dashes for an engine number the printed memo then shows.

    Read-only by construction: the order is a transient object that is
    never added to the session, built inside no_autoflush, expunged if
    anything pulled it in, and the session is rolled back before
    returning. No row is written and no document number is consumed.
    """
    from datetime import date as _date
    from app.extensions import db
    from app.modules.master_data.driver.models import Driver
    from app.modules.master_data.vehicle.models import Vehicle
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder, TransactionType)
    from app.modules.api.company_letterhead import company_letterhead

    body = request.get_json(silent=True) or {}

    def _int(key):
        try:
            v = body.get(key)
            return int(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    vehicle = db.session.get(Vehicle, _int("vehicle_id")) if _int("vehicle_id") else None
    if vehicle is None:
        return _not_found("Vehicle")
    driver = db.session.get(Driver, _int("driver_id")) if _int("driver_id") else None
    ttype = (db.session.get(TransactionType, _int("transaction_type_id"))
             if _int("transaction_type_id") else None)
    try:
        sched = _date.fromisoformat(str(body.get("scheduled_date"))[:10])
    except (TypeError, ValueError):
        sched = None

    with db.session.no_autoflush:
        o = MaintenanceOrder()
        o.order_category = body.get("order_category") or "OPERATIONAL"
        o.status = "DRAFT"
        o.vehicle_id = vehicle.id
        o.vehicle = vehicle
        o.driver_id = driver.id if driver else None
        o.driver = driver
        o.transaction_type_id = ttype.id if ttype else None
        o.transaction_type = ttype
        o.assignment_classification = body.get("assignment_classification") or None
        o.description = body.get("description") or None
        o.scheduled_date = sched
        o.odometer_at_service = _int("odometer_at_service")
        o.requested_by = getattr(api_user, "id", None)
        o.requester = api_user if hasattr(api_user, "full_name") else None
        try:
            data = _order_json(o, detail=True)
            data.update(_vam_print_extras(o))
            data["company"] = company_letterhead()
            data["oath_body"] = _oath_body_for(o)
            data["approval_chain"] = []
        finally:
            if o in db.session:
                db.session.expunge(o)
            db.session.rollback()
    return jsonify(data)


@bp.route("/maintenance-orders", methods=["POST"])
@api_auth_required("maintenanceorder.create")
def create_maintenance_order(api_user):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderCategoryError,
        InvalidOrderStateError, ScopeValidationError,
        InvalidFieldMappingError)
    from app.modules.transactions.maintenance_order.equipment import (
        EquipmentWorkError)

    p = request.get_json(silent=True) or {}
    try:
        vehicle_id = int(p["vehicle_id"])
    except (KeyError, TypeError, ValueError):
        return _validation("vehicle_id is required.", "vehicle_id")
    # Odometer at Service is required on every MO creation (Michael,
    # 2026-11-02: "the Odo meter should be required field you cannot
    # proceed") -- 0 is a real reading (a brand-new vehicle), so this
    # checks that a NUMBER was supplied, not that the value is truthy.
    # Enforced here rather than inside MaintenanceOrderService.create()
    # so the PM auto-generation Celery task and the checklist-triggered
    # corrective-MO path (both call the service directly, never this
    # route, and always pass a real int already) are untouched.
    try:
        odometer_at_service = int(p["odometer_at_service"])
    except (KeyError, TypeError, ValueError):
        return _validation("Odometer at Service is required.",
                           "odometer_at_service")
    sched = p.get("scheduled_date")
    if not sched:
        # Operational Assignment hides the date on the form but the
        # column is NOT NULL. Default to today (Flask uses the same
        # date as the VAM "Date" line).
        from datetime import date as _date
        sched = _date.today().isoformat()
    try:
        scheduled_date = date.fromisoformat(str(sched)[:10])
    except ValueError:
        return _validation("scheduled_date must be YYYY-MM-DD.", "scheduled_date")

    def _int(key):
        v = p.get(key)
        if v in (None, ""):
            return None
        return int(v)

    def _cost(key):
        v = p.get(key)
        if v in (None, ""):
            return None
        try:
            # Accept normal user-entered currency formats such as
            # "15000", "15,000", "15,000.00", and "15000.00".
            # The React form may send a formatted amount with commas.
            text = str(v).strip().replace(",", "")
        except (TypeError, ValueError):
            return None
        if not text:
            return None
        try:
            return Decimal(text)
        except (InvalidOperation, ValueError, TypeError):
            return None

    try:
        order = MaintenanceOrderService().create(
            vehicle_id=vehicle_id,
            scheduled_date=scheduled_date,
            user=api_user,
            order_category=(p.get("order_category") or "MAINTENANCE"),
            maintenance_type_id=_int("maintenance_type_id"),
            transaction_type_id=_int("transaction_type_id"),
            scope_template_id=_int("scope_template_id"),
            pm_schedule_id=_int("pm_schedule_id"),
            description=p.get("description") or None,
            odometer_at_service=odometer_at_service,
            assigned_mechanic=p.get("assigned_mechanic") or None,
            vendor_id=_int("vendor_id"),
            estimated_cost=_cost("estimated_cost"),
            driver_id=_int("driver_id"),
            destination_branch_id=_int("destination_branch_id"),
            disposal_value=_cost("disposal_value"),
            disposal_recipient=p.get("disposal_recipient") or None,
            assignment_classification=p.get("assignment_classification") or None,
            # Scope of Work lines. Absent key -> None -> the template is
            # copied as before; present (even []) -> these lines ARE the
            # order's scope. Any order category.
            scope_items=p.get("scope_items") if "scope_items" in p else None,
            equipment_lines=p.get("equipment_lines") or None,
            # Vehicle Master Data Update Mapping (2026-11-02). Absent key
            # -> None -> nothing recorded, exactly as before this
            # feature existed; present (even []) -> these are the
            # order's proposed changes.
            vehicle_changes=(p.get("vehicle_changes")
                             if "vehicle_changes" in p else None),
        )
    except EquipmentWorkError as e:
        return _equipment_error(e)
    except ScopeValidationError as e:
        return _validation(str(e), "scope_items")
    except InvalidFieldMappingError as e:
        return _validation(str(e), "vehicle_changes")
    except InvalidOrderCategoryError as e:
        return _validation(str(e), "order_category")
    except InvalidOrderStateError as e:
        return _conflict(str(e))
    except Exception as e:
        return _validation(str(e))

    return jsonify(_order_json(order, detail=True)), 201


@bp.route("/maintenance-orders/<int:oid>", methods=["PUT", "PATCH"])
# view, not update: the initiator may edit their OWN order without
# holding maintenanceorder.update. The real gate is
# MaintenanceOrderService.can_edit(), enforced inside update() --
# initiator, or update permission, and only while the order is open.
@api_auth_required("maintenanceorder.view")
def update_maintenance_order(api_user, oid):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderStateError,
        InvalidOrderCategoryError, OrderEditForbiddenError, OrderFieldError)
    if MaintenanceOrderService().get_visible(oid, api_user) is None:
        return _not_found()
    # Coerced by the shared edit-policy helper from the service's own
    # EDIT_FIELDS, so the API list can never drift from what update()
    # accepts -- the drift that silently dropped destination_branch_id.
    from app.modules.api.document_edit import (
        EditPayloadError, coerce_edit_fields)
    try:
        fields = coerce_edit_fields(request.get_json(silent=True) or {},
                                    MaintenanceOrderService.EDIT_FIELDS)
    except EditPayloadError as e:
        return _validation(str(e), e.field)

    svc = MaintenanceOrderService()
    try:
        order = svc.update(oid, user=api_user, **fields)
    except OrderEditForbiddenError as e:
        return _forbidden(str(e))
    except OrderFieldError as e:
        return _validation(str(e), e.field)
    except InvalidOrderCategoryError as e:
        return _validation(str(e))
    except InvalidOrderStateError as e:
        return _conflict(str(e))
    if order is None:
        return _not_found()
    data = _order_json(order, detail=True)
    data["editable"] = svc.editable_scope(order)
    data["can_edit"] = svc.can_edit(order, api_user)
    return jsonify(data)


@bp.route("/maintenance-orders/<int:oid>/save-as-template", methods=["POST"])
@api_auth_required("pmscopetemplate.create")
def save_mo_scope_as_template(api_user, oid):
    """Promote this order's Scope of Work to a new PM Scope Template.

    Body: {"name": str, "description"?: str}
    Returns 201 with the new template JSON.
    Requires pmscopetemplate.create (same as creating a template directly).
    Only works for MAINTENANCE-category orders; 400 for Operational.
    """
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderCategoryError,
        InvalidOrderStateError, ScopeValidationError)
    from app.modules.api.pm_config import _scope_json
    p = request.get_json(silent=True) or {}
    name = (p.get("name") or "").strip()
    if not name:
        return _validation("name is required.", "name")
    try:
        tmpl = MaintenanceOrderService().save_scope_as_template(
            oid, name=name, description=p.get("description") or None)
    except (InvalidOrderCategoryError, ScopeValidationError) as e:
        return _validation(str(e), "name")
    except InvalidOrderStateError as e:
        if "not found" in str(e).lower():
            return _not_found()
        return _validation(str(e), "items")
    return jsonify(_scope_json(tmpl, detail=True)), 201


@bp.route("/maintenance-orders/<int:oid>/scope", methods=["PUT"])
@api_auth_required("maintenanceorder.view")  # real gate: _edit_gate
def replace_maintenance_order_scope(api_user, oid):
    """Replace the order's Scope of Work lines.

    Body: {"items": [{"id"?: int, "activity_code"?: str,
                      "activity_description": str}, ...]} -- the full,
    ordered list; lines left out are removed. Allowed only while the
    order is open (editable_scope FULL): 409 otherwise. Who: the
    order's initiator or a maintenanceorder.update holder (_edit_gate).
    """
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderStateError,
        ScopeValidationError)
    denied = _edit_gate(api_user, oid)
    if denied:
        return denied
    p = request.get_json(silent=True) or {}
    items = p.get("items")
    if items is None:
        return _validation("items is required.", "scope_items")
    svc = MaintenanceOrderService()
    try:
        order = svc.replace_scope(oid, items, user=api_user)
    except ScopeValidationError as e:
        return _validation(str(e), "scope_items")
    except InvalidOrderStateError as e:
        if "not found" in str(e).lower():
            return _not_found()
        return _conflict(str(e))
    data = _order_json(order, detail=True)
    data["editable"] = svc.editable_scope(order)
    return jsonify(data)


@bp.route("/maintenance-orders/<int:oid>/vehicle-changes", methods=["PUT"])
@api_auth_required("maintenanceorder.view")  # real gate: _edit_gate
def replace_maintenance_order_vehicle_changes(api_user, oid):
    """Replace the order's proposed Vehicle Master Data changes.

    Body: {"items": [{"target_field": str, "new_value": str}, ...]} --
    the full list; a field left out is dropped as PENDING. Allowed only
    while the order is open (editable_scope FULL), same as /scope.
    Vehicle Master Data itself is never touched here -- only on
    completion (see /complete).
    """
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderStateError,
        InvalidFieldMappingError)
    denied = _edit_gate(api_user, oid)
    if denied:
        return denied
    p = request.get_json(silent=True) or {}
    items = p.get("items")
    if items is None:
        return _validation("items is required.", "vehicle_changes")
    svc = MaintenanceOrderService()
    try:
        order = svc.replace_vehicle_changes(oid, items, user=api_user)
    except InvalidFieldMappingError as e:
        return _validation(str(e), "vehicle_changes")
    except InvalidOrderStateError as e:
        if "not found" in str(e).lower():
            return _not_found()
        return _conflict(str(e))
    data = _order_json(order, detail=True)
    data["editable"] = svc.editable_scope(order)
    return jsonify(data)


@bp.route("/maintenance-orders/<int:oid>/submit", methods=["POST"])
# Flask gates submit on maintenanceorder.update, not a
# ".submit" action -- no such action is ever registered
# (routes.py registers view/create/update/delete/print only),
# so the invented code could not be granted by ANY seed and
# the endpoint was permanently unusable for every user.
@api_auth_required("maintenanceorder.view")  # real gate: submit_gate (own, or .update)
def submit_maintenance_order(api_user, oid):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    gate = _submit_gate(api_user, oid)
    if gate:
        return gate
    try:
        MaintenanceOrderService().submit(oid, api_user)
    except Exception as e:
        return _conflict(str(e))
    return jsonify({"ok": True})


@bp.route("/maintenance-orders/<int:oid>/start-work", methods=["POST"])
@api_auth_required("maintenanceorder.update")
def start_work_maintenance_order(api_user, oid):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderStateError)
    try:
        MaintenanceOrderService().start_work(oid)
    except InvalidOrderStateError as e:
        return _conflict(str(e))
    return jsonify({"ok": True})


@bp.route("/maintenance-orders/<int:oid>/complete", methods=["POST"])
@api_auth_required("maintenanceorder.update")
def complete_maintenance_order(api_user, oid):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, IncompleteChecklistError,
        InvalidOrderStateError, VehicleMasterDataConflictError,
        InvalidFieldMappingError)
    p = request.get_json(silent=True) or {}
    completed_date = p.get("completed_date") or date.today().isoformat()
    try:
        cd = date.fromisoformat(str(completed_date)[:10])
    except ValueError:
        return _validation("completed_date must be YYYY-MM-DD.", "completed_date")
    actual_cost = p.get("actual_cost")
    try:
        MaintenanceOrderService().complete(oid, actual_cost, cd,
                                           user=api_user)
    except IncompleteChecklistError as e:
        return _conflict(str(e))
    # Vehicle Master Data Update Mapping (2026-11-02): a stale value or
    # a since-removed whitelist entry blocks completion outright -- see
    # MaintenanceOrderService._apply_pending_vehicle_changes.
    except VehicleMasterDataConflictError as e:
        return _conflict(str(e))
    except InvalidFieldMappingError as e:
        return _conflict(str(e))
    except InvalidOrderStateError as e:
        return _conflict(str(e))
    except Exception as e:
        return _conflict(str(e))
    return jsonify({"ok": True})


@bp.route("/maintenance-orders/<int:oid>/cancel", methods=["POST"])
@api_auth_required("maintenanceorder.update")
def cancel_maintenance_order(api_user, oid):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    p = request.get_json(silent=True) or {}
    try:
        MaintenanceOrderService().cancel(oid, api_user, remarks=p.get("remarks"))
    except Exception as e:
        return _conflict(str(e))
    return jsonify({"ok": True})


@bp.route("/maintenance-orders/<int:oid>/checklist/<int:item_id>", methods=["POST"])
@api_auth_required("maintenanceorder.update")
def toggle_checklist_item(api_user, oid, item_id):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderStateError)
    p = request.get_json(silent=True) or {}
    done = bool(p.get("done", True))
    try:
        MaintenanceOrderService().toggle_checklist_item(item_id, done, api_user)
    except InvalidOrderStateError as e:
        return _conflict(str(e))
    return jsonify({"ok": True})


@bp.route("/maintenance-orders/<int:oid>/checklist/mark-all", methods=["POST"])
@api_auth_required("maintenanceorder.update")
def mark_all_checklist(api_user, oid):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderStateError)
    p = request.get_json(silent=True) or {}
    done = bool(p.get("done", True))
    try:
        MaintenanceOrderService().mark_all_checklist_items(oid, done, api_user)
    except InvalidOrderStateError as e:
        return _conflict(str(e))
    return jsonify({"ok": True})


@bp.route("/maintenance-orders/<int:oid>/parts", methods=["POST"])
@api_auth_required("maintenanceorder.view")  # real gate: _edit_gate
def add_mo_part(api_user, oid):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderStateError)
    denied = _edit_gate(api_user, oid)
    if denied:
        return denied
    p = request.get_json(silent=True) or {}
    desc = (p.get("part_description") or "").strip()
    if not desc:
        return _validation("part_description is required.", "part_description")
    try:
        part = MaintenanceOrderService().add_part(
            oid,
            part_description=desc,
            quantity=p.get("quantity", 1),
            estimated_unit_cost=p.get("estimated_unit_cost", 0),
            part_number=p.get("part_number"),
            specification=p.get("specification"),
            uom=p.get("uom"),
            remarks=p.get("remarks"),
        )
    except InvalidOrderStateError as e:
        return _conflict(str(e))
    except TypeError:
        # older signature without optional kwargs
        try:
            part = MaintenanceOrderService().add_part(
                oid,
                part_description=desc,
                quantity=p.get("quantity", 1),
                estimated_unit_cost=p.get("estimated_unit_cost", 0),
            )
        except Exception as e:
            return _conflict(str(e))
    return jsonify({"id": part.id if part else None, "ok": True}), 201


@bp.route("/maintenance-orders/<int:oid>/parts/<int:part_id>", methods=["DELETE"])
@api_auth_required("maintenanceorder.view")  # real gate: _edit_gate
def remove_mo_part(api_user, oid, part_id):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService, InvalidOrderStateError)
    from app.extensions import db
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrderPart)
    denied = _edit_gate(api_user, oid)
    if denied:
        return denied
    # The gate was checked against the order in the URL, so the part
    # must belong to THAT order; otherwise edit rights on one order
    # would reach the parts of any other.
    part = db.session.get(MaintenanceOrderPart, part_id)
    if part is None or part.order_id != oid:
        return _not_found("Part")
    try:
        MaintenanceOrderService().remove_part(part_id)
    except InvalidOrderStateError as e:
        return _conflict(str(e))
    return jsonify({"ok": True})


@bp.route("/maintenance-orders/equipment-prefill", methods=["GET"])
@api_auth_required("maintenanceorder.view")
def maintenance_order_equipment_prefill(api_user):
    """Suggested Tire & Battery Work lines for the New MO form: what is
    on the vehicle now, per position, with condition from the System
    Parameters. Empty lines when the maintenance type is not a tire or
    battery type."""
    from app.modules.master_data.vehicle.service import VehicleService
    from app.modules.transactions.maintenance_order.equipment import (
        EquipmentWorkService)
    vehicle_id = request.args.get("vehicle_id", type=int)
    if not vehicle_id:
        return _validation("vehicle_id is required.", "vehicle_id")
    if VehicleService().get_visible(vehicle_id, api_user) is None:
        return _not_found("Vehicle")
    svc = EquipmentWorkService()
    out = svc.prefill(vehicle_id,
                      request.args.get("maintenance_type_id", type=int))
    out["installed"] = svc.installed(vehicle_id)
    return jsonify(out)


@bp.route("/maintenance-orders/<int:oid>/equipment-lines", methods=["PUT"])
@api_auth_required("maintenanceorder.view")  # real gate below
def replace_maintenance_order_equipment(api_user, oid):
    """Replace the order's Tire & Battery Work lines.

    Body: {"lines": [...]} -- the full list (same contract as /scope).
    Allowed while the order is open (draft, awaiting approval, approved,
    in progress) for the initiator while they may edit, or any holder of
    maintenanceorder.update -- the mechanic recording actuals on an
    approved order is the normal case. 409 once completed / cancelled.
    """
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    from app.modules.transactions.maintenance_order.equipment import (
        EquipmentWorkError, EquipmentWorkService, CLOSED_ORDER_STATUSES)
    svc = MaintenanceOrderService()
    order = svc.get_visible(oid, api_user)
    if order is None:
        return _not_found()
    if order.status in CLOSED_ORDER_STATUSES:
        return _conflict("This order is closed; its tire & battery work "
                         "can no longer change.")
    if not (api_user.has_permission("maintenanceorder.update")
            or svc.can_edit(order, api_user)):
        return _forbidden(
            "Only the person who raised this order, or a user with the "
            "Maintenance Order Update permission, can record tire & "
            "battery work.")
    p = request.get_json(silent=True) or {}
    if not isinstance(p.get("lines"), list):
        return _validation("lines is required.", "equipment_lines")
    try:
        EquipmentWorkService().replace_lines(oid, p["lines"])
    except EquipmentWorkError as e:
        return _equipment_error(e)
    from app.extensions import db
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder)
    fresh = db.session.get(MaintenanceOrder, oid)
    data = _order_json(fresh, detail=True)
    data["editable"] = svc.editable_scope(fresh)
    data["can_edit"] = svc.can_edit(fresh, api_user)
    return jsonify(data)


@bp.route("/mo-transaction-types", methods=["GET"])
@api_auth_required("maintenanceorder.view")
def list_mo_transaction_types(api_user):
    from app.modules.transactions.maintenance_order.service import (
        TransactionTypeService, PRINT_TEMPLATE_LABELS,
        resolve_print_template)
    cat = request.args.get("order_category")
    rows = TransactionTypeService().list(
        order_category=cat, include_inactive=False)
    return jsonify({
        "items": [
            {
                "id": t.id,
                "code": t.code,
                "name": t.name,
                "order_category": t.order_category,
                "group": t.group,
                # PREVENTIVE | CORRECTIVE | PREDICTIVE | null. The New MO
                # form needs it to know whether the vehicle's due PM
                # package is relevant: a Repainting (CORRECTIVE) order
                # must not be pre-filled with a Tire Replacement PM.
                "maintenance_class": t.maintenance_class,
                # Template that pre-fills the Scope of Work when this
                # Transaction Type is chosen (System Administration). An
                # inactive template is reported as none, so a retired
                # checklist is never pre-filled onto a new order.
                "default_scope_template_id": (
                    t.default_scope_template_id
                    if t.default_scope_template is not None
                    and t.default_scope_template.is_active else None),
                "print_template": resolve_print_template(t),
                "print_label": PRINT_TEMPLATE_LABELS.get(
                    resolve_print_template(t), "Work Order"),
                # Vehicle Master Data Update Mapping (2026-11-02): lets
                # the New MO form know, per transaction type, whether to
                # show the Vehicle Master Data Change panel -- without a
                # second round trip once the user picks a type. None for
                # the overwhelming majority of types that were never
                # configured for this feature.
                "vehicle_mapping": _vehicle_mapping_for_dropdown(t),
            }
            for t in rows
        ]
    })


def _vehicle_mapping_for_dropdown(t):
    from app.modules.transactions.maintenance_order.service import (
        TransactionTypeService)
    mapping = TransactionTypeService().get_vehicle_mapping(t.id)
    if mapping is None:
        return None
    return {
        "target_field": mapping.target_field,
        "display_label": mapping.display_label,
        "input_type": mapping.input_type,
        "is_required": bool(mapping.is_required),
    }


@bp.route("/maintenance-orders/<int:oid>/cost-summary", methods=["GET"])
@api_auth_required("maintenanceorder.view")
def maintenance_order_cost_summary(api_user, oid):
    """Actual cost for one order, grouped by the expense category used.

    The Cost Summary panel was drawn with three fixed rows -- Parts,
    Labor, Shop supplies -- and only the first two exist as stored
    fields on the invoice header:

        total_parts_cost = sum(line_amount where category == "PARTS")
        total_labor_cost = sum(line_amount where category == "LABOR")

    But EXPENSE_CATEGORY has nine values (PARTS, LABOR, TIRES, BATTERY,
    OIL, LUBRICANTS, EXTERNAL_SERVICES, TOWING, MISC). Seven of them are
    invisible in that header: a TOWING line lands in net_amount and
    total_invoice_amount, and under neither named row.

    So three fixed rows would present a breakdown that DOES NOT SUM TO
    THE TOTAL, on a document that authorises payment -- leaving money
    belonging to no row and nothing on screen to explain it.

    Grouping by the category actually used keeps every row real and
    makes the rows reconcile by construction. It also needs no schema
    change: expense_category is already NOT NULL on every line.

    A category with no lines is ABSENT, not zero. A zero row invites the
    reader to wonder what was meant to be there; absence says the
    invoice had none.

    Spans every invoice on the order. An MO can carry several -- parts
    from one supplier, labour from another -- and reading only the first
    would understate the spend being approved.

    Category rows are NET. VAT belongs to the invoice rather than to any
    category, and folding it into the rows would make them disagree with
    the invoice they came from, so it is reported separately.
    """
    from decimal import Decimal

    from app.modules.system_admin.services.lookup_service import LookupService
    from app.modules.transactions.maintenance_invoice.models import (
        MaintenanceInvoiceLine)
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder)

    order = MaintenanceOrder.query.filter_by(id=oid).first()
    if order is None:
        return _not_found()

    invoice_ids = [inv.id for inv in order.invoices]
    lines = (MaintenanceInvoiceLine.query
             .filter(MaintenanceInvoiceLine.invoice_id.in_(invoice_ids))
             .all()) if invoice_ids else []

    # Labels come from the EXPENSE_CATEGORY lookup, not a map in code, so
    # a category renamed in Lookup Maintenance changes here too. Falls
    # back to the raw code rather than hiding a row whose lookup entry
    # was removed -- an unlabelled amount is still money.
    labels = {row.code: row.description
              for row in LookupService().get_by_type_with_fallback(
                  "EXPENSE_CATEGORY")}

    totals = {}
    for line in lines:
        code = line.expense_category
        totals[code] = totals.get(code, Decimal("0")) + (
            line.line_amount or Decimal("0"))

    by_category = [
        {"category": code,
         "label": labels.get(code, code),
         "amount": f"{amount:.2f}"}
        # Largest first: on a summary an approver skims, the number that
        # decides the answer should not be last.
        for code, amount in sorted(totals.items(), key=lambda kv: -kv[1])
    ]

    def _sum(attr):
        return sum((getattr(inv, attr) or Decimal("0"))
                   for inv in order.invoices) or Decimal("0")

    return jsonify({
        "by_category": by_category,
        "net_amount": f"{_sum('net_amount'):.2f}",
        "total_vat": f"{_sum('total_vat'):.2f}",
        "total_discount": f"{_sum('total_discount'):.2f}",
        "gross_amount": f"{_sum('gross_amount'):.2f}",
        "total_invoice_amount": f"{_sum('total_invoice_amount'):.2f}",
        # Carried alongside so the panel is readable BEFORE any invoice
        # exists -- which is exactly when approval happens.
        "estimated_cost": (f"{order.estimated_cost:.2f}"
                           if order.estimated_cost is not None else None),
        "actual_cost": (f"{order.actual_cost:.2f}"
                        if order.actual_cost is not None else None),
        "invoice_count": len(invoice_ids),
    })


def _oath_body_for(order):
    try:
        from app.modules.system_admin.services.print_template_service import (
            PrintTemplateService)
        svc = PrintTemplateService()
        tpl = svc.get("OATH_OF_UNDERTAKING")
        if tpl is None:
            return None
        return svc.render(tpl.body_html, order=order)
    except Exception:
        return None


def _attach_approval_chain(data, order, api_user):
    """Approval workflow for the detail screen's right panel.

    Same shape ATD already returns, built from the same
    ApprovalEngine.get_approval_chain(). Mirrored rather than
    reinvented: two shapes for one concept would mean two React
    components rendering the same workflow differently, and an approver
    seeing a different chain on ATD than on MO has no way to tell which
    one is right.

    A DRAFT order has no approval instance. That is the normal state of
    every order before submission, so the chain comes back EMPTY and the
    panel renders "not yet submitted" rather than failing.

    `can_act` drives whether the decision buttons appear. It asks the
    engine, not the payload -- offering Approve and Reject to someone
    who then gets a 403 tells them the system is broken, when in fact
    they were never the approver.
    """
    from app.core.approval.engine import ApprovalEngine

    inst = getattr(order, "approval_instance", None)
    engine = ApprovalEngine()
    chain = []
    if inst is not None:
        engine.repair_instance(inst)
        from app.extensions import db as _db
        try:
            _db.session.commit()
        except Exception:
            _db.session.rollback()
        for entry in engine.get_approval_chain(inst):
            acted_at = entry.get("acted_at")
            chain.append({
                "level_number": entry.get("level_number"),
                "approver_label": entry.get("approver_label"),
                # APPROVED | REJECTED | RETURNED | CURRENT | WAITING
                "status": entry.get("status"),
                "acted_by_name": entry.get("acted_by_name"),
                "acted_at": acted_at.isoformat() if acted_at else None,
                "remarks": entry.get("remarks"),
            })
        data["approval_instance_status"] = inst.status
        data["approval_current_level"] = inst.current_level
        data["can_act"] = can_act_on(inst, api_user,
                                          data.get("status"))
        data["is_final_level"] = bool(getattr(inst, "is_final_level", False))
    else:
        data["approval_instance_status"] = None
        data["approval_current_level"] = None
        data["can_act"] = False
    data["approval_chain"] = chain

    # Flask gates Submit on `not item.approval_instance`. Knowing the
    # instance EXISTS is different from knowing its status: a rejected
    # order has a status and still must not be submittable again.
    data["has_approval_instance"] = inst is not None

    # Flask shows Cancel only to the requester
    # (`item.requester.id == current_user.id`). Sent as a DECISION, not
    # as an id to compare: the client should not do identity arithmetic
    # to decide whether a destructive button appears, and shipping the
    # requester's user id to every reader discloses more than the
    # question needs.
    data["is_requester"] = bool(
        api_user is not None
        and getattr(order, "requested_by", None) == getattr(api_user, "id", None))
    return data


# ── Approval actions ────────────────────────────────────────────────────────
#
# Flask offers approve, reject and return on the MO detail screen. The
# API had none, so a React approver could READ the workflow and not act
# on it -- the screen showed a decision it could not carry out.
#
# Gated on `maintenanceorder.view`, exactly as the Jinja routes are,
# with ELIGIBILITY left to the ApprovalEngine. Holding view is not the
# same as being on the approval path, and re-checking eligibility here
# would be a second definition of who an approver is -- one that would
# drift from the engine the moment an approval path changed.
#
# Each returns the refreshed detail payload, including the recomputed
# approval chain, so the screen updates from the response rather than
# re-fetching and briefly showing a stale workflow.


def _approval_action(api_user, oid, method_name):
    """Shared body for approve / reject / return.

    Errors from the engine are 409, not 400: the request was
    well-formed and the DOCUMENT is in the wrong state, or the caller is
    not the approver. That is a conflict with reality, not malformed
    input, and telling the client "bad request" would send someone
    checking their payload for a fault that is not there.
    """
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder)
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)

    svc = MaintenanceOrderService()
    if MaintenanceOrder.query.filter_by(id=oid).first() is None:
        return _not_found()

    p = request.get_json(silent=True) or {}
    try:
        # remarks travels on every action. A rejection or return without
        # its reason leaves the requester knowing they must act and not
        # what to change.
        getattr(svc, method_name)(oid, user=api_user,
                                  remarks=p.get("remarks"))
    except Exception as e:
        return _conflict(str(e))

    o = MaintenanceOrder.query.filter_by(id=oid).first()
    data = _order_json(o, detail=True)
    data["editable"] = svc.editable_scope(o)
    _attach_approval_chain(data, o, api_user)
    return jsonify(data)


@bp.route("/maintenance-orders/<int:oid>/approve", methods=["POST"])
@api_auth_required("maintenanceorder.view")  # eligibility: ApprovalEngine
def approve_maintenance_order(api_user, oid):
    return _approval_action(api_user, oid, "approve")


@bp.route("/maintenance-orders/<int:oid>/reject", methods=["POST"])
@api_auth_required("maintenanceorder.view")
def reject_maintenance_order(api_user, oid):
    return _approval_action(api_user, oid, "reject")


@bp.route("/maintenance-orders/<int:oid>/return", methods=["POST"])
@api_auth_required("maintenanceorder.view")
def return_maintenance_order(api_user, oid):
    return _approval_action(api_user, oid, "return_document")


@bp.route("/maintenance-orders/<int:oid>/resubmit", methods=["POST"])
@api_auth_required("maintenanceorder.view")  # real gate: submit_gate (own, or .update)
def resubmit_maintenance_order(api_user, oid):
    """RETURNED orders go back for approval after correction. Without
    this a returned order is a dead end in React: the requester can see
    why it came back and has no way to send it on again."""
    gate = _submit_gate(api_user, oid)
    return gate or _approval_action(api_user, oid, "resubmit")


@bp.route("/maintenance-orders/<int:oid>/generate-pr", methods=["POST"])
@api_auth_required("purchaserequest.create")
def generate_purchase_request(api_user, oid):
    """Draft Purchase Request for an order that has parts but no PR.

    Automatic generation fires on the approval EVENT, so it only covers
    orders approved after that feature was installed. An order approved
    before then -- or one where generation failed and was logged rather
    than blocking the approval -- would otherwise be stuck with a parts
    list and no way to raise its PR without re-keying everything.

    Gated on purchaserequest.create, not maintenanceorder.view: raising
    a purchase request is procurement, not maintenance.

    Both of Flask's guards are kept, and both are 409 rather than 400 --
    the request is well-formed and the ORDER is in the wrong state:

      * already has a PR -- a second would duplicate the procurement and
        double-order the parts;
      * no parts -- a PR with no lines is a document nobody can act on,
        and generating one would look like success.

    Attributed to the ORDER'S REQUESTER, not whoever presses the button,
    so the PR names the person who actually stated the requirement.
    """
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder)
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)

    order = MaintenanceOrder.query.filter_by(id=oid).first()
    if order is None:
        return _not_found()
    if order.purchase_request_id:
        return _conflict("This order already has a Purchase Request.")
    if not order.parts:
        return _conflict("Add at least one part to procure before "
                         "generating a Purchase Request.")

    try:
        pr = MaintenanceOrderService().generate_purchase_request(
            oid, user=order.requester)
    except Exception as exc:
        from app.extensions import db
        db.session.rollback()
        return _conflict(str(exc))

    if pr is None:
        return _conflict("Nothing to generate for this order.")
    return jsonify({
        "id": pr.id,
        "document_number": getattr(pr, "document_number", None),
        "status": getattr(pr, "status", None),
    }), 201


@bp.route("/maintenance-orders/summary", methods=["GET"])
@api_auth_required("maintenanceorder.view")
def maintenance_orders_summary(api_user):
    """Stat counts for the list screen's tile row.

    Built from a client mockup showing seven tiles (Total, For Approval,
    Submitted, Approved, Draft, Completed, Rejected). Two things in it
    are NOT built here, deliberately:

      * A Priority split. No such column exists on MaintenanceOrder, and
        Flask's own list route has no priority filter either
        (_txn_list_context). Inventing one would be exactly the kind of
        hardcoded, undecided business rule this project's own governing
        rule says not to add.
      * Treating "For Approval" and "Submitted" as different states.
        The real vocabulary (ApprovalInstance.status: PENDING /
        APPROVED / REJECTED / RETURNED / CANCELLED) has no state
        matching one of those two labels -- they are almost certainly
        the same PENDING state under two names in the mockup, or one
        means "pending at MY level" specifically. Guessing which would
        present an invented distinction as a real one.

    What IS built: the MO's own PHYSICAL status (draft / in_progress /
    completed / cancelled) counted separately from its APPROVAL status
    (pending_approval / approved / rejected / returned), because an
    order can be COMPLETED and have also been APPROVED earlier -- two
    different facts about the same order that a flat seven-tile list
    cannot represent without double-counting or losing one of them.

    An order with no approval instance at all (most orders, since
    submission is optional) counts toward NEITHER approval bucket --
    those describe orders that entered the workflow, not every order
    that exists.
    """
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)

    # v316 performance audit (PERF-2): GROUP BY in SQL over the SAME
    # visibility rule list_filtered() uses. The previous version hydrated
    # up to 100,000 orders and then lazy-loaded each one's
    # approval_instance (one extra query per order) just to count them.
    from sqlalchemy import func
    from app.extensions import db
    from app.core.approval.models import ApprovalInstance
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder)
    visible = MaintenanceOrderService().visible_ids_subquery(api_user)
    visible_ids = db.session.query(visible.c.id)
    by_status = dict(
        db.session.query(MaintenanceOrder.status,
                         func.count(MaintenanceOrder.id))
        .filter(MaintenanceOrder.id.in_(visible_ids))
        .group_by(MaintenanceOrder.status).all())
    by_approval = dict(
        db.session.query(ApprovalInstance.status,
                         func.count(MaintenanceOrder.id))
        .join(ApprovalInstance,
              ApprovalInstance.id == MaintenanceOrder.approval_instance_id)
        .filter(MaintenanceOrder.id.in_(visible_ids))
        .group_by(ApprovalInstance.status).all())

    def physical(status):
        return int(by_status.get(status, 0))

    def approval(status):
        return int(by_approval.get(status, 0))

    return jsonify({
        "total": int(sum(by_status.values())),
        "draft": physical("DRAFT"),
        "in_progress": physical("IN_PROGRESS"),
        "completed": physical("COMPLETED"),
        "cancelled": physical("CANCELLED"),
        "pending_approval": approval("PENDING"),
        "approved": approval("APPROVED"),
        "rejected": approval("REJECTED"),
        "returned": approval("RETURNED"),
    })


@bp.route("/maintenance-orders/new-prefill", methods=["GET"])
@api_auth_required("maintenanceorder.create")
def maintenance_order_new_prefill(api_user):
    """Vehicle summary + PM package recommendation for the New
    Maintenance Order form.

    Matches Flask's own maintenanceorder_new route exactly, reusing the
    SAME service calls (PMScopeTemplateService.get_next_due_recommendation,
    list_applicable_for_vehicle) rather than re-deriving the
    recommendation logic here. Two implementations of "which PM package
    is next due" would eventually disagree, and the due-detection math
    (odometer AND date thresholds, whichever binds) is exactly the kind
    of logic that is easy to get subtly wrong a second time.

    This is what the Dashboard's "Due for Maintenance" list deep-links
    into: clicking a due vehicle was landing on a blank New Order form
    because nothing on the client read the ?vehicle_id= the link
    already carried, and nothing server-side pre-computed what Flask's
    own form shows automatically -- the vehicle's own current odometer,
    branch, and its recommended PM package with the reason it was
    chosen.
    """
    from app.modules.master_data.vehicle.service import VehicleService
    from app.modules.maintenance_config.service import PMScopeTemplateService
    from app.modules.transactions.maintenance_order.service import (
        VEHICLE_FIELD_WHITELIST)

    vehicle_id = request.args.get("vehicle_id", type=int)
    if not vehicle_id:
        return _validation("vehicle_id is required.", "vehicle_id")

    vehicle = VehicleService().get_visible(vehicle_id, api_user)
    if vehicle is None:
        return _not_found("Vehicle")

    maintenance_type_id = request.args.get("maintenance_type_id", type=int)

    # Only look up PM recommendations when the maintenance type is
    # actually PM-category. NOR (Normal Work Order) and CM (Corrective)
    # maintenance types should never auto-select a PM scope template --
    # a Repainting order must not inherit a Tire Replacement PM package
    # just because the vehicle has one due.
    mt_category = None
    if maintenance_type_id:
        from app.extensions import db
        from app.modules.master_data.reference.models import MaintenanceType
        mt = db.session.get(MaintenanceType, maintenance_type_id)
        mt_category = mt.category if mt else None

    is_pm_type = (mt_category or "").upper() in ("PM", "PREVENTIVE", "")
    # When no maintenance_type_id is supplied yet (form just loaded),
    # we still show the recommendation as a hint, but we don't force
    # it if the user has already picked a non-PM type.
    if maintenance_type_id and not is_pm_type:
        rec = {"status": "N/A", "reason": "Not a PM type", "due_by": None,
               "due_odometer": None, "due_date": None,
               "beyond_defined_cycle": False}
        due_template = None
        templates = PMScopeTemplateService().list_applicable_for_vehicle(
            vehicle, maintenance_type_id=maintenance_type_id)
    else:
        templates = PMScopeTemplateService().list_applicable_for_vehicle(
            vehicle, maintenance_type_id=maintenance_type_id)
        if maintenance_type_id:
            rec = PMScopeTemplateService().get_next_due_recommendation(
                vehicle, maintenance_type_id=maintenance_type_id)
            due_template = PMScopeTemplateService().get_next_due_scope_template(
                vehicle, maintenance_type_id=maintenance_type_id)
        else:
            # No type chosen yet: compare every PM profile on the vehicle
            # and offer the most urgent package, not whichever profile the
            # database happens to return first.
            rec = PMScopeTemplateService().get_most_urgent_recommendation(
                vehicle)
            pkg = rec.get("recommended_package")
            due_template = (pkg.scope_templates[0]
                            if pkg is not None and pkg.scope_templates
                            else None)

    return jsonify({
        "vehicle": {
            "id": vehicle.id,
            "plate_number": vehicle.plate_number,
            "conduction_number": vehicle.conduction_number,
            "brand": vehicle.brand,
            "model": vehicle.model,
            "branch": vehicle.branch.name if vehicle.branch else None,
            # Mirrors vehicles.py's own serialiser and this module's
            # own maintenance_order_json "vehicle_company" (own
            # company_id only, no branch fallback) so the New MO form's
            # Vehicle Information Summary can show Company instead of
            # Branch, consistent with every other Branch->Company
            # screen -- it never carried this field at all before.
            "company": vehicle.company.short_name if vehicle.company else None,
            "assigned_driver": (vehicle.assigned_driver.full_name
                               if vehicle.assigned_driver else None),
            "assigned_driver_position": (
                vehicle.assigned_driver.job_title
                if vehicle.assigned_driver else None),
            "current_odometer": vehicle.current_odometer,
            # Vehicle Master Data Update Mapping (2026-11-02): the
            # vehicle's CURRENT value for every whitelisted field, keyed
            # by field name -- the New MO form's Vehicle Master Data
            # Change panel reads whichever one its chosen transaction
            # type is mapped to and shows it as the "From" value. Always
            # sent (cheap getattr calls); the panel itself only appears
            # when a mapping exists.
            "vehicle_fields": {
                field: getattr(vehicle, field, None)
                for field in VEHICLE_FIELD_WHITELIST
            },
        },
        "scope_templates": [
            {"id": t.id, "name": t.name,
             "maintenance_type_id": t.maintenance_type_id}
            for t in templates
        ],
        "pm_recommendation": {
            "status": rec.get("status"),
            "reason": rec.get("reason"),
            "due_by": rec.get("due_by"),
            "due_odometer": rec.get("due_odometer"),
            "due_date": (rec["due_date"].isoformat()
                        if rec.get("due_date") else None),
            # No package_name: checked against Flask's own template
            # afterward (should have been checked before writing this
            # the first time) -- maintenanceorder_form.html's
            # recommendation banner never displays a name or label for
            # the recommended package at all, only status/due_by/
            # due_odometer/due_date/reason/beyond_defined_cycle, all of
            # which are already here. PMSchedule has no naming column;
            # this field was invented from nothing, not merely
            # mis-spelled, and the fix is to drop it rather than guess
            # a second attribute name.
            "scope_template_id": due_template.id if due_template else None,
            "beyond_defined_cycle": rec.get("beyond_defined_cycle", False),
        },
    })


@bp.route("/maintenance-orders/scope-template-details", methods=["GET"])
@api_auth_required("maintenanceorder.create")
def maintenance_order_scope_template_details(api_user):
    """Powers the New Maintenance Order form's "Work Description"
    Template" box and the collapsible "View Scope Details" table --
    reuses Flask's own get_pm_scope_template_details logic exactly
    (app/modules/api_search/routes.py), including token resolution
    against the vehicle (pm2/pm3/... become the vehicle's actual plate,
    driver, branch) so a fleet manager sees "65,000 km servicing of
    Toyota Vios, Plate no. NAO-907" rather than raw placeholders.

    {"found": false}, not a 404, for an unknown template -- matching
    Flask's own contract exactly, since the client's collapse panel
    just stays hidden either way.
    """
    from app.core.reporting.token_resolver import resolve_pm_tokens
    from app.modules.maintenance_config.service import PMScopeTemplateService

    template_id = request.args.get("template_id", type=int)
    tmpl = (PMScopeTemplateService().get_by_id(template_id)
           if template_id else None)
    if tmpl is None:
        return jsonify({"found": False})

    items = sorted(tmpl.items, key=lambda i: i.sort_order)
    work_description = None
    # Resolved up front, not inside the work-description branch below:
    # the item list needs `vehicle` too, and a generic template with no
    # linked PM schedule used to reach it unbound (UnboundLocalError ->
    # 500), which broke the form's Scope of Work pre-fill.
    vehicle_id = request.args.get("vehicle_id", type=int)
    vehicle = None
    if vehicle_id:
        from app.modules.master_data.vehicle.models import Vehicle
        vehicle = Vehicle.query.filter_by(id=vehicle_id).first()
    if tmpl.pm_schedule and tmpl.pm_schedule.work_description_template:
        raw = tmpl.pm_schedule.work_description_template
        if vehicle is not None:
            from app.core.reporting.token_resolver import resolve_pm_tokens
            work_description = resolve_pm_tokens(
                raw,
                vehicle=vehicle,
                maintenance_type_id=(
                    tmpl.pm_schedule.maintenance_type_id
                    if tmpl.pm_schedule else None))
        else:
            work_description = raw

    return jsonify({
        "found": True,
        "name": tmpl.name,
        "work_description": work_description,
        "items": [{
            "sort_order": i.sort_order,
            "activity_code": i.activity_code,
            "activity_description": (
                resolve_pm_tokens(
                    i.activity_description,
                    vehicle=vehicle,
                    maintenance_type_id=(
                        tmpl.pm_schedule.maintenance_type_id
                        if tmpl.pm_schedule else None))
                if i.activity_description else i.activity_description),
            "standard_labor_hours": (str(i.standard_labor_hours)
                                    if i.standard_labor_hours else None),
            "required_parts": i.required_parts,
        } for i in items],
    })


@bp.route("/maintenance-orders/<int:oid>/print-documents", methods=["GET"])
@api_auth_required("maintenanceorder.view")
def maintenance_order_print_documents(api_user, oid):
    """Which printed documents THIS order can actually produce.

    Flask has four distinct print outputs for a Maintenance Order --
    the generic work order, the Vehicle Assignment Memo, the Asset
    Transfer Report and the Asset Disposal Report -- and each of its
    routes gates on the DATA being present rather than on the
    transaction type code:

        no driver_id                 -> refuses the assignment memo
        no destination_branch_id     -> refuses the transfer report
        no disposal_reference_number -> refuses the disposal report

    That is the more robust rule and it is reused here rather than
    replaced with a code-to-template map. A DEP-ASSIGNMENT order whose
    driver was never set cannot produce a truthful memo, and a
    code-based map would offer the action anyway, only for the print
    route to refuse it. Flask's own comment says it plainly: the memo
    "is only true if it reflects what was actually approved".

    The Actions menu reads this list, so it names the actual document
    rather than a generic "Print" -- a fleet admin choosing between
    four possible outputs needs to know which one they are producing.
    """
    from app.modules.transactions.maintenance_order.models import (
        MaintenanceOrder)

    o = MaintenanceOrder.query.filter_by(id=oid).first()
    if o is None:
        return _not_found("Maintenance Order")

    base = f"/maintenance-orders/{o.id}/print"
    documents = [{
        "code": "WORK_ORDER",
        "label": "Work Order",
        "url": base,
    }]

    # The transaction type's configured template, when it has one.
    # Held as DATA on the type (flask migration a7c419e35d02) so a
    # client mapping a NEW transaction type to a form in System
    # Administration does not need a developer. NULL means the generic
    # work order, which is already in the list above -- so an unmapped
    # type still prints something rather than nothing.
    _TEMPLATES = {
        "vehicle_assignment_memo":
            ("VEHICLE_ASSIGNMENT_MEMO", "Vehicle Assignment Memo", "vam"),
        "vehicle_reassignment_memo":
            ("VEHICLE_REASSIGNMENT_MEMO", "Vehicle Reassignment Memo", "vam"),
        "vehicle_relocation_memo":
            ("VEHICLE_RELOCATION_MEMO", "Vehicle Relocation Memo", "vam"),
        "maintenanceorder_print_transfer":
            ("ASSET_TRANSFER_REPORT", "Asset Transfer Report", "transfer"),
        "maintenanceorder_print_disposal":
            ("ASSET_DISPOSAL_REPORT", "Asset Disposal Report", "disposal"),
        "pm_work_order":
            ("PM_WORK_ORDER", "Preventive Maintenance Work Order", ""),
        "repair_work_order":
            ("REPAIR_WORK_ORDER", "Repair Work Order", ""),
    }
    configured = getattr(getattr(o, "transaction_type", None),
                         "print_template", None)
    entry = _TEMPLATES.get(configured or "")
    if entry:
        code, label, suffix = entry
        if code not in {d["code"] for d in documents}:
            documents.append({
                "code": code,
                "label": label,
                "url": f"{base}/{suffix}" if suffix else base,
            })

    known = {d["code"] for d in documents}
    if o.driver_id and "VEHICLE_ASSIGNMENT_MEMO" not in known:
        documents.append({
            "code": "VEHICLE_ASSIGNMENT_MEMO",
            "label": "Vehicle Assignment Memo",
            "url": f"{base}/vam",
        })
    if o.destination_branch_id and "ASSET_TRANSFER_REPORT" not in known:
        documents.append({
            "code": "ASSET_TRANSFER_REPORT",
            "label": "Asset Transfer Report",
            "url": f"{base}/transfer",
        })
    if o.disposal_reference_number and "ASSET_DISPOSAL_REPORT" not in known:
        documents.append({
            "code": "ASSET_DISPOSAL_REPORT",
            "label": "Asset Disposal Report",
            "url": f"{base}/disposal",
        })
    return jsonify({"documents": documents})
