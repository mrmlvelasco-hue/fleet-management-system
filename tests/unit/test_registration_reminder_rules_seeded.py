"""Registration expiry reminders reach someone out of the box.

KI-18 / BRD SC-04 (UAT gap review B2, 2026-12-08): the daily
registration task dispatches `registration_due_soon` and
`registration_overdue`, but `flask seed all` seeded no rule for either,
so every reminder went to nobody until an administrator happened to add
one. The PMS events have been seeded to the Fleet Officer role from the
start; registration now gets the same, on BOTH channels because the BRD
asks for an in-app and an email reminder.
"""
from app.cli import _seed_notification_rules
from app.core.security.password import hash_password
from app.extensions import db as _db
from app.modules.system_admin.models import InAppNotification, NotificationRule
from app.modules.system_admin.services.notification_engine import (
    NotificationEngine)
from app.modules.transactions.vehicle_registration.tasks import (
    _RegistrationNotificationContext)
from app.modules.user_management.models import Role, User


def _fleet_officer(db):
    role = Role.query.filter_by(name="Fleet Officer").first()
    if role is None:
        role = Role(name="Fleet Officer")
        db.session.add(role)
    user = User(username="fo1", email="fo1@e.com",
                password_hash=hash_password("secret123"), is_active=True)
    user.roles.append(role)
    db.session.add(user)
    db.session.commit()
    return role, user


def test_both_registration_events_are_seeded_for_fleet_officers(db):
    role, _user = _fleet_officer(db)
    _seed_notification_rules()
    _db.session.commit()
    for event in ("registration_due_soon", "registration_overdue"):
        rule = NotificationRule.query.filter_by(
            event_code=event, recipient_type="ROLE").first()
        assert rule is not None, event
        assert rule.role_id == role.id
        assert rule.channel == "BOTH"


def test_seeding_twice_adds_no_duplicate(db):
    _fleet_officer(db)
    _seed_notification_rules()
    _seed_notification_rules()
    _db.session.commit()
    assert NotificationRule.query.filter_by(
        event_code="registration_due_soon").count() == 1


def test_a_due_registration_now_reaches_the_fleet_officer(db):
    _role, user = _fleet_officer(db)
    _seed_notification_rules()
    _db.session.commit()
    NotificationEngine().dispatch(
        "registration_due_soon",
        _RegistrationNotificationContext(
            document_type_code="VR", reference_table="vehicles",
            reference_id=1))
    _db.session.commit()
    assert InAppNotification.query.filter_by(
        user_id=user.id, event_code="registration_due_soon").count() == 1
