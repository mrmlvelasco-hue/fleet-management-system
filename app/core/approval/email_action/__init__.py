"""Secure email-based approval (v329).

An approver receives an HTML email for a document waiting at their
approval level, with Approve / Disapprove / Return to Initiator buttons.
Each button carries a single-use, action-bound token; opening it only
shows a confirmation page. The decision itself still needs the approver's
own FMS sign-in, an explicit confirmation POST, and passes through the
same module service -> ApprovalEngine path as every other approval.

    document_view.py  what an approver reads, for every approvable type
    service.py        token issue / validate / execute / resend
    mailer.py         the approval email (HTML + plain text)
"""
