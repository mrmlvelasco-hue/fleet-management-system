"""v316 performance audit -- parity and hydration tests.

PERF-1  Attachment/comment visibility checks used list_filtered
        (per_page=100000) and searched the hydrated rows.
PERF-2  MO and PR summary tiles hydrated every visible document (and, for
        MO, lazy-loaded each one's approval_instance) just to count them.

Every test asserts the new path returns EXACTLY what the old one did, and
that it no longer materialises the whole table.
"""
from contextlib import contextmanager
from datetime import date

import pytest
from sqlalchemy import event

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.master_data.org.service import BranchService
from app.modules.master_data.reference.service import (
    MaintenanceTypeService, VehicleTypeService)
from app.modules.master_data.vehicle.service import VehicleService
from app.modules.transactions.maintenance_order.models import (
    MaintenanceOrder)
from app.modules.transactions.maintenance_order.service import (
    MaintenanceOrderService)
from app.modules.transactions.purchase_request.models import PurchaseRequest
from app.modules.transactions.purchase_request.service import (
    PurchaseRequestService)
from app.modules.user_management.models import Permission, Role, User
from app.modules.user_management.org_scope_service import (
    UserOrgScopeService)

from tests.unit.test_v316_security_audit import _ensure_doc_type

PASSWORD = "secret123"


@contextmanager
def count_loads(model):
    """How many `model` instances SQLAlchemy hydrates inside the block."""
    seen = {"n": 0}

    def on_load(target, context):
        seen["n"] += 1
    event.listen(model, "load", on_load)
    try:
        yield seen
    finally:
        event.remove(model, "load", on_load)


@pytest.fixture()
def fleet(db):
    sync_permissions()
    db.session.commit()
    a = BranchService().create(code="PF-A", name="Perf A")
    b = BranchService().create(code="PF-B", name="Perf B")
    vt = VehicleTypeService().create(code="LV-PF", name="Light",
                                     category="LIGHT")
    mt = MaintenanceTypeService().create(code="PF-MT", name="PMS",
                                         category="PM")
    _ensure_doc_type("MO")
    _ensure_doc_type("PR")
    svc = MaintenanceOrderService()
    orders = []
    # One vehicle per order: the service allows only one open order per
    # vehicle and maintenance type.
    for i in range(6):
        v = VehicleService().create(
            vehicle_type_id=vt.id, brand="Isuzu", model="D-Max", year=2023,
            branch_id=(a if i % 2 == 0 else b).id,
            conduction_number=f"PF-{i}")
        orders.append(svc.create(
            vehicle_id=v.id, maintenance_type_id=mt.id,
            scheduled_date=date.today(), user=None))
    orders[0].status = "COMPLETED"
    orders[1].status = "CANCELLED"
    prs = []
    for i in range(3):
        prs.append(PurchaseRequestService().create(
            description=f"PR {i}", justification="x",
            lines=[{"item_description": "Oil", "quantity": 1,
                    "unit_cost": 100 * (i + 1)}], user=None))
    prs[0].status = "APPROVED"
    db.session.commit()

    role = Role(name="Perf viewer")
    role.permissions = Permission.query.filter(Permission.code.in_([
        "maintenanceorder.view", "purchaserequest.view"])).all()
    scoped = User(username="pfscoped", email="pfs@e.com",
                  password_hash=hash_password(PASSWORD), is_active=True)
    scoped.roles = [role]
    unscoped = User(username="pfall", email="pfa@e.com",
                    password_hash=hash_password(PASSWORD), is_active=True)
    unscoped.roles = [role]
    db.session.add_all([role, scoped, unscoped])
    db.session.commit()
    UserOrgScopeService().assign(scoped.id, scope_type="BRANCH",
                                 branch_id=a.id)
    db.session.commit()
    return {"orders": orders, "prs": prs, "scoped": scoped,
            "unscoped": unscoped}


def _old_visible_ids(service, user):
    rows, _ = service.list_filtered(user=user, page=1, per_page=100000)
    return {r.id for r in rows}


# ── PERF-1 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("who", ["scoped", "unscoped"])
def test_visible_by_id_matches_list_filtered(db, fleet, who):
    user = fleet[who]
    svc = MaintenanceOrderService()
    expected = _old_visible_ids(svc, user)
    actual = {o.id for o in fleet["orders"]
              if svc.visible_by_id(o.id, user) is not None}
    assert actual == expected
    assert svc.visible_by_id(999999, user) is None


def test_attachment_visibility_hydrates_one_order_not_all(db, fleet):
    from app.modules.api.attachments import _visible_maintenance_order
    target = fleet["orders"][0]
    db.session.expunge_all()
    with count_loads(MaintenanceOrder) as loads:
        assert _visible_maintenance_order(target.id,
                                          fleet["unscoped"]) is not None
    assert loads["n"] <= 1


# ── PERF-2 ──────────────────────────────────────────────────────────────────

def _token(client, username):
    r = client.post("/api/v1/auth/token",
                    json={"username": username, "password": PASSWORD})
    return r.get_json()["access_token"]


@pytest.mark.parametrize("who", ["pfscoped", "pfall"])
def test_mo_summary_matches_python_count(db, client, fleet, who):
    user = User.query.filter_by(username=who).first()
    rows, _ = MaintenanceOrderService().list_filtered(
        user=user, page=1, per_page=100000)
    r = client.get("/api/v1/maintenance-orders/summary",
                   headers={"Authorization": f"Bearer {_token(client, who)}"})
    body = r.get_json()
    assert body["total"] == len(rows)
    for key, status in (("draft", "DRAFT"), ("completed", "COMPLETED"),
                        ("cancelled", "CANCELLED")):
        assert body[key] == sum(1 for o in rows if o.status == status)


def test_mo_summary_does_not_hydrate_orders(db, client, fleet):
    token = _token(client, "pfall")
    db.session.expunge_all()
    with count_loads(MaintenanceOrder) as loads:
        client.get("/api/v1/maintenance-orders/summary",
                   headers={"Authorization": f"Bearer {token}"})
    assert loads["n"] == 0


def test_pr_summary_matches_python_count_and_value(db, client, fleet):
    user = User.query.filter_by(username="pfall").first()
    rows, _ = PurchaseRequestService().list_filtered(
        user=user, page=1, per_page=100000)
    token = _token(client, "pfall")
    db.session.expunge_all()
    with count_loads(PurchaseRequest) as loads:
        r = client.get("/api/v1/purchase-requests/summary",
                       headers={"Authorization": f"Bearer {token}"})
    body = r.get_json()
    assert loads["n"] == 0
    assert body["total"] == len(rows)
    assert body["approved"] == sum(1 for p in rows if p.status == "APPROVED")
    assert body["total_value"] == f"{sum((p.amount or 0) for p in rows):.2f}"
