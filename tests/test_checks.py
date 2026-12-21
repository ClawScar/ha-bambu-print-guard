"""Tests of the checks that need no AI, on a made-up print: two square columns, drawn by the
renderer itself over a speckled plate. Run with

    .venv/bin/python -m unittest discover tests
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from custom_components.bambu_print_guard.engine import camera as camera_mod  # noqa: E402
from custom_components.bambu_print_guard.engine import checks as checks_mod  # noqa: E402
from custom_components.bambu_print_guard.engine import empty_plate  # noqa: E402
from custom_components.bambu_print_guard.engine import job as job_mod  # noqa: E402
from custom_components.bambu_print_guard.engine import moves  # noqa: E402
from custom_components.bambu_print_guard.engine import out_of_place  # noqa: E402
from custom_components.bambu_print_guard.engine import part_check  # noqa: E402
from custom_components.bambu_print_guard.engine import toolpath  # noqa: E402

Camera = camera_mod.Camera
Checks = checks_mod.Checks
Job = job_mod.Job

LAYERS, HEIGHT = 120, 0.2
PARTS = {11: ("tower.stl", 100, 120), 12: ("post.stl", 160, 110)}


def gcode(side=16.0):
    out = ["G90", "M83"]
    for n in range(1, LAYERS + 1):
        z = n * HEIGHT
        out += [f"; Z_HEIGHT: {z:.2f}", f"; layer num/total_layer_count: {n}/{LAYERS}",
                "M204 S5000", f"G1 Z{z:.2f} F600"]
        for label, (name, x, y) in PARTS.items():
            a, b = x - side / 2, y - side / 2
            out += [f"; printing object {name} id:{label} copy 0",
                    f"; start printing object, unique label id: {label}",
                    "; FEATURE: Outer wall", "; LINE_WIDTH: 0.42", "; LAYER_HEIGHT: 0.2",
                    f"G1 X{a} Y{b} F30000", f"G1 X{a + side} Y{b} E0.5 F6000",
                    f"G1 X{a + side} Y{b + side} E0.5", f"G1 X{a} Y{b + side} E0.5",
                    f"G1 X{a} Y{b} E0.5",
                    f"; stop printing object, unique label id: {label}"]
    return "\n".join(out) + "\n"


class ChecksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = gcode()
        cls.job = Job(cls.text, Camera.load(ROOT / "custom_components" / "bambu_print_guard" / "cameras" / "p1s.json"))
        cls.shape = cls.job.cam.height, cls.job.cam.width
        cls.open = np.zeros(cls.shape, bool)  # no toolhead in the way

    def setUp(self):
        self.rng = np.random.default_rng(1)

    def still(self, layer, gone=(), strand=False, guide=False):
        """A picture of the print once a layer is done."""
        a = np.full((*self.shape, 3), (70, 62, 50), float)
        a[self.job.body(layer, gone)] = (215, 220, 230)
        if guide:  # a fixed bright plate guide at the rear corner, same pixels each still
            a[295:345, 500:540] = (215, 220, 230)
        if strand:
            a[500:504, 600:740] = (215, 220, 230)
        a += self.rng.normal(0, 4, self.shape)[..., None]
        return Image.fromarray(a.clip(0, 255).astype(np.uint8))

    def checks(self, plate=None):
        """Checks with no toolhead library, and the toolhead never in the way."""
        c = Checks(self.job, None, plate)
        c.toolhead = lambda *a: self.open
        return c

    def test_objects_are_read_by_name(self):
        tp = toolpath.parse(self.text)
        self.assertEqual(tp.objects, {11: "tower", 12: "post"})
        self.assertEqual(set(np.unique(tp.obj)), set((11, 12)))

    def test_objects_without_names_are_not_named_after_a_feature(self):
        # Bambu Studio for its own printers writes only "start printing object, unique
        # label id: N", with no "printing object <name>" comment before it.
        text = "; FEATURE: Bottom surface\n; start printing object, unique label id: 7\n"
        text += "; FEATURE: Outer wall\nG1 X0 Y0\n; stop printing object, unique label id: 7\n"
        text += "; start printing object, unique label id: 9\nG1 X10 Y0\n"
        text += "; stop printing object, unique label id: 9\n"
        tp = toolpath.parse(text)
        self.assertEqual(tp.objects, {7: "Objekt 7", 9: "Objekt 9"})
        # A name comment still wins, for OrcaSlicer and other printers.
        text = "; FEATURE: Bottom surface\n; printing object ring.stl id:7 copy 0\n"
        text += "; start printing object, unique label id: 7\nG1 X0 Y0\n"
        self.assertEqual(toolpath.parse(text).objects, {7: "ring"})

    def test_copies_are_numbered(self):
        self.assertEqual(toolpath.plain_names({1: "a.stl", 2: "a.stl", 3: "b"}),
                         {1: "a", 2: "a 2", 3: "b"})

    def test_unlabeled_skirt_is_drawn_without_an_error(self):
        # Bambu Studio puts a skirt outside every object. It has no label, and a job
        # with it must still be drawn instead of ending in "Prüfungsfehler".
        text = "\n".join([
            "G90", "M83", "; Z_HEIGHT: 0.20",
            "; layer num/total_layer_count: 1/10",
            "; FEATURE: Skirt", "; LINE_WIDTH: 0.42", "; LAYER_HEIGHT: 0.2",
            "G1 X92 Y112 F3000", "G1 X172 Y112 E0.5",
            "; printing object tower.stl id:11 copy 0",
            "; start printing object, unique label id: 11",
            "; FEATURE: Outer wall", "; LINE_WIDTH: 0.42", "; LAYER_HEIGHT: 0.2",
            "G1 X100 Y120 F30000", "G1 X116 Y120 E0.5",
            "G1 X116 Y136 E0.5", "G1 X100 Y136 E0.5", "G1 X100 Y120 E0.5",
            "; stop printing object, unique label id: 11",
        ]) + "\n"
        job = Job(text, Camera.load(ROOT / "custom_components" / "bambu_print_guard" /
                                     "cameras" / "p1s.json"))
        self.assertIn("unlabeled", job.parts)
        self.assertEqual(job._label_of["unlabeled"], -1)
        scene = job.scene(1)
        self.assertIn("tower", scene)

    def test_a_layer_takes_as_long_as_its_moves(self):
        m = moves.Moves(self.text).layer(50)
        xy, reached = moves.in_time(m)
        # Eight walls of 16 mm at 100 mm/s are 1.28 s; corners and travels add to that.
        self.assertTrue(1.28 < reached[-1] < 2.2, reached[-1])
        self.assertTrue((np.diff(reached) >= 0).all())
        self.assertLess(abs(len(xy) * moves.DT - reached[-1]), 0.05)

    def test_a_skipped_object_takes_no_time(self):
        path = moves.Moves(self.text)
        whole, one = (moves.in_time(path.layer(50, s))[1][-1] for s in ((), (12,)))
        self.assertLess(one, 0.7 * whole)

    def test_a_missing_part_scores_low(self):
        layer = 100
        good = part_check.score(self.job, layer, self.still(layer), self.open)
        bad = part_check.score(self.job, layer, self.still(layer, ["post"]), self.open)
        self.assertGreater(min(good.values()), 0.9)
        self.assertGreater(bad["tower"], 0.9)
        self.assertLess(bad["post"], 0.2)

    def test_nothing_hidden_is_scored(self):
        s = part_check.score(self.job, 100, self.still(100), ~self.open)
        self.assertEqual(s, {"tower": None, "post": None})

    def test_a_fallen_part_is_reported_once(self):
        c, found = self.checks(), []
        for i in range(30):
            gone = ["post"] if i >= 12 else []
            look = c.add(self.still(99 + i // 10, gone), i, 100 + i // 10, "running", "printing")
            found += [(i, n) for n in look.failed]
        self.assertEqual([n for _, n in found], ["post"])
        self.assertLessEqual(found[0][0], 12 + part_check.WINDOW)

    def test_a_strand_is_reported_and_a_clean_print_is_not(self):
        for strand in (False, True):
            c, found = self.checks(), []
            for i in range(30):
                look = c.add(self.still(99, strand=strand and i >= 12), i, 100, "running",
                             "printing")
                found += [look] * look.strange
            self.assertEqual(len(found), int(strand))
            if strand:
                where = np.zeros(self.shape, bool)
                where[496:508, 594:746] = True
                self.assertGreater(found[0].marks[501:503, 605:735].mean(), 0.9)
                self.assertFalse((found[0].marks & ~where).any())

    def bright_still(self, shaded, strand, exposure=1.0):
        """A picture of the print on a bright plate, with walls above it that the bed
        never hides, part of the plate in shadow or not, and a strand there or not."""
        a = np.full((*self.shape, 3), 150.0)
        a[:100] = 100
        a[self.job.body(99)] = 225
        if shaded:
            a[460:560, 560:760] *= 0.55
        if strand:
            a[500:504, 600:740] = 225
        a = a * exposure + self.rng.normal(0, 4, self.shape)[..., None]
        return Image.fromarray(a.clip(0, 255).astype(np.uint8))

    def bright_plate(self):
        """The bright plate's library, from stills exposed differently at each height."""
        a = np.full((self.shape[0] // 2, self.shape[1] // 2), 150.0)
        a[:50] = 100
        walls = np.zeros(a.shape, bool)
        walls[5:45] = True
        px = np.stack([a * k for k in (0.5, 0.8, 1.0)]).astype(np.uint8)
        return empty_plate.EmptyPlate(self.job.cam, np.array([8.0, 20.0, 60.0]), px, walls)

    def test_plate_out_of_a_shadow_is_told_from_a_strand(self):
        # (empty plate's stills, a strand, the camera's exposure): reports
        for known, strand, exposure, reports in ((False, False, 1.0, 0), (False, True, 1.0, 1),
                                                 (True, False, 1.0, 0),
                                                 (True, False, 0.6, 0), (True, True, 1.0, 1),
                                                 (True, True, 0.6, 1)):
            c, found = self.checks(self.bright_plate() if known else None), []
            for i in range(40):
                still = self.bright_still(i < 20, strand and i >= 20, exposure)
                look = c.add(still, i, 100, "running", "printing")
                found += [look] * look.strange
            with self.subTest(known=known, strand=strand, exposure=exposure):
                self.assertEqual(len(found), reports)
                if strand:
                    self.assertGreater(found[0].marks[501:503, 605:735].mean(), 0.9)

    def test_a_plate_is_found_by_its_type(self):
        job = SimpleNamespace(cam=self.job.cam, tp=SimpleNamespace(
            settings={"curr_bed_type": "Textured PEI Plate"}))
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(empty_plate.EmptyPlate.of_job(job, folder))
            made = self.bright_plate()
            made.save(empty_plate.file_for("Textured PEI Plate", folder))
            found = empty_plate.EmptyPlate.of_job(job, folder)
            self.assertTrue((found.px == made.px).all() and (found.walls == made.walls).all())
            job.tp.settings["curr_bed_type"] = "Cool Plate"
            self.assertIsNone(empty_plate.EmptyPlate.of_job(job, folder))
            self.assertIsNone(empty_plate.EmptyPlate.of_job(self.job, folder))

    def test_no_judging_around_a_pause(self):
        c, clean = self.checks(), self.still(99)
        self.assertIsNotNone(c.add(clean, 0, 100, "running", "printing"))
        self.assertIsNone(c.add(clean, 1, 100, "pause", "printing"))
        self.assertIsNone(c.add(clean, 2, 100, "running", "heating"))
        self.assertIsNone(c.add(clean, 3, 100, "running", "printing"))
        self.assertIsNotNone(c.add(self.still(100), 4, 101, "running", "printing"))

    def test_a_fixed_plate_guide_is_not_filament(self):
        # A bright plate guide stays at the same image spot while the bed moves; it must
        # not be reported as filament, and a real strand must still be reported.
        for strand in (False, True):
            c, found = self.checks(), []
            for layer in range(2, 10):
                c.add(self.still(layer - 1, guide=True), layer, layer, "running", "printing")
            for i in range(32):
                layer = 100 + i // 2
                look = c.add(self.still(layer - 1, guide=True, strand=strand and i >= 10),
                             i, layer, "running", "printing")
                if look is not None:
                    found += [look] * look.strange
            with self.subTest(strand=strand):
                self.assertEqual(len(found), int(strand))
                if strand:
                    self.assertGreater(found[0].marks[501:503, 605:735].mean(), 0.9)
                    self.assertFalse((found[0].marks[295:345, 500:540]).any())

    def shifted_still(self, layer, dx=0, dy=0):
        a = np.full((*self.shape, 3), (70, 62, 50), float)
        a[np.roll(self.job.body(layer), (dy, dx), axis=(0, 1))] = (215, 220, 230)
        a += self.rng.normal(0, 4, self.shape)[..., None]
        return Image.fromarray(a.clip(0, 255).astype(np.uint8))

    def test_a_camera_offset_is_learned_and_not_a_fallen_part(self):
        # Another camera mount shifts the whole picture by a few pixels. The checks
        # measure that offset and move the expected outlines by it, so the print scores
        # high and no part is reported as fallen.
        c, found, last = self.checks(), [], None
        for i in range(20):
            layer = 100 + i // 2
            last = c.add(self.shifted_still(layer, 6, 0), i, layer, "running", "printing")
            found += list(last.failed)
        self.assertEqual(found, [])
        self.assertAlmostEqual(c.alignment["offset_x"], 6.0, delta=1.0)
        self.assertGreater(min(last.scores.values()), 0.9)
        # Without a measurement, the same scene is unclear, not a fallen part.
        with mock.patch.object(checks_mod.calibration, "measure_alignment", return_value=None):
            look = self.checks().add(self.shifted_still(100, 6, 0), 0, 100, "running", "printing")
        self.assertTrue(look.unclear)
        self.assertEqual(look.scores, {})
        self.assertEqual(look.failed, set())

    def test_shifted_outlines_without_clean_alignment_are_unclear_not_fallen(self):
        # The outlines sit 6 px off and the alignment cannot be measured. Scores would
        # be low, but the guard treats this as an unclear camera alignment and never
        # reports a fallen part.
        with mock.patch.object(checks_mod.calibration, "measure_alignment", return_value=None):
            c, found, unclear = self.checks(), [], []
            for i in range(30):
                layer = 100 + i // 2
                look = c.add(self.shifted_still(layer, 6, 0), i, layer, "running", "printing")
                found += list(look.failed)
                unclear.append(look.unclear)
        self.assertEqual(found, [])
        self.assertTrue(all(unclear))
        self.assertIsNone(c.alignment)

    def test_a_fallen_part_is_unclear_while_alignment_cannot_be_measured(self):
        # Even a truly missing part is not reported as fallen while the alignment is
        # not clean; the state stays unclear.
        with mock.patch.object(checks_mod.calibration, "measure_alignment", return_value=None):
            c, found, unclear = self.checks(), [], []
            for i in range(30):
                gone = ["post"] if i >= 12 else []
                look = c.add(self.still(99 + i // 10, gone), i, 100 + i // 10,
                             "running", "printing")
                found += list(look.failed)
                unclear.append(look.unclear)
        self.assertEqual(found, [])
        self.assertTrue(all(unclear))

    def test_an_unresolved_offset_is_unclear_until_the_correction_applies(self):
        # One measurement of a 6 px offset is not enough for the automatic correction.
        # Looks before the correction apply count as unclear; from the second matching
        # measurement on the outlines are shifted by the offset and scored normally.
        found_offset = {"time": "2026-01-01T00:00:00", "offset_x": 6.0, "offset_y": 0.0,
                        "shift": 6.0, "residual": 0.5, "score": 1.0, "edges": 20,
                        "ok": False}
        with mock.patch.object(checks_mod.calibration, "measure_alignment",
                               return_value=found_offset):
            c, looks = self.checks(), []
            for i in range(12):
                layer = 100 + i // 2
                looks.append(c.add(self.shifted_still(layer, 6, 0), i, layer,
                                   "running", "printing"))
        self.assertEqual([x.unclear for x in looks[:2]], [True, True])
        self.assertFalse(any(x.unclear for x in looks[2:]))
        self.assertEqual([n for x in looks for n in x.failed], [])
        self.assertGreater(min(looks[-1].scores.values()), 0.9)

    def test_small_patches_are_dropped(self):
        held = np.zeros((50, 80), bool)
        held[10:13, 10:13] = held[30:34, 20:50] = True
        out = out_of_place.patches(held)
        self.assertFalse(out[:20].any())
        self.assertTrue(out[30:34, 20:50].all())


if __name__ == "__main__":
    unittest.main()
