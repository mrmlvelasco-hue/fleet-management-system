"""Attachment endpoints for React master-data screens.

Flask exposes upload / list / download / delete on vehicle and driver
detail/form pages; React inherits the same behaviour.

Every rule about what may be uploaded lives in AttachmentService, driven
by System Parameters (ATTACHMENT_ALLOWED_EXTENSIONS,
ATTACHMENT_MAX_SIZE_MB). None of it is restated here. Re-checking an
extension in this layer would create a second definition of "an
acceptable file" that drifts from the one the Jinja upload enforces the
moment an admin changes a setting.

For the same reason `/attachments/rules` exists: the frontend needs to
tell the user what is allowed BEFORE they pick a file, and the only
honest source for that is the server. A hardcoded list in React would
accept a file the server then rejects, which reads as a broken upload.
"""
from io import BytesIO

from flask import jsonify, request, send_file

from app.modules.api.auth import api_auth_required
from app.modules.api.routes import bp


def _bad(message, code=400, kind="validation"):
    return jsonify({"error": kind, "message": message}), code


def _not_found(kind="Record"):
    return jsonify({"error": "not_found",
                    "message": f"{kind} not found or not visible to "
                               "this account."}), 404


def _visible_driver(driver_id, api_user):
    from app.modules.master_data.driver.service import DriverService
    return DriverService().get_visible(driver_id, api_user)


def _visible_tire(tire_id, api_user):
    from app.modules.master_data.tire.service import TireService
    return TireService().get_visible(tire_id, api_user)


def _visible_battery(battery_id, api_user):
    from app.modules.master_data.battery.service import BatteryService
    return BatteryService().get_visible(battery_id, api_user)


def _visible_transaction(service_cls, record_id, api_user):
    """A transaction document if `api_user` may see it, else None.

    Reuses list_filtered()'s org-scope rule via
    BaseTransactionService.visible_by_id() -- the same _visible_query()
    list_filtered() is built on, narrowed to one id. Before v316 every
    helper below called list_filtered(per_page=100000) and searched the
    hydrated rows, which loaded every visible document on each
    attachment request (see the v316 performance audit, PERF-1).
    """
    return service_cls().visible_by_id(record_id, api_user)


def _visible_maintenance_order(order_id, api_user):
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    return _visible_transaction(MaintenanceOrderService, order_id, api_user)


def _visible_trip_ticket(trip_id, api_user):
    from app.modules.transactions.trip_ticket.service import TripTicketService
    return _visible_transaction(TripTicketService, trip_id, api_user)


def _visible_movement(move_id, api_user):
    from app.modules.transactions.vehicle_movement.service import (
        VehicleMovementService)
    return _visible_transaction(VehicleMovementService, move_id, api_user)


def _visible_checklist(checklist_id, api_user):
    """Reuses VehicleChecklistService.get_visible -- the exact same rule
    the checklist endpoints themselves enforce, so a driver who may open
    their own inspection may also open its evidence photos, and nobody
    else can."""
    from app.modules.transactions.vehicle_checklist.service import (
        VehicleChecklistService)
    return VehicleChecklistService().get_visible(checklist_id, api_user)


def _visible_atd(atd_id, api_user):
    """ATD attachment visibility follows the ATD's own organisation/branch
    visibility -- approvers need to read supporting documents on ATDs
    assigned to their approval workflow."""
    from app.modules.transactions.atd.service import ATDService
    return _visible_transaction(ATDService, atd_id, api_user)


def _visible_registration(reg_id, api_user):
    from app.modules.transactions.vehicle_registration.service import (
        VehicleRegistrationService)
    return _visible_transaction(VehicleRegistrationService, reg_id, api_user)


def _visible_purchase_request(pr_id, api_user):
    from app.modules.transactions.purchase_request.service import (
        PurchaseRequestService)
    return _visible_transaction(PurchaseRequestService, pr_id, api_user)


def _parent_visible(reference_table, reference_id, api_user):
    """Visibility of the parent record an attachment hangs off."""
    if reference_table == "vehicles":
        return _visible_vehicle(reference_id, api_user) is not None
    if reference_table == "drivers":
        return _visible_driver(reference_id, api_user) is not None
    if reference_table == "tires":
        return _visible_tire(reference_id, api_user) is not None
    if reference_table == "batteries":
        return _visible_battery(reference_id, api_user) is not None
    if reference_table == "maintenance_orders":
        return _visible_maintenance_order(reference_id, api_user) is not None
    if reference_table == "purchase_requests":
        return _visible_purchase_request(reference_id, api_user) is not None
    if reference_table == "trip_tickets":
        return _visible_trip_ticket(reference_id, api_user) is not None
    if reference_table == "vehicle_registrations":
        return _visible_registration(reference_id, api_user) is not None
    if reference_table == "vehicle_movements":
        return _visible_movement(reference_id, api_user) is not None
    if reference_table == "atds":
        return _visible_atd(reference_id, api_user) is not None
    if reference_table == "vehicle_checklists":
        # Missing entirely until 2026-10-20: every checklist evidence
        # photo fell through to the final `return False` below and
        # 404'd on download for EVERYONE, including the driver who took
        # it -- reported from UAT as "we cannot check or view the
        # picture or download".
        return _visible_checklist(reference_id, api_user) is not None
    if reference_table == "incidents":
        # Optional module: while it is switched off its photos are as
        # unreachable as the rest of it -- this download route lives
        # outside /incidents, so the prefix guard does not cover it.
        from app.core.feature_flags import is_enabled
        if not is_enabled("incident"):
            return False
        from app.modules.incident.service import IncidentService
        return IncidentService().get_visible(reference_id, api_user) \
            is not None
    return False


def _can(api_user, code: str) -> bool:
    check = getattr(api_user, "has_permission", None)
    if callable(check):
        return bool(check(code))
    # Some User shapes expose permissions as a set/list of codes.
    perms = getattr(api_user, "permissions", None) or []
    if isinstance(perms, (set, list, tuple)):
        return code in perms
    return False



#: Which DocumentType code governs each attachable transaction table.
#: Master-data tables (vehicles, drivers, tires, batteries) are
#: deliberately ABSENT: they have no DocumentType at all, because
#: "Attachment Allowed" is a transaction-document setting. Absent
#: configuration means unrestricted, not forbidden -- defaulting them
#: to "not allowed" would silently break every master-data attachment
#: panel that has worked since those modules shipped.
_DOC_TYPE_FOR_TABLE = {
    "maintenance_orders": "MO",
    "purchase_requests": "PR",
    "trip_tickets": "TT",
    "vehicle_registrations": "VR",
    "vehicle_checklists": "CHK",
    "vehicle_movements": "VM",
    "atds": "ATD",
    "maintenance_invoices": "INV",
    "incidents": "INC",
}


def _attachments_allowed_for(reference_table) -> bool:
    """Whether the Document Type governing this record permits
    attachments at all.

    The master prompt requires every Document Type to define
    "Attachment Allowed", and System Administration has always exposed
    it -- but nothing enforced it, in this API or in Flask's own UI
    (the shared _attachment_panel.html include renders
    unconditionally). A configurable control that does nothing is worse
    than no control: it reads as working.

    A table with no mapped Document Type, or a Document Type that has
    not been configured yet, is unrestricted.
    """
    code = _DOC_TYPE_FOR_TABLE.get(reference_table)
    if code is None:
        return True
    from app.modules.document_config.models import DocumentType
    dt = DocumentType.query.filter_by(code=code).first()
    if dt is None:
        return True
    return bool(dt.attachment_allowed)


def _attachments_blocked(reference_table):
    """The 409 body for a disallowed upload, naming the setting and
    where to change it -- otherwise the person hits a wall with no idea
    it is a configuration choice rather than a fault."""
    return jsonify({
        "error": "conflict",
        "message": ("Attachments are not enabled for this document type. "
                    "Turn on 'Attachment Allowed' in System Administration "
                    "> Document Types to allow them."),
    }), 409


def _attachment_json(a):
    return {
        "id": a.id,
        "original_filename": a.original_filename,
        "filename": a.filename,
        "file_size": a.file_size,
        "mime_type": a.mime_type,
        "uploaded_by": a.uploaded_by,
        "uploaded_at": a.created_at.isoformat() if a.created_at else None,
        "document_type": getattr(a, "document_type", None),
    }


def _visible_vehicle(vehicle_id, api_user):
    from app.modules.master_data.vehicle.service import VehicleService
    return VehicleService().get_visible(vehicle_id, api_user)


@bp.route("/attachments/rules", methods=["GET"])
@api_auth_required()
def attachment_rules(api_user):
    """What the server will accept, so the client can say so up front."""
    from app.core.attachments.attachment_service import AttachmentService
    svc = AttachmentService()
    return jsonify({
        "allowed_extensions": sorted(
            e.strip().lstrip(".").lower() for e in svc._allowed if e.strip()),
        "max_size_mb": round(svc._max_bytes / (1024 * 1024), 2),
        "max_size_bytes": svc._max_bytes,
        # From Lookup Maintenance (ATTACHMENT_DOC_TYPE), so an admin can
        # add a type without a frontend deploy. A list hardcoded in
        # React would go stale the moment they did, and the server would
        # then reject a type its own UI offered.
        "document_types": [
            {"code": row.code, "label": getattr(row, "label", None) or row.code}
            for row in svc.document_types()
        ],
    })


@bp.route("/vehicles/<int:vehicle_id>/attachments", methods=["GET"])
@api_auth_required("vehicle.view")
def vehicle_attachments(api_user, vehicle_id):
    if _visible_vehicle(vehicle_id, api_user) is None:
        # Same answer as the detail endpoint. A file list for an
        # invisible vehicle would leak both that it exists and what
        # documents it holds.
        return _not_found()
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("vehicles", vehicle_id)
    return jsonify({"items": [_attachment_json(a) for a in rows]})


@bp.route("/vehicles/<int:vehicle_id>/attachments", methods=["POST"])
@api_auth_required("vehicle.update")
def upload_vehicle_attachment(api_user, vehicle_id):
    """Attach a document. Requires vehicle.update, not vehicle.view --
    being able to read a vehicle does not imply the right to add
    documents to its record."""
    if _visible_vehicle(vehicle_id, api_user) is None:
        return _not_found()

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "vehicles", vehicle_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        # The service owns the wording; this layer only chooses the
        # status code.
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


def _attachment_for(attachment_id, api_user):
    """Load an attachment, enforcing the parent record's visibility.

    Checked through the parent rather than the attachment row, because
    the attachment carries no scope of its own -- its confidentiality is
    entirely the parent record's (vehicle or driver).
    """
    from app.extensions import db
    from app.core.models.attachment import Attachment

    att = db.session.get(Attachment, attachment_id)
    if att is None or not att.is_active:
        return None
    if not _parent_visible(att.reference_table, att.reference_id, api_user):
        return None
    return att


@bp.route("/attachments/<int:attachment_id>/download", methods=["GET"])
@api_auth_required()
def download_attachment(api_user, attachment_id):
    """Download any attachment the caller can see via its parent.

    Permission is the parent's view right (vehicle.view or driver.view),
    enforced inside _attachment_for via visibility rather than a single
    hardcoded code -- a driver-only account must still open photographs.
    """
    att = _attachment_for(attachment_id, api_user)
    if att is None:
        return jsonify({"error": "not_found",
                        "message": "Attachment not found."}), 404
    from app.core.attachments.attachment_service import AttachmentService
    # Bytes come from the service, never from att.file_data directly.
    # That is THE storage boundary: production storage is not yet chosen,
    # and every direct column read is another place that would need
    # editing to move attachments to object storage. An existing test
    # enforces this, and it caught me reading the column here.
    data = AttachmentService().get_bytes(att) or b""
    return send_file(
        BytesIO(data),
        as_attachment=True,
        # The stored name is uniquified to avoid collisions; the user
        # gets back the name they uploaded.
        download_name=att.original_filename or att.filename,
        mimetype=att.mime_type or "application/octet-stream")


#: Longest side, in pixels. A mobile list tile shows this at roughly
#: 48-64dp; 160px covers that comfortably even at 2x device pixel
#: ratio, while staying tiny next to a multi-megapixel phone photo
#: (already shrunk once at upload -- see image_resize.py -- but a
#: display-sized image is still far larger than a list thumbnail
#: needs, and generating the small one again on every row would be
#: the same cost paid for nothing).
THUMBNAIL_MAX_DIMENSION = 160


@bp.route("/attachments/<int:attachment_id>/thumbnail", methods=["GET"])
@api_auth_required()
def attachment_thumbnail(api_user, attachment_id):
    """A small, fast-loading rendition of an image attachment.

    Same visibility rule as /download (through the parent record), but
    inline rather than as-attachment -- this is for an <img>/Image
    widget to render directly, not to save. Resized on every request
    rather than cached in a column: thumbnails are cheap to regenerate
    (a few KB, one Pillow resize) and this way there is only ever one
    stored copy of the file to keep consistent, never a second column
    that can drift from it after a re-upload.

    For anything shrink_to_max_dimension can't resize (not an image,
    or a format it deliberately leaves alone -- see its own docstring)
    this returns the original bytes unchanged; the mobile list simply
    falls back to its placeholder icon on a non-image attachment.
    """
    att = _attachment_for(attachment_id, api_user)
    if att is None:
        return jsonify({"error": "not_found",
                        "message": "Attachment not found."}), 404
    from app.core.attachments.attachment_service import AttachmentService
    from app.core.attachments.image_resize import shrink_to_max_dimension
    data = AttachmentService().get_bytes(att) or b""
    thumb = shrink_to_max_dimension(data, THUMBNAIL_MAX_DIMENSION,
                                    mime_type=att.mime_type)
    return send_file(
        BytesIO(thumb),
        as_attachment=False,
        mimetype=att.mime_type or "application/octet-stream",
        # A day is generous enough to spare a repeat view the request
        # entirely, short enough that a replaced photo (same
        # attachment id does not happen -- a re-upload creates a new
        # row -- but a corrected one via delete+re-upload) is not
        # stuck behind a stale cache for long.
        max_age=86400)


@bp.route("/attachments/<int:attachment_id>", methods=["DELETE"])
@api_auth_required()
def delete_attachment(api_user, attachment_id):
    """Soft-delete. Parent update permission required."""
    att = _attachment_for(attachment_id, api_user)
    if att is None:
        return jsonify({"error": "not_found",
                        "message": "Attachment not found."}), 404
    # maintenance_orders and purchase_requests added here for the same
    # reason tires/batteries use .create instead of .update: gate on
    # whichever permission this module actually has for "may modify
    # this record's supporting documents." Missing either of these two
    # entries would make `need` resolve to None for that table, and
    # the check below SKIPS permission enforcement entirely when `need`
    # is falsy -- confirmed by a failing test before this fix existed:
    # a mere viewer could delete an attachment on an order or request
    # they could not otherwise modify at all.
    need = {"vehicles": "vehicle.update", "drivers": "driver.update",
            "tires": "tire.create", "batteries": "battery.create",
            "maintenance_orders": "maintenanceorder.update",
            "purchase_requests": "purchaserequest.create",
            "trip_tickets": "tripticket.update",
            "vehicle_registrations": "vehicleregistration.update",
            "vehicle_checklists": "checklist.update",
            "vehicle_movements": "vehiclemovement.update",
            "atds": "atd.update",
            "incidents": "incident.update"}.get(
        att.reference_table)
    if need and not _can(api_user, need):
        return jsonify({"error": "forbidden",
                        "message": "You do not have permission to remove "
                                   "this attachment."}), 403
    from app.core.attachments.attachment_service import AttachmentService
    # Soft delete, as the service does: the row survives so the audit
    # trail still has something to point at.
    AttachmentService().delete(attachment_id, user=api_user)
    return jsonify({"ok": True})


@bp.route("/drivers/<int:driver_id>/attachments", methods=["GET"])
@api_auth_required("driver.view")
def driver_attachments(api_user, driver_id):
    if _visible_driver(driver_id, api_user) is None:
        return _not_found("Driver")
    from app.core.attachments.attachment_service import AttachmentService
    try:
        rows = AttachmentService().list_for("drivers", driver_id)
    except Exception:
        # Missing table / migration should not blank the whole driver page.
        rows = []
    return jsonify({"items": [_attachment_json(a) for a in rows]})


@bp.route("/drivers/<int:driver_id>/attachments", methods=["POST"])
@api_auth_required("driver.update")
def upload_driver_attachment(api_user, driver_id):
    """Attach a document to a driver. Requires driver.update."""
    if _visible_driver(driver_id, api_user) is None:
        return _not_found("Driver")

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "drivers", driver_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201




@bp.route("/tires/<int:tire_id>/attachments", methods=["GET"])
@api_auth_required("tire.view")
def tire_attachments(api_user, tire_id):
    if _visible_tire(tire_id, api_user) is None:
        return _not_found("Tire")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("tires", tire_id)
    return jsonify({"items": [_attachment_json(a) for a in rows]})


@bp.route("/tires/<int:tire_id>/attachments", methods=["POST"])
@api_auth_required("tire.create")
def upload_tire_attachment(api_user, tire_id):
    if _visible_tire(tire_id, api_user) is None:
        return _not_found("Tire")
    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")
    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "tires", tire_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201



@bp.route("/batteries/<int:battery_id>/attachments", methods=["GET"])
@api_auth_required("battery.view")
def battery_attachments(api_user, battery_id):
    if _visible_battery(battery_id, api_user) is None:
        return _not_found("Battery")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("batteries", battery_id)
    return jsonify({"items": [_attachment_json(a) for a in rows]})


@bp.route("/batteries/<int:battery_id>/attachments", methods=["POST"])
@api_auth_required("battery.create")
def upload_battery_attachment(api_user, battery_id):
    if _visible_battery(battery_id, api_user) is None:
        return _not_found("Battery")
    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")
    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "batteries", battery_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/maintenance-orders/<int:order_id>/attachments", methods=["GET"])
@api_auth_required("maintenanceorder.view")
def maintenance_order_attachments(api_user, order_id):
    if _visible_maintenance_order(order_id, api_user) is None:
        return _not_found("Maintenance Order")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("maintenance_orders", order_id)
    # Reported alongside the rows so a client knows whether to offer an
    # upload control at all. Existing attachments stay readable even
    # when the setting is off: blocking new uploads is a policy change,
    # hiding evidence already attached to a record is data loss.
    return jsonify({"items": [_attachment_json(a) for a in rows],
                    "attachment_allowed": _attachments_allowed_for("maintenance_orders")})


@bp.route("/maintenance-orders/<int:order_id>/attachments", methods=["POST"])
@api_auth_required("maintenanceorder.update")
def upload_maintenance_order_attachment(api_user, order_id):
    """Requires maintenanceorder.update, not .view -- being able to
    read an order does not imply the right to attach documents to its
    record, matching the same reasoning already recorded on vehicles'
    upload endpoint."""
    if _visible_maintenance_order(order_id, api_user) is None:
        return _not_found("Maintenance Order")
    if not _attachments_allowed_for("maintenance_orders"):
        return _attachments_blocked("maintenance_orders")
    from app.extensions import db
    from app.modules.transactions.maintenance_order.models import MaintenanceOrder
    from app.modules.transactions.maintenance_order.service import (
        MaintenanceOrderService)
    order = db.session.get(MaintenanceOrder, order_id)
    if order is not None and MaintenanceOrderService().editable_scope(order) != "FULL":
        return jsonify({
            "error": "conflict",
            "message": ("This order is awaiting approval and cannot be edited. "
                        "Ask the approver to return it before attaching files."),
        }), 409

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "maintenance_orders", order_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/purchase-requests/<int:pr_id>/attachments", methods=["GET"])
@api_auth_required("purchaserequest.view")
def purchase_request_attachments(api_user, pr_id):
    if _visible_purchase_request(pr_id, api_user) is None:
        return _not_found("Purchase Request")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("purchase_requests", pr_id)
    # Reported alongside the rows so a client knows whether to offer an
    # upload control at all. Existing attachments stay readable even
    # when the setting is off: blocking new uploads is a policy change,
    # hiding evidence already attached to a record is data loss.
    return jsonify({"items": [_attachment_json(a) for a in rows],
                    "attachment_allowed": _attachments_allowed_for("purchase_requests")})


@bp.route("/purchase-requests/<int:pr_id>/attachments", methods=["POST"])
@api_auth_required("purchaserequest.create")
def upload_purchase_request_attachment(api_user, pr_id):
    """Requires purchaserequest.create, not .view. There is no
    purchaserequest.update permission for this action to hang off of
    the way maintenanceorder.update covers MO -- create is the closest
    real permission this module has for "may modify this record's
    supporting documents," matching how the create-time line-editing
    guards on this same model are gated."""
    if _visible_purchase_request(pr_id, api_user) is None:
        return _not_found("Purchase Request")
    if not _attachments_allowed_for("purchase_requests"):
        return _attachments_blocked("purchase_requests")

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "purchase_requests", pr_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/trip-tickets/<int:trip_id>/attachments", methods=["GET"])
@api_auth_required("tripticket.view")
def trip_ticket_attachments(api_user, trip_id):
    if _visible_trip_ticket(trip_id, api_user) is None:
        return _not_found("Trip Ticket")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("trip_tickets", trip_id)
    # Reported alongside the rows so a client knows whether to offer an
    # upload control at all. Existing attachments stay readable even
    # when the setting is off: blocking new uploads is a policy change,
    # hiding evidence already attached to a record is data loss.
    return jsonify({"items": [_attachment_json(a) for a in rows],
                    "attachment_allowed": _attachments_allowed_for("trip_tickets")})


@bp.route("/trip-tickets/<int:trip_id>/attachments", methods=["POST"])
@api_auth_required("tripticket.update")
def upload_trip_ticket_attachment(api_user, trip_id):
    if _visible_trip_ticket(trip_id, api_user) is None:
        return _not_found("Trip Ticket")
    if not _attachments_allowed_for("trip_tickets"):
        return _attachments_blocked("trip_tickets")

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "trip_tickets", trip_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/atds/<int:atd_id>/attachments", methods=["GET"])
@api_auth_required("atd.view")
def atd_attachments(api_user, atd_id):
    if _visible_atd(atd_id, api_user) is None:
        return _not_found("Authority To Drive")

    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("atds", atd_id)
    return jsonify({
        "items": [_attachment_json(a) for a in rows],
        "attachment_allowed": _attachments_allowed_for("atds"),
    })


@bp.route("/atds/<int:atd_id>/attachments", methods=["POST"])
@api_auth_required("atd.update")
def upload_atd_attachment(api_user, atd_id):
    if _visible_atd(atd_id, api_user) is None:
        return _not_found("Authority To Drive")
    if not _attachments_allowed_for("atds"):
        return _attachments_blocked("atds")

    from app.extensions import db
    from app.modules.transactions.atd.models import AuthorityToDrive
    atd = db.session.get(AuthorityToDrive, atd_id)
    if atd is None:
        return _not_found("Authority To Drive")

    approval_status = (
        getattr(getattr(atd, "approval_instance", None), "status", None) or ""
    ).upper()

    # Supporting files may be added while preparing a draft or correcting
    # a returned request. Once approval is pending/approved, the document
    # is locked and the approver sees the existing files read-only.
    if atd.status != "DRAFT" or approval_status not in ("", "RETURNED"):
        return jsonify({
            "error": "conflict",
            "message": (
                "This ATD is not editable. Attachments can only be added "
                "to a draft or a returned ATD."
            ),
        }), 409

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (
        AttachmentError, AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file,
            "atds",
            atd_id,
            user=api_user,
            document_type=(request.form.get("document_type") or None),
        )
    except AttachmentError as exc:
        return _bad(str(exc))

    return jsonify(_attachment_json(attachment)), 201


@bp.route("/vendors/<int:vendor_id>/attachments", methods=["GET"])
@api_auth_required("vendor.view")
def vendor_attachments(api_user, vendor_id):
    """Mirrors registration_attachments() exactly.

    Flask's Jinja form gets this for free from one fully generic
    /master/attachments/upload route keyed by a bare reference_table
    string -- vendor attachments already work there with zero
    vendor-specific code. The JSON API deliberately does NOT mirror
    that genericness: each entity gets its own route pair so the
    permission code and the visibility check stay entity-specific
    (vendor.view / VendorService().get_visible(), not a blanket
    attachment permission that couldn't tell a vendor from a vehicle).
    """
    from app.modules.master_data.vendor.service import VendorService
    if VendorService().get_visible(vendor_id, api_user) is None:
        return _not_found("Vendor")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("vendors", vendor_id)
    return jsonify({
        "items": [_attachment_json(a) for a in rows],
        "attachment_allowed": _attachments_allowed_for("vendors"),
    })


@bp.route("/vendors/<int:vendor_id>/attachments", methods=["POST"])
@api_auth_required("vendor.update")
def upload_vendor_attachment(api_user, vendor_id):
    from app.modules.master_data.vendor.service import VendorService
    if VendorService().get_visible(vendor_id, api_user) is None:
        return _not_found("Vendor")
    if not _attachments_allowed_for("vendors"):
        return _attachments_blocked("vendors")

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "vendors", vendor_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/vehicle-registrations/<int:reg_id>/attachments", methods=["GET"])
@api_auth_required("vehicleregistration.view")
def registration_attachments(api_user, reg_id):
    if _visible_registration(reg_id, api_user) is None:
        return _not_found("Vehicle Registration")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("vehicle_registrations", reg_id)
    return jsonify({
        "items": [_attachment_json(a) for a in rows],
        "attachment_allowed": _attachments_allowed_for("vehicle_registrations"),
    })


@bp.route("/vehicle-registrations/<int:reg_id>/attachments", methods=["POST"])
@api_auth_required("vehicleregistration.update")
def upload_registration_attachment(api_user, reg_id):
    if _visible_registration(reg_id, api_user) is None:
        return _not_found("Vehicle Registration")
    if not _attachments_allowed_for("vehicle_registrations"):
        return _attachments_blocked("vehicle_registrations")

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "vehicle_registrations", reg_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/vehicle-handovers/<int:hid>/attachments", methods=["GET"])
@api_auth_required("vehiclehandover.view")
def handover_attachments(api_user, hid):
    """Mirrors registration_attachments() exactly. Damage photos and
    scanned receipts attach here through the generic AttachmentService
    -- reused because it is cross-cutting infrastructure, not part of
    the checklist module this feature must stay independent of."""
    from app.modules.transactions.vehicle_handover.service import (
        VehicleHandoverService)
    if VehicleHandoverService().get_visible(hid, api_user) is None:
        return _not_found("Vehicle Handover Checklist")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("vehicle_handover_checklists", hid)
    return jsonify({
        "items": [_attachment_json(a) for a in rows],
        "attachment_allowed": _attachments_allowed_for(
            "vehicle_handover_checklists"),
    })


@bp.route("/vehicle-handovers/<int:hid>/attachments", methods=["POST"])
@api_auth_required("vehiclehandover.update")
def upload_handover_attachment(api_user, hid):
    from app.modules.transactions.vehicle_handover.service import (
        VehicleHandoverService)
    if VehicleHandoverService().get_visible(hid, api_user) is None:
        return _not_found("Vehicle Handover Checklist")
    if not _attachments_allowed_for("vehicle_handover_checklists"):
        return _attachments_blocked("vehicle_handover_checklists")

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "vehicle_handover_checklists", hid, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/vehicle-movements/<int:move_id>/attachments", methods=["GET"])
@api_auth_required("vehiclemovement.view")
def movement_attachments(api_user, move_id):
    if _visible_movement(move_id, api_user) is None:
        return _not_found("Vehicle Movement")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("vehicle_movements", move_id)
    return jsonify({
        "items": [_attachment_json(a) for a in rows],
        "attachment_allowed": _attachments_allowed_for("vehicle_movements"),
    })


@bp.route("/vehicle-movements/<int:move_id>/attachments", methods=["POST"])
@api_auth_required("vehiclemovement.update")
def upload_movement_attachment(api_user, move_id):
    if _visible_movement(move_id, api_user) is None:
        return _not_found("Vehicle Movement")
    if not _attachments_allowed_for("vehicle_movements"):
        return _attachments_blocked("vehicle_movements")

    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")

    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "vehicle_movements", move_id, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/invoices/<int:iid>/attachments", methods=["GET"])
@api_auth_required("maintenanceinvoice.view")
def invoice_attachments(api_user, iid):
    from app.modules.transactions.maintenance_invoice.models import (
        MaintenanceInvoice)
    from app.core.attachments.attachment_service import AttachmentService
    if MaintenanceInvoice.query.filter_by(id=iid).first() is None:
        return _not_found("Invoice")
    rows = AttachmentService().list_for("maintenance_invoices", iid)
    return jsonify({
        "items": [_attachment_json(a) for a in rows],
        "attachment_allowed": _attachments_allowed_for("maintenance_invoices"),
    })


@bp.route("/invoices/<int:iid>/attachments", methods=["POST"])
@api_auth_required("maintenanceinvoice.create")
def upload_invoice_attachment(api_user, iid):
    from app.modules.transactions.maintenance_invoice.models import (
        MaintenanceInvoice)
    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    inv = MaintenanceInvoice.query.filter_by(id=iid).first()
    if inv is None:
        return _not_found("Invoice")
    mo = getattr(inv, "maintenance_order", None)
    if inv.status in ("APPROVED", "COMPLETED") or (mo is not None and mo.status in ("COMPLETED", "CANCELLED")):
        return jsonify({
            "error": "conflict",
            "message": "This maintenance order is completed. Invoice files cannot be changed.",
        }), 409
    if not _attachments_allowed_for("maintenance_invoices"):
        return _attachments_blocked("maintenance_invoices")
    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")
    try:
        attachment = AttachmentService().upload(
            file, "maintenance_invoices", iid, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201


@bp.route("/checklists/<int:cid>/attachments", methods=["GET"])
@api_auth_required("checklist.view")
def checklist_attachments(api_user, cid):
    from app.modules.transactions.vehicle_checklist.service import (
        VehicleChecklistService)
    if VehicleChecklistService().get(cid) is None:
        return _not_found("Checklist")
    from app.core.attachments.attachment_service import AttachmentService
    rows = AttachmentService().list_for("vehicle_checklists", cid)
    return jsonify({
        "items": [_attachment_json(a) for a in rows],
        "attachment_allowed": _attachments_allowed_for("vehicle_checklists"),
    })


@bp.route("/checklists/<int:cid>/attachments", methods=["POST"])
@api_auth_required("checklist.update")
def upload_checklist_attachment(api_user, cid):
    from app.modules.transactions.vehicle_checklist.service import (
        VehicleChecklistService)
    if VehicleChecklistService().get(cid) is None:
        return _not_found("Checklist")
    if not _attachments_allowed_for("vehicle_checklists"):
        return _attachments_blocked("vehicle_checklists")
    file = request.files.get("file")
    if file is None or not file.filename:
        return _bad("No file was uploaded.", kind="bad_request")
    from app.core.attachments.attachment_service import (AttachmentError,
                                                         AttachmentService)
    try:
        attachment = AttachmentService().upload(
            file, "vehicle_checklists", cid, user=api_user,
            document_type=(request.form.get("document_type") or None))
    except AttachmentError as exc:
        return _bad(str(exc))
    return jsonify(_attachment_json(attachment)), 201
