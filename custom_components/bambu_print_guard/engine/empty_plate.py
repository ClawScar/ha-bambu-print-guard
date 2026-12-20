#!/usr/bin/env python3
"""How bright the empty plate can look, from stills of it at many bed heights
(calibrate.py heights, with nothing on the plate).

    empty_plate.py HEIGHTS_DIR --type "Textured PEI Plate"     # make that plate's library

The toolhead and the gantry's rods shade part of the plate, and the shadows move with
them. Bare plate that comes out of a long shadow turns brighter and stays that way, just
as if filament had landed there. A still of the empty plate at the same height tells the
two apart: filament is brighter than the plate ever gets.

The library keeps a half-size gray copy of each still. Between two heights, the brighter
of the two counts, and each is also moved to where the plate is now, through the camera's
model: near the nozzle, where the bed wasn't photographed, that is all there is to go by.
The camera's exposure doubles as the bed goes down, so stills are scaled to each other by
the chamber's walls, where the bed never shows and the toolhead isn't in the way.

Each type of plate needs its own library. A job's G-code names the type it was sliced for.
"""
import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

from . import toolhead
from .camera import Camera

FOLDER = Path.home() / ".local" / "share" / "3d-print-monitor" / "plates"
PLATE, RIM = 256.0, 12.0  # mm: the printable area's sides, and what else moves with it
GLITTER = 1.5  # px, at half size: smooths the plate's specks, which change with height
WALLS = 1000  # px, at half size, that tell the exposure, at least
AROUND = 3  # px, at half size: the camera's model and the plate's place are a little off
DARK, BRIGHT = 25.0, 230.0  # gray levels: what is useful for the exposure is between


def file_for(plate, folder=FOLDER):
    """Where the library for a type of plate is kept."""
    return Path(folder).expanduser() / (re.sub(r"\W+", "-", plate.strip().lower()) + ".npz")


def half(a):
    """A picture (h, w, 3) at half size, in gray."""
    g = a.mean(-1)
    return (g[::2, ::2] + g[1::2, ::2] + g[::2, 1::2] + g[1::2, 1::2]) / 4


class EmptyPlate:
    def __init__(self, cam, z, px, walls):
        """z: the bed's heights, mm below the nozzle; px: a still for each; walls: the
        pixels to tell the exposure by."""
        self.cam, self.z, self.px, self.walls = cam, z, px, walls
        self.usual = np.median(px[:, walls], axis=0).astype(np.float32)
        self.exposures = np.median(px[:, walls] / self.usual, axis=1)
        h, w = px.shape[1:]
        v, u = np.mgrid[0:h, 0:w]
        self.rays = cam.rays(2 * u + 1.0, 2 * v + 1.0)
        self._brightest = None, None

    @classmethod
    def build(cls, folder, cam, lib):
        """From a run of calibrate.py heights. lib: the toolhead.Library."""
        rows = [json.loads(line) for line in open(Path(folder) / "log.jsonl")]
        rows.sort(key=lambda r: r["z"])
        stills = [Image.open(Path(folder) / r["file"]).convert("RGB") for r in rows]
        px = np.stack([half(np.asarray(im, np.float32)) for im in stills])
        # The toolhead is parked in the same place throughout.
        head = lib.masks[lib.locate(stills[len(stills) // 2])[0]]
        free = lib.upper & ~ndi.binary_dilation(head, iterations=2)
        walls = np.asarray(Image.fromarray(free).resize(px.shape[:0:-1], Image.NEAREST))
        usual = np.median(px, axis=0)
        walls = walls & (usual > DARK) & (usual < BRIGHT)
        return cls(cam, np.array([r["z"] for r in rows], float), px.round().astype(np.uint8), walls)

    def save(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(path, z=self.z, px=self.px, walls=self.walls)

    @classmethod
    def load(cls, path, cam):
        z = np.load(path)
        return cls(cam, z["z"], z["px"], z["walls"])

    @classmethod
    def of_job(cls, job, folder=FOLDER):
        """The library for a job's plate, or None if there is none."""
        path = file_for(job.tp.settings.get("curr_bed_type", ""), folder)
        return cls.load(path, job.cam) if path.exists() else None

    def brightest(self, h):
        """The most that each pixel can show of the empty scene with the bed h mm below
        the nozzle, at the library's usual exposure."""
        if self._brightest[0] != h:
            far = (-h - self.cam.z) / np.minimum(self.rays[..., 2], -1e-6)
            xy = np.array([self.cam.x, self.cam.y]) + far[..., None] * self.rays[..., :2]
            on = ((self.rays[..., 2] < -1e-4) & (xy > -RIM).all(-1)
                  & (xy < PLATE + RIM).all(-1))
            i = int(np.clip(np.searchsorted(self.z, h), 1, len(self.z) - 1))
            out = np.zeros(on.shape, np.float32)
            for k in (i - 1, i):
                a = ndi.gaussian_filter(self.px[k] / np.float32(self.exposures[k]), GLITTER)
                u, v, depth = self.cam.project(np.c_[xy[on], np.full(on.sum(), -self.z[k])])
                moved = ndi.map_coordinates(a, [v / 2 - 0.5, u / 2 - 0.5], order=1,
                                            mode="constant")
                out = np.maximum(out, a)
                out[on] = np.maximum(out[on], np.where(depth > 1, moved, 0))
            self._brightest = h, ndi.maximum_filter(out, 2 * AROUND + 1)
        return self._brightest[1]

    def limit(self, a, h, hidden, learn=None):
        """The most that each pixel of a picture (h, w, 3) can show of the empty scene, or
        None if the toolhead hides nearly all of the walls. hidden: the pixels that the
        toolhead may cover. learn is accepted for OnlinePlate's interface and ignored."""
        cap = self.limit_small(half(a), h, hidden[::2, ::2])
        if cap is None:
            return None
        return np.repeat(np.repeat(cap, 2, 0), 2, 1)

    def limit_small(self, g, h, hidden, learn=None):
        """limit for a half-size gray still g and a half-size hidden mask."""
        free = ~hidden[self.walls]
        if free.sum() < WALLS:
            return None
        exposure = np.median(g[self.walls][free] / self.usual[free])
        return self.brightest(h) * exposure


class OnlinePlate:
    """What the empty plate has shown so far, learned from the running print's stills.

    Every still is mapped through the camera model onto the plate in world coordinates,
    and each part of the plate keeps the brightest value it has shown there, corrected
    for the camera's exposure by the chamber walls. It replaces the old library made from
    a separate run of stills of the empty plate; no calibration print is needed.
    """

    CELL = 4.0  # mm per world cell of the plate
    LEARN = 0.02  # share of the plate that must have been seen before its limit counts
    HEIGHT_STEP = 0.5  # mm: bed heights closer than this share one plate mapping

    def __init__(self, cam):
        self.cam = cam
        n = int(round((PLATE + 2 * RIM) / self.CELL))
        self.size = n
        self.bright = np.zeros((n, n), np.float32)  # brightest normalized plate value
        self.seen = np.zeros((n, n), bool)
        self._reference = None
        self._light = None
        self._plate_cache: dict = {}
        self._half_src = None
        self._half_val = None

    def _half(self, a):
        """The half-size gray still, computed once per array (limit and observe share it)."""
        if self._half_src is not a:
            self._half_src = a
            self._half_val = half(a)
        return self._half_val

    def _setup(self, a):
        """Half-size rays, the pixels over the plate, and the wall pixels for exposure."""
        self._setup_from(self._half(a))

    def _setup_from(self, sh):
        if self._light is not None:
            return
        h, w = sh.shape
        vv, uu = np.mgrid[0:h, 0:w]
        self._rays = self.cam.rays(2 * uu + 1.0, 2 * vv + 1.0).astype(np.float32)
        # Pixels above the bed's reach that the bed never hides: the chamber's walls.
        upper = ~toolhead.bed_zone(self.cam)
        if upper.shape != (self.cam.height // 2, self.cam.width // 2):
            upper = np.asarray(
                Image.fromarray(upper).resize((self.cam.width // 2, self.cam.height // 2),
                                              Image.NEAREST)
            )
        if upper.shape != (h, w):
            upper = upper[:h, :w]
        walls = upper & (sh > DARK) & (sh < BRIGHT)
        self._light = walls

    def _on_plate(self, h):
        """World cell indices (iy, ix) for each half-size pixel whose ray meets the plate
        when the bed is h mm below the nozzle, and the in-frame mask."""
        step = self.HEIGHT_STEP
        h = round(round(float(h) / step) * step, 2)
        key = h
        if key in self._plate_cache:
            return self._plate_cache[key]
        far = (-h - self.cam.z) / np.minimum(self._rays[..., 2], -1e-6)
        x = self.cam.x + far * self._rays[..., 0]
        y = self.cam.y + far * self._rays[..., 1]
        on = ((self._rays[..., 2] < -1e-4) & (x > -RIM) & (x < PLATE + RIM)
              & (y > -RIM) & (y < PLATE + RIM))
        ix = np.clip(((x + RIM) / self.CELL).astype(int), 0, self.size - 1)
        iy = np.clip(((y + RIM) / self.CELL).astype(int), 0, self.size - 1)
        if len(self._plate_cache) > 32:
            self._plate_cache.clear()
        self._plate_cache[key] = on, iy, ix
        return on, iy, ix

    def _exposure_small(self, g, hidden):
        """Brightness relative to the first still, from a half-size still and mask."""
        walls = self._light & ~hidden
        if walls.sum() < 50:
            return None
        value = float(np.median(g[walls]))
        if value <= 1e-3:
            return None
        if self._reference is None:
            self._reference = value
        return float(np.clip(value / self._reference, 0.2, 5.0))

    def _exposure(self, a, hidden):
        """This still's brightness relative to the first one, told by the walls."""
        self._setup(a)
        return self._exposure_small(self._half(a), hidden[::2, ::2])

    def _cap_small(self, g, h, hidden):
        self._setup_from(g)
        exposure = self._exposure_small(g, hidden)
        if exposure is None:
            return None
        on, iy, ix = self._on_plate(h)
        if on.sum() == 0:
            return None
        if self.seen[iy[on], ix[on]].mean() < self.LEARN:
            return None
        good = on & self.seen[iy, ix]
        raw = np.where(good, self.bright[iy, ix] * exposure, np.inf)
        # A little slack for the camera model and the plate's place.
        filled = ndi.maximum_filter(np.where(good, raw, 0.0), 2 * AROUND + 1)
        return np.where(good, filled, np.inf)

    def limit_small(self, g, h, hidden, learn=None):
        """Brightness cap at height h at half size, or None until enough was seen."""
        return self._cap_small(g, h, hidden)

    def limit(self, a, h, hidden, learn=None):
        """Brightness cap at height h from what was seen before, or None until enough of
        the plate has been seen."""
        cap = self._cap_small(self._half(a), h, hidden[::2, ::2])
        if cap is None:
            return None
        return np.repeat(np.repeat(cap, 2, 0), 2, 1)

    def _observe_small(self, g, h, hidden, clear, odd=None, block=7):
        self._setup_from(g)
        exposure = self._exposure_small(g, hidden)
        if exposure is None:
            return
        on, iy, ix = self._on_plate(h)
        ok = on & clear & ~hidden
        if odd is not None and odd.any():
            big = ndi.binary_opening(odd, structure=np.ones((block, block), bool))
            ok &= ~odd | big
        if not ok.any():
            return
        g = g / exposure
        ys, xs = np.nonzero(ok)
        values = g[ys, xs].astype(np.float32)
        # Keep a sudden bright strand or blob from being learned as plate: learn only
        # values up to the plate's own high percentile, not isolated brighter outliers.
        if values.size >= 30:
            ceiling = float(np.percentile(values, 99)) * 1.01
            keep = values <= ceiling
            ys, xs, values = ys[keep], xs[keep], values[keep]
        if not len(values):
            return
        cells = (iy[ys, xs], ix[ys, xs])
        np.maximum.at(self.bright, cells, values)
        self.seen[cells] = True

    def observe(self, a, h, hidden, clear, odd=None):
        """Learn from this still's clear plate pixels. odd: pixels that already look out
        of place; small odd patches (a strand) are not learned, large bright areas (the
        plate leaving a shadow) are."""
        self._observe_small(
            self._half(a), h, hidden[::2, ::2], clear[::2, ::2],
            None if odd is None else odd[::2, ::2],
        )

    def observe_small(self, g, h, hidden, clear, odd=None):
        """observe for a half-size gray still and half-size masks."""
        self._observe_small(g, h, hidden, clear, odd, block=4)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("heights", help="the folder of stills of the empty plate")
    ap.add_argument("--type", required=True,
                    help="the plate's type, as the slicer's G-code has it (curr_bed_type)")
    ap.add_argument("--camera", default=str(Path.home() / ".config" / "3d-print-monitor/camera.json"))
    ap.add_argument("--toolhead", default=str(toolhead.LIBRARY),
                    help="the toolhead library (toolhead.py build)")
    ap.add_argument("--folder", default=str(FOLDER), help="where the libraries are kept")
    args = ap.parse_args()
    made = EmptyPlate.build(args.heights, Camera.load(args.camera),
                            toolhead.Library.load(args.toolhead))
    path = file_for(args.type, args.folder)
    made.save(path)
    print(f"{len(made.z)} heights, {made.z[0]:g} to {made.z[-1]:g} mm; wrote {path}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
