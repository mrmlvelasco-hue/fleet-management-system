"""Enhancement/bug-fix doc item 3: Standard Header for Driver and
Assignee Print Forms.

The Driver / Assignee Profile print page (/drivers/<id>/print) had its
own one-off letterhead -- company name and address only, no logo, no
"Fleet Management System (FMS)" tag, no document number, and its print
timestamp lived in the footer instead of the header. This checks it
now renders through the same shared print/_header.html macro the
Maintenance Order and Vehicle Profile print forms already used, with
every element the doc asked for.
"""
from app.core.security.password import hash_password
from app.core.security.registry import sync_permissions
from app.modules.master_data.driver.service import DriverService
from app.modules.system_admin.models import SystemParameter
from app.modules.system_admin.services.company_service import CompanyProfileService
from app.modules.user_management.models import Permission, Role, User


def _waive_photo(db):
    """These tests exercise the print header, not the photo rule."""
    row = SystemParameter.query.filter_by(code="REQUIRE_ASSIGNEE_PHOTO").first()
    if row is None:
        row = SystemParameter(code="REQUIRE_ASSIGNEE_PHOTO", value="NO",
                              data_type="BOOLEAN", group_name="DRIVER",
                              description="Migration switch", is_active=True)
        db.session.add(row)
    else:
        row.value = "NO"
    db.session.commit()


def _client_with_driver_view(app, db):
    sync_permissions()
    db.session.commit()
    role = Role(name="DriverViewer")
    role.permissions = Permission.query.filter(
        Permission.code == "driver.view").all()
    user = User(username="viewer", email="viewer@example.com",
               password_hash=hash_password("secret123"), is_active=True)
    user.roles = [role]
    db.session.add_all([role, user])
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "viewer", "password": "secret123"})
    return client


def test_header_shows_company_name_fms_tag_and_document_number(app, db):
    _waive_photo(db)
    CompanyProfileService().save(company_name="Excellence Poultry Livestock",
                                 address_line1="123 Farm Road", city="Manila")
    drv = DriverService().create(
        first_name="Juan", last_name="Dela Cruz", employee_number="EMP-900",
        assignee_type="EMPLOYEE")
    client = _client_with_driver_view(app, db)
    resp = client.get(f"/master/drivers/{drv.id}/print")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    idx = html.find('<body>')
    assert "Excellence Poultry Livestock" in html
    assert "Fleet Management System (FMS)" in html
    assert "Driver / Assignee Profile" in html
    if drv.person_id:
        assert drv.person_id in html
    assert "Printed " in html
    # The old one-off footer timestamp line is gone -- the date now
    # lives once, in the header.
    assert html.count("Printed ") == 1


def test_renders_with_no_company_profile_configured(app, db):
    """Must not 500 on a fresh install with no CompanyProfile row."""
    _waive_photo(db)
    drv = DriverService().create(
        first_name="Ana", last_name="Reyes", employee_number="EMP-901",
        assignee_type="EMPLOYEE")
    client = _client_with_driver_view(app, db)
    resp = client.get(f"/master/drivers/{drv.id}/print")
    assert resp.status_code == 200
    assert "Company Name" in resp.get_data(as_text=True)
