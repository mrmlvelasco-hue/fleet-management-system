"""Accident & Incident Management -- optional module
(FMS_INCIDENT_MODULE_ENABLED).

Field users report accidents, breakdowns and damage (FMS Field: GPS,
photos, offline); fleet staff investigate, link a corrective Work Order
/ Maintenance Order, and resolve. Status tracking, not an approval
document -- see service.TRANSITIONS.

Permission codes (registered at import; which ROLES get them is set in
the Roles screen -- nothing here names a role):

  incident.view    see incidents about vehicles in the user's scope
  incident.create  report an incident (a vehicle the user can see, or
                   one currently assigned to them)
  incident.update  investigate: move the status, record findings and
                   resolution, link a Work Order / Maintenance Order
  incident.delete  cancel an incident (kept as CANCELLED, never deleted)

The reporter always sees their own reports, and may correct or cancel
one until investigation starts, without any of the above.

Incident types are a Lookup (INCIDENT_TYPE), editable in Lookup
Maintenance; the codes below are only the first-install defaults.
"""
from app.core.security.registry import registry
from app.modules.system_admin.services.lookup_service import (
    registry as lookup_registry)

registry.register("incident.view", "incident", "view",
                  "View accident & incident reports")
registry.register("incident.create", "incident", "create",
                  "Report accidents and incidents")
registry.register("incident.update", "incident", "update",
                  "Investigate and resolve incidents, link work orders")
registry.register("incident.delete", "incident", "delete",
                  "Cancel incident reports (records are kept)")

for _order, (_code, _desc) in enumerate([
        ("ACCIDENT", "Accident"),
        ("BREAKDOWN", "Breakdown"),
        ("VEHICLE_DAMAGE", "Vehicle Damage"),
        ("OTHER", "Other"),
], start=1):
    lookup_registry.register("INCIDENT_TYPE", _code, _desc, _order)
