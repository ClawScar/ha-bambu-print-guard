"""Config and options flow for Bambu Print Guard."""
from __future__ import annotations

import logging
from pathlib import Path

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CALIBRATION_DIR,
    CONF_ACCESS_CODE,
    CONF_CALIBRATE_NEXT,
    CONF_CAMERA_ENTITY,
    CONF_HOST,
    CONF_NOTIFY_SERVICE,
    CONF_SERIAL,
    DOMAIN,
    PAUSE_OPTIONS,
)
from .local import AuthError, SerialMismatch, probe

_LOGGER = logging.getLogger(__name__)

ACCESS_CODE_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)
DEFAULT_CAMERA = Path(__file__).resolve().parent / "cameras" / "p1s.json"


def _normalize_service(value: str | None) -> str:
    name = (value or "").strip()
    if name.startswith("notify."):
        name = name[len("notify."):]
    return name


def _notify_selector(hass, current: str | None = ""):
    """Dropdown of existing notify services; typing another name stays allowed."""
    names = sorted(hass.services.async_services().get("notify", {}))
    options = [f"notify.{name}" for name in names]
    value = (current or "").strip()
    if value:
        full = value if value.startswith("notify.") else f"notify.{value}"
        if full not in options:
            options.append(full)
        value = full
    if not options:
        return selector.TextSelector()
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            custom_value=True,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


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
                ): _notify_selector(
                    self.hass, (user_input or {}).get(CONF_NOTIFY_SERVICE, "")
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return BambuPrintGuardOptionsFlow()


class BambuPrintGuardOptionsFlow(config_entries.OptionsFlow):
    """Options menu: connection/notification settings and calibration."""

    def _base_dir(self) -> Path:
        return Path(self.hass.config.path(CALIBRATION_DIR))

    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init",
            menu_options=["settings", "pause", "calibration"],
        )

    async def async_step_settings(self, user_input=None):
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
                    **current,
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
                ): _notify_selector(
                    self.hass,
                    (user_input or {}).get(
                        CONF_NOTIFY_SERVICE, current.get(CONF_NOTIFY_SERVICE, "")
                    ),
                ),
                vol.Optional(
                    CONF_CAMERA_ENTITY,
                    default=(user_input or {}).get(
                        CONF_CAMERA_ENTITY, current.get(CONF_CAMERA_ENTITY, "")
                    ),
                ): str,
                vol.Optional(CONF_ACCESS_CODE): ACCESS_CODE_SELECTOR,
            }
        )
        return self.async_show_form(step_id="settings", data_schema=schema, errors=errors)

    async def async_step_pause(self, user_input=None):
        current = self.config_entry.options
        if user_input is not None:
            options = {**current}
            for key in PAUSE_OPTIONS.values():
                options[key] = bool(user_input.get(key, False))
            return self.async_create_entry(title="", data=options)
        schema = vol.Schema(
            {
                vol.Optional(key, default=bool(current.get(key, False))): bool
                for key in PAUSE_OPTIONS.values()
            }
        )
        return self.async_show_form(step_id="pause", data_schema=schema)

    def _calibration_summary(self) -> str:
        from .engine.calibration import ALIGN_OK, load_alignment

        base = self._base_dir()
        cam = "eigenes Kameramodell" if (base / "camera.json").is_file() else "eingebautes P1S-Modell"
        th = "eigene Library" if (base / "toolhead-library.npz").is_file() else "eingebaut (aus dem G-Code)"
        plates = base / "plates"
        pl = "eigene Leerplatte" if plates.is_dir() and any(plates.glob("*.npz")) else "lernt selbst"
        align = load_alignment(base)
        if align:
            if align.get("ok"):
                state = "in Ordnung"
            elif float(align.get("shift", 0) or 0) > ALIGN_OK:
                state = "zu groß"
            else:
                state = "unsicher, zu wenige Umrisse erkannt"
            a = f"letzter Kamera-Abgleich: Versatz {align.get('shift', 0)} px ({state})"
        else:
            a = "Kamera-Abgleich: noch nicht gemessen"
        return f"Kamera: {cam} · Druckkopf: {th} · Druckbett: {pl} · {a}"

    async def _import_pack_file(self, base: Path, value: str):
        """Import a ZIP: the frontend hands over a file_upload ID (a UUID), while tests
        and API users may pass a readable path directly."""
        from .engine import calibration as calibration_mod

        path = Path(str(value))
        if path.is_file():
            return await self.hass.async_add_executor_job(calibration_mod.import_pack, base, path)
        from homeassistant.components.file_upload import process_uploaded_file

        with process_uploaded_file(self.hass, value) as uploaded:
            return await self.hass.async_add_executor_job(
                calibration_mod.import_pack, base, str(uploaded)
            )

    async def async_step_calibration(self, user_input=None):
        from .engine import calibration as calibration_mod

        errors: dict[str, str] = {}
        current = self.config_entry.options
        base = self._base_dir()
        if user_input is not None:
            try:
                if user_input.get("import_file"):
                    await self._import_pack_file(base, user_input["import_file"])
                if user_input.get("apply_alignment"):
                    align = calibration_mod.load_alignment(base)
                    if not align:
                        errors["apply_alignment"] = "no_alignment"
                    else:
                        await self.hass.async_add_executor_job(
                            calibration_mod.apply_alignment, base, DEFAULT_CAMERA, align
                        )
                if user_input.get("export_pack") and not errors:
                    target, added = await self.hass.async_add_executor_job(
                        calibration_mod.export_pack, base, base / "alerts"
                    )
                    _LOGGER.info(
                        "Kalibrierpaket mit %d Dateien bereit: %s", len(added), target
                    )
                    try:
                        if self.hass.services.has_service("persistent_notification", "create"):
                            await self.hass.services.async_call(
                                "persistent_notification",
                                "create",
                                {
                                    "title": "Bambu Print Guard – Kalibrierpaket",
                                    "message": (
                                        f"Kalibrierpaket mit {len(added)} Dateien bereit: "
                                        f"`/{DOMAIN}/calibration.zip` (Datei: `{target}`)."
                                    ),
                                    "notification_id": f"{DOMAIN}_calibration_export",
                                },
                                blocking=False,
                            )
                    except Exception:  # notification is a convenience only
                        _LOGGER.debug("Hinweis zum Kalibrierpaket nicht möglich", exc_info=True)
            except (ValueError, KeyError) as error:
                _LOGGER.warning("Kalibrierpaket konnte nicht gelesen werden: %s", error)
                if user_input.get("import_file"):
                    errors["import_file"] = "invalid_pack"
                else:
                    errors["base"] = "calibration_failed"
            except OSError:
                _LOGGER.exception("Kalibrierung konnte nicht geändert werden")
                errors["base"] = "calibration_failed"
            if not errors:
                options = {
                    **current,
                    CONF_CALIBRATE_NEXT: bool(user_input.get(CONF_CALIBRATE_NEXT, False)),
                }
                return self.async_create_entry(title="", data=options)
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_CALIBRATE_NEXT,
                    default=(user_input or {}).get(
                        CONF_CALIBRATE_NEXT, current.get(CONF_CALIBRATE_NEXT, False)
                    ),
                ): bool,
                vol.Optional("apply_alignment", default=False): bool,
                vol.Optional("export_pack", default=False): bool,
                vol.Optional("import_file"): selector.FileSelector(
                    selector.FileSelectorConfig(accept=".zip")
                ),
            }
        )
        return self.async_show_form(
            step_id="calibration",
            data_schema=schema,
            errors=errors,
            description_placeholders={"status": self._calibration_summary()},
        )
