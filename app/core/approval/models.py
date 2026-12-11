"""Runtime approval models: one ApprovalInstance per submitted document,
one ApprovalAction row per state change."""
from datetime import datetime, timezone

from app.extensions import db
from app.core.models.base import BaseModel


class ApprovalInstance(db.Model, BaseModel):
    __tablename__ = "approval_instances"
    document_type_id = db.Column(db.Integer, db.ForeignKey("document_types.id"),
                                 nullable=False)
    approval_path_id = db.Column(db.Integer, db.ForeignKey("approval_paths.id"),
                                 nullable=True)  # NULL when auto-approved
    reference_table = db.Column(db.String(100), nullable=False, index=True)
    reference_id = db.Column(db.Integer, nullable=False, index=True)
    amount = db.Column(db.Numeric(18, 2), nullable=True)
    # Organizational context of the transaction being approved — supplied
    # by the submitting module (same pattern as `amount`). NULL means "no
    # org context recorded", in which case eligibility falls back to
    # role-only matching for full backward compatibility.
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"),
                          nullable=True)
    business_unit_id = db.Column(db.Integer,
                                 db.ForeignKey("business_units.id"),
                                 nullable=True)
    # Stage 3B (D4): the vehicle/transaction's Company at submission time,
    # snapshotted the same way branch_id/business_unit_id already are —
    # NULL means "no company context recorded", same role-only fallback.
    company_id = db.Column(db.Integer, db.ForeignKey("org_companies.id"),
                           nullable=True)
    current_level = db.Column(db.Integer, default=0, nullable=False)
    # DRAFT | PENDING | APPROVED | REJECTED | RETURNED | CANCELLED
    status = db.Column(db.String(12), default="DRAFT", nullable=False, index=True)
    submitted_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    document_type = db.relationship("DocumentType")
    approval_path = db.relationship("ApprovalPath")
    actions = db.relationship("ApprovalAction", backref="instance",
                              order_by="ApprovalAction.id")


    @property
    def is_final_level(self) -> bool:
        """True when the level currently awaiting action is the LAST one
        on this instance's approval path -- i.e. approving now completes
        the document rather than passing it onward.

        Surfaced on the model rather than recomputed in each template so
        the label an approver sees and the decision
        ApprovalEngine.approve() actually makes come from one place. If
        they ever disagreed, the button would promise something the
        engine doesn't do.

        Defensive: an instance with no path, or a path with no levels,
        reports False. A missing configuration must not make the button
        claim finality it can't deliver.
        """
        path = self.approval_path
        if path is None or not path.levels:
            return False
        try:
            return self.current_level >= max(
                lvl.level_number for lvl in path.levels)
        except (TypeError, ValueError):
            return False


class ApprovalAction(db.Model, BaseModel):
    __tablename__ = "approval_actions"
    instance_id = db.Column(db.Integer, db.ForeignKey("approval_instances.id"),
                            nullable=False)
    level_number = db.Column(db.Integer, nullable=False)
    # SUBMIT | APPROVE | REJECT | RETURN | CANCEL
    action = db.Column(db.String(10), nullable=False)
    acted_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    remarks = db.Column(db.String(500))
    # Channel the decision came through. NULL = the FMS screens (web,
    # legacy Jinja or mobile) -- every row written before email approval
    # existed, and every row still written by those screens. "EMAIL" =
    # confirmed from an email approval link (EmailActionToken). Set by
    # ApprovalEngine._record() from approval_source(), so no module
    # service needed a new parameter.
    source = db.Column(db.String(10), nullable=True)
    acted_at = db.Column(db.DateTime,
                         default=lambda: datetime.now(timezone.utc),
                         nullable=False)


class ApprovalTask(db.Model, BaseModel):
    """Generic Approval Task / Inbox entity (F2) — one row per pending (or
    completed/cancelled) approval level, across every module. This is the
    single, reusable query behind the "For My Action" worklist; no module
    needs its own pending-approval query. Fully managed by the
    ApprovalEngine — never created/updated directly by business modules.
    """
    __tablename__ = "approval_tasks"
    approval_instance_id = db.Column(db.Integer,
                                     db.ForeignKey("approval_instances.id"),
                                     nullable=False)
    level_number = db.Column(db.Integer, nullable=False)
    document_type_id = db.Column(db.Integer, db.ForeignKey("document_types.id"),
                                 nullable=False)
    document_number = db.Column(db.String(40), nullable=True)
    reference_table = db.Column(db.String(100), nullable=False)
    reference_id = db.Column(db.Integer, nullable=False)
    assigned_role_id = db.Column(db.Integer, db.ForeignKey("roles.id"),
                                 nullable=True)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                                 nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"),
                          nullable=True)
    # Stage 3D: Company counterpart of branch_id, mirroring the snapshot
    # ApprovalInstance.company_id already carries (D7) so a task can be
    # matched on Company once Branch is retired.
    company_id = db.Column(db.Integer,
                           db.ForeignKey("org_companies.id"),
                           nullable=True, index=True)
    business_unit_id = db.Column(db.Integer,
                                 db.ForeignKey("business_units.id"),
                                 nullable=True)
    # PENDING | COMPLETED | CANCELLED
    status = db.Column(db.String(12), default="PENDING", nullable=False,
                      index=True)
    requested_by = db.Column(db.Integer, db.ForeignKey("users.id"),
                             nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    completed_by = db.Column(db.Integer, db.ForeignKey("users.id"),
                             nullable=True)

    instance = db.relationship("ApprovalInstance", backref="tasks")
    document_type = db.relationship("DocumentType")
    assigned_role = db.relationship("Role")
    assigned_user = db.relationship("User", foreign_keys=[assigned_user_id])
    requester = db.relationship("User", foreign_keys=[requested_by])


class EmailActionToken(db.Model, BaseModel):
    """One single-use, action-bound credential carried by an approval
    email's Approve / Disapprove / Return button.

    Only a SHA-256 of the random token is stored; the raw value exists
    in the email alone. A row is bound to exactly one approval task
    (instance + level), one approver, and one action, so an Approve link
    can never be replayed as a Disapprove, used by someone else, or used
    after the step it was issued for has moved on.

    Opening the link proves nothing by itself: execution additionally
    needs the approver's own FMS sign-in, an explicit confirmation POST,
    and every approval rule re-checked by the existing ApprovalEngine.
    See app/core/approval/email_action/service.py.

    Lifecycle history (issued / used / revoked) lives here; the decision
    itself is recorded in approval_actions like any other approval, with
    source="EMAIL". The two are linked by approval_action_id.
    """
    __tablename__ = "email_action_tokens"
    token_hash = db.Column(db.String(64), nullable=False, unique=True,
                           index=True)
    approval_instance_id = db.Column(
        db.Integer, db.ForeignKey("approval_instances.id"), nullable=False,
        index=True)
    approval_task_id = db.Column(
        db.Integer, db.ForeignKey("approval_tasks.id"), nullable=False,
        index=True)
    document_type_id = db.Column(db.Integer,
                                 db.ForeignKey("document_types.id"),
                                 nullable=False)
    reference_table = db.Column(db.String(100), nullable=False)
    reference_id = db.Column(db.Integer, nullable=False)
    level_number = db.Column(db.Integer, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                        nullable=False, index=True)
    # APPROVE | REJECT | RETURN -- the ApprovalAction vocabulary.
    action = db.Column(db.String(10), nullable=False)
    # ACTIVE | USED | REVOKED. Expiry is not a status: it is derived from
    # expires_at at check time, so no job has to run for a link to die.
    status = db.Column(db.String(10), nullable=False, default="ACTIVE",
                       index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    # SUPERSEDED (a newer email replaced it) | SIBLING_USED (another of
    # this step's links was used) | SEND_FAILED (its email never left)
    revoke_reason = db.Column(db.String(20), nullable=True)
    approval_action_id = db.Column(
        db.Integer, db.ForeignKey("approval_actions.id"), nullable=True)

    instance = db.relationship("ApprovalInstance")
    task = db.relationship("ApprovalTask")
    document_type = db.relationship("DocumentType")
    user = db.relationship("User", foreign_keys=[user_id])
