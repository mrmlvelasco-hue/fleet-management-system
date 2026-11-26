"""Company Profile service — singleton row management."""
from app.extensions import db
from app.modules.system_admin.models import CompanyProfile


class SingletonError(Exception):
    pass


class CompanyProfileService:
    def get(self) -> CompanyProfile | None:
        return CompanyProfile.query.filter_by(is_active=True).first()

    def save(self, **kwargs) -> CompanyProfile:
        profile = self.get()
        if profile is None:
            profile = CompanyProfile(**kwargs)
            db.session.add(profile)
        else:
            for k, v in kwargs.items():
                setattr(profile, k, v)
        db.session.commit()
        return profile

    def logo_data_uri(self, company: "CompanyProfile | None" = None) -> str | None:
        """The configured logo as a base64 data: URI, for a server-
        rendered print template's <img src>.

        Previously duplicated near-identically in two places in
        transactions/routes.py (one per print-context helper); pulled
        out here, next to the service that already owns
        logo_attachment_id, so every Jinja print template -- not just
        the transaction ones -- can get the same logo the same way
        (see app/templates/print/_header.html, the standard header
        macro this was built for).
        """
        company = company if company is not None else self.get()
        if company is None or not getattr(company, "logo_attachment_id", None):
            return None
        import base64
        from app.core.models.attachment import Attachment
        from app.core.attachments.attachment_service import AttachmentService
        logo_attachment = db.session.get(Attachment, company.logo_attachment_id)
        if logo_attachment is None or not logo_attachment.is_active:
            return None
        logo_bytes = AttachmentService().get_bytes(logo_attachment) or b""
        if not logo_bytes:
            return None
        mime = logo_attachment.mime_type or "image/png"
        return f"data:{mime};base64," + base64.b64encode(logo_bytes).decode("ascii")
