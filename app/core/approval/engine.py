"""Generic Approval Workflow Engine (runtime).

Any module submits a document with a document type code and a reference to
its own record; the engine resolves the path via the Approval Matrix
(Document Type → Amount Range → Matrix → Path → Levels), walks the levels,
validates approver eligibility, records every action, and emits events that
the Notification Engine (Phase 1c) subscribes to. No approval logic ever
lives inside business modules.
"""
import contextvars
from contextlib import contextmanager

from app.extensions import db
from app.core.approval.models import ApprovalInstance, ApprovalAction, ApprovalTask
from app.core.approval.task_service import ApprovalTaskService
from app.modules.approval_config.service import ApprovalMatrixService
from app.modules.document_config.repository import DocumentTypeRepository
from app.modules.user_management.org_scope_service import UserOrgScopeService


#: Channel of the decision being recorded (ApprovalAction.source). None
#: means "the FMS screens" -- the default for every existing caller, so
#: nothing that does not opt in changes. The email-approval path wraps
#: its call to the module's own approve/reject/return in
#: ``with approval_source("EMAIL"):`` rather than every module service
#: growing a new argument just to pass it through.
_approval_source = contextvars.ContextVar("fms_approval_source",
                                          default=None)


@contextmanager
def approval_source(source):
    token = _approval_source.set(source)
    try:
        yield
    finally:
        _approval_source.reset(token)


class NotEligibleApproverError(Exception):
    pass


class InvalidStateError(Exception):
    pass


def approver_label(level) -> str:
    """How an approval level's approver is described, everywhere.

    The approval chain, the mobile approval card and the Approval
    Configuration screen all name an approver the same way because they
    all call this; ApprovalEngine._approver_label() delegates here so
    the wording has exactly one definition.
    """
    if level.approver_type == "USER":
        return f"User: {level.user.full_name}" if level.user else "User: (unassigned)"
    return f"Role: {level.role.name}" if level.role else "Role: (unassigned)"


# Module-level event subscribers: callables (event_name, instance) -> None.
_subscribers: list = []


def publish(name: str, instance) -> None:
    """Send an approval-lifecycle event to every subscriber (the
    Notification Engine among them). Public so a document service can
    raise an event about its own approval instance -- e.g.
    edited_after_submission -- through the same configurable
    notification rules, instead of hard-coding recipients."""
    for cb in _subscribers:
        cb(name, instance)


class ApprovalEngine:
    """Events emitted: submitted, approved_level, approved_final, rejected,
    returned, resubmitted, cancelled."""

    def __init__(self):
        self.doc_types = DocumentTypeRepository()
        self.matrices = ApprovalMatrixService()
        self.tasks = ApprovalTaskService()

    # ---------- events ----------

    def on_event(self, callback) -> None:
        _subscribers.append(callback)

    def _emit(self, name: str, instance: ApprovalInstance) -> None:
        publish(name, instance)

    # ---------- helpers ----------

    def _current_level_def(self, instance: ApprovalInstance):
        for level in instance.approval_path.levels:
            if level.level_number == instance.current_level:
                return level
        raise InvalidStateError("Current level not found on path.")

    def _check_eligible(self, instance: ApprovalInstance, user) -> None:
        level = self._current_level_def(instance)
        if level.approver_type == "USER":
            if level.user_id != user.id:
                raise NotEligibleApproverError(
                    "You are not the designated approver for this level.")
        else:  # ROLE
            if not any(r.id == level.role_id and r.is_active
                       for r in user.roles):
                raise NotEligibleApproverError(
                    "You do not hold the approver role for this level.")
            # F1: Role alone is never sufficient — the user's organizational
            # scope must also cover this transaction's branch/business
            # unit, unless the instance has no recorded org context (full
            # backward compatibility for modules that don't pass one).
            if not UserOrgScopeService().covers(
                    user.id, branch_id=instance.branch_id,
                    business_unit_id=instance.business_unit_id,
                    company_id=instance.company_id):
                raise NotEligibleApproverError(
                    "You hold the approver role, but your organizational "
                    "scope does not cover this transaction's branch/"
                    "business unit/company.")

    def _approver_label(self, level) -> str:
        return approver_label(level)

    def is_eligible_approver(self, instance, user) -> bool:
        """Non-raising, read-only check — safe to call at display time to
        decide whether to show Approve/Reject/Return buttons at all,
        rather than showing them to everyone and only failing on click."""
        if instance is None or user is None:
            return False
        if instance.status != "PENDING" or not instance.approval_path:
            return False
        try:
            self._check_eligible(instance, user)
            return True
        except (NotEligibleApproverError, InvalidStateError):
            return False

    def get_approval_chain(self, instance) -> list:
        """Every level of the resolved path, in order, with its current
        status (APPROVED/REJECTED/RETURNED/CURRENT/WAITING) and who acted
        on it — the full "approval line" showing who has approved and who
        is next, for display on any transaction's detail page."""
        if instance is None or not instance.approval_path:
            return []
        self.repair_instance(instance)
        from app.modules.user_management.models import User

        actions_by_level = {}
        for a in instance.actions:
            if a.action in ("APPROVE", "REJECT", "RETURN"):
                actions_by_level[a.level_number] = a

        status_labels = {"APPROVE": "APPROVED", "REJECT": "REJECTED",
                         "RETURN": "RETURNED"}
        chain = []
        for level in instance.approval_path.levels:
            entry = {
                "level_number": level.level_number,
                "approver_label": self._approver_label(level),
                "status": "WAITING",
                "acted_by_name": None,
                "acted_at": None,
                "remarks": None,
            }
            action = actions_by_level.get(level.level_number)
            resumed = (
                instance.status == "PENDING"
                and action is not None
                and action.action == "RETURN"
                and level.level_number == instance.current_level
            )
            if action and not resumed:
                entry["status"] = status_labels.get(action.action, action.action)
                actor = db.session.get(User, action.acted_by)
                entry["acted_by_name"] = actor.full_name if actor else None
                entry["acted_at"] = action.acted_at
                entry["remarks"] = action.remarks
            elif (level.level_number == instance.current_level
                 and instance.status == "PENDING"):
                entry["status"] = "CURRENT"
                if action and action.action == "RETURN":
                    entry["remarks"] = action.remarks
            chain.append(entry)
        return chain

    def _record(self, instance, action, user, remarks=None) -> None:
        db.session.add(ApprovalAction(
            instance_id=instance.id, level_number=instance.current_level,
            action=action, acted_by=user.id, remarks=remarks,
            source=_approval_source.get()))
        db.session.flush()

    def _lock(self, instance) -> None:
        """Re-read the instance under a row lock before deciding on it.

        Without this, two decisions on the same level arriving together
        (a double-click, a browser retry, two people in the same approver
        role, or an email confirmation racing the web screen) each read
        status=PENDING from their own snapshot and BOTH recorded an
        action. With SELECT ... FOR UPDATE the second waits for the first
        to commit, then sees the instance has moved on and is refused by
        _require_status/_check_eligible like any stale request.

        SQLite (tests, demo) does not render FOR UPDATE; it serialises
        writers at the database level instead, so this is a plain
        refresh there.
        """
        if instance is not None and instance.id is not None:
            db.session.refresh(instance, with_for_update=True)

    def _require_status(self, instance, *allowed) -> None:
        if instance.status not in allowed:
            raise InvalidStateError(
                f"Action not allowed while status is {instance.status}.")

    # ---------- actions ----------

    def _last_return_level(self, instance):
        """Level that sent the document back.

        Older Return rows stored level_number=0 after a bug that zeroed
        current_level. Treat 0 as missing and infer: last APPROVE + 1.
        Query the table so a detached instance still resolves.
        """
        from app.core.approval.models import ApprovalAction
        rows = (ApprovalAction.query
                .filter_by(instance_id=instance.id)
                .order_by(ApprovalAction.id.asc())
                .all())
        last_return_level = None
        last_approve_level = 0
        for a in rows:
            if a.action == "APPROVE" and a.level_number:
                last_approve_level = max(last_approve_level, a.level_number)
            if a.action == "RETURN":
                last_return_level = a.level_number or None
        if last_return_level:
            return last_return_level
        if last_approve_level:
            return last_approve_level + 1
        return None

    def repair_instance(self, instance):
        """Unstick an instance after Return zeroed current_level.

        Do NOT flip a live PENDING instance back to RETURNED — that
        undid resubmit on the next GET and left Level 2 with no task.
        """
        if instance is None:
            return instance
        last_ret = self._last_return_level(instance)
        actions = list(instance.actions or [])
        last = actions[-1] if actions else None
        if last and last.action == "SUBMIT" and instance.status in ("PENDING", "RETURNED"):
            instance.status = "PENDING"
            instance.current_level = (
                instance.current_level
                or last.level_number
                or last_ret
                or 1
            )
            return instance
        if instance.status == "RETURNED" and (not instance.current_level) and last_ret:
            instance.current_level = last_ret
        return instance

    def submit(self, document_type_code, reference_table, reference_id,
               amount=None, user=None, branch_id=None,
               business_unit_id=None, company_id=None,
               document_number=None) -> ApprovalInstance:
        dt = self.doc_types.get_by_code(document_type_code)
        if dt is None:
            raise InvalidStateError(
                f"Unknown document type '{document_type_code}'.")

        # Guard against duplicate submission (e.g. a double-click on
        # Submit before the button disables, or a resubmitted browser
        # tab) creating a second ApprovalInstance -- and therefore a
        # second ApprovalTask -- for the same document. Without this, the
        # same document shows up twice in "For My Action".
        existing_pending = (ApprovalInstance.query
                   .filter_by(reference_table=reference_table,
                             reference_id=reference_id, status="PENDING")
                   .first())
        if existing_pending is not None:
            self.repair_instance(existing_pending)
            if existing_pending.status == "RETURNED":
                return self.resubmit(existing_pending, user)
            return existing_pending
        existing_returned = (ApprovalInstance.query
                   .filter_by(reference_table=reference_table,
                             reference_id=reference_id, status="RETURNED")
                   .order_by(ApprovalInstance.id.desc())
                   .first())
        if existing_returned is not None:
            return self.resubmit(existing_returned, user)

        instance = ApprovalInstance(
            document_type_id=dt.id, reference_table=reference_table,
            reference_id=reference_id, amount=amount,
            branch_id=branch_id, business_unit_id=business_unit_id,
            company_id=company_id,
            submitted_by=user.id if user else None)
        db.session.add(instance)
        db.session.flush()

        if not dt.requires_approval:
            instance.status = "APPROVED"
            instance.current_level = 0
            self._record(instance, "SUBMIT", user)
            db.session.commit()
            self._emit("approved_final", instance)
            return instance

        matrix = self.matrices.resolve(dt.id, amount=amount)
        instance.approval_path_id = matrix.approval_path_id
        instance.status = "PENDING"
        instance.current_level = 1
        self._record(instance, "SUBMIT", user)
        db.session.commit()
        level_1 = self._current_level_def(instance)
        self.tasks.create_for_level(instance, level_1,
                                    document_number=document_number,
                                    requested_by=user.id if user else None)
        db.session.commit()
        self._emit("submitted", instance)
        return instance

    def approve(self, instance, user, remarks=None) -> ApprovalInstance:
        self._lock(instance)
        self._require_status(instance, "PENDING")
        self._check_eligible(instance, user)
        self._record(instance, "APPROVE", user, remarks)
        self.tasks.complete_current(instance, user)
        max_level = max(l.level_number for l in instance.approval_path.levels)
        if instance.current_level >= max_level:
            instance.status = "APPROVED"
            db.session.commit()
            self._emit("approved_final", instance)
        else:
            instance.current_level += 1
            db.session.commit()
            next_level = self._current_level_def(instance)
            self.tasks.create_for_level(
                instance, next_level, requested_by=instance.submitted_by)
            db.session.commit()
            self._emit("approved_level", instance)
        return instance

    def reject(self, instance, user, remarks=None) -> ApprovalInstance:
        self._lock(instance)
        self._require_status(instance, "PENDING")
        self._check_eligible(instance, user)
        self._record(instance, "REJECT", user, remarks)
        self.tasks.complete_current(instance, user)
        instance.status = "REJECTED"
        db.session.commit()
        self._emit("rejected", instance)
        return instance

    def return_document(self, instance, user, remarks=None) -> ApprovalInstance:
        self._lock(instance)
        self._require_status(instance, "PENDING")
        self._check_eligible(instance, user)
        note = (remarks or "").strip()
        if not note:
            raise InvalidStateError(
                "Comments are required when returning a request to the initiator.")
        self._record(instance, "RETURN", user, note)
        self.tasks.complete_current(instance, user)
        instance.status = "RETURNED"
        # Keep current_level so resubmit resumes at the level that
        # returned (L2 asked for an attachment → L2 reviews again).
        db.session.commit()
        self._emit("returned", instance)
        return instance

    def _ensure_pending_task(self, instance):
        from app.core.approval.models import ApprovalTask
        existing = (ApprovalTask.query
                    .filter_by(approval_instance_id=instance.id,
                               level_number=instance.current_level,
                               status="PENDING")
                    .first())
        if existing is not None:
            return existing
        level = self._current_level_def(instance)
        return self.tasks.create_for_level(
            instance, level,
            document_number=getattr(instance, "document_number", None),
            requested_by=instance.submitted_by)

    def resubmit(self, instance, user, remarks=None) -> ApprovalInstance:
        """Initiator sends a returned document back to the returning level.

        L2 returned → L2 reviews again. Level 1 must NOT get a new
        Approve button.
        """
        resume_at = self._last_return_level(instance) or instance.current_level or 1
        if instance.status not in ("RETURNED", "PENDING"):
            self._require_status(instance, "RETURNED")
        instance.status = "PENDING"
        instance.current_level = resume_at
        self._record(instance, "SUBMIT", user, remarks)
        # Drop stray PENDING tasks at other levels (a fallback to L1
        # used to leave a Level 1 inbox item after a Level 2 return).
        from app.core.approval.models import ApprovalTask
        (ApprovalTask.query
         .filter_by(approval_instance_id=instance.id, status="PENDING")
         .filter(ApprovalTask.level_number != resume_at)
         .update({"status": "CANCELLED"}, synchronize_session=False))
        db.session.commit()
        self._ensure_pending_task(instance)
        db.session.commit()
        self._emit("resubmitted", instance)
        return instance

    def cancel(self, instance, user, remarks=None) -> ApprovalInstance:
        self._require_status(instance, "DRAFT", "PENDING", "RETURNED")
        self._record(instance, "CANCEL", user, remarks)
        self.tasks.complete_current(instance, user, outcome_status="CANCELLED")
        self.tasks.cancel_remaining(instance)
        instance.status = "CANCELLED"
        db.session.commit()
        self._emit("cancelled", instance)
        return instance

    def reroute_if_unapproved(self, instance, new_amount, user=None) -> bool:
        """Re-resolve the Approval Matrix and rebuild the chain from
        Level 1 when the document's routing amount changes WHILE
        nothing has been approved yet.

        Narrow, explicitly-confirmed override (2026-11-08, Michael's
        MO-2026-000050 report) of the document-edit-policy's "approval
        is not restarted on edit" rule
        (docs/superpowers/specs/2026-10-12-document-edit-policy-design.md):
        that rule still governs -- and this is a no-op -- the moment
        ANY level has acted (APPROVE/REJECT/RETURN), so an approver's
        decision is never silently invalidated by a later edit. It
        only fires for a document still sitting untouched at Level 1,
        e.g. a cost typo (70,000 instead of 7,000) corrected before
        anyone has approved, which previously left the chain routed to
        the original, wrong amount's (higher) approval levels forever.

        Returns True when the chain actually changed shape (a
        different approval_path_id); False otherwise, including
        "resolved to the same path" (amount is still updated) and "no
        matrix matches the new amount" (left alone rather than
        blocking the edit -- the same defensive stance submit() takes
        elsewhere in this engine).
        """
        if instance is None or instance.status != "PENDING":
            return False
        if any(a.action in ("APPROVE", "REJECT", "RETURN")
               for a in instance.actions):
            return False
        try:
            matrix = self.matrices.resolve(
                instance.document_type_id, amount=new_amount)
        except Exception:
            instance.amount = new_amount
            db.session.commit()
            return False
        instance.amount = new_amount
        if matrix.approval_path_id == instance.approval_path_id:
            db.session.commit()
            return False
        current_task = (ApprovalTask.query
                        .filter_by(approval_instance_id=instance.id,
                                  status="PENDING")
                        .first())
        document_number = (current_task.document_number
                           if current_task else None)
        self.tasks.cancel_remaining(instance)
        instance.approval_path_id = matrix.approval_path_id
        instance.current_level = 1
        db.session.add(ApprovalAction(
            instance_id=instance.id, level_number=1, action="REROUTE",
            acted_by=(user.id if user else instance.submitted_by),
            remarks=f"Amount changed to {new_amount}; re-routed before "
                    f"any approval."))
        db.session.flush()
        db.session.commit()
        level_1 = self._current_level_def(instance)
        self.tasks.create_for_level(
            instance, level_1, document_number=document_number,
            requested_by=instance.submitted_by)
        db.session.commit()
        self._emit("rerouted", instance)
        return True
