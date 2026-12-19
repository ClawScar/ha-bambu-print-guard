"""Tests of the G-code fetch: local FTPS first, cloud link second, layer/MD5 checks."""
from __future__ import annotations

import hashlib
import io
import urllib.error
import zipfile

import pytest

from custom_components.bambu_print_guard import fetch


def job(layers: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(
            "Metadata/plate_1.gcode",
            f"; total layer number: {layers}\nG28\n; layer num/total_layer_count: 1/{layers}\n",
        )
        archive.writestr("Metadata/plate_1.png", b"png")
    return out.getvalue()


JOB120 = job(120)
JOB90 = job(90)
CLOUD_URL = (
    "https://example.s3.amazonaws.com/job.3mf?X-Amz-Date=20261219T100000Z"
    "&X-Amz-Expires=3600&X-Amz-Signature=secret"
)
EXPIRES = 1797678000.0  # 2026-12-19T11:00:00Z


class FakeFTP:
    def __init__(self, files, busy=0, fail=None):
        self.files, self.busy, self.fail = dict(files), busy, fail
        self.commands = []

    def __enter__(self):
        if self.fail:
            raise self.fail
        return self

    def __exit__(self, *exc):
        return False

    def fetch(self, command):
        self.commands.append(command)
        if self.busy:
            self.busy -= 1
            raise ftplib_425()
        if command.startswith("RETR "):
            return self.files.get(command[5:])
        if command.startswith("NLST "):
            folder = command[5:]
            names = [p.rsplit("/", 1)[1] for p in self.files if p.rsplit("/", 1)[0] + "/" == folder]
            return "".join(n + "\r\n" for n in names).encode()
        return None


class ftplib_425(Exception):
    pass


class FakeResponse:
    def __init__(self, data):
        self.data = io.BytesIO(data)

    def read(self, size=-1):
        return self.data.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_fetcher(files=None, urlopen=None, clock=lambda: 1000.0, fail=None):
    return fetch.Fetcher(lambda: FakeFTP(files or {}, fail=fail), urlopen=urlopen, clock=clock)


def project(**extra):
    base = {"task": "Two posts", "local_name": None, "cloud": None, "md5": None}
    base.update(extra)
    return base


def test_candidate_paths_for_raw_gcode_and_cache():
    paths = fetch.candidate_paths("Two posts", "", "")
    assert paths == [
        "/Two posts.gcode.3mf", "/cache/Two posts.gcode.3mf",
        "/Two posts.3mf", "/cache/Two posts.3mf",
    ]
    assert fetch.candidate_paths("Two posts", "Two posts.gcode.3mf", "")[0] == "/Two posts.gcode.3mf"
    assert fetch.candidate_paths("", "", "model.gcode.3mf") == ["/model.gcode.3mf", "/cache/model.gcode.3mf"]


def test_project_info_parses_cloud_link_and_file_names():
    command = {
        "command": "project_file",
        "subtask_name": "Two posts",
        "url": CLOUD_URL,
        "md5": "ABC123",
    }
    info = fetch.project_info(command, now=500.0)
    assert info["task"] == "Two posts"
    assert info["md5"] == "ABC123"
    assert info["cloud"] == {"url": CLOUD_URL, "expires_at": EXPIRES}
    assert info["local_name"] is None and info["received_at"] == 500.0

    screen = fetch.project_info(
        {"command": "project_file", "subtask_name": "Title",
         "url": "file:///userdata/model/history/my%20part.gcode.3mf", "md5": "0"}
    )
    assert screen["local_name"] == "my part.gcode.3mf" and screen["md5"] is None
    assert screen["cloud"] is None
    assert fetch.project_info({"command": "push_status"}) is None
    assert fetch.cloud_link("ftp://192.168.1.50/job.3mf") is None


def test_ftp_is_preferred_and_cloud_is_not_touched():
    calls = []

    def urlopen(url, timeout=None):
        calls.append(url)
        raise AssertionError("cloud must not be used when FTP has the file")

    fetched = make_fetcher({"/Two posts.gcode.3mf": JOB120}, urlopen=urlopen)
    data, source = fetched.fetch(
        "Two posts", "", "", 120,
        project(cloud={"url": CLOUD_URL, "expires_at": EXPIRES}),
    )
    assert source == "ftp" and data == JOB120 and not calls


def test_stale_file_with_same_name_is_skipped_and_fuzzy_name_is_found():
    files = {
        "/Two posts.gcode.3mf": JOB90,        # older job, same name
        "/cache/Two_posts.3mf": JOB120,       # slicer changed spaces/signs
    }
    data, source = make_fetcher(files).fetch("Two posts", "", "", 120, None)
    assert source == "ftp" and data == JOB120


def test_cloud_link_is_the_fallback_when_ftp_fails():
    calls = []

    def urlopen(url, timeout=None):
        calls.append((url, timeout))
        return FakeResponse(JOB120)

    md5 = hashlib.md5(JOB120).hexdigest()
    fetched = make_fetcher({"eins": b"x"}, urlopen=urlopen, fail=OSError("connection refused"))
    data, source = fetched.fetch(
        "Two posts", "", "", 120,
        project(cloud={"url": CLOUD_URL, "expires_at": EXPIRES}, md5=md5),
    )
    assert source == "cloud" and data == JOB120 and calls == [(CLOUD_URL, fetch.CLOUD_TIMEOUT)]


def test_cloud_link_is_used_when_ftp_has_nothing_matching():
    data, source = make_fetcher(
        {"/Two posts.gcode.3mf": JOB90}, urlopen=lambda url, timeout=None: FakeResponse(JOB120)
    ).fetch(
        "Two posts", "", "", 120, project(cloud={"url": CLOUD_URL, "expires_at": EXPIRES})
    )
    assert source == "cloud" and data == JOB120


def test_expired_link_is_not_downloaded_and_does_not_leak():
    calls = []

    def urlopen(url, timeout=None):
        calls.append(url)
        return FakeResponse(JOB120)

    fetched = make_fetcher({}, urlopen=urlopen, clock=lambda: EXPIRES - 10)
    with pytest.raises(fetch.FetchError) as err:
        fetched.fetch("Two posts", "", "", 120, project(cloud={"url": CLOUD_URL, "expires_at": EXPIRES}))
    text = str(err.value)
    assert "abgelaufen" in text and not calls
    assert "https://" not in text and "secret" not in text


def test_md5_mismatch_and_wrong_layer_count_are_rejected():
    with pytest.raises(fetch.FetchError, match="MD5"):
        make_fetcher({}, urlopen=lambda url, timeout=None: FakeResponse(JOB120)).fetch(
            "Two posts", "", "", 120,
            project(cloud={"url": CLOUD_URL, "expires_at": EXPIRES}, md5="deadbeef"),
        )
    with pytest.raises(fetch.FetchError, match="Schichtzahl"):
        make_fetcher({}, urlopen=lambda url, timeout=None: FakeResponse(JOB90)).fetch(
            "Two posts", "", "", 120, project(cloud={"url": CLOUD_URL, "expires_at": EXPIRES})
        )


def test_http_error_message_has_no_signed_url():
    def urlopen(url, timeout=None):
        raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

    with pytest.raises(fetch.FetchError) as err:
        make_fetcher({}, urlopen=urlopen).fetch(
            "Two posts", "", "", 120, project(cloud={"url": CLOUD_URL, "expires_at": EXPIRES})
        )
    text = str(err.value)
    assert "HTTP 403" in text and "https://" not in text and "secret" not in text


def test_no_source_raises_with_reason():
    with pytest.raises(fetch.FetchError) as err:
        make_fetcher({}).fetch("Two posts", "", "", 120, None)
    assert "FTP" in str(err.value) and "kein Cloud-Link" in str(err.value)


def test_read_job_text_and_layers_in_handle_plain_and_3mf():
    assert fetch.layers_in(JOB120) == 120
    assert fetch.layers_in(b"G28\n; total layer number: 7\n") == 7
    assert fetch.layers_in(b"not gcode") is None
    text = fetch.read_job_text(JOB120)
    assert "; total layer number: 120" in text
    assert fetch.read_job_text(b"G1 X1 Y1\n") == "G1 X1 Y1\n"


def multi_plate_job(plates):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for number, layers in plates.items():
            archive.writestr(
                f"Metadata/plate_{number}.gcode",
                f"; total layer number: {layers}\n; plate {number}\nG28\n",
            )
    return out.getvalue()


def test_multi_plate_3mf_uses_the_printed_plate():
    plates = multi_plate_job({1: 120, 2: 90, 10: 60})
    assert fetch.layers_in(plates) == 120
    assert fetch.layers_in(plates, plate=2) == 90
    assert "; plate 2" in fetch.read_job_text(plates, plate=2)
    # Without a plate number, the printer's layer count decides.
    assert fetch.layers_in(plates, layers=90) == 90
    assert "; plate 10" in fetch.read_job_text(plates, layers=60)
    # A plate that doesn't match the printer's layers is not accepted.
    with pytest.raises(fetch.FetchError, match="Schichtzahl"):
        make_fetcher({}, urlopen=lambda url, timeout=None: FakeResponse(plates)).fetch(
            "Two posts", "", "", 75,
            project(cloud={"url": CLOUD_URL, "expires_at": EXPIRES}, plate=2),
        )

    assert fetch.plate_number("Metadata/plate_12.gcode") == 12
    assert fetch.plate_number("/data/Metadata/plate_2.gcode") == 2
    assert fetch.plate_number("snaps_plate_3.gcode.3mf") == 3
    assert fetch.plate_number("Two posts.gcode.3mf") is None
    info = fetch.project_info(
        {"command": "project_file", "subtask_name": "x", "param": "Metadata/plate_2.gcode"}
    )
    assert info["plate"] == 2
    assert fetch.plate_hint(info, "", "") == 2
    assert fetch.plate_hint(None, "/data/Metadata/plate_3.gcode", "") == 3
    assert fetch.plate_hint(None, "", "snaps_plate_4.3mf") == 4


def test_multi_plate_file_is_fetched_for_the_printed_plate():
    plates = multi_plate_job({1: 120, 2: 90})
    # Both plates have 120 layers: only the print command's plate number picks plate 2.
    same = multi_plate_job({1: 120, 2: 120})
    fetched = make_fetcher({"/Two posts.gcode.3mf": same})
    data, source = fetched.fetch("Two posts", "/data/Metadata/plate_2.gcode", "", 120, None)
    assert source == "ftp" and data == same
    fetched = make_fetcher({"/Two posts.gcode.3mf": plates})
    data, source = fetched.fetch(
        "Two posts", "", "", 90,
        project(cloud=None, plate=2),
    )
    assert source == "ftp" and data == plates
