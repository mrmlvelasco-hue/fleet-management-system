"""Emergency Force-Track -- optional module (FMS_FORCE_TRACK_ENABLED).

An authorised fleet officer, from the FMS Field app, orders location
tracking to start on the phone of a vehicle's CURRENT driver, for a
limited time and with a recorded reason. The order reaches the phone by
an FCM push (a wake-up hint only) and by the phone checking
/my/force-track/active whenever the app opens; the phone then runs the
normal Rescue Map tracking service, at the Force-Track interval, until
the order expires or is cancelled. The driver cannot stop it.

Built on what exists, not beside it:
  - points, sessions and the map are the Rescue Map tables
    (vehicle_location_logs / vehicle_tracking_sessions), so a forced
    session shows up everywhere a normal one does;
  - numbering is the Auto Numbering Engine (FTR-YYYY-NNNNNN);
  - the driver's and the requester's bell messages are the Notification
    Engine (rules force_track_requested / force_track_started);
  - every row is in the generic audit trail, plus an append-only
    timeline (force_track_events) of what happened to the order.

Permission codes (registered at import; which ROLES get them is set in
the Roles screen -- nothing here names a role):

  forcetrack.view    see force-track orders and their timeline for
                     vehicles in the user's org scope
  forcetrack.create  issue (and re-send) a force-track order for a
                     vehicle in the user's org scope
  forcetrack.update  cancel an active order

The DRIVER needs nothing extra: the order is addressed to them, and
their points go through the Rescue Map endpoints they already use
(vehiclelocation.create).
"""
from app.core.security.registry import registry

registry.register("forcetrack.view", "forcetrack", "view",
                  "View Emergency Force-Track orders")
registry.register("forcetrack.create", "forcetrack", "create",
                  "Issue an Emergency Force-Track order")
registry.register("forcetrack.update", "forcetrack", "update",
                  "Cancel an Emergency Force-Track order")
