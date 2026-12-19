"""Constants for the Bambu Print Guard integration."""
from __future__ import annotations

DOMAIN = "bambu_print_guard"
NAME = "Bambu Print Guard"

CONF_HOST = "host"
CONF_SERIAL = "serial"
CONF_ACCESS_CODE = "access_code"
CONF_NOTIFY_SERVICE = "notify_service"
CONF_CAMERA_ENTITY = "camera_entity"

EVENT_ALERT = f"{DOMAIN}_alert"
PLATFORMS = ["binary_sensor", "sensor"]

# Calibration files live in <config>/bambu_print_guard/:
#   camera.json             fitted camera (else the built-in P1S model is used)
#   toolhead-library.npz    toolhead stills library (needed for the full checks)
#   plates/<type>.npz       empty-plate libraries, one per plate type
CALIBRATION_DIR = DOMAIN

ALERT_TITLE = "Bambu Print Guard"
ALERT_QUIET = 600.0  # seconds between two "filament out of place" alerts of one print
