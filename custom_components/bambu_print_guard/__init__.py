"""Bambu Print Guard: check a P1S print against its G-code, without AI or cloud fees."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

from .const import (
    CALIBRATION_DIR,
    CONF_ACCESS_CODE,
    CONF_CAMERA_ENTITY,
    CONF_HOST,
    CONF_NOTIFY_SERVICE,
    CONF_SERIAL,
    DOMAIN,
    EVENT_NOTIFICATION_ACTION,
    PLATFORMS,
)

_LOGGER = logging.getLogger(__name__)


async def _async_update_listener(hass: "HomeAssistant", entry: "ConfigEntry") -> None:
    manager = getattr(entry, "runtime_data", None)
    if manager is not None and not manager.needs_reload():
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: "HomeAssistant", entry: "ConfigEntry") -> bool:
    """Set up one printer from its config entry."""
    from .coordinator import PrintGuardCoordinator
    from .manager import PrintGuardManager

    base_dir = Path(hass.config.path(CALIBRATION_DIR))
    alerts_dir = base_dir / "alerts"
    await hass.async_add_executor_job(lambda: alerts_dir.mkdir(parents=True, exist_ok=True))

    domain_data = hass.data.setdefault(DOMAIN, {})
    if not domain_data.get("static_registered") and getattr(hass, "http", None) is not None:
        try:
            from homeassistant.components.http import StaticPathConfig

            await hass.http.async_register_static_paths(
                [StaticPathConfig(f"/{DOMAIN}", str(alerts_dir), False)]
            )
            domain_data["static_registered"] = True
        except Exception:  # images stay optional
            _LOGGER.warning("Alarmbilder können nicht über HTTP bereitgestellt werden", exc_info=True)

    coordinator = PrintGuardCoordinator(hass, entry)
    options = entry.options
    data = entry.data
    manager = PrintGuardManager(
        hass,
        entry,
        coordinator,
        host=data[CONF_HOST],
        serial=data[CONF_SERIAL],
        access_code=options.get(CONF_ACCESS_CODE) or data[CONF_ACCESS_CODE],
        notify_service=options.get(CONF_NOTIFY_SERVICE, ""),
        camera_entity=options.get(CONF_CAMERA_ENTITY, ""),
        base_dir=base_dir,
    )
    entry.runtime_data = manager

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    manager.start()
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_NOTIFICATION_ACTION, manager.handle_notification_action)
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    _LOGGER.info(
        "Bambu Print Guard gestartet für %s (%s)", data[CONF_SERIAL], data[CONF_HOST]
    )
    return True


async def async_unload_entry(hass: "HomeAssistant", entry: "ConfigEntry") -> bool:
    """Unload one printer."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        manager = getattr(entry, "runtime_data", None)
        if manager is not None:
            await hass.async_add_executor_job(manager.stop)
    return unload_ok
