"""HTTP security response headers (v316 security audit, SEC-09).

Before v316 Flask set none of these, and neither did the nginx in front
of the React app. Two consequences mattered in practice:

* Files served back from the API (company logo, lookup pictures, the
  public login picture) carry the Content-Type the UPLOADER's browser
  claimed. An SVG or HTML file uploaded under an image name would be
  rendered as a document on the API's origin -- which, behind nginx, is
  the SAME origin as the React app, so a script inside it could call
  /api/v1/auth/refresh with the victim's cookie.
* Nothing stopped the app from being framed by another site
  (clickjacking an Approve button).

The API never needs to execute script or be framed, so every /api/
response gets a locked-down CSP with `sandbox`: even if an active file
slipped through, a browser navigating to it renders it in an opaque,
script-less origin. `nosniff` stops content-type guessing everywhere.

These are set with setdefault, so a route that deliberately sets its own
value (e.g. Cache-Control on an APK download) keeps it.
"""
from flask import request

API_PREFIX = "/api/"

#: For JSON and file responses: no script, no plugins, no framing, and a
#: sandboxed (unique, script-less) origin if a browser renders it.
API_CSP = "default-src 'none'; frame-ancestors 'none'; sandbox"

#: Legacy server-rendered pages: same-origin assets only. 'unsafe-inline'
#: is kept because the Jinja templates use inline <script>/<style>
#: blocks; the meaningful protections here are framing and plugins.
PAGE_CSP = ("default-src 'self'; img-src 'self' data: blob:; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; font-src 'self' data:; "
            "object-src 'none'; base-uri 'self'; form-action 'self'; "
            "frame-ancestors 'self'")


def apply_security_headers(response):
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault("Permissions-Policy",
                       "camera=(self), geolocation=(self), microphone=()")
    if request.path.startswith(API_PREFIX):
        headers.setdefault("Content-Security-Policy", API_CSP)
        headers.setdefault("X-Frame-Options", "DENY")
        # Tokens and personal data travel in API bodies; a shared proxy
        # or the browser's disk cache has no business keeping them.
        # Routes that WANT caching (the versioned login picture) already
        # set their own Cache-Control, which setdefault leaves alone.
        headers.setdefault("Cache-Control", "no-store")
    else:
        headers.setdefault("Content-Security-Policy", PAGE_CSP)
        headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return response


def init_security_headers(app):
    app.after_request(apply_security_headers)
