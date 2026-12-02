"""Environment-based module switches.

Which OPTIONAL modules exist on a deployment is decided by the operator
in .env and applied by restarting (or recreating) the services:

    FMS_INCIDENT_MODULE_ENABLED=true   Accident & Incident Management
    FMS_VEHICLE_QR_ENABLED=true        Vehicle QR Identification
    FMS_FORCE_TRACK_ENABLED=true       Emergency Force-Track

Why not System Parameters
-------------------------
System Parameters are business rules an administrator changes at
runtime from the UI. A module switch is a deployment decision: an
unfinished or unlicensed module must not be one click away from being
switched on by anyone holding `sysparam.update`. So these are read from
the environment ONCE, when the app starts, into
``app.config["FMS_FEATURES"]``. Changing .env therefore needs a
restart -- that is the intended behaviour, not a limitation.

Defaults
--------
Both default to OFF when the variable is missing, empty or unreadable.
An optional module only appears on a server whose .env says so; a
deployment that never heard of it is unaffected.

What "disabled" means
---------------------
Nothing is ever deleted. Disabling hides the module and refuses its API
with one consistent answer (see :func:`feature_disabled_response`);
every row, attachment and history entry stays exactly where it is and
reappears when the module is switched back on.

Enforcement is server-side, in two layers:

1. :func:`install_api_guard` -- an app-level ``before_request`` that
   refuses every path under a disabled module's URL
   prefix. An endpoint someone forgets to decorate is still covered.
2. :func:`feature_required` -- an explicit decorator on each endpoint,
   so the rule is visible where the route is read, and holds for any
   route that lives outside the module's prefix.

Frontends receive the same switches on GET /api/v1/me (``features``) and
use them only to decide what to draw.
"""
from __future__ import annotations

import functools
import logging
import os
from dataclasses import dataclass
from typing import Mapping

from flask import current_app, jsonify, request

log = logging.getLogger(__name__)

#: Spellings that switch a flag ON / OFF. Anything else (a typo, an
#: empty string, an unset variable) leaves the documented default --
#: "ture" must never switch a module on by accident.
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class FeatureSpec:
    """One optional module."""
    #: Environment variable that switches it.
    env_var: str
    #: Shown in the FEATURE_DISABLED message.
    label: str
    #: /api/v1 paths owned by the module. Every path at or below one of
    #: these is refused while the module is disabled.
    api_prefixes: tuple[str, ...]
    #: Value when the variable is missing or unreadable.
    default: bool = False


#: The registry. Key = the name frontends see in /me `features`.
FEATURES: dict[str, FeatureSpec] = {
    "incident": FeatureSpec(
        env_var="FMS_INCIDENT_MODULE_ENABLED",
        label="Accident & Incident Management",
        api_prefixes=("/api/v1/incidents",),
    ),
    "vehicle_qr": FeatureSpec(
        env_var="FMS_VEHICLE_QR_ENABLED",
        label="Vehicle QR Identification",
        api_prefixes=("/api/v1/vehicle-qr",),
    ),
    # Emergency Force-Track: an authorised fleet officer starts location
    # tracking on a driver's phone from the FMS Field app. Device
    # registration (/api/v1/devices) is NOT under this switch -- it is
    # generic push plumbing other modules can use later.
    "force_track": FeatureSpec(
        env_var="FMS_FORCE_TRACK_ENABLED",
        label="Emergency Force-Track",
        api_prefixes=("/api/v1/force-track", "/api/v1/my/force-track"),
    ),
}


def parse_bool(raw: str | None, default: bool) -> bool:
    """Read an environment boolean, falling back to ``default``."""
    if raw is None:
        return default
    value = str(raw).strip().lower()
    if not value:
        return default
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    log.warning("Unrecognised boolean %r; using the default (%s).",
                raw, default)
    return default


def load_features(env: Mapping[str, str] | None = None) -> dict[str, bool]:
    """Every registered flag, read from ``env`` (default: os.environ)."""
    env = os.environ if env is None else env
    return {name: parse_bool(env.get(spec.env_var), spec.default)
            for name, spec in FEATURES.items()}


def is_enabled(name: str) -> bool:
    """Whether optional module ``name`` is switched on for this app.

    Raises KeyError for a name that isn't registered: a misspelt check
    must fail loudly, never quietly read as "disabled".
    """
    if name not in FEATURES:
        raise KeyError(f"Unknown feature flag: {name!r}")
    flags = current_app.config.get("FMS_FEATURES") or {}
    return bool(flags.get(name, False))


def enabled_features() -> dict[str, bool]:
    """All flags, for GET /api/v1/me. Plain booleans only."""
    return {name: is_enabled(name) for name in FEATURES}


def feature_disabled_response(name: str):
    """The one answer every disabled module gives.

    404 rather than 403: the module does not exist on this deployment,
    which is not the same thing as "you lack permission" -- a 403 would
    send someone off to ask for a role that would not help. The body
    carries a stable machine-readable code for clients that want to say
    something specific.
    """
    spec = FEATURES[name]
    return jsonify({
        "error": "feature_disabled",
        "code": "FEATURE_DISABLED",
        "feature": name,
        "message": f"{spec.label} is not enabled on this server.",
    }), 404


def feature_required(name: str):
    """Refuse the decorated view while module ``name`` is disabled.

    Put it OUTSIDE (above) the auth decorator: a disabled module answers
    the same way whoever asks, and does no token work for nothing.
    """
    if name not in FEATURES:
        raise KeyError(f"Unknown feature flag: {name!r}")

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            if not is_enabled(name):
                return feature_disabled_response(name)
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def _under(path: str, prefix: str) -> bool:
    """``path`` is ``prefix`` itself or below it -- whole segments only,
    so /incidents-report is NOT under /incidents."""
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def disabled_feature_for_path(path: str) -> str | None:
    """The disabled module that owns ``path``, if any."""
    for name, spec in FEATURES.items():
        if any(_under(path, p) for p in spec.api_prefixes) \
                and not is_enabled(name):
            return name
    return None


def install_api_guard(app) -> None:
    """Refuse every request under a disabled module's API prefix.

    Installed on the APP, not the /api/v1 blueprint: a blueprint's
    before_request only runs for paths that already match one of its
    routes, so a mistyped or not-yet-written route under the prefix
    would slip past. At app level it runs for every request.
    """
    @app.before_request
    def _refuse_disabled_modules():
        name = disabled_feature_for_path(request.path)
        if name is not None:
            return feature_disabled_response(name)
        return None
