"""Settings that apply only to the native (mobile) API channel.

The field app's screens are built for a handful of recent records, not
a growing multi-year history -- unlike the FMS Web list pages, which
page through everything. MOBILE_INCIDENT_HISTORY_DAYS caps how far
back a native session's incident list reaches; FMS Web (never a
"client": "native" token -- see auth.issue_token) always sees the
full, unfiltered history regardless of this value.

Same defensive shape as session_settings.py: a misconfigured or
missing parameter degrades to a safe default rather than breaking the
endpoint or silently showing nothing.
"""
from flask import g

from app.modules.system_admin.services.system_parameter_service import (
    SystemParameterService)

#: Used when the parameter is missing, unreadable, or out of range.
FALLBACK_MOBILE_INCIDENT_HISTORY_DAYS = 30

#: Below this, a typo (e.g. "3" meaning "30") would hide nearly every
#: open incident from the very person who has to act on it.
_MIN_INCIDENT_HISTORY_DAYS = 7


def mobile_incident_history_days() -> int:
    cached = getattr(g, "_fms_mobile_incident_days", None)
    if cached is not None:
        return cached

    try:
        value = SystemParameterService().get(
            "MOBILE_INCIDENT_HISTORY_DAYS",
            default=FALLBACK_MOBILE_INCIDENT_HISTORY_DAYS)
        days = int(value)
        if days < _MIN_INCIDENT_HISTORY_DAYS:
            days = FALLBACK_MOBILE_INCIDENT_HISTORY_DAYS
    except Exception:
        days = FALLBACK_MOBILE_INCIDENT_HISTORY_DAYS

    g._fms_mobile_incident_days = days
    return days
