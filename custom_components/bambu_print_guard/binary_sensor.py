"""Binary sensor: is a problem detected on the current print?"""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_SERIAL, DOMAIN


def device_info(entry: ConfigEntry) -> DeviceInfo:
    serial = entry.data.get(CONF_SERIAL, "")
    return DeviceInfo(
        identifiers={(DOMAIN, serial)},
        manufacturer="Bambu Lab",
        model="P1S",
        name="Bambu Print Guard",
        serial_number=serial,
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    manager = entry.runtime_data
    async_add_entities([PrintGuardProblemSensor(manager.coordinator, entry)])


class PrintGuardProblemSensor(CoordinatorEntity, BinarySensorEntity):
    """On when a part fell, filament is out of place, the printer reports an error, or
    the checks could not run."""

    _attr_has_entity_name = True
    _attr_translation_key = "problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_problem"
        self._attr_device_info = device_info(entry)

    @property
    def suggested_object_id(self) -> str | None:
        return "Problem"

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("problem"))

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        return {
            "verdict": data.get("verdict"),
            "task": data.get("task"),
            "layer": data.get("layer"),
            "layers": data.get("layers"),
            "failed_parts": data.get("failed_parts", []),
            "message": data.get("message", ""),
            "last_alert": data.get("last_alert"),
        }
