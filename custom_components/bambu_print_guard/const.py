"""Constants for the Bambu Print Guard integration."""
from __future__ import annotations

DOMAIN = "bambu_print_guard"
NAME = "Bambu Print Guard"

CONF_HOST = "host"
CONF_SERIAL = "serial"
CONF_ACCESS_CODE = "access_code"
CONF_NOTIFY_SERVICE = "notify_service"
CONF_CAMERA_ENTITY = "camera_entity"
CONF_CALIBRATE_NEXT = "calibrate_next"
CONF_PAUSE_PART_FAILED = "pause_on_part_failed"
CONF_PAUSE_FILAMENT = "pause_on_filament_out_of_place"
CONF_PAUSE_PRINTER_ERROR = "pause_on_printer_error"
CONF_PAUSE_CHECK_ERROR = "pause_on_error"
PAUSE_OPTIONS = {
    "part_failed": CONF_PAUSE_PART_FAILED,
    "filament_out_of_place": CONF_PAUSE_FILAMENT,
    "printer_error": CONF_PAUSE_PRINTER_ERROR,
    "error": CONF_PAUSE_CHECK_ERROR,
}

EVENT_ALERT = f"{DOMAIN}_alert"
EVENT_NOTIFICATION_ACTION = "mobile_app_notification_action"
PLATFORMS = ["binary_sensor", "sensor"]

# Optional calibration files in <config>/bambu_print_guard/ override the built-in P1S
# pack (camera model, projected toolhead masks, and a plate map learned online):
#   camera.json             fitted camera model
#   toolhead-library.npz    toolhead stills library from the original project
#   plates/<type>.npz       empty-plate libraries, one per plate type
#   alignment.json          last measured camera offset
#   capture/                stills from a calibration capture
#   alerts/calibration.zip  exported calibration pack
CALIBRATION_DIR = DOMAIN

ALERT_TITLE = "Bambu Print Guard"
ALERT_QUIET = 600.0  # seconds between two "filament out of place" alerts of one print
