"""Email approval tokens: issue, validate, execute, resend.

Security model (FMS Enhancement -- Secure Email-Based Transaction
Approval, section 5):

* A token is 256 bits from ``secrets``; only its SHA-256 is stored.
* Each email carries THREE tokens -- one per action -- each bound to one
  approval task (instance + level), one approver and one action. An
  Approve link cannot be turned into a Disapprove one: the action comes
  from the row, never from the request.
* Possessing a link authorises nothing. Execution needs the approver's
  own FMS sign-in (the caller's identity comes from the bearer token
  server-side, never from the request body), an explicit POST with
  ``confirm: true``, and every check below passing again at that moment.
* Opening a link (GET/preview) never changes anything, so mail scanners
  that pre-fetch links cannot approve or burn a token.
* Execution locks the approval task, the token and the instance, re-runs
  every check, marks the token USED and revokes the step's other links
  in the SAME database transaction that records the decision. A
  double-click, a browser retry, or two approvers racing each other
  therefore produce exactly one decision.
* The decision is executed by the module's OWN service method -- the
  same one the FMS screens and the mobile app call -- so the approval
  matrix, eligibility, org scope, comments rule, status transitions and
  notifications are the existing ones. Nothing here re-implements them.
"""
import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db

logger = logging.getLogger(__name__)

#: Engine vocabulary -> the module service method that executes it.
#: Mirrors approvals._ACTIONS; nothing outside this map is dispatchable.
ACTION_METHODS = {"APPROVE": "approve", "REJECT": "reject",
                  "RETURN": "return_document"}
ACTION_LABELS = {"APPROVE": "Approve", "REJECT": "Disapprove",
                 "RETURN": "Return to Initiator"}

#: Approval-engine events after which a document is WAITING on someone:
#: the email that goes to that someone is the one that carries action
#: links. Every other event (approved_final, rejected, returned, edited,
#: cancelled...) keeps its existing informational email.
REQUEST_EVENTS = frozenset({"submitted", "approved_level", "resubmitted",
                            "rerouted", "approval_reminder"})

DEFAULT_TTL_HOURS = 24
MAX_TTL_HOURS = 24 * 30
REMARKS_MAX = 500

# Outcome codes -- the React page maps each to its own message.
VALID = "VALID"
LOGIN_REQUIRED = "LOGIN_REQUIRED"
INVALID = "INVALID"
EXPIRED = "EXPIRED"
USED = "USED"
REVOKED = "REVOKED"
PROCESSED = "PROCESSED"          # the step was decided / moved on
REASSIGNED = "REASSIGNED"        # you are no longer this step's approver
NOT_YOURS = "NOT_YOURS"          # signed in as someone else
INACTIVE = "INACTIVE"
FORBIDDEN = "FORBIDDEN"          # lacks the module's permission
MISSING_REASON = "MISSING_REASON"
MISSING_COMMENT = "MISSING_COMMENT"
NOT_CONFIRMED = "NOT_CONFIRMED"
REFUSED = "REFUSED"              # the workflow itself refused
ERROR = "ERROR"
SUCCESS = "SUCCESS"

HTTP_STATUS = {
    VALID: 200, SUCCESS: 200, LOGIN_REQUIRED: 200,
    INVALID: 404, EXPIRED: 410, USED: 409, REVOKED: 410,
    PROCESSED: 409, REASSIGNED: 403, NOT_YOURS: 403, INACTIVE: 403,
    FORBIDDEN: 403, MISSING_REASON: 400, MISSING_COMMENT: 400,
    NOT_CONFIRMED: 400, REFUSED: 409, ERROR: 500,
}

MESSAGES = {
    INVALID: "This approval link is not valid.",
    EXPIRED: "This approval link has expired.",
    USED: "This approval link has already been used.",
    REVOKED: "This approval link was replaced by a newer approval email "
             "and can no longer be used.",
    PROCESSED: "This transaction has already been processed or is no "
               "longer pending at this approval step.",
    REASSIGNED: "This approval step is no longer assigned to you.",
    NOT_YOURS: "You are signed in as a different FMS user than the "
               "approver this link was sent to.",
    INACTIVE: "Your FMS account is not active.",
    FORBIDDEN: "Your FMS account does not have access to this document "
               "type.",
    MISSING_REASON: "Please enter the reason for disapproving.",
    MISSING_COMMENT: "Please explain what the initiator needs to correct.",
    NOT_CONFIRMED: "Please confirm the action.",
    ERROR: "The action could not be completed. Please try again or use "
           "the FMS approval screen.",
}


def _now():
    """Naive UTC, matching how every DateTime column here is stored."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive(value):
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def hash_token(raw: str) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


@dataclass
class Outcome:
    code: str
    token: object = None
    message: str | None = None
    data: dict = field(default_factory=dict)

    @property
    def ok(self):
        return self.code in (VALID, SUCCESS)

    @property
    def http_status(self):
        return HTTP_STATUS.get(self.code, 400)

    def to_json(self):
        body = {"state": self.code,
                "message": self.message or MESSAGES.get(self.code)}
        if not self.ok and self.code != LOGIN_REQUIRED:
            # The web client's ApiError carries body["error"] as its code.
            body["error"] = self.code
        if self.token is not None:
            body["action"] = self.token.action
            body["action_label"] = ACTION_LABELS.get(self.token.action)
        body.update(self.data)
        return body


class EmailApprovalService:

    # ------------------------------------------------------- configuration

    def _param(self, code, default):
        try:
            from app.modules.system_admin.services.system_parameter_service \
                import SystemParameterService
            return SystemParameterService().get(code, default)
        except Exception:  # noqa: BLE001 -- unset/garbled -> default
            return default

    def public_url(self) -> str:
        return (self._param("APP_PUBLIC_URL", "") or "").strip().rstrip("/")

    def enabled(self) -> bool:
        """On when switched on AND there is a public URL to link to --
        an approval email whose buttons point nowhere is worse than the
        plain notification it replaces."""
        return bool(self._param("EMAIL_APPROVAL_ENABLED", True)) \
            and bool(self.public_url())

    def ttl_hours(self) -> int:
        try:
            hours = int(self._param("EMAIL_APPROVAL_TOKEN_HOURS",
                                    DEFAULT_TTL_HOURS))
        except (TypeError, ValueError):
            hours = DEFAULT_TTL_HOURS
        return max(1, min(hours, MAX_TTL_HOURS))

    def action_url(self, raw: str) -> str:
        # In the FRAGMENT, not the path or query: a fragment is never
        # sent to any server, so the token stays out of web-server and
        # proxy access logs and out of Referer headers. The page reads it
        # with JavaScript and sends it in a request header.
        return f"{self.public_url()}/email-action#t={raw}"

    # ---------------------------------------------------------------- issue

    @staticmethod
    def current_task(instance):
        from app.core.approval.models import ApprovalTask
        if instance is None or instance.status != "PENDING":
            return None
        return (ApprovalTask.query
                .filter_by(approval_instance_id=instance.id,
                           level_number=instance.current_level,
                           status="PENDING")
                .order_by(ApprovalTask.id.desc()).first())

    def issue(self, instance, user) -> dict | None:
        """Mint this approver's three links for the step the document is
        waiting at now, or None when they must not get any: the document
        is not pending, or this user is not an eligible approver for the
        current level (role, named user, org scope -- the engine's own
        test, so a link is never sent to someone who could not act).

        Any still-active links this user holds for the same step are
        revoked first, so a re-sent email never leaves two valid sets.
        Caller commits.
        """
        from app.core.approval.engine import ApprovalEngine
        from app.core.approval.models import EmailActionToken

        task = self.current_task(instance)
        if task is None or user is None or not user.is_active:
            return None
        if not ApprovalEngine().is_eligible_approver(instance, user):
            return None

        now = _now()
        db.session.execute(
            update(EmailActionToken)
            .where(EmailActionToken.approval_task_id == task.id,
                   EmailActionToken.user_id == user.id,
                   EmailActionToken.status == "ACTIVE")
            .values(status="REVOKED", revoked_at=now,
                    revoke_reason="SUPERSEDED"))
        expires = now + timedelta(hours=self.ttl_hours())
        raws, ids = {}, []
        for action in ACTION_METHODS:
            raw = secrets.token_urlsafe(32)
            row = EmailActionToken(
                token_hash=hash_token(raw),
                approval_instance_id=instance.id, approval_task_id=task.id,
                document_type_id=instance.document_type_id,
                reference_table=instance.reference_table,
                reference_id=instance.reference_id,
                level_number=instance.current_level, user_id=user.id,
                action=action, status="ACTIVE", expires_at=expires)
            db.session.add(row)
            raws[action] = raw
            ids.append(row)
        db.session.flush()
        return {"raw": raws, "ids": [r.id for r in ids], "expires_at": expires}

    def revoke_ids(self, ids, reason) -> None:
        from app.core.approval.models import EmailActionToken
        if not ids:
            return
        db.session.execute(
            update(EmailActionToken)
            .where(EmailActionToken.id.in_(ids),
                   EmailActionToken.status == "ACTIVE")
            .values(status="REVOKED", revoked_at=_now(),
                    revoke_reason=reason))

    # ------------------------------------------------------------- validate

    @staticmethod
    def lookup(raw):
        from app.core.approval.models import EmailActionToken
        if not raw or len(raw) > 200:
            return None
        return EmailActionToken.query.filter_by(
            token_hash=hash_token(raw)).first()

    def _token_state(self, token):
        """Lifecycle of the token itself -- nothing about the document."""
        if token is None:
            return INVALID
        if token.status == "USED":
            return USED
        if token.status == "REVOKED":
            # A sibling link was used: the step was decided through this
            # same email. Saying "processed" is more useful than
            # "revoked", which reads like an administrator intervened.
            return PROCESSED if token.revoke_reason == "SIBLING_USED" \
                else REVOKED
        if _naive(token.expires_at) <= _now():
            return EXPIRED
        return VALID

    def evaluate(self, token, user) -> str:
        """Every condition of section 5.5 except the comment rule, in an
        order that never tells a different signed-in user anything about
        the document."""
        from app.core.approval.engine import ApprovalEngine
        from app.modules.api.approvals import resolve_entry

        if token is None:
            return INVALID
        if user is None:
            return LOGIN_REQUIRED
        if user.id != token.user_id:
            return NOT_YOURS
        if not user.is_active:
            return INACTIVE
        state = self._token_state(token)
        if state != VALID:
            return state

        instance, task = token.instance, token.task
        if (instance is None or task is None
                or task.status != "PENDING"
                or instance.status != "PENDING"
                or instance.current_level != token.level_number
                or instance.document_type_id != token.document_type_id
                or instance.reference_table != token.reference_table
                or instance.reference_id != token.reference_id):
            return PROCESSED

        entry = resolve_entry(token.reference_table)
        if entry is None:
            return INVALID
        if not user.has_permission(entry.permission):
            return FORBIDDEN
        if not ApprovalEngine().is_eligible_approver(instance, user):
            return REASSIGNED
        return VALID

    def status(self, raw) -> Outcome:
        """Pre-sign-in check: says only whether the link itself is still
        usable. Never reveals the document."""
        token = self.lookup(raw)
        state = self._token_state(token)
        if state == VALID:
            return Outcome(LOGIN_REQUIRED, token)
        return Outcome(state, token if state != INVALID else None)

    def preview(self, raw, user) -> Outcome:
        """Read-only. Validates and returns what the approver confirms
        from. Changes nothing -- safe for link scanners and reloads."""
        from app.core.approval.email_action.document_view import (
            build_document_view)
        token = self.lookup(raw)
        code = self.evaluate(token, user)
        if code != VALID:
            self._audit_refusal(token, user, code, stage="preview")
            return Outcome(code, token if code not in (INVALID,
                                                       NOT_YOURS) else None)
        view = build_document_view(token.instance)
        if view is None:
            return Outcome(INVALID)
        return Outcome(VALID, token, data={
            "document": view,
            "approver": {"name": user.full_name, "username": user.username},
            "requires_comment": token.action in ("REJECT", "RETURN"),
            "expires_at": _naive(token.expires_at).isoformat() + "Z",
        })

    # -------------------------------------------------------------- execute

    def execute(self, raw, user, *, remarks=None, confirm=False) -> Outcome:
        """Perform the link's action for the signed-in approver."""
        from app.core.approval.engine import (
            ApprovalEngine, InvalidStateError, NotEligibleApproverError,
            approval_source)
        from app.core.approval.models import (
            ApprovalAction, ApprovalInstance, ApprovalTask, EmailActionToken)
        from app.modules.api.approvals import resolve_entry

        token = self.lookup(raw)
        code = self.evaluate(token, user)
        if code != VALID:
            self._audit_refusal(token, user, code, stage="execute")
            return Outcome(code, token if code not in (INVALID,
                                                       NOT_YOURS) else None)
        if not confirm:
            return Outcome(NOT_CONFIRMED, token)
        note = (remarks or "").strip()
        if len(note) > REMARKS_MAX:
            return Outcome(REFUSED, token, message=(
                f"Comments are limited to {REMARKS_MAX} characters."))
        if token.action == "REJECT" and not note:
            return Outcome(MISSING_REASON, token)
        if token.action == "RETURN" and not note:
            return Outcome(MISSING_COMMENT, token)

        token_id, action = token.id, token.action
        # ---- critical section: lock, re-check, claim, decide, commit ----
        try:
            task = (ApprovalTask.query.filter_by(id=token.approval_task_id)
                    .with_for_update().first())
            token = (EmailActionToken.query.filter_by(id=token_id)
                     .populate_existing().with_for_update().first())
            (ApprovalInstance.query
             .filter_by(id=token.approval_instance_id)
             .populate_existing().with_for_update().first())
            if task is not None:
                db.session.refresh(task)
            code = self.evaluate(token, user)
            if code != VALID:
                db.session.rollback()
                self._audit_refusal(token, user, code, stage="execute")
                return Outcome(code, token)

            now = _now()
            claimed = db.session.execute(
                update(EmailActionToken)
                .where(EmailActionToken.id == token_id,
                       EmailActionToken.status == "ACTIVE")
                .values(status="USED", used_at=now))
            if claimed.rowcount != 1:
                db.session.rollback()
                return Outcome(USED, token)
            # Every other link for this step -- this approver's other two
            # actions AND any other approver's set for the same step.
            db.session.execute(
                update(EmailActionToken)
                .where(EmailActionToken.approval_task_id
                       == token.approval_task_id,
                       EmailActionToken.id != token_id,
                       EmailActionToken.status == "ACTIVE")
                .values(status="REVOKED", revoked_at=now,
                        revoke_reason="SIBLING_USED"))

            entry = resolve_entry(token.reference_table)
            method = getattr(entry.service(), ACTION_METHODS[action])
            # The module's own decision method: the engine records the
            # action (source=EMAIL) and commits -- that commit also
            # commits the claim above, so the decision and the spent
            # link land together or not at all.
            with approval_source("EMAIL"):
                method(token.reference_id, user=user,
                       remarks=note or None)
        except (NotEligibleApproverError,) as exc:
            db.session.rollback()
            if self._was_recorded(token_id):
                return self._finish(token_id, user, note)
            self._audit_refusal(token, user, REASSIGNED, stage="execute")
            return Outcome(REASSIGNED, token, message=str(exc) or None)
        except InvalidStateError as exc:
            db.session.rollback()
            if self._was_recorded(token_id):
                return self._finish(token_id, user, note)
            self._audit_refusal(token, user, PROCESSED, stage="execute")
            return Outcome(PROCESSED, token)
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Email approval failed (token record %s)",
                             token_id)
            if self._was_recorded(token_id):
                return self._finish(token_id, user, note)
            return Outcome(ERROR, token)
        except Exception as exc:  # noqa: BLE001 -- module-level refusal
            db.session.rollback()
            if self._was_recorded(token_id):
                return self._finish(token_id, user, note)
            logger.warning("Email approval refused by workflow (token "
                           "record %s): %s", token_id, exc)
            self._audit_refusal(token, user, REFUSED, stage="execute")
            # Same as the generic approvals API: a business-rule refusal
            # carries a message meant for people. Database errors (above)
            # never reach the user.
            return Outcome(REFUSED, token, message=str(exc)[:300] or None)
        return self._finish(token_id, user, note)

    @staticmethod
    def _was_recorded(token_id) -> bool:
        """After an exception: did the decision commit anyway? (A module
        side effect after the engine's commit can raise; the decision
        stands, exactly as it would on the web screen.)"""
        from app.core.approval.models import EmailActionToken
        db.session.expire_all()
        row = db.session.get(EmailActionToken, token_id)
        return row is not None and row.status == "USED"

    def _finish(self, token_id, user, note) -> Outcome:
        from app.core.approval.email_action.document_view import (
            build_document_view)
        from app.core.approval.models import ApprovalAction, EmailActionToken
        db.session.expire_all()
        token = db.session.get(EmailActionToken, token_id)
        action_row = (ApprovalAction.query
                      .filter_by(instance_id=token.approval_instance_id,
                                 acted_by=user.id, action=token.action,
                                 level_number=token.level_number,
                                 source="EMAIL")
                      .order_by(ApprovalAction.id.desc()).first())
        if action_row is not None and token.approval_action_id is None:
            token.approval_action_id = action_row.id
        self._audit(token, user, token.action, {
            "result": SUCCESS, "comment": note or None,
            "approval_action_id": getattr(action_row, "id", None)})
        db.session.commit()
        view = build_document_view(token.instance) or {}
        return Outcome(SUCCESS, token, data={
            "document": {k: view.get(k) for k in (
                "type_label", "document_number", "status_label",
                "level_label", "view_url")}})

    # --------------------------------------------------------------- resend

    def resend(self, raw, user) -> Outcome:
        """Queue a fresh approval email to the signed-in approver for a
        link that expired (or was replaced). Only for the same person the
        link was sent to, and only while they are still the eligible
        approver of a step that is still pending -- so it can never open
        a second path to a decision someone else now owns. The new
        email's links revoke this approver's old ones when it is sent."""
        token = self.lookup(raw)
        if token is None:
            return Outcome(INVALID)
        if user is None or user.id != token.user_id:
            return Outcome(NOT_YOURS)
        if not self.enabled():
            return Outcome(REFUSED, token, message=(
                "Email approval is not enabled. Please use the FMS "
                "approval screen."))
        if token.status == "USED":
            return Outcome(USED, token)
        instance = token.instance
        task = self.current_task(instance)
        if task is None:
            return Outcome(PROCESSED, token)
        from app.core.approval.engine import ApprovalEngine
        if not ApprovalEngine().is_eligible_approver(instance, user):
            return Outcome(REASSIGNED, token)
        queued = queue_approval_email(instance, user)
        if not queued:
            return Outcome(REFUSED, token, message=(
                "A new approval email is already on its way."))
        return Outcome(SUCCESS, token, message=(
            "A new approval email has been sent to your FMS email "
            "address."))

    # ---------------------------------------------------------------- audit

    def _audit(self, token, user, action, details):
        from app.core.models.audit_log import AuditLog
        try:
            from flask import has_request_context, request
            ip = request.remote_addr if has_request_context() else None
        except Exception:  # noqa: BLE001
            ip = None
        values = {"source": "EMAIL"}
        if token is not None:
            from app.core.reference_resolver import get_document_number
            values.update({
                "token_record_id": token.id,
                "reference_table": token.reference_table,
                "reference_id": token.reference_id,
                "document_number": get_document_number(
                    token.reference_table, token.reference_id),
                "approval_instance_id": token.approval_instance_id,
                "approval_task_id": token.approval_task_id,
                "level_number": token.level_number,
                "link_action": token.action,
                "link_user_id": token.user_id,
            })
        values.update({k: v for k, v in details.items() if v is not None})
        db.session.add(AuditLog(
            table_name="email_approvals",
            record_id=getattr(token, "id", None), action=action[:10],
            new_values=values, user_id=getattr(user, "id", None),
            ip_address=ip))

    def _audit_refusal(self, token, user, code, *, stage):
        """Security-relevant refusals. Never the token or its hash."""
        if code in (VALID, LOGIN_REQUIRED):
            return
        try:
            self._audit(token, user, "DENIED", {"reason": code,
                                                "stage": stage})
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()


def queue_approval_email(instance, user) -> bool:
    """Put one approval-request email for `user` in the outbox (the
    regular, retried, out-of-band delivery). Skipped if an identical one
    is already waiting there. The links are minted at SEND time by the
    outbox drain, so a queued email never carries a link for a step
    that has moved on before it left."""
    from app.modules.system_admin.models import EmailOutbox
    if not user or not user.email:
        return False
    pending = EmailOutbox.query.filter_by(
        to_user_id=user.id, event_code="approval_reminder",
        reference_table=instance.reference_table,
        reference_id=instance.reference_id, status="PENDING").first()
    if pending is not None:
        return False
    from app.core.reference_resolver import get_document_number
    number = get_document_number(instance.reference_table,
                                 instance.reference_id)
    db.session.add(EmailOutbox(
        to_email=user.email, to_user_id=user.id,
        subject=f"[FMS] Approval needed: {number}"[:255],
        event_code="approval_reminder",
        reference_table=instance.reference_table,
        reference_id=instance.reference_id, status="PENDING"))
    db.session.commit()
    return True
