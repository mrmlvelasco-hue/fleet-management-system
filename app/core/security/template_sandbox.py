"""Rendering for ADMIN-EDITABLE Jinja templates (v316 audit, SEC-03).

Email templates are edited in System Administration and stored in the
database. They were rendered with a plain `jinja2.Template(src)`, which
evaluates arbitrary Python attribute chains: a template body such as
``{{ cycler.__init__.__globals__.os.popen('id').read() }}`` executes a
shell command inside the web or scheduler container. Holding the
email-template edit permission therefore meant holding code execution on
the server, a far larger capability than the permission describes.

SandboxedEnvironment renders the same template language -- variables,
filters, loops, conditionals, ordinary attribute access -- but refuses
the underscore/internal attribute access those escapes depend on.
autoescape stays OFF, exactly as plain Template had it, so every
existing template renders byte-for-byte the same (they already apply
`|e` to user-entered values where HTML matters).
"""
from jinja2.sandbox import SandboxedEnvironment

_ENV = SandboxedEnvironment(autoescape=False)


def render_admin_template(source, **context) -> str:
    """Render an administrator-authored template string safely."""
    return _ENV.from_string(source or "").render(**context)
