"""A print job as the camera should see it, part by part: which pixels each object on the
plate should cover at a layer, and which outline edges it should show."""
import bisect
import dataclasses
import math

import numpy as np
from scipy import ndimage as ndi

from . import compare
from . import moves
from . import render_layer
from . import toolpath

CLEAR, DEPTH = 1.0, 60.0  # mm below the nozzle's plane: the outline edges kept
STEP = 0.25  # mm between points along each line
# What a part's silhouette is made of. The rest lies inside it, and leaving it out makes
# drawing a layer several times faster.
SHELL = ("Outer wall", "Overhang wall", "Top surface", "Bottom surface", "Bridge",
         "Support", "Support interface", "Brim", "Prime tower")
SUPPORTS = ("Support", "Support interface", "Support transition")
WHOLE = "the print"  # the one part of a job whose G-code doesn't label its objects
LOOSE = "unlabeled"  # what is printed outside any object: a skirt, a prime tower


class _Points:
    """One part's surface points, built one layer at a time and kept at absolute Z."""

    def __init__(self, tp, step):
        self.tp, self.step = tp, step
        order = np.argsort(tp.layer, kind="stable")
        layers = tp.layer[order]
        unique, starts = np.unique(layers, return_index=True)
        ends = np.r_[starts[1:], len(order)] if len(starts) else np.array([], int)
        self.order = order
        self.keys = [int(k) for k in unique]
        self.spans = [(int(a), int(b)) for a, b in zip(starts, ends)]
        self.taken = 0
        self.ends = []
        self.buf = np.zeros((0, 3))
        self.size = 0

    def points(self, layer):
        """The points of every layer up to the given one, as a view."""
        want = bisect.bisect_right(self.keys, layer)
        while self.taken < want:
            a, b = self.spans[self.taken]
            k = self.keys[self.taken]
            sub = self.tp.take(self.order[a:b])
            pts, _, _ = render_layer.surface_points(sub, k, self.step, first=1)
            pts[:, 2] += sub.nozzle_z(k)  # cached at absolute Z
            need = self.size + len(pts)
            if need > len(self.buf):
                grown = np.empty((max(1024, 2 * len(self.buf), need), 3))
                grown[:self.size] = self.buf[:self.size]
                self.buf = grown
            self.buf[self.size:need] = pts
            self.size = need
            self.taken += 1
            self.ends.append(self.size)
        n = self.ends[want - 1] if want else 0
        return self.buf[:n]


class Job:
    def __init__(self, text, cam):
        """text: the job's G-code (toolpath.read_text)."""
        self.tp, self.path, self.cam = toolpath.parse(text), moves.Moves(text), cam
        self.names = dict(self.tp.objects)  # label ID: name
        part = self.tp.layer > 0  # not the start G-code's purge line
        self.names[-1] = LOOSE if self.names else WHOLE
        self._label_of: dict[str, int] = {}
        for label, name in self.names.items():
            self._label_of.setdefault(name, label)
        shell = self.tp.feature_mask(*SHELL)
        self.shell = self.tp.select(part & (shell if shell.any() else True))
        held = self.shell.feature_mask(*SUPPORTS)
        self.bare, self.supports = self.shell.select(~held), self.shell.select(held)
        self.parts = {}  # name: the X and Y of its middle
        for i, name in self.names.items():
            m = part & (self.tp.obj == i)
            if m.any():
                self.parts[name] = ((self.tp.x0[m].min() + self.tp.x0[m].max()) / 2,
                                    (self.tp.y0[m].min() + self.tp.y0[m].max()) / 2)
        self._scenes = {}
        self._part_tp: dict = {}
        self._geom: dict = {}

    @property
    def checked(self):
        """The parts that can be judged."""
        return [n for n in self.parts if n != LOOSE]

    def distance(self, name):
        """How far a part stands from the camera."""
        x, y = self.parts[name]
        return math.hypot(x - self.cam.x, y - self.cam.y)

    def height(self, layer):
        """The nozzle's height above the plate once a layer is done, mm."""
        return float(self.tp.nozzle_z(layer))

    def scene(self, layer, scale=1, bare=False):
        """{part: (pixels it covers, its outline's xs, ys, and outward normals)} once a
        layer is done, at scale times the frame's size, leaving out the edges behind
        nearer parts. bare: without the parts' supports."""
        key = layer, scale, bare
        if key not in self._scenes:
            while len(self._scenes) > 3:
                del self._scenes[next(iter(self._scenes))]
            self._scenes[key] = self._draw(layer, scale, self.bare if bare else self.shell)
        return self._scenes[key]

    def _points(self, shell, name, step):
        """The part's points, cached and extended by one layer when a new one is asked
        for, instead of sampling the whole part again."""
        variant = shell is self.bare
        key = variant, name, step
        cache = self._geom.get(key)
        if cache is None:
            part_key = variant, name
            one = self._part_tp.get(part_key)
            if one is None:
                one = shell.select(shell.obj == self._label_of[name])
                self._part_tp[part_key] = one
            cache = self._geom[key] = _Points(one, step)
        return cache.points

    def _draw(self, layer, scale, shell):
        cam = enlarge(self.cam, scale)
        h, w = cam.height, cam.width
        z_nozzle = self.tp.nozzle_z(layer)
        out, front = {}, np.zeros((h, w), bool)
        margin = 8 + int(math.ceil(8 * scale))  # blank room around a part's render
        for name in sorted(self.parts, key=self.distance):
            points = self._points(shell, name, STEP / scale)
            pts = points(layer)
            if not len(pts):
                continue
            _, cov0, z0 = render_layer.render(cam, pts, None, dz=-z_nozzle)
            if not cov0.any():
                continue
            # Work on the part's own window: the full-frame filters and nearest-pixel
            # lookup are then only paid for the part's size, with the same result.
            ys, xs = np.nonzero(cov0)
            y0, y1 = max(0, int(ys.min()) - margin), min(h, int(ys.max()) + margin + 1)
            x0, x1 = max(0, int(xs.min()) - margin), min(w, int(xs.max()) + margin + 1)
            cw = cov0[y0:y1, x0:x1]
            cov = render_layer.fill_holes(
                ndi.binary_closing(np.pad(cw, 4), iterations=2 * scale)
            )[4:-4, 4:-4]
            zw = z0[y0:y1, x0:x1]
            near = ndi.distance_transform_edt(np.isnan(zw), return_distances=False,
                                              return_indices=True)
            ex, ey, nx, ny = compare.expected_edges(cov, zw[tuple(near)], CLEAR, DEPTH)
            ex, ey = ex + x0, ey + y0
            k = ~front[ey, ex]
            full = np.zeros((h, w), bool)
            full[y0:y1, x0:x1] = cov
            out[name] = full, (ex[k], ey[k], nx[k], ny[k])
            front[y0:y1, x0:x1] |= ndi.binary_dilation(cov, iterations=3 * scale)
        return out

    def body(self, layer, gone=()):
        """Pixels that the parts should cover once a layer is done."""
        out = np.zeros((self.cam.height, self.cam.width), bool)
        for name, (cov, _) in self.scene(layer).items():
            if name not in gone:
                out |= cov
        return out


def enlarge(cam, scale):
    """The camera with scale times as many pixels each way."""
    return dataclasses.replace(cam, f=cam.f * scale, u0=cam.u0 * scale, v0=cam.v0 * scale,
                               width=cam.width * scale, height=cam.height * scale)
