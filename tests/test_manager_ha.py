"""End-to-end test of the manager with a stand-in printer and a small fake HA core.

Runs only where Home Assistant is installed (it is skipped in the plain test venv):
    /tmp/venv-ha/bin/python -m pytest tests/test_manager_ha.py
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_print_guard import fetch, local, manager  # noqa: E402
from custom_components.bambu_print_guard.const import CONF_PAUSE_PART_FAILED  # noqa: E402
from custom_components.bambu_print_guard.engine import Camera, Job  # noqa: E402

import stand_in  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CAMERA = ROOT / "custom_components" / "bambu_print_guard" / "cameras" / "p1s.json"
LAYERS, HEIGHT = 120, 0.2
PARTS = {11: ("tower.stl", 100, 120), 12: ("post.stl", 160, 110)}


def gcode(side=16.0):
    out = ["G90", "M83", f"; total layer number: {LAYERS}"]
    for n in range(1, LAYERS + 1):
        z = n * HEIGHT
        out += [
            f"; Z_HEIGHT: {z:.2f}", f"; layer num/total_layer_count: {n}/{LAYERS}",
            "M204 S5000", f"G1 Z{z:.2f} F600",
        ]
        for label, (name, x, y) in PARTS.items():
            a, b = x - side / 2, y - side / 2
            out += [
                f"; printing object {name} id:{label} copy 0",
                f"; start printing object, unique label id: {label}",
                "; FEATURE: Outer wall", "; LINE_WIDTH: 0.42", "; LAYER_HEIGHT: 0.2",
                f"G1 X{a} Y{b} F30000", f"G1 X{a + side} Y{b} E0.5 F6000",
                f"G1 X{a + side} Y{b + side} E0.5", f"G1 X{a} Y{b + side} E0.5",
                f"G1 X{a} Y{b} E0.5",
                f"; stop printing object, unique label id: {label}",
            ]
    return "\n".join(out) + "\n"


TEXT = gcode()


def sliced_3mf(layers=LAYERS):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Metadata/plate_1.gcode", TEXT)
        z.writestr("Metadata/plate_1.png", b"png")
    return out.getvalue()


JOB = sliced_3mf()


class FakeServices:
    def __init__(self):
        self.calls = []

    def has_service(self, domain, service):
        return domain == "notify" and service == "mobile_app_test"

    async def async_call(self, domain, service, data=None, blocking=False):
        self.calls.append((domain, service, data))


class FakeBus:
    def __init__(self):
        self.events = []

    def async_fire(self, event_type, data=None):
        self.events.append((event_type, data))


class FakeCoordinator:
    def __init__(self):
        self.data = None
        self.updates = []

    def async_set_updated_data(self, data):
        self.data = data
        self.updates.append(data)


class FakeHass:
    def __init__(self):
        self.services = FakeServices()
        self.bus = FakeBus()
        self.config = SimpleNamespace(path=lambda *parts: str(ROOT.joinpath(*parts)))
        self.loop = asyncio.get_running_loop()

    async def async_add_executor_job(self, func, *args):
        return await asyncio.get_running_loop().run_in_executor(None, func, *args)


def frames_for(job, gone, count=2):
    """A few JPEGs of the print at layer 99, one with the post missing if gone=(post)."""
    import numpy as np
    from PIL import Image

    out = []
    for seed in range(count):
        a = np.full((job.cam.height, job.cam.width, 3), (70, 62, 50), float)
        a[job.body(99, gone)] = (215, 220, 230)
        a[:, :, :] += np.random.default_rng(seed + (5 if gone else 1)).normal(0, 4, a.shape[:2])[..., None]
        buf = io.BytesIO()
        Image.fromarray(a.clip(0, 255).astype(np.uint8)).save(buf, "JPEG", quality=92)
        out.append(buf.getvalue())
    return out


class Rotator:
    def __init__(self, frames):
        self.frames, self.i = frames, 0

    def __call__(self):
        jpeg = self.frames[self.i % len(self.frames)]
        self.i += 1
        return jpeg


async def wait_for(predicate, timeout=45.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"timeout waiting for {what}")


def make_manager(hass, there, tmp_path, camera_entity="", options=None):
    coord = FakeCoordinator()
    entry = SimpleNamespace(entry_id="entry1", data={}, options=dict(options or {}))
    mgr = manager.PrintGuardManager(
        hass, entry, coord, host="127.0.0.1", serial=stand_in.SERIAL,
        access_code=stand_in.CODE, notify_service="notify.mobile_app_test",
        base_dir=tmp_path, camera_entity=camera_entity,
    )
    mgr._printer = local.Printer(
        "127.0.0.1", stand_in.SERIAL, stand_in.CODE, there_ca, there.ports
    )
    return mgr, coord


def setUpModule():
    global there_ca, tmpdir
    import tempfile

    tmpdir = tempfile.TemporaryDirectory()
    there_ca, crt, key = stand_in.certificate(tmpdir.name)
    global CERT
    CERT = (crt, key)
    local.RETRY = (0.1, 0.2)
    local.FIRST = 2
    manager.LOOP = 0.2
    manager.FETCH_RETRY = 0.5
    manager.CHECK_INTERVAL = 0.0


def tearDownModule():
    tmpdir.cleanup()


def test_part_failure_alerts_without_pausing(tmp_path, socket_enabled):
    async def scenario():
        hass = FakeHass()
        crt, key = CERT
        there = stand_in.StandIn(
            crt, key,
            dict(gcode_state="PREPARE", stg_cur=1, layer_num=0, total_layer_num=LAYERS,
                 subtask_name="Two posts", gcode_file="", print_error=0, hms=[], s_obj=[]),
            None, {"/Two posts.gcode.3mf": JOB},
        )
        job = Job(TEXT, Camera.load(str(CAMERA)))
        good, bad = frames_for(job, (), 2), frames_for(job, ["post"], 2)
        cam = Rotator(good)
        there.still = cam
        mgr, coord = make_manager(hass, there, tmp_path)
        mgr.start()
        try:
            await wait_for(lambda: coord.data and coord.data["verdict"] == "watching",
                           what="checks ready")
            assert coord.data["source"] == "ftp"
            assert coord.data["calibration"]["mode"] == "full"
            assert coord.data["calibration"]["toolhead"] == "builtin"
            assert coord.data["calibration"]["plates"] == "online"
            there.state.update(gcode_state="RUNNING", stg_cur=0, layer_num=100)
            there.change(gcode_state="RUNNING", stg_cur=0, layer_num=100)
            # Wait until the post has been judged well at least 8 times.
            await wait_for(
                lambda: (coord.data or {}).get("looks", 0) >= 9
                and ((coord.data or {}).get("scores") or {}).get("post", 0) > 80,
                what="8 good looks",
            )
            cam.frames = bad
            await wait_for(lambda: (coord.data or {}).get("verdict") == "part_failed",
                           what="part failure alert")
            await wait_for(
                lambda: any(c[0] == "notify" and c[1] == "mobile_app_test"
                            for c in hass.services.calls),
                what="notify service call",
            )
            # Persistent notification and Companion alert were both sent.
            kinds = [(c[0], c[1]) for c in hass.services.calls]
            assert ("persistent_notification", "create") in kinds
            notify = next(c for c in hass.services.calls if c[0] == "notify")
            payload = notify[2]
            assert "post" in payload["message"] and "Teil steht nicht mehr" in payload["message"]
            assert payload["data"]["image"] == "/bambu_print_guard/latest.jpg"
            assert payload["data"]["clickAction"] == "/bambu_print_guard/latest.html"
            actions = payload["data"]["actions"]
            assert actions and actions[0]["title"] == "Pausieren"
            assert actions[0]["action"].startswith("bambu_print_guard_entry1_pause_")
            image = tmp_path / "alerts" / "latest.jpg"
            assert image.is_file() and image.read_bytes()[:2] == b"\xff\xd8"
            page = (tmp_path / "alerts" / "latest.html").read_text(encoding="utf-8")
            assert "Teil steht nicht mehr: post" in page
            assert "src=\"latest.jpg\"" in page
            assert "Bambu Print Guard" in page
            event = next(e for e in hass.bus.events if e[0] == "bambu_print_guard_alert")[1]
            assert event["type"] == "part_failed" and event["parts"] == ["post"]
            assert event["layer"] == 100 and event["task"] == "Two posts"
            assert coord.data["failed_parts"] == ["post"]
            assert coord.data["problem"] is True
            # No command (pause, stop, gcode line) was ever sent to the printer.
            assert there.heard == []
            # Print end: sensor goes to "finished", alert state clears.
            there.state.update(gcode_state="FINISH", stg_cur=255)
            there.change(gcode_state="FINISH", stg_cur=255)
            await wait_for(lambda: (coord.data or {}).get("verdict") == "finished",
                           what="finished state")
            assert coord.data["problem"] is False
        finally:
            await asyncio.get_running_loop().run_in_executor(None, mgr.stop)
            there.stop()

    asyncio.run(scenario())


def test_part_failure_pauses_when_pause_option_is_on(tmp_path, socket_enabled):
    async def scenario():
        hass = FakeHass()
        crt, key = CERT
        there = stand_in.StandIn(
            crt, key,
            dict(gcode_state="PREPARE", stg_cur=1, layer_num=0, total_layer_num=LAYERS,
                 subtask_name="Two posts", gcode_file="", print_error=0, hms=[], s_obj=[]),
            None, {"/Two posts.gcode.3mf": JOB},
        )
        job = Job(TEXT, Camera.load(str(CAMERA)))
        good, bad = frames_for(job, (), 2), frames_for(job, ["post"], 2)
        cam = Rotator(good)
        there.still = cam
        mgr, coord = make_manager(
            hass, there, tmp_path, options={CONF_PAUSE_PART_FAILED: True}
        )
        mgr.start()
        try:
            await wait_for(lambda: coord.data and coord.data["verdict"] == "watching",
                           what="checks ready")
            there.state.update(gcode_state="RUNNING", stg_cur=0, layer_num=100)
            there.change(gcode_state="RUNNING", stg_cur=0, layer_num=100)
            await wait_for(
                lambda: (coord.data or {}).get("looks", 0) >= 9
                and ((coord.data or {}).get("scores") or {}).get("post", 0) > 80,
                what="8 good looks",
            )
            cam.frames = bad
            await wait_for(lambda: (coord.data or {}).get("verdict") == "part_failed",
                           what="part failure alert")
            await wait_for(
                lambda: any(m.get("print", {}).get("command") == "pause"
                            for m in there.heard),
                what="pause command",
            )
            await wait_for(
                lambda: any(c[0] == "notify" and c[1] == "mobile_app_test"
                            for c in hass.services.calls),
                what="notify service call",
            )
            payload = next(c for c in hass.services.calls if c[0] == "notify")[2]
            assert "Teil steht nicht mehr: post" in payload["message"]
            assert "automatisch pausiert" in payload["message"]
            event = next(e for e in hass.bus.events
                         if e[0] == "bambu_print_guard_alert")[1]
            assert event["type"] == "part_failed" and event["paused"] is True
            assert coord.data["last_alert"]["paused"] is True
        finally:
            await asyncio.get_running_loop().run_in_executor(None, mgr.stop)
            there.stop()

    asyncio.run(scenario())


def test_notification_pause_action_asks_first_and_can_cancel_or_confirm(tmp_path, socket_enabled):
    async def scenario():
        hass = FakeHass()
        crt, key = CERT
        there = stand_in.StandIn(
            crt, key,
            dict(gcode_state="RUNNING", stg_cur=0, layer_num=100, total_layer_num=LAYERS,
                 subtask_name="Two posts", gcode_file="", print_error=0, hms=[], s_obj=[]),
            None, {},
        )
        mgr, coord = make_manager(hass, there, tmp_path)
        try:
            base = "bambu_print_guard_entry1"
            tag = "bambu_print_guard_entry1"
            now = time.monotonic()
            for rid in ("r1", "r2"):
                mgr._pending_pause[rid] = {
                    "task": "Two posts", "image": None, "tag": tag,
                    "expires": now + 60,
                }
            await mgr._async_notification_action(f"{base}_pause_r1")
            prompt = next(c for c in hass.services.calls if c[0] == "notify")[2]
            assert "Wirklich pausieren" in prompt["title"]
            actions = prompt["data"]["actions"]
            assert [a["title"] for a in actions] == ["Ja, pausieren", "Abbrechen"]
            assert there.heard == []
            cancel = next(a["action"] for a in actions if a["title"] == "Abbrechen")
            await mgr._async_notification_action(cancel)
            assert there.heard == []

            await mgr._async_notification_action(f"{base}_pause_r2")
            prompt2 = [c for c in hass.services.calls if c[0] == "notify"][-1][2]
            confirm = next(
                a["action"] for a in prompt2["data"]["actions"]
                if a["title"] == "Ja, pausieren"
            )
            await mgr._async_notification_action(confirm)
            assert any(m.get("print", {}).get("command") == "pause"
                       for m in there.heard)
            result = [c for c in hass.services.calls if c[0] == "notify"][-1][2]
            assert "pausiert" in result["message"]
            kinds = [(c[0], c[1]) for c in hass.services.calls]
            assert ("persistent_notification", "create") in kinds
        finally:
            mgr._printer.close()
            there.stop()

    asyncio.run(scenario())


def test_uses_camera_entity_without_own_stream(tmp_path, monkeypatch, socket_enabled):
    async def scenario():
        import homeassistant.components.camera as ha_camera

        hass = FakeHass()
        crt, key = CERT
        there = stand_in.StandIn(
            crt, key,
            dict(gcode_state="PREPARE", stg_cur=1, layer_num=0, total_layer_num=LAYERS,
                 subtask_name="Two posts", gcode_file="", print_error=0, hms=[], s_obj=[]),
            lambda: None, {"/Two posts.gcode.3mf": JOB},  # no own camera on the stand-in
        )
        job = Job(TEXT, Camera.load(str(CAMERA)))
        good, bad = frames_for(job, (), 2), frames_for(job, ["post"], 2)
        cam = Rotator(good)
        asked = []

        async def fake_get_image(hass_, entity_id, timeout=10, width=None, height=None):
            assert entity_id == "camera.drucker"
            asked.append(entity_id)
            return SimpleNamespace(content=cam(), content_type="image/jpeg")

        monkeypatch.setattr(ha_camera, "async_get_image", fake_get_image)
        mgr, coord = make_manager(hass, there, tmp_path, camera_entity="camera.drucker")
        own = []
        mgr._printer.still = lambda: own.append(1) or None
        mgr.start()
        try:
            await wait_for(lambda: coord.data and coord.data["verdict"] == "watching",
                           what="checks ready via camera entity")
            there.state.update(gcode_state="RUNNING", stg_cur=0, layer_num=100)
            there.change(gcode_state="RUNNING", stg_cur=0, layer_num=100)
            await wait_for(
                lambda: (coord.data or {}).get("looks", 0) >= 9
                and ((coord.data or {}).get("scores") or {}).get("post", 0) > 80,
                what="8 good looks via camera entity",
            )
            cam.frames = bad
            await wait_for(lambda: (coord.data or {}).get("verdict") == "part_failed",
                           what="part failure via camera entity")
            assert own == [], "the guard opened its own camera stream despite the entity"
            assert asked, "camera entity was never asked for an image"
            assert there.heard == []
        finally:
            await asyncio.get_running_loop().run_in_executor(None, mgr.stop)
            there.stop()

    asyncio.run(scenario())


def test_checks_wait_between_stills(tmp_path, monkeypatch, socket_enabled):
    """Two image checks are at least CHECK_INTERVAL seconds apart."""
    async def scenario():
        import homeassistant.components.camera as ha_camera

        hass = FakeHass()
        crt, key = CERT
        there = stand_in.StandIn(
            crt, key,
            dict(gcode_state="PREPARE", stg_cur=1, layer_num=0, total_layer_num=LAYERS,
                 subtask_name="Two posts", gcode_file="", print_error=0, hms=[], s_obj=[]),
            lambda: None, {"/Two posts.gcode.3mf": JOB},
        )
        job = Job(TEXT, Camera.load(str(CAMERA)))
        cam = Rotator(frames_for(job, (), 4))
        asked = []

        async def fake_get_image(hass_, entity_id, timeout=10, width=None, height=None):
            asked.append(time.monotonic())
            return SimpleNamespace(content=cam(), content_type="image/jpeg")

        monkeypatch.setattr(ha_camera, "async_get_image", fake_get_image)
        monkeypatch.setattr(manager, "CHECK_INTERVAL", 0.6)
        mgr, coord = make_manager(hass, there, tmp_path, camera_entity="camera.drucker")
        mgr.start()
        try:
            await wait_for(lambda: len(asked) >= 3, timeout=25.0,
                           what="3 throttled camera asks")
            gaps = [b - a for a, b in zip(asked, asked[1:])]
            assert all(gap >= 0.45 for gap in gaps), gaps
            assert there.heard == []
        finally:
            await asyncio.get_running_loop().run_in_executor(None, mgr.stop)
            there.stop()

    asyncio.run(scenario())


def test_cloud_link_fallback_when_ftp_has_no_file(tmp_path, monkeypatch, socket_enabled):
    async def scenario():
        hass = FakeHass()
        crt, key = CERT
        from PIL import Image

        tiny = io.BytesIO()
        Image.new("RGB", (32, 18), (80, 80, 80)).save(tiny, "JPEG")
        tiny_jpeg = tiny.getvalue()
        there = stand_in.StandIn(
            crt, key,
            dict(gcode_state="PREPARE", stg_cur=1, layer_num=0, total_layer_num=LAYERS,
                 subtask_name="Cloud job", gcode_file="", print_error=0, hms=[], s_obj=[]),
            lambda: tiny_jpeg, {},  # nothing on the printer's FTP server
        )
        signed = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y%m%dT%H%M%SZ")
        url = (f"https://example.s3.amazonaws.com/job.3mf?X-Amz-Date={signed}"
               f"&X-Amz-Expires=7200&X-Amz-Signature=secret")
        md5 = hashlib.md5(JOB).hexdigest()
        called = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(target, timeout=None):
            called.append((target, timeout))
            return Response(JOB)

        monkeypatch.setattr(fetch.urllib.request, "urlopen", fake_urlopen)
        mgr, coord = make_manager(hass, there, tmp_path)
        mgr.start()
        try:
            await wait_for(lambda: bool(there.subscribers), what="MQTT subscribed")
            there.tell({"print": {
                "command": "project_file", "subtask_name": "Cloud job", "url": url, "md5": md5,
            }})
            await wait_for(lambda: coord.data and coord.data["verdict"] == "watching",
                           what="cloud fetch ready")
            assert coord.data["source"] == "cloud"
            assert coord.data["layers"] == LAYERS
            assert called == [(url, fetch.CLOUD_TIMEOUT)]
            assert "https://" not in repr(coord.data) and "secret" not in repr(coord.data)
            assert there.heard == []
        finally:
            await asyncio.get_running_loop().run_in_executor(None, mgr.stop)
            there.stop()

    asyncio.run(scenario())


def test_calibration_capture_saves_stills_and_report(tmp_path):
    """The armed calibration capture keeps at most eight stills with metadata."""
    async def scenario():
        from PIL import Image

        hass = FakeHass()
        entry = SimpleNamespace(entry_id="cap1", data={}, options={})
        mgr = manager.PrintGuardManager(
            hass, entry, FakeCoordinator(), host="127.0.0.1", serial=stand_in.SERIAL,
            access_code=stand_in.CODE, notify_service="", base_dir=tmp_path,
        )
        session = manager.PrintSession(task="Two posts", started=0.0)
        session.capture_dir = tmp_path / "capture" / "run1"
        session.checks = SimpleNamespace(_alignments=[], alignment=None)
        look = SimpleNamespace(image=Image.new("RGB", (32, 18), (90, 90, 90)), layer=12,
                               time=1.0, scores={"post": 0.92})
        for _ in range(10):
            mgr._capture_look(session, look, {"offset_x": 0.0, "offset_y": 0.0})
        assert session.captured == 8
        assert len(list((session.capture_dir).glob("still_*.jpg"))) == 8
        mgr._finish_capture(session)
        import json
        report = json.loads((session.capture_dir / "report.json").read_text())
        assert report["task"] == "Two posts" and report["stills"] == 8
        lines = (session.capture_dir / "captures.jsonl").read_text().strip().splitlines()
        assert len(lines) == 8 and json.loads(lines[0])["layer"] == 12

    asyncio.run(scenario())
