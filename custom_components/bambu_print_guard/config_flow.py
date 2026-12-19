"""Config and options flow for Bambu Print Guard."""
from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ACCESS_CODE,
    CONF_CAMERA_ENTITY,
    CONF_HOST,
    CONF_NOTIFY_SERVICE,
    CONF_SERIAL,
    DOMAIN,
)
from .local import AuthError, SerialMismatch, probe

_LOGGER = logging.getLogger(__name__)

ACCESS_CODE_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)


def _normalize_service(value: str | None) -> str:
    name = (value or "").strip()
    if name.startswith("notify."):
        name = name[len("notify."):]
    return name


class BambuPrintGuardConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Add a Bambu Lab P1S in cloud mode."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            serial = user_input[CONF_SERIAL].strip()
            code = user_input[CONF_ACCESS_CODE].strip()
            notify = _normalize_service(user_input.get(CONF_NOTIFY_SERVICE))
            await self.async_set_unique_id(serial)
            self._abort_if_unique_id_configured()
            try:
                await self.hass.async_add_executor_job(probe, host, serial, code)
            except SerialMismatch:
                errors[CONF_SERIAL] = "serial_mismatch"
            except AuthError:
                errors[CONF_ACCESS_CODE] = "invalid_auth"
            except Exception:  # noqa: BLE001 - shown as cannot_connect
                _LOGGER.debug("Verbindungsprüfung zum Drucker fehlgeschlagen", exc_info=True)
                errors["base"] = "cannot_connect"
            else:
                if notify and not self.hass.services.has_service("notify", notify):
                    errors[CONF_NOTIFY_SERVICE] = "service_not_found"
                else:
                    return self.async_create_entry(
                        title=f"Bambu Lab P1S ({serial[-6:]})",
                        data={
                            CONF_HOST: host,
                            CONF_SERIAL: serial,
                            CONF_ACCESS_CODE: code,
                        },
                        options={CONF_NOTIFY_SERVICE: notify},
                    )
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=(user_input or {}).get(CONF_HOST, "")): str,
                vol.Required(CONF_SERIAL, default=(user_input or {}).get(CONF_SERIAL, "")): str,
                vol.Required(CONF_ACCESS_CODE): ACCESS_CODE_SELECTOR,
                vol.Optional(
                    CONF_NOTIFY_SERVICE,
                    default=(user_input or {}).get(CONF_NOTIFY_SERVICE, ""),
                ): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return BambuPrintGuardOptionsFlow()


class BambuPrintGuardOptionsFlow(config_entries.OptionsFlow):
    """Change the Companion notification service and the access code."""

    async def async_step_init(self, user_input=None):
        errors: dict[str, str] = {}
        current = self.config_entry.options
        data = self.config_entry.data
        if user_input is not None:
            notify = _normalize_service(user_input.get(CONF_NOTIFY_SERVICE))
            new_code = (user_input.get(CONF_ACCESS_CODE) or "").strip()
            camera_entity = (user_input.get(CONF_CAMERA_ENTITY) or "").strip()
            if camera_entity and self.hass.states.get(camera_entity) is None:
                errors[CONF_CAMERA_ENTITY] = "camera_not_found"
            elif notify and not self.hass.services.has_service("notify", notify):
                errors[CONF_NOTIFY_SERVICE] = "service_not_found"
            else:
                options = {
                    CONF_NOTIFY_SERVICE: notify,
                    CONF_CAMERA_ENTITY: camera_entity,
                }
                if not new_code and current.get(CONF_ACCESS_CODE):
                    options[CONF_ACCESS_CODE] = current[CONF_ACCESS_CODE]
                if not new_code:
                    return self.async_create_entry(title="", data=options)
                try:
                    await self.hass.async_add_executor_job(
                        probe, data[CONF_HOST], data[CONF_SERIAL], new_code
                    )
                except SerialMismatch:
                    errors[CONF_ACCESS_CODE] = "serial_mismatch"
                except AuthError:
                    errors[CONF_ACCESS_CODE] = "invalid_auth"
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Verbindungsprüfung mit neuem Zugangscode fehlgeschlagen", exc_info=True)
                    errors["base"] = "cannot_connect"
                else:
                    options[CONF_ACCESS_CODE] = new_code
                    return self.async_create_entry(title="", data=options)
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_NOTIFY_SERVICE,
                    default=(user_input or {}).get(
                        CONF_NOTIFY_SERVICE, current.get(CONF_NOTIFY_SERVICE, "")
                    ),
                ): str,
                vol.Optional(
                    CONF_CAMERA_ENTITY,
                    default=(user_input or {}).get(
                        CONF_CAMERA_ENTITY, current.get(CONF_CAMERA_ENTITY, "")
                    ),
                ): str,
                vol.Optional(CONF_ACCESS_CODE): ACCESS_CODE_SELECTOR,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
