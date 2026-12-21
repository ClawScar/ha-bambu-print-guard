"""Sensors: verdict, lowest part score, and where the G-code came from."""
from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .binary_sensor import device_info

VERDICTS = [
    "idle",
    "starting",
    "downloading_gcode",
    "watching",
    "part_failed",
    "filament_out_of_place",
    "printer_error",
    "gcode_unavailable",
    "finished",
    "print_failed",
    "error",
]
SOURCES = ["none", "ftp", "cloud"]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    manager = entry.runtime_data
    coordinator = manager.coordinator
    async_add_entities(
        [
            PrintGuardVerdictSensor(coordinator, entry),
            PrintGuardScoreSensor(coordinator, entry),
            PrintGuardSourceSensor(coordinator, entry),
        ]
    )


class _BaseSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry: ConfigEntry, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = device_info(entry)


class PrintGuardVerdictSensor(_BaseSensor):
    """What the guard makes of the current print."""

    _attr_translation_key = "verdict"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = VERDICTS

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "verdict")

    @property
    def suggested_object_id(self) -> str | None:
        return "Verdict"

    @property
    def native_value(self) -> str | None:
        return (self.coordinator.data or {}).get("verdict")

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        return {
            "task": data.get("task"),
            "layer": data.get("layer"),
            "layers": data.get("layers"),
            "failed_parts": data.get("failed_parts", []),
            "part_scores": data.get("scores", {}),
            "part_unclear": data.get("part_unclear", False),
            "filament_out_of_place": data.get("marks", False),
            "message": data.get("message", ""),
            "gcode_source": data.get("source"),
            "connected": data.get("connected", False),
            "calibration": data.get("calibration", {}),
            "last_alert": data.get("last_alert"),
        }


class PrintGuardScoreSensor(_BaseSensor):
    """Lowest share of its outline that the still shows for any part."""

    _attr_translation_key = "lowest_score"
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "lowest_score")

    @property
    def suggested_object_id(self) -> str | None:
        return "Lowest Part Score"

    @property
    def native_value(self) -> float | None:
        return (self.coordinator.data or {}).get("min_score")


class PrintGuardSourceSensor(_BaseSensor):
    """Where the G-code of the current job was fetched from."""

    _attr_translation_key = "gcode_source"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = SOURCES

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "gcode_source")

    @property
    def suggested_object_id(self) -> str | None:
        return "G-code Source"

    @property
    def native_value(self) -> str:
        return (self.coordinator.data or {}).get("source") or "none"
