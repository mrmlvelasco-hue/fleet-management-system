import pytest

from app.modules.user_management.models import Role, User
from app.modules.user_management.service import (
    UserService, RoleService, DuplicateUsernameError, SystemRoleError)


def test_create_user_hashes_password_and_assigns_roles(db):
    role = Role(name="Clerk")
    db.session.add(role)
    db.session.commit()
    svc = UserService()
    u = svc.create_user(username="dora", email="d@example.com",
                        password="secret123", first_name="Dora",
                        last_name="D", role_ids=[role.id])
    assert u.password_hash != "secret123"
    assert [r.name for r in u.roles] == ["Clerk"]


def test_duplicate_username_rejected(db):
    svc = UserService()
    svc.create_user(username="eve", email="e1@example.com", password="x" * 8)
    with pytest.raises(DuplicateUsernameError):
        svc.create_user(username="eve", email="e2@example.com", password="x" * 8)


def test_deactivate_user(db):
    svc = UserService()
    u = svc.create_user(username="finn", email="f@example.com", password="x" * 8)
    svc.deactivate_user(u.id)
    assert db.session.get(User, u.id).is_active is False


def test_system_role_cannot_be_deleted(db):
    role = Role(name="SuperAdmin", is_system_role=True)
    db.session.add(role)
    db.session.commit()
    with pytest.raises(SystemRoleError):
        RoleService().delete_role(role.id)


def test_reactivate_role(db):
    """Enhancement doc item 2: Role Activation/Deactivation."""
    role = Role(name="Dispatcher")
    db.session.add(role)
    db.session.commit()
    svc = RoleService()
    svc.delete_role(role.id)
    assert db.session.get(Role, role.id).is_active is False

    reactivated = svc.reactivate_role(role.id)
    assert reactivated.is_active is True
    assert db.session.get(Role, role.id).is_active is True


def test_reactivate_unknown_role_returns_none(db):
    assert RoleService().reactivate_role(999999) is None


def test_deactivated_role_assignment_is_retained_on_unrelated_user_update(db):
    """The core audit requirement: a user already holding a role that
    gets deactivated afterwards must keep it when the user record is
    later updated for an unrelated reason (e.g. changing their email) --
    update_user() clears and re-applies the whole role list from
    whatever role_ids it's given, so this only holds if that
    re-application doesn't silently drop ids that are no longer
    'active'."""
    role = Role(name="Inspector")
    db.session.add(role)
    db.session.commit()
    user_svc = UserService()
    user = user_svc.create_user(
        username="ramon", email="ramon@example.com", password="x" * 8,
        role_ids=[role.id])
    assert [r.name for r in user.roles] == ["Inspector"]

    RoleService().delete_role(role.id)  # deactivated, not deleted

    # An edit that doesn't touch roles at all, but the UI still submits
    # the user's current role_ids as part of the save.
    user_svc.update_user(user.id, email="ramon2@example.com",
                         role_ids=[r.id for r in user.roles])
    db.session.refresh(user)
    assert [r.name for r in user.roles] == ["Inspector"]
    assert user.email == "ramon2@example.com"


def test_deactivate_user_commits_so_it_survives_a_rollback(db):
    """Regression (2026-12-09): UserService.deactivate_user() called
    soft_delete(), which only flushes -- every other soft_delete() caller
    in the codebase (RoleService.delete_role, document type/numbering
    scheme deactivate, approval path/matrix deactivate) follows it with
    its own db.session.commit(). Without that commit here, the change
    lived only in the request's still-open transaction: it looked
    correct to anything reading through that same session (including
    the old version of this very test, which never caught it), but
    Flask-SQLAlchemy's end-of-request session.remove() discarded it
    before it reached the row -- so the user never actually left Active
    in the database. A rollback distinguishes a flush from a commit:
    a flush is undone by it, a commit is not.
    """
    svc = UserService()
    u = svc.create_user(username="deactivated_commit_check",
                        email="dcc@example.com", password="x" * 8)
    svc.deactivate_user(u.id)
    db.session.rollback()
    assert db.session.get(User, u.id).is_active is False
