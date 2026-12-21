"""Tests for the built-in P1S calibration, camera alignment and pack exchange."""
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from custom_components.bambu_print_guard.engine import calibration  # noqa: E402
from custom_components.bambu_print_guard.engine import empty_plate  # noqa: E402
from custom_components.bambu_print_guard.engine import toolhead  # noqa: E402
from custom_components.bambu_print_guard.engine.camera import Camera  # noqa: E402

CAMERA = ROOT / "custom_components" / "bambu_print_guard" / "cameras" / "p1s.json"


class CalibrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cam = Camera.load(str(CAMERA))
        cls.shape = cls.cam.height, cls.cam.width

    def test_builtin_camera_and_body_mask(self):
        # The built-in P1S pack is the camera model plus the measured body shape; the
        # mask is projected on demand, so no large calibration files are shipped.
        self.assertTrue(CAMERA.is_file())
        m = toolhead.silhouette(self.cam, toolhead.BODY, [(100, 120)], (640, 360))
        self.assertEqual(m.shape, (360, 640))
        self.assertTrue(m.any())
        self.assertLess(m.mean(), 0.5)

    def test_online_plate_learns_from_stills(self):
        plate = empty_plate.OnlinePlate(self.cam)
        hidden = np.zeros(self.shape, bool)
        a = np.full((*self.shape, 3), 120, np.uint8)
        clear = np.ones(self.shape, bool)
        plate.observe(a, 20.0, hidden, clear)
        self.assertTrue(plate.seen.any())
        self.assertTrue((plate.bright > 0).any())
        limit = plate.limit(a, 20.0, hidden)
        self.assertIsNotNone(limit)
        self.assertEqual(limit.shape, self.shape)

    def test_measure_alignment_finds_a_small_shift(self):
        image = np.full((200, 240, 3), 40, np.uint8)
        image[20:180, 123:] = 210  # the real edge sits 3 px right of the expected one
        edge = np.arange(20, 180)
        job = SimpleNamespace(
            checked=["part"],
            scene=lambda layer: {
                "part": (None, (np.full(len(edge), 120), edge,
                                np.ones(len(edge)), np.zeros(len(edge))))
            },
        )
        hidden = np.zeros(image.shape[:2], bool)
        found = calibration.measure_alignment(job, 10, Image.fromarray(image), hidden)
        self.assertIsNotNone(found)
        self.assertAlmostEqual(found["offset_x"], 3.0, delta=1.0)
        self.assertAlmostEqual(found["offset_y"], 0.0, delta=1.0)
        self.assertTrue(found["ok"])
        combined = calibration.combine_alignments([found, found])
        self.assertEqual(combined["count"], 2)
        self.assertAlmostEqual(combined["offset_x"], found["offset_x"], places=2)
        self.assertIsNone(calibration.combine_alignments([None]))

    def test_checked_offset_is_none_until_alignment_is_clean(self):
        def measurement(x=0.0, y=0.0, residual=0.5, score=1.0):
            return {"offset_x": x, "offset_y": y, "shift": float(np.hypot(x, y)),
                    "residual": residual, "score": score}

        self.assertIsNone(calibration.checked_offset([]))
        self.assertEqual(calibration.checked_offset([measurement()]), (0.0, 0.0))
        # A poor fit or too little outline seen is not a clean alignment.
        self.assertIsNone(calibration.checked_offset([measurement(residual=3.0)]))
        self.assertIsNone(calibration.checked_offset([measurement(score=0.3)]))
        self.assertIsNone(calibration.checked_offset([measurement(11.0, 0.0)]))
        # A large offset stays unclear until two matching measurements correct it.
        self.assertIsNone(calibration.checked_offset([measurement(6.0, 0.0)]))
        self.assertEqual(calibration.checked_offset([measurement(6.0, 0.0),
                                                     measurement(6.0, 0.0)]), (6.0, 0.0))
        # Measurements that do not agree are unclear, even when each is near zero.
        self.assertIsNone(calibration.checked_offset(
            [measurement(5.0, 0.0), measurement(5.0, 0.0), measurement(1.0, 0.0)]))

    def test_export_apply_and_import_pack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base, other = root / "base", root / "other"
            (base / "plates").mkdir(parents=True)
            (base / "capture" / "run").mkdir(parents=True)
            (base / "plates" / "textured.npz").write_bytes(b"plate")
            (base / "capture" / "run" / "report.json").write_text('{"stills": 2}')
            (base / "alignment.json").write_text(json.dumps({
                "offset_x": 2.5, "offset_y": -1.5, "shift": 2.92, "ok": True,
                "time": "2026-01-01T00:00:00", "score": 0.8, "edges": 30,
            }))
            applied = calibration.apply_alignment(base, CAMERA)
            self.assertEqual(applied, {"shift_u": 2.5, "shift_v": -1.5})
            camera = calibration.apply_alignment(base, CAMERA)
            self.assertEqual(camera, {"shift_u": 5.0, "shift_v": -3.0})
            pack, added = calibration.export_pack(base, base / "alerts")
            self.assertTrue(pack.is_file())
            self.assertIn("camera.json", added)
            self.assertIn("plates/textured.npz", added)
            self.assertIn("capture/run/report.json", added)
            self.assertIn("alignment.json", added)
            names = calibration.import_pack(other, pack)
            self.assertIn("camera.json", names)
            self.assertEqual(json.loads((other / "camera.json").read_text())["shift_u"], 5.0)
            self.assertEqual((other / "plates" / "textured.npz").read_bytes(), b"plate")
            self.assertTrue((other / "capture" / "run" / "report.json").is_file())

            bad = root / "bad.zip"
            with zipfile.ZipFile(bad, "w") as z:
                z.writestr("../evil.txt", "no")
            with self.assertRaises(ValueError):
                calibration.import_pack(root / "third", bad)
            with self.assertRaises(ValueError):
                calibration.import_pack(root / "third", root / "missing.zip")
            with self.assertRaises(ValueError):
                calibration.apply_alignment(root / "empty", CAMERA, None)


if __name__ == "__main__":
    unittest.main()
