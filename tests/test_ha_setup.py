"""Home Assistant setup, entities, config flow and options flow with a stand-in printer.

Needs Home Assistant and pytest-homeassistant-custom-component; skipped otherwise.
"""
from __future__ import annotations

import asyncio
import io
import tempfile
import zipfile

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import SOURCE_USER  # noqa: E402
import shutil  # noqa: E402
from pathlib import Path  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.bambu_print_guard import config_flow, local  # noqa: E402
from custom_components.bambu_print_guard.const import (  # noqa: E402
    CONF_ACCESS_CODE,
    CONF_CALIBRATE_NEXT,
    CONF_CAMERA_ENTITY,
    CONF_HOST,
    CONF_NOTIFY_SERVICE,
    CONF_PAUSE_CHECK_ERROR,
    CONF_PAUSE_FILAMENT,
    CONF_PAUSE_PART_FAILED,
    CONF_PAUSE_PRINTER_ERROR,
    CONF_SERIAL,
    DOMAIN,
)

import stand_in  # noqa: E402

LAYERS = 120


def job(layers=LAYERS):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Metadata/plate_1.gcode", f"; total layer number: {layers}\nG28\n")
    return out.getvalue()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(hass, enable_custom_integrations):
    base = Path(hass.config.path(DOMAIN))
    shutil.rmtree(base, ignore_errors=True)
    yield
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
async def fakes(hass, monkeypatch, socket_enabled):
    folder = tempfile.TemporaryDirectory()
    ca, crt, key = stand_in.certificate(folder.name)
    there = stand_in.StandIn(
        crt, key,
        dict(gcode_state="PREPARE", stg_cur=1, layer_num=0, total_layer_num=LAYERS,
             subtask_name="Two posts", gcode_file="", print_error=0, hms=[], s_obj=[]),
        None, {"/Two posts.gcode.3mf": job()},
    )
    from PIL import Image

    tiny = io.BytesIO()
    Image.new("RGB", (32, 18), (80, 80, 80)).save(tiny, "JPEG")
    tiny_jpeg = tiny.getvalue()
    there.still = lambda: tiny_jpeg
    old_retry, old_first = local.RETRY, local.FIRST
    local.RETRY, local.FIRST = (0.1, 0.2), 2

    real_printer = local.Printer

    def make_printer(host, serial, code, ca_path=None, ports=None):
        return real_printer("127.0.0.1", serial, code, ca, there.ports)

    monkeypatch.setattr(local, "Printer", make_printer)
    yield there
    there.stop()
    local.RETRY, local.FIRST = old_retry, old_first
    folder.cleanup()


async def wait_state(hass, entity_id, wanted, timeout=30.0):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        if state is not None and (wanted is None or state.state == wanted):
            return state
        await asyncio.sleep(0.1)
    raise AssertionError(f"{entity_id} did not become {wanted!r}: {hass.states.get(entity_id)}")


async def test_setup_entities_options_and_unload(hass, fakes):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=stand_in.SERIAL,
        data={CONF_HOST: "127.0.0.1", CONF_SERIAL: stand_in.SERIAL, CONF_ACCESS_CODE: stand_in.CODE},
        options={CONF_NOTIFY_SERVICE: ""},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    verdict = await wait_state(hass, "sensor.bambu_print_guard_verdict", "watching")
    assert verdict.attributes["task"] == "Two posts"
    assert verdict.attributes["gcode_source"] == "ftp"
    assert verdict.attributes["calibration"]["mode"] == "full"
    assert verdict.attributes["calibration"]["camera"] == "default_p1s"
    assert verdict.attributes["calibration"]["toolhead"] == "builtin"
    assert verdict.attributes["calibration"]["plates"] == "online"
    assert verdict.attributes["connected"] is True

    problem = hass.states.get("binary_sensor.bambu_print_guard_problem")
    assert problem is not None and problem.state == "off"
    source = hass.states.get("sensor.bambu_print_guard_g_code_source")
    assert source is not None and source.state == "ftp"
    score = hass.states.get("sensor.bambu_print_guard_lowest_part_score")
    assert score is not None and score.state == "unknown"

    # Options flow: set a Companion service; the entry reloads.
    async def dummy_notify(call):
        return None

    hass.services.async_register("notify", "mobile_app_test", dummy_notify)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.MENU and result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "settings"
    notify_field = next(
        key
        for key in result["data_schema"].schema
        if getattr(key, "schema", key) == CONF_NOTIFY_SERVICE
    )
    notify_selector = result["data_schema"].schema[notify_field]
    assert "notify.mobile_app_test" in notify_selector.config["options"]
    assert notify_selector.config["custom_value"] is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_NOTIFY_SERVICE: "notify.mobile_app_test"}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_NOTIFY_SERVICE] == "mobile_app_test"
    await wait_state(hass, "sensor.bambu_print_guard_verdict", "watching")
    assert hass.states.get("binary_sensor.bambu_print_guard_problem") is not None

    # Pause checkboxes: saved at once and the running manager is kept.
    manager_before = entry.runtime_data
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "pause"}
    )
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "pause"
    fields = {getattr(key, "schema", key) for key in result["data_schema"].schema}
    assert {
        CONF_PAUSE_PART_FAILED,
        CONF_PAUSE_FILAMENT,
        CONF_PAUSE_PRINTER_ERROR,
        CONF_PAUSE_CHECK_ERROR,
    } <= fields
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_PAUSE_PART_FAILED: True,
            CONF_PAUSE_FILAMENT: False,
            CONF_PAUSE_PRINTER_ERROR: False,
            CONF_PAUSE_CHECK_ERROR: True,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_PAUSE_PART_FAILED] is True
    assert entry.options[CONF_PAUSE_CHECK_ERROR] is True
    await hass.async_block_till_done()
    await wait_state(hass, "sensor.bambu_print_guard_verdict", "watching")
    assert entry.runtime_data is manager_before

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_config_flow_user(hass, monkeypatch, fakes):
    async def dummy_notify(call):
        return None

    hass.services.async_register("notify", "mobile_app_test", dummy_notify)
    monkeypatch.setattr(config_flow, "probe", lambda host, serial, code: {"status": "idle"})

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] == FlowResultType.FORM
    notify_field = next(
        key
        for key in result["data_schema"].schema
        if getattr(key, "schema", key) == CONF_NOTIFY_SERVICE
    )
    notify_selector = result["data_schema"].schema[notify_field]
    assert "notify.mobile_app_test" in notify_selector.config["options"]
    assert notify_selector.config["custom_value"] is True
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_HOST: "127.0.0.1",
            CONF_SERIAL: stand_in.SERIAL,
            CONF_ACCESS_CODE: stand_in.CODE,
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Bambu Lab P1S (000000)"
    assert result["options"][CONF_NOTIFY_SERVICE] == "mobile_app_test"
    assert result["data"][CONF_SERIAL] == stand_in.SERIAL
    created = next(
        e for e in hass.config_entries.async_entries(DOMAIN)
        if e.unique_id == stand_in.SERIAL
    )
    if created.state.name == "LOADED":
        await hass.config_entries.async_unload(created.entry_id)
    await hass.config_entries.async_remove(created.entry_id)
    await hass.async_block_till_done()


async def test_options_flow_unknown_camera_entity(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=stand_in.SERIAL,
        data={CONF_HOST: "127.0.0.1", CONF_SERIAL: stand_in.SERIAL, CONF_ACCESS_CODE: stand_in.CODE},
        options={},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_NOTIFY_SERVICE: "", CONF_CAMERA_ENTITY: "camera.gibt_es_nicht"},
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_CAMERA_ENTITY: "camera_not_found"}


async def test_camera_entity_auto_detected_from_ha_bambulab(hass, tmp_path):
    from types import SimpleNamespace

    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from custom_components.bambu_print_guard.manager import PrintGuardManager

    bambu_entry = MockConfigEntry(domain="bambu_lab", data={})
    bambu_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=bambu_entry.entry_id,
        identifiers={("bambu_lab", stand_in.SERIAL)},
        name="P1S",
    )
    cam = er.async_get(hass).async_get_or_create(
        "camera", "bambu_lab", f"{stand_in.SERIAL}_camera",
        suggested_object_id="bambu_kamera", device_id=device.id,
    )
    entry = SimpleNamespace(entry_id="guard1", data={}, options={})
    mgr = PrintGuardManager(
        hass, entry, None, host="127.0.0.1", serial=stand_in.SERIAL,
        access_code=stand_in.CODE, notify_service="", base_dir=tmp_path,
    )
    mgr._refresh_camera_entity()
    assert mgr._camera_entity == cam.entity_id

    # A configured camera entity overrides the automatic detection.
    chosen = PrintGuardManager(
        hass, entry, None, host="127.0.0.1", serial=stand_in.SERIAL,
        access_code=stand_in.CODE, notify_service="", base_dir=tmp_path,
        camera_entity="camera.meine_kamera",
    )
    chosen._refresh_camera_entity()
    assert chosen._camera_entity == "camera.meine_kamera"


async def test_config_flow_wrong_access_code(hass, monkeypatch):
    def fail(host, serial, code):
        raise local.AuthError("the printer turned down the access code")

    monkeypatch.setattr(config_flow, "probe", fail)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_HOST: "127.0.0.1",
            CONF_SERIAL: "01P00A222222222",
            CONF_ACCESS_CODE: "00000000",
            CONF_NOTIFY_SERVICE: "",
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_ACCESS_CODE: "invalid_auth"}


async def test_options_calibration_export_apply_import(hass, tmp_path):
    """Calibration menu exports, applies the measured offset and imports a pack."""
    import json
    import shutil
    from uuid import uuid4

    base = tmp_path / "bambu_print_guard"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=stand_in.SERIAL,
        data={CONF_HOST: "127.0.0.1", CONF_SERIAL: stand_in.SERIAL, CONF_ACCESS_CODE: stand_in.CODE},
        options={},
    )
    entry.add_to_hass(hass)
    base.mkdir(parents=True, exist_ok=True)
    # Point the config dir path at tmp_path for the flow under test.
    real_path = hass.config.path

    def fake_path(*parts):
        if parts and parts[0] == DOMAIN:
            return str(base.joinpath(*parts[1:]))
        return real_path(*parts)

    hass.config.path = fake_path
    try:
        (base / "alignment.json").write_text(json.dumps({
            "offset_x": 2.0, "offset_y": -1.0, "shift": 2.24, "ok": True,
            "time": "2026-01-01T00:00:00", "score": 0.8, "edges": 30,
        }))
        (base / "capture" / "run").mkdir(parents=True)
        (base / "capture" / "run" / "report.json").write_text("{}")

        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["step_id"] == "init"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "calibration"}
        )
        assert result["type"] == FlowResultType.FORM and result["step_id"] == "calibration"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"calibrate_next": True, "apply_alignment": True,
                        "export_pack": True},
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert entry.options[CONF_CALIBRATE_NEXT] is True
        camera = json.loads((base / "camera.json").read_text())
        # Built-in camera model copied with the measured shift applied.
        assert camera["shift_u"] == 2.0 and camera["shift_v"] == -1.0
        pack = base / "alerts" / "calibration.zip"
        assert pack.is_file()
        with zipfile.ZipFile(pack) as z:
            names = set(z.namelist())
        assert {"camera.json", "alignment.json", "capture/run/report.json"} <= names

        # Import the exported pack through the file_upload UUID path.
        from homeassistant.components.file_upload import DOMAIN as FILE_UPLOAD, FileUploadData

        if FILE_UPLOAD not in hass.data:
            hass.data[FILE_UPLOAD] = await FileUploadData.create(hass)
        upload_data = hass.data[FILE_UPLOAD]
        upload_id = str(uuid4())
        folder = upload_data.file_dir(upload_id)
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy(pack, folder / "pack.zip")
        upload_data.files[upload_id] = "pack.zip"

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "calibration"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"calibrate_next": False, "apply_alignment": False,
                        "export_pack": False, "import_file": upload_id},
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert entry.options[CONF_CALIBRATE_NEXT] is False
        assert (base / "camera.json").is_file()
        assert (base / "capture" / "run" / "report.json").is_file()
    finally:
        hass.config.path = real_path
        shutil.rmtree(base, ignore_errors=True)
