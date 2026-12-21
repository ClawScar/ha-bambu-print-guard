"""Data update coordinator for Bambu Print Guard (pushed from the manager)."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def initial_snapshot() -> dict[str, Any]:
    """The data the entities show before the manager has seen the printer."""
    return {
        "verdict": "idle",
        "problem": False,
        "min_score": None,
        "source": "none",
        "task": None,
        "layer": None,
        "layers": None,
        "failed_parts": [],
        "scores": {},
        "looks": 0,
        "marks": False,
        "part_unclear": False,
        "message": "",
        "last_alert": None,
        "connected": False,
        "calibration": {},
    }


class PrintGuardCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Holds the last snapshot; the manager pushes a new one on changes."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=f"{DOMAIN} {entry.entry_id}", update_interval=None)
        self.data = initial_snapshot()

    async def _async_update_data(self) -> dict[str, Any]:
        return self.data
