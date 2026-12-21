"""Watch the printer, fetch the job's G-code, run the checks without AI, and alert.

A pause is sent to the printer only for the alert kinds that are switched on in the
options. No stop is ever sent. Alerts go out as a persistent notification, as a
Companion app notification through the configured ``notify`` service, and as the
``bambu_print_guard_alert`` event.
"""
from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from . import local
from .const import (
    ALERT_QUIET,
    ALERT_TITLE,
    CONF_ACCESS_CODE,
    CONF_CALIBRATE_NEXT,
    CONF_CAMERA_ENTITY,
    CONF_NOTIFY_SERVICE,
    DOMAIN,
    EVENT_ALERT,
    PAUSE_OPTIONS,
)
from .coordinator import initial_snapshot
from .fetch import FetchError, plate_hint, read_job_text

_LOGGER = logging.getLogger(__name__)

ACTIVE_STATUSES = ("prepare", "running", "pause")
LOOP = 1.0  # seconds between looks at the printer's state while a print is active
IDLE_LOOP = 5.0  # seconds between looks while no print is running (news wakes at once)
CHECK_INTERVAL = 10.0  # seconds between two image checks at least (keeps the Pi cool)
FETCH_DEADLINE = 600.0  # seconds we keep trying to get the G-code of a starting print
FETCH_RETRY = 8.0  # seconds between attempts
LAYERS_WAIT = 3.0  # seconds between looks while the printer hasn't reported its layers
GONE = 300.0  # seconds without the printer during a print before an alert
CAMERA_ENTITY_RETRY = 60.0  # seconds before an unusable camera entity is tried again
ALERT_FILE = "latest.jpg"
ALERT_PAGE = "latest.html"
PENDING_PAUSE = 1800.0  # seconds a notification button stays usable
DEFAULT_CAMERA = Path(__file__).resolve().parent / "cameras" / "p1s.json"

KIND_TITLES = {
    "part_failed": "Teil umgefallen",
    "filament_out_of_place": "Filament an falscher Stelle",
    "printer_error": "Drucker meldet einen Fehler",
    "printer_unreachable": "Drucker nicht erreichbar",
    "print_failed": "Druck fehlgeschlagen",
    "error": "Prüfung gestört",
}


@dataclass
class PrintSession:
    """What the manager knows about the print in progress."""

    task: str
    started: float
    stop: threading.Event = field(default_factory=threading.Event)
    ready: threading.Event = field(default_factory=threading.Event)
    layers: int | None = None
    layer: int | None = None
    job: Any = None
    checks: Any = None
    last_look: Any = None
    source: str = "none"
    fetch_error: str | None = None
    engine_error: str | None = None
    alerted_failed: set[str] = field(default_factory=set)
    told_codes: set[str] = field(default_factory=set)
    error_codes: list[str] = field(default_factory=list)
    last_strange_alert: float = 0.0
    last_alert: dict[str, Any] | None = None
    paused: bool = False
    pause_done: set[str] = field(default_factory=set)
    marks: bool = False
    part_unclear: bool = False
    scores: dict[str, float | None] = field(default_factory=dict)
    min_score: float | None = None
    looks: int = 0
    calibration: dict[str, Any] = field(default_factory=dict)
    capture_dir: Path | None = None
    captured: int = 0
    fetch_thread: threading.Thread | None = None
    checks_thread: threading.Thread | None = None


class PrintGuardManager:
    """Owns the printer connection threads, the checks and the alerts."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: Any,
        *,
        host: str,
        serial: str,
        access_code: str,
        notify_service: str,
        base_dir: Path,
        camera_entity: str = "",
    ) -> None:
        self.hass, self.entry, self.coordinator = hass, entry, coordinator
        self._serial = serial
        self._configured_camera_entity = (camera_entity or "").strip()
        self._camera_entity: str | None = self._configured_camera_entity or None
        self._camera_failed_at = 0.0
        self._camera_warned = False
        self.base_dir = Path(base_dir)
        self.alerts_dir = self.base_dir / "alerts"
        self.notify_service = (notify_service or "").strip()
        if self.notify_service.startswith("notify."):
            self.notify_service = self.notify_service[len("notify."):]
        self._printer = local.Printer(host, serial, access_code)
        self._lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._stop = threading.Event()
        self._main: threading.Thread | None = None
        self._session: PrintSession | None = None
        self._calibration_cache: dict[str, Any] | None = None
        self._idle: dict[str, Any] = self._idle_snapshot()
        self._last_snapshot: dict[str, Any] | None = None
        self._last_connected = time.time()
        self._gone_told = False
        self._prev_status: str | None = None
        self._action_base = f"{DOMAIN}_{entry.entry_id}"
        self._pending_pause: dict[str, dict[str, Any]] = {}
        self._entry_settings = self._current_entry_settings()

    def _current_entry_settings(self) -> tuple[str, str, str]:
        options = getattr(self.entry, "options", None) or {}
        data = getattr(self.entry, "data", None) or {}
        code = str(options.get(CONF_ACCESS_CODE) or data.get(CONF_ACCESS_CODE) or "").strip()
        notify = str(options.get(CONF_NOTIFY_SERVICE) or "").strip()
        if notify.startswith("notify."):
            notify = notify[len("notify."):]
        camera = str(options.get(CONF_CAMERA_ENTITY) or "").strip()
        return code, notify, camera

    def needs_reload(self) -> bool:
        """Only connection and notification settings need a reload; pause options do not."""
        return self._current_entry_settings() != self._entry_settings

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Start the watcher thread (non-blocking)."""
        if self._main is not None:
            return
        self._stop.clear()
        self._refresh_camera_entity()
        self._main = threading.Thread(target=self._run, name=f"{DOMAIN}-watch", daemon=True)
        self._main.start()

    def stop(self) -> None:
        """Stop watching and close the printer connections. Blocks a few seconds."""
        with self._lock:
            self._stop.set()
            session = self._session
            if session is not None:
                session.stop.set()
            threads = [self._main]
            if session is not None:
                threads += [session.fetch_thread, session.checks_thread]
        self._printer.close()
        for thread in threads:
            if thread is None or thread is threading.current_thread():
                continue
            try:
                if thread.is_alive():
                    thread.join(timeout=6.0)
            except RuntimeError:  # not started yet
                pass
        self._main = None

    # ------------------------------------------------------------------ camera

    def _resolve_camera_entity(self) -> str | None:
        """Find the ha-bambulab camera entity of this printer (on the HA loop)."""
        if self._configured_camera_entity:
            return self._configured_camera_entity
        try:
            from homeassistant.helpers import device_registry as dr
            from homeassistant.helpers import entity_registry as er

            ent_reg = er.async_get(self.hass)
            dev_reg = dr.async_get(self.hass)
            device = dev_reg.async_get_device(identifiers={("bambu_lab", self._serial)})
            if device is not None:
                for item in er.async_entries_for_device(
                    ent_reg, device.id, include_disabled_entities=False
                ):
                    if item.domain == "camera":
                        return item.entity_id
            for item in ent_reg.entities.values():
                if (
                    item.domain == "camera"
                    and item.platform == "bambu_lab"
                    and self._serial in (item.unique_id or "")
                ):
                    return item.entity_id
        except Exception:  # registry not ready during startup, or no HA registries
            _LOGGER.debug("Kamera-Entität konnte nicht automatisch gefunden werden", exc_info=True)
        return None

    def _refresh_camera_entity(self) -> None:
        """(Re)resolve the camera source. Runs on the Home Assistant loop."""
        if self._configured_camera_entity:
            self._camera_entity = self._configured_camera_entity
            return
        found = self._resolve_camera_entity()
        if found != self._camera_entity:
            self._camera_entity = found
            self._camera_failed_at = 0.0
            self._camera_warned = False
            if found:
                _LOGGER.info("Kamera: nutze die Entität %s des Druckers", found)
            else:
                _LOGGER.info("Kamera: eigene Verbindung auf Port 6000")

    def _entity_still(self) -> bytes | None:
        """Latest still from the camera entity (e.g. ha-bambulab), if it has one."""
        entity_id = self._camera_entity
        if not entity_id:
            return None
        now = time.monotonic()
        if self._camera_failed_at and now - self._camera_failed_at < CAMERA_ENTITY_RETRY:
            return None
        try:
            from homeassistant.components.camera import async_get_image
        except Exception:
            return None

        async def fetch_image():
            return await async_get_image(self.hass, entity_id, timeout=10)

        try:
            future = asyncio.run_coroutine_threadsafe(fetch_image(), self.hass.loop)
            result = future.result(timeout=12.0)
        except Exception as error:
            self._camera_failed_at = time.monotonic()
            if not self._camera_warned:
                self._camera_warned = True
                _LOGGER.warning(
                    "Kamerabild von %s nicht verfügbar (%s); nutze eigene Verbindung auf Port 6000",
                    entity_id, error,
                )
            else:
                _LOGGER.debug("Kamerabild von %s nicht verfügbar: %s", entity_id, error)
            return None
        data = getattr(result, "content", None)
        if not data or bytes(data[:2]) != b"\xff\xd8":
            self._camera_failed_at = time.monotonic()
            if not self._camera_warned:
                self._camera_warned = True
                _LOGGER.warning(
                    "Entität %s liefert kein Kamerabild; nutze eigene Verbindung auf Port 6000",
                    entity_id,
                )
            return None
        self._camera_failed_at = 0.0
        self._camera_warned = False
        return bytes(data)

    def _next_still(self) -> bytes | None:
        """Use the camera entity when it works, so a 24/7 view needs no second stream."""
        jpeg = self._entity_still()
        if jpeg is not None:
            return jpeg
        return self._printer.still()

    # ------------------------------------------------------------------ snapshots

    def _calibration_status(self, force: bool = False) -> dict[str, Any]:
        if self._calibration_cache is not None and not force:
            return dict(self._calibration_cache)
        from .engine.calibration import load_alignment

        cam = (self.base_dir / "camera.json").is_file()
        lib = (self.base_dir / "toolhead-library.npz").is_file()
        plates = any((self.base_dir / "plates").glob("*.npz")) if (self.base_dir / "plates").is_dir() else False
        options = getattr(self.entry, "options", None) or {}
        self._calibration_cache = {
            "camera": "custom" if cam else "default_p1s",
            "toolhead": "custom" if lib else "builtin",
            "plates": "custom" if plates else "online",
            "mode": "full",
            "alignment": load_alignment(self.base_dir),
            "calibrate_next": bool(options.get(CONF_CALIBRATE_NEXT, False)),
        }
        return dict(self._calibration_cache)

    def _idle_snapshot(self, **overrides: Any) -> dict[str, Any]:
        snap = initial_snapshot()
        snap.update(
            connected=False,
            calibration=self._calibration_status(),
            last_alert=self._idle.get("last_alert") if hasattr(self, "_idle") else None,
        )
        snap.update(overrides)
        return snap

    def _snapshot(self, s: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        with self._lock:
            session = self._session
            if session is None:
                snap = dict(self._idle)
                snap["connected"] = s.get("status") is not None
                snap["calibration"] = self._calibration_status()
                return snap
            checks = session.checks
            layers = s.get("layers") or session.layers
            layer = session.layer if session.layer is not None else s.get("layer")
            if session.engine_error:
                verdict = "error"
                message = session.engine_error
            elif checks is None and session.fetch_error:
                verdict = "gcode_unavailable"
                message = session.fetch_error
            elif session.alerted_failed:
                verdict = "part_failed"
                message = "Teil steht nicht mehr: " + ", ".join(sorted(session.alerted_failed))
            elif checks is None:
                verdict = "downloading_gcode" if layers else "starting"
                message = ""
            elif session.marks:
                verdict = "filament_out_of_place"
                message = "Filament an einer unerwarteten Stelle erkannt"
            elif session.error_codes:
                verdict = "printer_error"
                message = "Drucker meldet: " + ", ".join(session.error_codes)
            else:
                verdict = "watching"
                message = (
                    "Kamera-Abgleich unklar: Die Teile werden nicht bewertet."
                    if session.part_unclear else ""
                )
            problem = verdict in (
                "part_failed", "filament_out_of_place", "printer_error", "gcode_unavailable", "error"
            )
            return {
                "verdict": verdict,
                "problem": problem,
                "min_score": session.min_score,
                "source": session.source,
                "task": session.task or s.get("task"),
                "layer": layer,
                "layers": layers,
                "failed_parts": sorted(session.alerted_failed),
                "scores": dict(session.scores),
                "looks": session.looks,
                "marks": session.marks,
                "part_unclear": session.part_unclear,
                "message": message,
                "last_alert": session.last_alert,
                "connected": s.get("status") is not None,
                "calibration": session.calibration or self._calibration_status(),
            }

    def _publish(self, snapshot: dict[str, Any]) -> None:
        with self._publish_lock:
            if snapshot == self._last_snapshot:
                return
            self._last_snapshot = snapshot
        try:
            self.hass.loop.call_soon_threadsafe(self.coordinator.async_set_updated_data, snapshot)
        except RuntimeError:  # loop already closed during shutdown
            pass

    # ------------------------------------------------------------------ main loop

    def _run(self) -> None:
        _LOGGER.info("Bambu Print Guard wartet auf Drucke (%s)", self._printer.host)
        while not self._stop.is_set():
            try:
                s = self._printer.state()
            except Exception:  # never let the watcher die
                _LOGGER.exception("Fehler beim Lesen des Druckerzustands")
                self._stop.wait(5.0)
                continue
            now = time.time()
            status = s.get("status")
            if status is None:
                if (
                    self._session is not None
                    and not self._gone_told
                    and now - self._last_connected > GONE
                ):
                    self._gone_told = True
                    self._emit_alert(
                        self._session, "printer_unreachable",
                        "Der Drucker ist nicht mehr erreichbar. Die Überwachung kann den Druck "
                        "nicht weiter prüfen.",
                    )
                self._publish(self._snapshot(s, now))
                self._prev_status = None
                self._wait_next()
                continue
            self._last_connected, self._gone_told = now, False
            session = self._session
            if status in ACTIVE_STATUSES:
                task = s.get("task") or ""
                restart = (
                    session is not None
                    and status == "prepare"
                    and self._prev_status != "prepare"
                )
                if session is None or restart or (task and session.task and task != session.task):
                    if session is not None:
                        self._finish_session("idle", s)
                    session = self._start_session(task, s, now)
                self._tick_session(session, s, now)
            elif session is not None and status in ("finish", "failed", "idle"):
                self._finish_session(status, s)
            self._prev_status = status
            self._publish(self._snapshot(s, now))
            self._wait_next()

    def _wait_next(self) -> None:
        """Wait for the next look. While no print runs, wait longer and wake at once when
        the printer reports something; during a print, poll once a second."""
        if self._session is not None:
            self._stop.wait(LOOP)
            return
        self._printer.wake.wait(IDLE_LOOP)
        self._printer.wake.clear()

    def _start_session(self, task: str, s: dict[str, Any], now: float) -> PrintSession:
        session = PrintSession(
            task=task or "Druck",
            started=now,
            layers=s.get("layers"),
            layer=s.get("layer"),
            calibration=self._calibration_status(force=True),
        )
        options = getattr(self.entry, "options", None) or {}
        if options.get(CONF_CALIBRATE_NEXT):
            try:
                folder = self.base_dir / "capture" / datetime.now().strftime("%Y%m%d-%H%M%S")
                folder.mkdir(parents=True, exist_ok=True)
                session.capture_dir = folder
                _LOGGER.info("Kalibrieraufnahme aktiv für %s", session.task)
            except OSError:
                _LOGGER.exception("Kalibrieraufnahme konnte nicht angelegt werden")
        session.fetch_thread = threading.Thread(
            target=self._fetch_worker, args=(session,), name=f"{DOMAIN}-fetch", daemon=True
        )
        session.checks_thread = threading.Thread(
            target=self._checks_worker, args=(session,), name=f"{DOMAIN}-checks", daemon=True
        )
        with self._lock:
            if self._stop.is_set():
                return session
            self._session = session
            session.fetch_thread.start()
            session.checks_thread.start()
        if not self._configured_camera_entity:
            try:  # ha-bambulab may have loaded after this integration
                self.hass.loop.call_soon_threadsafe(self._refresh_camera_entity)
            except RuntimeError:
                pass
        _LOGGER.info("Druckstart erkannt: %s", session.task)
        self._publish(self._snapshot(s, now))
        return session

    def _tick_session(self, session: PrintSession, s: dict[str, Any], now: float) -> None:
        if s.get("layers"):
            with self._lock:
                session.layers = s["layers"]
        if s.get("layer") is not None:
            with self._lock:
                session.layer = s["layer"]
        status = s.get("status")
        if status == "pause":
            session.paused = True
        elif status == "running" and session.paused:
            session.paused = False
            with self._lock:
                session.alerted_failed.clear()
                session.marks = False
                session.pause_done.clear()
            _LOGGER.info("Druck nach Pause fortgesetzt: %s", session.task)
        codes = [c for c in (s.get("error"), *(x.strip() for x in (s.get("health") or "").split(","))) if c]
        with self._lock:
            session.error_codes = codes
        new = [c for c in codes if c not in session.told_codes]
        if new:
            session.told_codes.update(codes)
            self._emit_alert(
                session, "printer_error",
                f"Drucker meldet einen Fehler ({', '.join(new)}).",
                s.get("layer"),
                status=status,
            )

    def _finish_session(self, status: str, s: dict[str, Any]) -> None:
        with self._lock:
            session = self._session
            self._session = None
        if session is None:
            return
        self._finish_capture(session)
        session.stop.set()
        for thread in (session.fetch_thread, session.checks_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        layer, layers = s.get("layer"), s.get("layers") or session.layers
        if status == "failed":
            codes = [c for c in (s.get("error"), *(x.strip() for x in (s.get("health") or "").split(","))) if c]
            message = "Der Drucker meldet den Druck als fehlgeschlagen."
            if codes:
                message += f" Meldung: {', '.join(codes)}."
            self._emit_alert(session, "print_failed", message + " Bitte im Bambu Handy prüfen.", layer)
            verdict, problem, text = "print_failed", True, message
        elif status == "finish":
            verdict, problem, text = "finished", False, ""
            _LOGGER.info("Druck fertig: %s", session.task)
        else:
            verdict, problem, text = "idle", False, ""
            _LOGGER.info("Druck beendet (%s): %s", status, session.task)
        calibration = self._calibration_status(force=True)
        with self._lock:
            self._idle = self._idle_snapshot(
                verdict=verdict,
                problem=problem,
                message=text,
                task=session.task,
                layer=layer if layer is not None else session.layer,
                layers=layers,
                failed_parts=sorted(session.alerted_failed),
                scores=dict(session.scores),
                looks=session.looks,
                min_score=session.min_score,
                source=session.source,
                last_alert=session.last_alert,
                calibration=calibration,
            )

    # ------------------------------------------------------------------ G-code fetch

    def _prepare_checks(
        self, data: bytes, plate: int | None = None, layers: int | None = None
    ) -> tuple[Any, Any, dict[str, Any]]:
        """Build (Job, Checks, calibration info) from the downloaded file bytes."""
        from .engine import Camera, Checks, EmptyPlate, Job
        from .engine import toolhead as toolhead_engine

        from .engine.calibration import load_alignment

        text = read_job_text(data, plate, layers)
        cam_path = self.base_dir / "camera.json"
        camera = Camera.load(str(cam_path if cam_path.is_file() else DEFAULT_CAMERA))
        job = Job(text, camera)
        lib_path = self.base_dir / "toolhead-library.npz"
        lib = toolhead_engine.Library.load(str(lib_path)) if lib_path.is_file() else None
        plates = self.base_dir / "plates"
        plate_obj = EmptyPlate.of_job(job, plates) if plates.is_dir() else None
        checks = Checks(job, lib, plate_obj)
        info = {
            "camera": "custom" if cam_path.is_file() else "default_p1s",
            "toolhead": "custom" if lib is not None else "builtin",
            "plates": "custom" if plate_obj is not None else "online",
            "pack": "builtin_p1s",
            "toolhead_library": lib is not None,
            "plates_folder": plate_obj is not None,
            "mode": "full",
            "parts": len(job.checked),
            "alignment": load_alignment(self.base_dir),
        }
        return job, checks, info

    def _fetch_worker(self, session: PrintSession) -> None:
        # The checks thread waits on session.ready; always wake it, also when stopping.
        try:
            self._fetch_loop(session)
        finally:
            session.ready.set()

    def _fetch_loop(self, session: PrintSession) -> None:
        deadline = time.monotonic() + FETCH_DEADLINE
        attempt, last_error = 0, None
        while not session.stop.is_set() and time.monotonic() < deadline:
            s = self._printer.state()
            layers = s.get("layers")
            if s.get("status") is None or not layers:
                session.stop.wait(LAYERS_WAIT)
                continue
            with self._lock:
                session.layers = layers
            project = self._printer.project_for(session.task)
            local_name = (project or {}).get("local_name") or ""
            gcode_file = s.get("gcode_file") or ""
            plate = plate_hint(project, gcode_file, local_name)
            attempt += 1
            try:
                data, source = self._printer.fetch(
                    session.task, gcode_file, local_name, layers, project
                )
            except FetchError as error:
                last_error = str(error)
                if attempt == 1 or attempt % 5 == 0:
                    _LOGGER.info(
                        "G-Code für %s noch nicht verfügbar (Versuch %d): %s",
                        session.task, attempt, last_error,
                    )
                session.stop.wait(FETCH_RETRY)
                continue
            except Exception as error:  # never leave the checks waiting silently
                last_error = f"{type(error).__name__}: {error}"
                _LOGGER.exception("Unerwarteter Fehler beim G-Code-Abruf")
                session.stop.wait(FETCH_RETRY)
                continue
            try:
                job, checks, info = self._prepare_checks(data, plate, layers)
            except Exception as error:
                last_error = f"G-Code konnte nicht gelesen werden ({type(error).__name__}: {error})"
                _LOGGER.exception("G-Code für %s konnte nicht verarbeitet werden", session.task)
                session.stop.wait(FETCH_RETRY)
                continue
            if session.stop.is_set():
                return
            with self._lock:
                session.job, session.checks, session.source = job, checks, source
                session.calibration, session.fetch_error = info, None
            session.ready.set()
            _LOGGER.info(
                "G-Code für %s geladen: Quelle %s, %d Schichten, %d Teile, Prüfmodus %s",
                session.task, source, layers, info.get("parts", 0), info.get("mode"),
            )
            self._publish(self._snapshot(self._printer.state()))
            return
        if session.stop.is_set():
            return
        with self._lock:
            session.fetch_error = last_error or "Der Drucker hat keine Schichtzahl gemeldet."
        session.ready.set()
        _LOGGER.warning("Kein G-Code für %s: %s", session.task, session.fetch_error)
        self._publish(self._snapshot(self._printer.state()))

    # ------------------------------------------------------------------ checks

    def _checks_worker(self, session: PrintSession) -> None:
        session.ready.wait()
        if session.stop.is_set() or session.checks is None:
            return
        from PIL import Image

        checks = session.checks
        last_jpeg: bytes | None = None
        next_check = 0.0  # time.monotonic() value of the next allowed check
        while not session.stop.is_set():
            wait = next_check - time.monotonic()
            if wait > 0:
                session.stop.wait(wait)
                continue
            s = self._printer.state()
            if s.get("status") not in ACTIVE_STATUSES or s.get("layer") is None:
                session.stop.wait(0.5)
                continue
            next_check = time.monotonic() + CHECK_INTERVAL
            jpeg = self._next_still()
            if jpeg is None or jpeg == last_jpeg:
                session.stop.wait(0.5 if jpeg else 5.0)
                continue
            last_jpeg = jpeg
            try:
                image = Image.open(io.BytesIO(jpeg)).convert("RGB")
                look = checks.add(
                    image, time.time(), s["layer"], s["status"], s["stage"],
                    s.get("skipped") or (), elapsed=s.get("layer_age"),
                )
            except Exception as error:
                with self._lock:
                    session.engine_error = f"{type(error).__name__}: {error}"
                _LOGGER.exception("Die Prüfung ist gescheitert")
                self._emit_alert(
                    session, "error",
                    f"Die Prüfung wurde wegen eines Fehlers beendet ({type(error).__name__}: {error}).",
                    status=s.get("status"),
                )
                self._publish(self._snapshot(s))
                return
            if look is None or session.stop.is_set():
                continue
            self._handle_look(session, look, s)

    def _capture_look(self, session: PrintSession, look: Any, align: Any) -> None:
        """Save a few stills and their metadata when a calibration capture is armed."""
        if session.capture_dir is None or session.captured >= 8:
            return
        try:
            session.capture_dir.mkdir(parents=True, exist_ok=True)
            name = f"still_{session.captured:02d}.jpg"
            look.image.save(session.capture_dir / name, "JPEG", quality=85)
            record = {
                "file": name,
                "layer": look.layer,
                "time": look.time,
                "task": session.task,
                "scores": {k: (None if v is None else round(v * 100, 1))
                           for k, v in look.scores.items()},
                "alignment": align,
            }
            with open(session.capture_dir / "captures.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            session.captured += 1
        except OSError:
            _LOGGER.exception("Kalibrierbild konnte nicht gespeichert werden")

    def _finish_capture(self, session: PrintSession) -> None:
        if session.capture_dir is None:
            return
        alignments = list(getattr(session.checks, "_alignments", []) or [])
        report = {
            "task": session.task,
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "stills": session.captured,
            "alignment": getattr(session.checks, "alignment", None),
            "measurements": alignments,
            "note": "Bambu Print Guard calibration capture; export or inspect through the integration options.",
        }
        try:
            (session.capture_dir / "report.json").write_text(
                json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            _LOGGER.info("Kalibrieraufnahme gespeichert: %s", session.capture_dir)
        except OSError:
            _LOGGER.exception("Kalibrierbericht konnte nicht gespeichert werden")
        options = dict(getattr(self.entry, "options", None) or {})
        if options.get(CONF_CALIBRATE_NEXT):
            options[CONF_CALIBRATE_NEXT] = False
            try:
                self.hass.loop.call_soon_threadsafe(self._async_reset_calibrate, options)
            except RuntimeError:
                pass

    async def _async_reset_calibrate(self, options: dict[str, Any]) -> None:
        try:
            self.hass.config_entries.async_update_entry(self.entry, options=options)
        except Exception:  # entry removed while the print ended
            _LOGGER.debug("Kalibrierflag konnte nicht zurückgesetzt werden", exc_info=True)

    def _handle_look(self, session: PrintSession, look: Any, s: dict[str, Any]) -> None:
        if session.stop.is_set():
            return
        now = time.time()
        scores = {
            name: (None if value is None else round(value * 100, 1))
            for name, value in look.scores.items()
        }
        valid = [v for v in look.scores.values() if v is not None]
        min_score = round(min(valid) * 100, 1) if valid else None
        failed_now = sorted(look.failed)
        with self._lock:
            session.last_look = look
            session.layer = look.layer + 1
            session.marks = bool(look.marks.any())
            session.scores = scores
            session.min_score = min_score
            session.part_unclear = bool(getattr(look, "unclear", False))
            session.looks += 1
            if failed_now:
                session.alerted_failed.update(failed_now)
        align = getattr(session.checks, "alignment", None)
        if align and align != session.calibration.get("alignment"):
            from .engine.calibration import save_alignment

            session.calibration["alignment"] = align
            save_alignment(self.base_dir, align)
        self._capture_look(session, look, align)
        if failed_now:
            self._emit_alert(
                session, "part_failed",
                f"Teil steht nicht mehr: {', '.join(failed_now)}.",
                look,
                status=s.get("status"),
            )
        if look.strange and now - session.last_strange_alert >= ALERT_QUIET:
            with self._lock:
                session.last_strange_alert = now
            self._emit_alert(
                session, "filament_out_of_place",
                "Filament an einer Stelle erkannt, an der keines sein sollte.",
                look,
                status=s.get("status"),
            )
        self._publish(self._snapshot(s, now))

    # ------------------------------------------------------------------ alerts

    def handle_notification_action(self, event: Any) -> None:
        """React to a button in a Companion app notification (runs on the HA loop)."""
        action = str((getattr(event, "data", None) or {}).get("action") or "")
        prefixes = (
            f"{self._action_base}_pause_",
            f"{self._action_base}_confirm_",
            f"{self._action_base}_cancel_",
        )
        if not action.startswith(prefixes):
            return
        try:
            self.hass.async_create_task(self._async_notification_action(action))
        except Exception:
            _LOGGER.exception("Benachrichtigungsaktion konnte nicht verarbeitet werden")

    def pause_from_notification(self) -> tuple[bool, str]:
        """Pause the current print after the user confirmed a notification button."""
        try:
            status = self._printer.state().get("status")
        except Exception as error:
            return False, f"Der Druckerzustand konnte nicht gelesen werden ({type(error).__name__})."
        if status == "pause":
            return True, "Der Druck ist bereits pausiert."
        if status != "running":
            return False, "Es läuft gerade kein Druck, der pausiert werden kann."
        try:
            ok, reason = self._printer.pause()
        except Exception as error:
            return False, f"Die Pause hat nicht geklappt ({type(error).__name__}: {error})."
        if ok:
            _LOGGER.info("Druck über Benachrichtigung pausiert")
            return True, "Der Druck wurde pausiert."
        _LOGGER.warning("Pause über Benachrichtigung fehlgeschlagen: %s", reason)
        detail = f" ({reason})" if reason else ""
        return False, f"Die Pause hat nicht geklappt{detail}. Bitte im Bambu Handy pausieren oder abbrechen."

    def _new_pause_action(self, data: dict[str, Any], image: str | None, tag: str) -> str:
        now = time.monotonic()
        for key in [k for k, v in self._pending_pause.items() if v["expires"] < now]:
            self._pending_pause.pop(key, None)
        rid = uuid.uuid4().hex[:16]
        self._pending_pause[rid] = {
            "task": data.get("task") or "Druck",
            "image": image,
            "tag": tag,
            "expires": now + PENDING_PAUSE,
        }
        return f"{self._action_base}_pause_{rid}"

    async def _async_notification_action(self, action: str) -> None:
        now = time.monotonic()
        pause_prefix = f"{self._action_base}_pause_"
        confirm_prefix = f"{self._action_base}_confirm_"
        cancel_prefix = f"{self._action_base}_cancel_"
        if action.startswith(pause_prefix):
            rid = action[len(pause_prefix):]
            info = self._pending_pause.get(rid)
            if info is None or info["expires"] < now:
                self._pending_pause.pop(rid, None)
                return
            await self._async_send_pause_confirmation(rid, info)
        elif action.startswith(confirm_prefix):
            rid = action[len(confirm_prefix):]
            info = self._pending_pause.pop(rid, None)
            if info is None or info["expires"] < now:
                return
            ok, message = await self.hass.async_add_executor_job(self.pause_from_notification)
            await self._async_send_pause_result(info, ok, message)
        elif action.startswith(cancel_prefix):
            rid = action[len(cancel_prefix):]
            self._pending_pause.pop(rid, None)

    async def _async_send_pause_confirmation(self, rid: str, info: dict[str, Any]) -> None:
        if not self.notify_service or not self.hass.services.has_service("notify", self.notify_service):
            return
        task = info.get("task") or "Druck"
        extra: dict[str, Any] = {
            "group": DOMAIN,
            "tag": info.get("tag") or f"{DOMAIN}_{self.entry.entry_id}",
            "actions": [
                {"action": f"{self._action_base}_confirm_{rid}", "title": "Ja, pausieren"},
                {"action": f"{self._action_base}_cancel_{rid}", "title": "Abbrechen"},
            ],
        }
        if info.get("image"):
            extra["image"] = info["image"]
            extra["clickAction"] = f"/{DOMAIN}/{ALERT_PAGE}"
        payload = {
            "title": f"{ALERT_TITLE}: Wirklich pausieren?",
            "message": f"Druck „{task}“ wirklich pausieren?",
            "data": extra,
        }
        try:
            await self.hass.services.async_call(
                "notify", self.notify_service, payload, blocking=False
            )
        except Exception:
            _LOGGER.exception("Bestätigungsnachricht konnte nicht gesendet werden")

    async def _async_send_pause_result(
        self, info: dict[str, Any], ok: bool, message: str
    ) -> None:
        title = f"{ALERT_TITLE}: {'Pause' if ok else 'Pause nicht möglich'}"
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": f"{DOMAIN}_{self.entry.entry_id}_pause",
                },
                blocking=False,
            )
        except Exception:
            _LOGGER.exception("Interne Pausen-Benachrichtigung fehlgeschlagen")
        if not self.notify_service or not self.hass.services.has_service("notify", self.notify_service):
            return
        payload = {
            "title": title,
            "message": message,
            "data": {
                "group": DOMAIN,
                "tag": info.get("tag") or f"{DOMAIN}_{self.entry.entry_id}",
            },
        }
        try:
            await self.hass.services.async_call(
                "notify", self.notify_service, payload, blocking=False
            )
        except Exception:
            _LOGGER.exception("Pausen-Benachrichtigung über notify.%s fehlgeschlagen", self.notify_service)

    def _save_alert_image(
        self, session: PrintSession, look: Any, title: str, message: str = ""
    ) -> str | None:
        if look is None or session.job is None:
            return None
        try:
            from .alert_image import render_alert

            data = render_alert(session.job, look, title)
            self.alerts_dir.mkdir(parents=True, exist_ok=True)
            target = self.alerts_dir / ALERT_FILE
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(target)
            self._save_alert_page(title, message)
            return f"/{DOMAIN}/{ALERT_FILE}"
        except Exception:
            _LOGGER.exception("Alarmbild konnte nicht erstellt werden")
            return None

    def _save_alert_page(self, title: str, message: str) -> None:
        """A small phone page with the full alert text and the alert image."""
        stamp = datetime.now().astimezone().strftime("%d.%m.%Y %H:%M:%S")
        page = (
            "<!doctype html>\n<html lang=\"de\">\n<head>\n"
            "<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>{html.escape(title)}</title>\n"
            "<style>body{margin:0;padding:16px;background:#121212;color:#f0f0f0;"
            "font-family:system-ui,sans-serif}h1{font-size:1.25em;margin:0 0 10px}"
            "p{line-height:1.45;white-space:pre-wrap}.time{color:#aaa;font-size:.9em}"
            "img{width:100%;height:auto;border-radius:8px;margin-top:12px}</style>\n"
            "</head>\n<body>\n"
            f"<h1>{html.escape(title)}</h1>\n"
            f"<p>{html.escape(message)}</p>\n"
            f"<p class=\"time\">{html.escape(stamp)}</p>\n"
            f"<img src=\"{ALERT_FILE}\" alt=\"Alarmbild\">\n"
            "</body>\n</html>\n"
        )
        target = self.alerts_dir / ALERT_PAGE
        tmp = target.with_suffix(".tmp")
        tmp.write_text(page, encoding="utf-8")
        tmp.replace(target)

    def _pause_for_alert(
        self, session: PrintSession, kind: str, status: str | None
    ) -> tuple[str, bool]:
        """Send one pause for an enabled alert kind. Returns (note, paused)."""
        with self._lock:
            if kind in session.pause_done:
                return "", False
            session.pause_done.add(kind)
        if status is None:
            try:
                status = self._printer.state().get("status")
            except Exception:
                _LOGGER.debug("Druckerzustand vor der Pause nicht lesbar", exc_info=True)
                status = None
        if status == "pause":
            return "Der Druck ist bereits pausiert.", False
        if status != "running":
            _LOGGER.info("Automatische Pause nicht gesendet: Druckstatus ist %s", status)
            return "", False
        try:
            ok, reason = self._printer.pause()
        except Exception as error:
            _LOGGER.exception("Automatische Pause konnte nicht gesendet werden")
            ok, reason = False, f"{type(error).__name__}: {error}"
        if ok:
            _LOGGER.info("Druck nach Alarm %s pausiert: %s", kind, session.task)
            return (
                "Der Druck wurde automatisch pausiert. Bitte prüfen und im Bambu Handy "
                "fortsetzen oder abbrechen.",
                True,
            )
        _LOGGER.warning("Automatische Pause nach Alarm %s fehlgeschlagen: %s", kind, reason)
        detail = f" ({reason})" if reason else ""
        return (
            f"Die automatische Pause hat nicht geklappt{detail}. Bitte im Bambu Handy "
            "pausieren oder abbrechen.",
            False,
        )

    def _emit_alert(
        self,
        session: PrintSession,
        kind: str,
        message: str,
        look: Any = None,
        layer: int | None = None,
        status: str | None = None,
    ) -> None:
        """Send one alert through HA. Safe to call from any manager thread."""
        if self._stop.is_set():
            return
        paused = False
        key = PAUSE_OPTIONS.get(kind)
        if key is not None:
            options = getattr(self.entry, "options", None) or {}
            if options.get(key):
                note, paused = self._pause_for_alert(session, kind, status)
            else:
                note = "Bitte den Druck prüfen und im Bambu Handy pausieren oder abbrechen."
            if note:
                message = f"{message.rstrip()} {note}"
        title = f"{ALERT_TITLE}: {KIND_TITLES.get(kind, 'Hinweis')}"
        alert_look = look if look is not None else getattr(session, "last_look", None)
        image = self._save_alert_image(session, alert_look, title, message)
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with self._lock:
            session.last_alert = {
                "type": kind, "message": message, "time": stamp, "image": image,
                "paused": paused,
            }
            data = {
                "type": kind,
                "title": title,
                "message": message,
                "task": session.task,
                "layer": layer if layer is not None else session.layer,
                "layers": session.layers,
                "parts": sorted(session.alerted_failed),
                "source": session.source,
                "image": image,
                "time": stamp,
                "entry_id": self.entry.entry_id,
                "paused": paused,
            }
        _LOGGER.warning("%s: %s", title, message)
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._async_alert(data, title, message, image), self.hass.loop
            )
        except RuntimeError:
            return
        future.add_done_callback(self._alert_done)

    @staticmethod
    def _alert_done(future: Any) -> None:
        try:
            future.result()
        except Exception:
            _LOGGER.exception("Alarm konnte nicht zugestellt werden")

    async def _async_alert(
        self, data: dict[str, Any], title: str, message: str, image: str | None
    ) -> None:
        shown = message
        if image:
            shown += f"\n\n![Alarmbild](/{DOMAIN}/{ALERT_FILE})"
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": shown,
                    "notification_id": f"{DOMAIN}_{self.entry.entry_id}",
                },
                blocking=False,
            )
        except Exception:
            _LOGGER.exception("Interne Benachrichtigung fehlgeschlagen")
        if self.notify_service:
            if self.hass.services.has_service("notify", self.notify_service):
                payload: dict[str, Any] = {"title": title, "message": message}
                tag = f"{DOMAIN}_{self.entry.entry_id}"
                extra: dict[str, Any] = {"group": DOMAIN, "tag": tag}
                if image:
                    extra["image"] = image
                    extra["clickAction"] = f"/{DOMAIN}/{ALERT_PAGE}"
                if data.get("type") in PAUSE_OPTIONS and not data.get("paused"):
                    action = self._new_pause_action(data, image, tag)
                    extra["actions"] = [{"action": action, "title": "Pausieren"}]
                payload["data"] = extra
                try:
                    await self.hass.services.async_call(
                        "notify", self.notify_service, payload, blocking=False
                    )
                except Exception:
                    _LOGGER.exception("Benachrichtigung über notify.%s fehlgeschlagen", self.notify_service)
            else:
                _LOGGER.warning(
                    "Der Dienst notify.%s ist nicht verfügbar; nur die interne Benachrichtigung "
                    "wurde erstellt", self.notify_service,
                )
        try:
            self.hass.bus.async_fire(EVENT_ALERT, data)
        except Exception:
            _LOGGER.exception("Ereignis %s konnte nicht ausgelöst werden", EVENT_ALERT)
