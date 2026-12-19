"""Find and fetch the current job's G-code file, without the Bambu cloud API.

Two ways, tried in this order:

1. The printer's own FTPS server on port 990 (user ``bblp``, the printer's access code).
   It is served in cloud mode too. The file is kept on the microSD card, in the root
   folder or in ``/cache``, usually as ``<job>.gcode.3mf`` or ``<job>.3mf``.
2. The cloud download link that the printer gets with the ``project_file`` command. It is
   a presigned HTTPS link (no login), valid for about an hour. The printer echoes that
   command on its MQTT report topic when a cloud print starts.

A file is accepted only when its number of layers matches the printer's, so an older file
with the same name is not taken. A cloud download is also checked against the command's
MD5 when one was sent. The link itself is never written to a log line: anyone holding it
can fetch the file until it expires.
"""
from __future__ import annotations

import hashlib
import io
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from typing import Any, Callable

MAX_CLOUD_BYTES = 256 * 1024 * 1024  # bytes: more than any sliced file we expect
CLOUD_TIMEOUT = 180  # seconds for one download
CLOUD_MARGIN = 30.0  # seconds before a link's stated expiry that we stop using it
GCODE_IN_3MF = re.compile(r"Metadata/plate_(\d+)\.gcode")
PLATE_NAME = re.compile(r"(?:^|[/_])plate_(\d+)(?:\.gcode)?(?:\.3mf)?$", re.IGNORECASE)


def plate_number(value: Any) -> int | None:
    """The plate number in a path or file name, e.g. Metadata/plate_2.gcode."""
    if not isinstance(value, str):
        return None
    match = PLATE_NAME.search(value.strip())
    return int(match.group(1)) if match else None


def plate_hint(project: dict[str, Any] | None, gcode_file: str = "", local_name: str = "") -> int | None:
    """The plate of a multi-plate 3MF that is printed, as far as the printer tells us."""
    plate = (project or {}).get("plate")
    if plate is not None:
        return int(plate)
    return plate_number(gcode_file) or plate_number(local_name)


class FetchError(Exception):
    """The G-code could not be fetched. The message is safe to show and to log."""


def parse_amz_expiry(url: str) -> float | None:
    """When a presigned S3 link expires (epoch seconds), or None if the URL doesn't say."""
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        date = (query.get("X-Amz-Date") or [None])[0]
        seconds = int((query.get("X-Amz-Expires") or ["0"])[0])
        if not date or seconds <= 0:
            return None
        signed = datetime.strptime(date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return signed.timestamp() + seconds
    except (TypeError, ValueError):
        return None


def cloud_link(url: Any) -> dict[str, Any] | None:
    """The cloud link a ``project_file`` command names, or None (it isn't one)."""
    if not isinstance(url, str) or not re.match(r"(?i)^https://", url):
        return None
    return {"url": url, "expires_at": parse_amz_expiry(url)}


def local_file_name(url: Any) -> str | None:
    """The file name in a ``file://`` or ``ftp://`` URL, or None for anything else."""
    if not isinstance(url, str):
        return None
    match = re.match(r"(?i)^(?:file|ftp)://+", url)
    if not match:
        return None
    name = url[match.end():].split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return urllib.parse.unquote(name) or None


def project_info(command: dict[str, Any], now: float | None = None) -> dict[str, Any] | None:
    """What the printer's echo of a ``project_file`` command says about the job.

    Kept small and separate from the raw command, so the presigned link doesn't leak into
    logs or sensor attributes.
    """
    if not isinstance(command, dict) or command.get("command") != "project_file":
        return None
    md5 = command.get("md5")
    md5 = str(md5) if md5 not in (None, "", "0") else None
    task = command.get("subtask_name") if isinstance(command.get("subtask_name"), str) else ""
    return {
        "task": task,
        "local_name": local_file_name(command.get("url")),
        "cloud": cloud_link(command.get("url")),
        "md5": md5,
        "plate": plate_number(command.get("param")),
        "received_at": time.time() if now is None else now,
    }


def _text_layers(text: bytes) -> int | None:
    found = re.search(rb"; total layer number: (\d+)|total_layer_count: \d+/(\d+)", text)
    return int(found[1] or found[2]) if found else None


def _job_gcode(
    data: bytes, plate: int | None = None, layers: int | None = None
) -> tuple[int | None, bytes | None]:
    """(layer count, G-code bytes) of the printed plate.

    A 3MF holds one Metadata/plate_<n>.gcode per plate. The plate from the print command
    wins; without it, the first plate whose layer count matches the printer's is taken,
    so another plate's layout is never used for the checks.
    """
    if not data:
        return None, None
    if data[:2] != b"PK":
        return _text_layers(data), data
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            plates = sorted(
                (int(match.group(1)), name)
                for name in archive.namelist()
                if (match := GCODE_IN_3MF.fullmatch(name)) is not None
            )
            if not plates:
                return None, None
            order = sorted(plates, key=lambda item: (item[0] != plate, item[0]))
            first = None
            for _, name in order:
                body = archive.read(name)
                count = _text_layers(body)
                if first is None:
                    first = (count, body)
                if layers is None or count == layers:
                    return count, body
            return first
    except (zipfile.BadZipFile, KeyError, OSError):
        return None, None


def layers_in(data: bytes, plate: int | None = None, layers: int | None = None) -> int | None:
    """How many layers a job's file has, or None if it can't be told."""
    return _job_gcode(data, plate, layers)[0]


def read_job_text(data: bytes, plate: int | None = None, layers: int | None = None) -> str:
    """The G-code in a sliced .3mf's bytes or a plain G-code file's bytes."""
    _, body = _job_gcode(data, plate, layers)
    if body is None:
        if data[:2] == b"PK":
            raise ValueError("die 3MF enthält keinen G-Code (Metadata/plate_<n>.gcode)")
        return ""
    return body.decode("utf-8", "replace")


def candidate_paths(task: str, gcode_file: str = "", local_name: str = "") -> list[str]:
    """Paths on the printer's FTP server that may hold the job, likeliest first."""
    names: list[str] = []

    def add(raw: str | None) -> None:
        name = (raw or "").strip().lstrip("/")
        if name and name not in names:
            names.append(name)

    for raw in (gcode_file, local_name):
        if raw and raw.lower().endswith((".3mf", ".gcode")):
            add(raw)
    base = (task or "").strip().lstrip("/")
    if base:
        if base.lower().endswith((".3mf", ".gcode")):
            add(base)
        else:
            add(base + ".gcode.3mf")
            add(base + ".3mf")
    out: list[str] = []
    for name in names:
        for folder in ("/", "/cache/"):
            path = folder + name
            if path not in out:
                out.append(path)
    return out


def _plain(name: str) -> str:
    return re.sub(r"[\W_]+", "", re.sub(r"(\.gcode)?\.3mf$", "", name.lower()))


def fuzzy_name(listing: bytes | str, task: str) -> list[str]:
    """Names in an NLST listing that look like the task, after the slicer changed spaces."""
    if not task:
        return []
    text = listing.decode("utf-8", "replace") if isinstance(listing, bytes) else listing
    wanted = _plain(task)
    out = []
    for line in text.splitlines():
        name = line.strip().rsplit("/", 1)[-1]
        if name.lower().endswith(".3mf") and _plain(name) == wanted and name not in out:
            out.append(name)
    return out


def _safe_ftp_error(error: BaseException) -> str:
    text = str(error).strip()
    return text or type(error).__name__


class Fetcher:
    """Fetch the job's file, from the printer's FTPS first and the cloud link second."""

    def __init__(
        self,
        ftp_factory: Callable[[], Any] | None,
        urlopen: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        """ftp_factory: returns a context manager with ``fetch(command) -> bytes | None``;
        urlopen: like urllib.request.urlopen (for tests); clock: for the link's expiry."""
        self.ftp_factory = ftp_factory
        self.urlopen = urlopen or urllib.request.urlopen
        self.clock = clock

    def fetch(
        self,
        task: str,
        gcode_file: str,
        local_name: str,
        layers: int,
        project: dict[str, Any] | None = None,
    ) -> tuple[bytes, str]:
        """(file bytes, "ftp" or "cloud"). Raises FetchError with a safe message."""
        plate = plate_hint(project, gcode_file, local_name)
        ftp_problem: str | None = None
        if self.ftp_factory is not None:
            try:
                found = self._from_ftp(task, gcode_file, local_name, layers, plate)
                if found is not None:
                    return found, "ftp"
                ftp_problem = "keine Datei mit passender Schichtzahl"
            except Exception as error:  # ftplib errors, TLS errors, timeouts and EOF
                ftp_problem = _safe_ftp_error(error)

        cloud_problem: str | None = None
        link = (project or {}).get("cloud")
        if link:
            try:
                return self._from_cloud(project, layers, plate), "cloud"
            except FetchError as error:
                cloud_problem = str(error)
        else:
            cloud_problem = "kein Cloud-Link bekannt"

        parts = []
        if ftp_problem:
            parts.append(f"FTP: {ftp_problem}")
        if cloud_problem:
            parts.append(f"Cloud-Link: {cloud_problem}")
        raise FetchError("; ".join(parts) or "kein G-Code gefunden")

    def _from_ftp(
        self, task: str, gcode_file: str, local_name: str, layers: int, plate: int | None = None
    ) -> bytes | None:
        with self.ftp_factory() as ftp:  # type: ignore[misc]
            paths = candidate_paths(task, gcode_file, local_name)
            for path in paths:
                data = ftp.fetch(f"RETR {path}")
                if data and layers_in(data, plate, layers) == layers:
                    return data
            if task:
                for folder in ("/", "/cache/"):
                    listing = ftp.fetch(f"NLST {folder}") or b""
                    for name in fuzzy_name(listing, task):
                        path = folder + name
                        if path in paths:
                            continue
                        data = ftp.fetch(f"RETR {path}")
                        if data and layers_in(data, plate, layers) == layers:
                            return data
        return None

    def _from_cloud(self, project: dict[str, Any], layers: int, plate: int | None = None) -> bytes:
        link = project.get("cloud") or {}
        url = link.get("url")
        if not url:
            raise FetchError("kein Cloud-Link bekannt")
        expires = link.get("expires_at")
        now = self.clock()
        if expires is not None and now + CLOUD_MARGIN >= expires:
            raise FetchError("Cloud-Link ist abgelaufen")
        try:
            response = self.urlopen(url, timeout=CLOUD_TIMEOUT)
        except urllib.error.HTTPError as error:
            # Never put str(error) in the message: it contains the signed URL.
            raise FetchError(f"Download abgelehnt (HTTP {error.code})") from None
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            reason = getattr(error, "reason", None) or type(error).__name__
            raise FetchError(f"Download nicht möglich ({reason})") from None
        chunks: list[bytes] = []
        total = 0
        try:
            with response:
                while True:
                    block = response.read(1 << 20)
                    if not block:
                        break
                    total += len(block)
                    if total > MAX_CLOUD_BYTES:
                        raise FetchError("Datei ist zu groß")
                    chunks.append(block)
        except FetchError:
            raise
        except OSError as error:
            raise FetchError(f"Download abgebrochen ({type(error).__name__})") from None
        data = b"".join(chunks)
        md5 = (project or {}).get("md5")
        if md5 and hashlib.md5(data).hexdigest().lower() != str(md5).lower():
            raise FetchError("MD5 der Datei stimmt nicht")
        count = layers_in(data, plate, layers)
        if count != layers:
            raise FetchError(f"andere Schichtzahl ({count if count is not None else 'unbekannt'} statt {layers})")
        return data
