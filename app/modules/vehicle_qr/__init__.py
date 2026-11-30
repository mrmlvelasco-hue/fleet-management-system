"""Vehicle QR Identification -- optional module (FMS_VEHICLE_QR_ENABLED).

A printed sticker carries an opaque token; scanning it in FMS Field opens
the vehicle. See service.py for why the token carries no vehicle data.

Permission codes (registered here so they exist as soon as the module is
imported at startup; which ROLES get them is configured in the Roles
screen, nothing here names a role):

  vehicleqr.generate   create a vehicle's QR code, or replace it (the old
                       sticker stops working)
  vehicleqr.print      view a vehicle's QR and print labels, singly or in
                       bulk

Scanning needs no QR permission of its own: whoever can see the vehicle
in FMS (org scope with vehicle.view, or a current assignment) can scan
its sticker, and nobody else can.
"""
from app.core.security.registry import registry

registry.register("vehicleqr.generate", "vehicleqr", "generate",
                  "Generate or replace vehicle QR codes")
registry.register("vehicleqr.print", "vehicleqr", "print",
                  "View and print vehicle QR labels")
