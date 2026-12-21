"""Tests of the connection to a stand-in printer: MQTT state, project echo, FTPS, camera."""
from __future__ import annotations

import io
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from custom_components.bambu_print_guard import local
from custom_components.bambu_print_guard.fetch import FetchError

import stand_in

STATE = dict(
    gcode_state="RUNNING", stg_cur=0, layer_num=7, total_layer_num=120,
    subtask_name="Two posts", gcode_file="", print_error=0, hms=[], s_obj=[], fun="0",
)


def job(layers=120):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Metadata/plate_1.png", b"no plate")
        z.writestr("Metadata/plate_1.gcode", f"; total layer number: {layers}\nG28\n")
    return out.getvalue()


JOB = job()
CLOUD_URL = (
    "https://example.s3.amazonaws.com/job.3mf?X-Amz-Date=20261219T100000Z"
    "&X-Amz-Expires=3600&X-Amz-Signature=secret"
)


def until(test, seconds=5):
    end = time.monotonic() + seconds
    while not test() and time.monotonic() < end:
        time.sleep(0.02)
    return test()


class LocalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.ca, cls.crt, cls.key = stand_in.certificate(cls.folder.name)
        cls.retry, local.RETRY = local.RETRY, (0.1, 0.2)
        cls.first, local.FIRST = local.FIRST, 2

    @classmethod
    def tearDownClass(cls):
        local.RETRY, local.FIRST = cls.retry, cls.first
        cls.folder.cleanup()

    def setUp(self):
        self.count = 0
        self.there = stand_in.StandIn(
            self.crt, self.key, STATE, self.still, {"/Two posts.gcode.3mf": JOB}
        )
        self.printer = self.reach()
        self.addCleanup(self.printer.close)

    def still(self):
        self.count += 1
        return b"\xff\xd8" + str(self.count // 3).encode() + b"\xff\xd9"

    def reach(self, serial=stand_in.SERIAL, code=stand_in.CODE):
        p = local.Printer("127.0.0.1", serial, code, self.ca, self.there.ports)
        self.addCleanup(p.close)
        return p

    def test_state(self):
        s = self.printer.state()
        self.assertEqual(
            (s["status"], s["stage"], s["layer"], s["layers"], s["task"]),
            ("running", "printing", 7, 120, "Two posts"),
        )
        self.assertEqual((s["skipped"], s["error"], s["health"]), ([], "", ""))
        self.assertNotIn("https://", repr(s))

    def test_changes_are_added_to_what_is_known(self):
        self.printer.state()
        self.there.change(layer_num=8, s_obj=[12])
        self.assertTrue(until(lambda: self.printer.state()["layer"] == 8))
        self.assertEqual(self.printer.state()["skipped"], [12])

    def test_project_echo_is_kept_and_url_stays_out_of_state(self):
        self.printer.state()
        self.there.tell({"print": {
            "command": "project_file", "subtask_name": "Two posts",
            "url": CLOUD_URL, "md5": "abc123",
        }})
        self.assertTrue(until(lambda: self.printer.project_for("Two posts") is not None))
        info = self.printer.project_for("Two posts")
        self.assertEqual(info["cloud"]["url"], CLOUD_URL)
        self.assertEqual(info["md5"], "abc123")
        self.assertIsNotNone(info["cloud"]["expires_at"])
        self.assertNotIn("https://", repr(self.printer.state()))

    def test_pause_sends_command_and_is_confirmed(self):
        self.printer.state()
        ok, reason = self.printer.pause()
        self.assertTrue(ok, reason)
        pause = [m for m in self.there.heard if m.get("print", {}).get("command") == "pause"]
        self.assertEqual(len(pause), 1)
        self.assertEqual(pause[0]["print"]["param"], "")

    def test_pause_refusal_is_reported(self):
        self.printer.state()
        self.there.refuse = True
        ok, reason = self.printer.pause()
        self.assertFalse(ok)
        self.assertIn("verify", reason)

    def test_probe(self):
        result = local.probe(
            "127.0.0.1", stand_in.SERIAL, stand_in.CODE, self.ca, timeout=3,
            ports=self.there.ports,
        )
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["layers"], 120)

    def test_probe_wrong_access_code(self):
        with self.assertRaises(local.AuthError):
            local.probe(
                "127.0.0.1", stand_in.SERIAL, "00000000", self.ca, timeout=3,
                ports=self.there.ports,
            )

    def test_probe_other_serial_is_refused_by_certificate(self):
        with self.assertRaises(local.SerialMismatch):
            local.probe(
                "127.0.0.1", "01P00A999999999", stand_in.CODE, self.ca, timeout=3,
                ports=self.there.ports,
            )

    def test_stills(self):
        a = self.printer.still()
        self.assertEqual(a[:2], b"\xff\xd8")
        self.assertTrue(until(lambda: self.printer.still() != a))

    def test_job_from_ftp(self):
        self.printer.state()
        data, source = self.printer.fetch("Two posts", "", "", 120, None)
        self.assertEqual((source, data), ("ftp", JOB))

    def test_job_skips_old_layer_count_and_never_uses_cloud_without_echo(self):
        self.there.files.clear()
        self.there.files.update({
            "/Two posts.gcode.3mf": job(90),
            "/cache/Two posts.3mf": JOB,
        })
        self.printer.state()
        data, source = self.printer.fetch("Two posts", "", "", 120, None)
        self.assertEqual((source, data), ("ftp", JOB))

    def test_turned_down_download_raises_safe_error_and_can_be_retried(self):
        self.printer.state()
        self.there.busy = 1
        with self.assertRaises(FetchError) as err:
            self.printer.fetch("Two posts", "", "", 120, None)
        self.assertIn("425", str(err.exception))
        self.assertEqual(self.printer.fetch("Two posts", "", "", 120, None), (JOB, "ftp"))

    def test_wrong_access_code(self):
        p = self.reach(code="00000000")
        self.assertIsNone(p.state()["status"])
        self.assertIn("access code", p.why())
        self.assertIsNone(p.still())

    def test_another_printer_is_not_sent_the_code(self):
        p = self.reach(serial="01P00A999999999")
        self.assertIsNone(p.state()["status"])
        self.assertIn("serial number", p.why())


if __name__ == "__main__":
    unittest.main()
