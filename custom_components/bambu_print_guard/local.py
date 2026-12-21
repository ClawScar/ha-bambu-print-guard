"""Talk to a Bambu Lab P1S over the local network, in cloud mode too.

Three of the printer's services are used, all over TLS, as user ``bblp`` with the
printer's access code. No Bambu cloud login is needed for them, and the printer keeps
working in Bambu Handy and Bambu Studio's cloud mode.

- MQTT on port 8883: the printer reports its state, and echoes the ``project_file``
  command with the job's name, MD5 and (for a cloud print) its download link.
- The chamber camera on port 6000 (P1 and A1 series): JPEG stills. A P1S serves two
  connections at once; close the camera in other programs if a third one is needed.
- FTPS on port 990: the job's file, if the printer has it.

The printer's certificate must be signed by Bambu Lab and made out to the serial number
in the settings, so the access code goes to no other device.
"""
from __future__ import annotations

import ftplib
import io
import json
import re
import socket
import ssl
import struct
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .fetch import Fetcher, project_info

USER = "bblp"
CA = Path(__file__).resolve().parent / "certs" / "bambu-ca.pem"
CONNECT = 10  # s to wait for a connection
KEEPALIVE = 30  # s without a word before asking the printer whether it is there
RETRY = 2, 30  # s between attempts to connect: at first, and at most
TICK = 0.5  # s between looks for something to send (keeps idle wakeups low)
FIRST = 15  # s to wait for the first state or the first still
FRESH = 20  # s: an older still isn't handed out
UNUSED = 60  # s without a request before the camera's connection is closed
LASTS = 10  # s: an error code gone sooner was no error (canceling a print gives one)
PORTS = dict(reports=8883, camera=6000, files=990)
INFO = 4  # a health message's lowest severity: for information only
BIGGEST = 4 << 20  # bytes: more than any still
PROJECTS_KEPT = 8
PROJECT_FALLBACK = 300  # s: a recent project echo is used if the names differ slightly


class Refused(OSError):
    """The printer is there, but turned down the access code or the certificate."""


class AuthError(Refused):
    """The printer turned down the access code."""


class SerialMismatch(Refused):
    """The certificate belongs to another printer."""


class CannotConnect(OSError):
    """No usable connection to the printer."""


def context(ca: Path = CA) -> ssl.SSLContext:
    """TLS settings that accept only printers made by Bambu Lab."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(str(ca))
    ctx.check_hostname = False  # the name is the serial number: see check()
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT  # Bambu's CA lacks an extension
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2  # some firmware hangs on 1.3
    return ctx


def check(sock: ssl.SSLSocket, serial: str) -> None:
    """Make sure that a connection's certificate is made out to the serial number."""
    names = [v for part in sock.getpeercert()["subject"] for k, v in part if k == "commonName"]
    if serial not in names:
        sock.close()
        raise SerialMismatch(
            f"the printer there has the serial number {', '.join(names) or 'unknown'}, "
            f"not the one in the settings"
        )


def _text(value: str) -> bytes:
    raw = value.encode()
    return struct.pack(">H", len(raw)) + raw


def _send(sock: socket.socket, kind: int, body: bytes = b"") -> None:
    size, out = len(body), b""
    while True:
        size, low = divmod(size, 128)
        out += bytes([low | (128 if size else 0)])
        if not size:
            break
    sock.sendall(bytes([kind]) + out + body)


class Service(threading.Thread):
    """A connection that is kept up until close()."""

    def __init__(self, printer: "Printer", port_name: str):
        super().__init__(daemon=True, name=f"bambu_print_guard-{port_name}")
        self.printer = printer
        self.port = printer.ports[port_name]
        self.over, self.error = threading.Event(), None

    def run(self) -> None:
        wait = RETRY[0]
        while not self.over.is_set():
            begun = time.monotonic()
            try:
                with socket.create_connection((self.printer.host, self.port), CONNECT) as raw:
                    with context(self.printer.ca).wrap_socket(
                        raw, server_hostname=self.printer.serial
                    ) as sock:
                        check(sock, self.printer.serial)
                        self.talk(sock)
            except (OSError, ValueError, struct.error) as e:
                self.error = e
            self.lost()
            wait = RETRY[0] if time.monotonic() - begun > 60 else min(2 * wait, RETRY[1])
            self.over.wait(wait)

    def talk(self, sock: ssl.SSLSocket) -> None:
        raise NotImplementedError

    def lost(self) -> None:
        pass

    def close(self) -> None:
        self.over.set()


class Reports(Service):
    """The printer's state, kept up to date over MQTT 3.1.1, and the project echoes."""

    def __init__(self, printer: "Printer"):
        super().__init__(printer, "reports")
        self.state: dict[str, Any] = {}
        self.up, self.lock = threading.Event(), threading.Condition()
        self.projects: list[dict[str, Any]] = []
        self.topic = f"device/{printer.serial}/"
        self._out = threading.Lock()
        self._sock: ssl.SSLSocket | None = None
        self._seq = 0
        self._packet_id = 0
        self._waiting: dict[str, threading.Event] = {}
        self._answers: dict[str, dict[str, Any]] = {}

    def lost(self) -> None:
        self.up.clear()
        with self._out:
            self._sock = None
        with self.lock:
            self.state = {}
            for event in self._waiting.values():
                event.set()
        self.printer.wake.set()

    def _write(self, kind: int, body: bytes = b"") -> None:
        with self._out:
            sock = self._sock
            if sock is None:
                raise OSError("the printer closed the connection")
            _send(sock, kind, body)

    def _publish(self, message: dict[str, Any]) -> None:
        self._write(0x30, _text(self.topic + "request") + json.dumps(message).encode())

    def pause(self, timeout: float = 4.0) -> tuple[bool, str]:
        """Ask the printer to pause. Returns (accepted, reason)."""
        if not self.up.is_set():
            return False, "keine Verbindung zum Drucker"
        with self.lock:
            self._seq += 1
            seq = str(self._seq)
            self._packet_id = (self._packet_id % 65535) + 1
            packet = self._packet_id
            event = threading.Event()
            self._waiting[seq] = event
        message = {"print": {"sequence_id": seq, "command": "pause", "param": ""}}
        try:
            with self._out:
                sock = self._sock
                if sock is None:
                    raise OSError("the printer closed the connection")
                payload = (
                    _text(self.topic + "request") + struct.pack(">H", packet)
                    + json.dumps(message).encode()
                )
                _send(sock, 0x32, payload)
        except OSError as error:
            with self.lock:
                self._waiting.pop(seq, None)
            return False, str(error) or "Senden fehlgeschlagen"
        event.wait(timeout)
        with self.lock:
            self._waiting.pop(seq, None)
            answer = self._answers.pop(seq, None)
        if answer is None:
            return False, "keine Antwort vom Drucker"
        result = str(answer.get("result") or "").lower()
        if result == "success":
            return True, ""
        reason = str(answer.get("reason") or answer.get("result") or "abgelehnt")
        return False, reason

    def talk(self, sock: ssl.SSLSocket) -> None:
        topic = self.topic
        with self._out:
            self._sock = sock
        self._write(
            0x10,
            _text("MQTT") + b"\x04\xc2" + struct.pack(">H", 2 * KEEPALIVE)
            + _text(f"print-guard-{uuid.uuid4().hex[:12]}")
            + _text(USER) + _text(self.printer.code()),
        )
        sock.settimeout(TICK)
        data, heard, asked = b"", time.monotonic(), False
        while not self.over.is_set():
            try:
                more = sock.recv(65536)
                if not more:
                    raise OSError("the printer closed the connection")
                data, heard, asked = data + more, time.monotonic(), False
            except TimeoutError:
                quiet = time.monotonic() - heard
                if quiet > 2 * KEEPALIVE:
                    raise OSError("the printer stopped answering") from None
                if quiet > KEEPALIVE and not asked:
                    self._write(0xC0)  # a ping
                    asked = True
            while (packet := self.packet(data)) is not None:
                kind, body, data = packet
                if kind >> 4 == 2:  # the answer to the login
                    if body[1]:
                        raise AuthError("the printer turned down the access code")
                    self._write(0x82, b"\x00\x01" + _text(topic + "report") + b"\x00")
                elif kind >> 4 == 9:  # subscribed: ask for everything once
                    self._publish(dict(pushing=dict(sequence_id="0", command="pushall")))
                elif kind >> 4 == 3:
                    n = 2 + struct.unpack(">H", body[:2])[0] + (2 if kind & 6 else 0)
                    try:
                        self.take(json.loads(body[n:]))
                    except ValueError:
                        continue

    @staticmethod
    def packet(data: bytes) -> tuple[int, bytes, bytes] | None:
        """(kind, body, the rest) of the first packet, or None until it is complete."""
        size = shift = 0
        for i, b in enumerate(data[1:5], 2):
            size |= (b & 127) << shift
            shift += 7
            if b < 128:
                end = i + size
                return (data[0], data[i:end], data[end:]) if len(data) >= end else None
        return None

    def take(self, message: Any) -> None:
        p = message.get("print") if isinstance(message, dict) else None
        if not isinstance(p, dict):
            return
        if p.get("command") == "project_file":
            info = project_info(p)
            if info is not None:
                with self.lock:
                    self.projects.append(info)
                    del self.projects[:-PROJECTS_KEPT]
                    self.lock.notify_all()
                self.printer.wake.set()
            return
        if p.get("command") == "pause" and "result" in p:
            seq = str(p.get("sequence_id", ""))
            with self.lock:
                event = self._waiting.get(seq)
                if event is not None:
                    self._answers[seq] = dict(p)
                    event.set()
            self.printer.wake.set()
            return
        with self.lock:
            if p.get("command") == "push_status":
                if p.get("print_error") and p["print_error"] != self.state.get("print_error"):
                    self.state["error_since"] = time.monotonic()
                if "layer_num" in p and p["layer_num"] != self.state.get("layer_num"):
                    # When the printer reports a new layer, its path starts about now.
                    self.state["layer_since"] = time.monotonic()
                self.state.update(p)
                if "gcode_state" in self.state:
                    self.up.set()
            self.lock.notify_all()
        self.printer.wake.set()

    def project_for(self, task: str) -> dict[str, Any] | None:
        """The newest project echo for this job, if one was heard; a copy, with the URL."""
        now = time.time()
        with self.lock:
            recent = [p for p in self.projects if now - p["received_at"] <= 7200]
            wanted = (task or "").strip().lower()
            if wanted:
                for info in reversed(recent):
                    name = (info.get("task") or "").strip().lower()
                    if name == wanted or not name:
                        return self._copy(info)
                for info in reversed(recent):
                    if now - info["received_at"] <= PROJECT_FALLBACK:
                        return self._copy(info)
            elif recent:
                return self._copy(recent[-1])
        return None

    @staticmethod
    def _copy(info: dict[str, Any]) -> dict[str, Any]:
        out = dict(info)
        if info.get("cloud"):
            out["cloud"] = dict(info["cloud"])
        return out


class Stills(Service):
    """The latest still of the chamber camera. The connection is opened when a still is
    asked for and closed when none has been for a while."""

    def __init__(self, printer: "Printer"):
        super().__init__(printer, "camera")
        self.jpeg, self.at, self.wanted = None, 0.0, time.monotonic()
        self.new = threading.Condition()
        self._sock: ssl.SSLSocket | None = None

    def close(self) -> None:
        super().close()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)  # wake a blocked read so the thread ends
            except OSError:
                pass

    def talk(self, sock: ssl.SSLSocket) -> None:
        self._sock = sock
        name, code = USER.encode(), self.printer.code().encode()
        sock.sendall(struct.pack("<IIII32s32s", 0x40, 0x3000, 0, 0, name, code))
        sock.settimeout(FRESH)
        stream = sock.makefile("rb")
        while not self.over.is_set():
            head = stream.read(16)
            if len(head) < 16:
                raise Refused("the camera closed the connection: is the access code right?")
            size = struct.unpack("<I", head[:4])[0]
            if size > BIGGEST:
                raise ValueError("no still where one was expected")
            jpeg = stream.read(size)
            if jpeg[:2] != b"\xff\xd8" or jpeg[-2:] != b"\xff\xd9":
                raise ValueError("a broken still")
            with self.new:
                self.jpeg, self.at = jpeg, time.monotonic()
                self.new.notify_all()
            if time.monotonic() - self.wanted > UNUSED:
                self.close()


class Files(ftplib.FTP_TLS):
    """FTP under TLS from the first byte, with the data connections in the same TLS
    session, as the printer requires."""

    def __init__(self, printer: "Printer"):
        super().__init__(context=context(printer.ca), timeout=30)
        self.printer, self._sock = printer, None
        self.connect(printer.host, printer.ports["files"])
        self.login(USER, printer.code())
        self.prot_p()

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.printer.serial)
            check(value, self.printer.serial)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        return self.context.wrap_socket(
            conn, server_hostname=self.printer.serial, session=self.sock.session
        ), size

    def fetch(self, command: str) -> bytes | None:
        """The answer to a command that sends data, or None if the printer has no such
        file or folder. (ftplib's own methods end with a TLS goodbye, which the printer
        doesn't return.)"""
        self.voidcmd("TYPE I")
        try:
            conn = self.transfercmd(command)
        except ftplib.error_perm:
            return None
        out = io.BytesIO()
        with conn:
            while block := conn.recv(65536):
                out.write(block)
        self.voidresp()
        return out.getvalue()


class Printer:
    """One printer. Connections are opened when they are first needed."""

    def __init__(self, host: str, serial: str, code: str, ca: Path = CA, ports: dict | None = None):
        self.host, self.serial, self.ca = host, serial, ca
        self.ports = dict(PORTS if ports is None else ports)
        self._code = str(code).strip()
        self.lock = threading.Lock()
        self.wake = threading.Event()  # set when the printer sends news
        self._closed = False
        self.reports: Reports | None = None
        self.camera: Stills | None = None

    def code(self) -> str:
        return self._code

    def connected(self) -> Reports | None:
        """The connection for reports that has the printer's state, or None."""
        with self.lock:
            if self._closed:
                return None
            if self.reports is None:
                self.reports = Reports(self)
                self.reports.start()
                self.reports.up.wait(FIRST)
        return self.reports if self.reports.up.is_set() else None

    def why(self) -> str:
        """Why the printer can't be reached, in words."""
        e = self.reports and self.reports.error
        return str(e) if e else "no answer"

    def state(self) -> dict[str, Any]:
        """What the printer says it is doing. Missing things are None or empty."""
        link = self.connected()
        s: dict[str, Any] = {}
        if link:
            with link.lock:
                s = dict(link.state)
        status = str(s.get("gcode_state", "")).lower() or None
        stage = s.get("stg_cur")
        if stage in (-1, 255) or status in ("idle", "failed"):
            stage = "idle"
        elif stage is not None:
            stage = "printing" if stage == 0 else str(stage)
        lasted = time.monotonic() - s.get("error_since", 0) > LASTS
        code = f"{s.get('print_error') or 0:08X}"
        health = [
            f"{h['attr']:08X}{h['code']:08X}"
            for h in s.get("hms") or []
            if h["code"] >> 16 < INFO
        ]
        fun = s.get("fun")
        task = s.get("subtask_name") or Path(s.get("gcode_file") or "a print").name
        since = s.get("layer_since")
        return dict(
            status=status,
            stage=stage,
            layer=s.get("layer_num"),
            layers=s.get("total_layer_num"),
            layer_age=max(0.0, time.monotonic() - since) if since is not None else None,
            task=task,
            subtask_name=s.get("subtask_name") or "",
            gcode_file=s.get("gcode_file") or "",
            skipped=[int(i) for i in s.get("s_obj") or []],
            error=f"{code[:4]}-{code[4:]}" if s.get("print_error") and lasted else "",
            health=", ".join("-".join(re.findall("....", h)) for h in health),
            percent=s.get("mc_percent"),
            remaining=s.get("mc_remaining_time"),
        )

    def project_for(self, task: str) -> dict[str, Any] | None:
        """The project echo for this job (with the cloud link), if one was heard."""
        link = self.connected()
        return link.project_for(task) if link else None

    def still(self) -> bytes | None:
        """The camera's latest still (a JPEG), or None if there is no fresh one."""
        with self.lock:
            if self._closed:
                return None
            if self.camera is None or self.camera.over.is_set():
                self.camera = Stills(self)
                self.camera.start()
            camera = self.camera
            camera.wanted = time.monotonic()
        fresh = lambda: camera.jpeg and time.monotonic() - camera.at < FRESH
        with camera.new:
            return camera.jpeg if camera.new.wait_for(fresh, FIRST) else None

    def fetch(self, task: str, gcode_file: str, local_name: str, layers: int,
              project: dict[str, Any] | None) -> tuple[bytes, str]:
        """Get the job's file: FTPS first, then the cloud link. Raises FetchError."""
        return Fetcher(lambda: Files(self)).fetch(task, gcode_file, local_name, layers, project)

    def pause(self, timeout: float = 4.0) -> tuple[bool, str]:
        """Ask the printer to pause. Returns (accepted, reason)."""
        with self.lock:
            link = self.reports
        if link is None or not link.up.is_set():
            return False, "keine Verbindung zum Drucker"
        return link.pause(timeout)

    def close(self) -> None:
        with self.lock:
            self._closed = True
            camera = self.camera
        self.wake.set()
        services = [s for s in (self.reports, camera) if s is not None]
        for service in services:
            service.close()
        for service in services:
            if service.is_alive() and service is not threading.current_thread():
                service.join(timeout=3.0)


def probe(host: str, serial: str, code: str, ca: Path = CA, timeout: float = 10.0,
          ports: dict | None = None) -> dict[str, Any]:
    """Log in over MQTT, subscribe, ask for the printer's state and wait for it.

    Returns a small state summary. Raises AuthError if the access code is wrong,
    SerialMismatch if the certificate is for another printer, CannotConnect otherwise.
    """
    ports = PORTS if ports is None else ports
    topic = f"device/{serial}/"
    try:
        raw = socket.create_connection((host, ports["reports"]), timeout)
    except OSError as error:
        raise CannotConnect(f"no connection: {error}") from error
    try:
        with context(ca).wrap_socket(raw, server_hostname=serial) as sock:
            check(sock, serial)
            sock.settimeout(timeout)
            _send(
                sock, 0x10,
                _text("MQTT") + b"\x04\xc2" + struct.pack(">H", 2 * KEEPALIVE)
                + _text(f"print-guard-probe-{uuid.uuid4().hex[:8]}")
                + _text(USER) + _text(str(code).strip()),
            )
            data, deadline = b"", time.monotonic() + timeout
            while time.monotonic() < deadline:
                while (packet := Reports.packet(data)) is not None:
                    kind, body, data = packet
                    if kind >> 4 == 2:
                        if body[1]:
                            raise AuthError("the printer turned down the access code")
                        _send(sock, 0x82, b"\x00\x01" + _text(topic + "report") + b"\x00")
                    elif kind >> 4 == 9:  # subscribed: ask for everything once
                        _send(
                            sock, 0x30,
                            _text(topic + "request")
                            + json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}).encode(),
                        )
                    elif kind >> 4 == 3:
                        n = 2 + struct.unpack(">H", body[:2])[0] + (2 if kind & 6 else 0)
                        try:
                            message = json.loads(body[n:])
                        except ValueError:
                            continue
                        p = message.get("print") if isinstance(message, dict) else None
                        if isinstance(p, dict) and "gcode_state" in p:
                            return {
                                "status": str(p.get("gcode_state") or "").lower() or None,
                                "task": p.get("subtask_name") or "",
                                "layers": p.get("total_layer_num") or 0,
                            }
                try:
                    chunk = sock.recv(65536)
                except TimeoutError:
                    break
                if not chunk:
                    raise CannotConnect("the printer closed the connection")
                data += chunk
    except (AuthError, SerialMismatch, CannotConnect):
        raise
    except (ssl.SSLError, OSError, ValueError, struct.error) as error:
        raise CannotConnect(str(error) or type(error).__name__) from error
    raise CannotConnect("the printer sent no state in time")
