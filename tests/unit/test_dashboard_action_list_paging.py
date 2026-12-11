"""Dashboard "For Your Action List" paging (v330).

Reported: on the dashboard, every click on Next ADDED rows instead of
replacing them ("Showing 6-10 of 15" above nine rows).

Root cause: the list's first page is drawn from /dashboard/bootstrap,
later pages from /dashboard/awaiting-approval -- and the bootstrap built
its items with a second, older shape: `id` instead of `task_id`, and no
`kind` / `reference_table` / `reference_id`. The React list keys each
row on exactly those fields, so all five bootstrap rows got the SAME key
("undefined-undefined-undefined"); with duplicate keys React removed one
of them on the page change and left the other four on screen.

The bootstrap's first page must therefore be the paged endpoint's first
page -- same items, same fields, same total -- which is what these pin.
(The React side also no longer lets a malformed row share a key.)
"""
import json

import pytest

from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.extensions import db as _db
from app.modules.approval_config.service import (
    ApprovalMatrixService, ApprovalPathService)
from app.modules.document_config.service import (
    DocumentTypeService, NumberingSchemeService)
from app.modules.transactions.purchase_request.service import (
    PurchaseRequestService)
from app.modules.user_management.models import Permission, Role, User


@pytest.fixture()
def queue(db):
    sync_permissions()
    _db.session.commit()
    perms = Permission.query.filter(Permission.code.in_(
        ["purchaserequest.view", "vehicle.view"])).all()
    approver_role, requester_role = Role(name="DQ Approver"), Role(name="DQ Req")
    approver_role.permissions = list(perms)
    requester_role.permissions = list(perms)
    _db.session.add_all([approver_role, requester_role])
    approver = User(username="dq_appr", email="dq_appr@example.com",
                    password_hash=hash_password("secret123"),
                    is_active=True, roles=[approver_role])
    requester = User(username="dq_req", email="dq_req@example.com",
                     password_hash=hash_password("secret123"),
                     is_active=True, roles=[requester_role])
    _db.session.add_all([approver, requester])
    _db.session.commit()
    dt = DocumentTypeService().create(code="PR", name="Purchase Request",
                                      requires_approval=True,
                                      auto_numbering=True)
    NumberingSchemeService().create(document_type_id=dt.id, prefix="PR",
                                    include_year=True, digit_count=6,
                                    reset_policy="YEARLY")
    path = ApprovalPathService().create(name="DQ", levels=[
        {"level_number": 1, "approver_type": "ROLE",
         "role_id": approver_role.id}])
    ApprovalMatrixService().create(dt.id, path.id, min_amount=None,
                                   max_amount=None)
    svc = PurchaseRequestService()
    for n in range(12):
        pr = svc.create(description=f"PR {n}", user=requester,
                        lines=[{"item_description": "Item", "quantity": 1,
                                "unit_cost": 100}])
        svc.submit(pr.id, user=requester)
    _db.session.commit()
    return approver


def _get(client, url):
    r = client.post("/api/v1/auth/token",
                    json={"username": "dq_appr", "password": "secret123"})
    token = json.loads(r.get_data(as_text=True))["access_token"]
    resp = client.get(url, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


def test_bootstrap_first_page_is_the_paged_endpoints_first_page(
        db, client, queue):
    boot = _get(client, "/api/v1/dashboard/bootstrap")["awaiting_approval"]
    page1 = _get(client, "/api/v1/dashboard/awaiting-approval?limit=5&offset=0")
    assert boot["total"] == page1["total"] == 12
    assert boot["items"] == page1["items"]


def test_every_row_carries_the_fields_the_list_keys_on(db, client, queue):
    boot = _get(client, "/api/v1/dashboard/bootstrap")["awaiting_approval"]
    for it in boot["items"]:
        assert it["kind"] == "approval"
        assert isinstance(it["task_id"], int)
        assert it["reference_table"] == "purchase_requests"
        assert isinstance(it["reference_id"], int)


def test_pages_do_not_overlap(db, client, queue):
    seen = []
    for offset in (0, 5, 10):
        page = _get(client, "/api/v1/dashboard/awaiting-approval"
                            f"?limit=5&offset={offset}")
        seen += [it["task_id"] for it in page["items"]]
    assert len(seen) == 12 and len(set(seen)) == 12
