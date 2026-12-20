"""Is there filament where none should be? Finds strands, debris, fallen parts, and parts
that moved.

The empty scene is learned from the stills, pixel by pixel, wherever neither the toolhead
nor an expected part is in the way. A pixel is out of place when its color is at least
SHARE of the way from the empty scene to the filament's, as measured on the parts in the
same still, and well past the usual change at that spot. It must hold for KEEP views, in a
patch of some size. Only the space over the plate and below the nozzle is searched.

What was learned under the toolhead's shadow is too dark once the light is back. With
stills of the empty plate (empty_plate.py), a pixel also has to be brighter than the plate
gets at that height.

The empty scene stops learning around a patch, so something that stays isn't absorbed, and
what was learned about the plate moves down with it. A part that failed or was skipped is
no longer expected, so one that only shifted shows up whole.

It needs filament brighter than the plate. It was tested with white filament on the
textured plate only.
"""
import math

import numpy as np
from scipy import ndimage as ndi

from . import empty_plate
from .render_layer import fill_holes

PLATE = 256.0  # mm: the printable area's sides
RIM = 12.0  # mm around it that moves with the plate
SHARE, LIFT = 0.35, 22.0  # share of the way to the filament's color; gain in brightness
MARGIN = 4  # px left out around expected parts: the camera's model is a few px off
KEEP, AREA, LONG = 3, 30, 12  # views; px; px
RATE = 0.06  # how fast the empty scene follows the stills
STEP = 15.0  # the most brightness one still can teach
NOISE = 3.5  # times the usual change at a pixel or near it
LEARNED = 5  # views of a pixel before it is judged
CORE = 300  # px of parts in the open, at least, to measure the filament's color
SPACE_STEP = 0.5  # mm: the space mask is rounded up to this height step, so nearby layers share it


class Finder:
    def __init__(self, job, plate=None):
        """plate: the empty_plate.EmptyPlate for the job's plate, if there is one;
        otherwise the plate's brightness is learned online from the running print."""
        self.job, self.cam = job, job.cam
        self.plate = plate if plate is not None else empty_plate.OnlinePlate(job.cam)
        self.online = plate is None
        self.shape = self.cam.height, self.cam.width
        self.empty = self.noise = self.axis = self.down = None
        self.count, self.views = np.zeros((2, *self.shape), np.float32)
        self.marks = np.zeros(self.shape, bool)
        v, u = np.mgrid[0:self.cam.height, 0:self.cam.width]
        self.rays = self.cam.rays(u + 0.5, v + 0.5).astype(np.float32)
        self._space = None, None

    def space(self, h):
        """Pixels that look into the space over the plate, from the nozzle's plane down h
        mm. The mask is computed for the next SPACE_STEP up, so nearby heights share it
        and the region is never smaller than the still's."""
        h = round(math.ceil(round(h / SPACE_STEP, 6)) * SPACE_STEP, 2)
        if self._space[0] != h:
            g, z = np.arange(0, PLATE + 0.5, 0.5), np.arange(-h, 0.25, 0.25)
            x, y = np.meshgrid(g, g)
            pts = [np.c_[x.ravel(), y.ravel(), np.full(x.size, -h)]]
            s, t = (a.ravel() for a in np.meshgrid(g, z))
            for side in (0.0, PLATE):
                pts += [np.c_[np.full(s.size, side), s, t], np.c_[s, np.full(s.size, side), t]]
            u, v, depth = self.cam.project(np.concatenate(pts))
            k = (depth > 1) & (u >= 0) & (u < self.shape[1]) & (v >= 0) & (v < self.shape[0])
            out = np.zeros(self.shape, bool)
            out[v[k].astype(int), u[k].astype(int)] = True
            out = ndi.binary_closing(np.pad(out, 8), iterations=5)
            self._space = h, fill_holes(out)[8:-8, 8:-8]
        return self._space[1]

    def lower(self, h):
        """Move what was learned about the plate down with it, to h mm below the
        nozzle."""
        if self.down is not None and h != self.down:
            far = (-h - self.cam.z) / np.minimum(self.rays[..., 2], -1e-6)
            x = self.cam.x + far * self.rays[..., 0]
            y = self.cam.y + far * self.rays[..., 1]
            ok = ((self.rays[..., 2] < -1e-4) & (x > -RIM) & (x < PLATE + RIM)
                  & (y > -RIM) & (y < PLATE + RIM))
            u, v, depth = self.cam.project(np.c_[x[ok], y[ok], np.full(ok.sum(), -self.down)])
            at = np.array([v - 0.5, u - 0.5])
            k = ((depth > 1) & (at >= 0).all(0) & (at[0] <= self.shape[0] - 1)
                 & (at[1] <= self.shape[1] - 1))
            rows, cols = (i[k] for i in np.nonzero(ok))
            at = at[:, k]
            for c in range(3):
                self.empty[rows, cols, c] = ndi.map_coordinates(self.empty[..., c], at, order=1)
            self.noise[rows, cols] = ndi.map_coordinates(self.noise, at, order=1)
            # Nearest neighbour as map_coordinates(..., order=0) does, without its overhead.
            r = np.floor(at[0] + 0.5).astype(np.intp)
            c = np.floor(at[1] + 0.5).astype(np.intp)
            inside = (r >= 0) & (r < self.shape[0]) & (c >= 0) & (c < self.shape[1])
            r = np.clip(r, 0, self.shape[0] - 1)
            c = np.clip(c, 0, self.shape[1] - 1)
            for a in (self.views, self.count):
                vals = a[r, c]
                if not inside.all():
                    vals = np.where(inside, vals, 0)
                a[rows, cols] = vals
        self.down = h

    def forget(self):
        """Take whatever is there now as part of the empty scene, after a pause: whoever
        resumed the print has seen it."""
        near = ndi.binary_dilation(self.marks, iterations=10)
        self.count[near] = self.views[near] = 0
        self.marks[:] = False

    def seed(self, image, layer, hidden):
        """Let the online plate map learn from an early still that isn't judged yet."""
        if not self.online:
            return
        a = ndi.gaussian_filter(np.asarray(image, np.float32), (0.8, 0.8, 0))
        body = self.job.body(layer)
        near = ndi.binary_dilation(body, iterations=MARGIN)
        clear = ~near & ~ndi.binary_dilation(hidden, iterations=3)
        h = self.job.height(layer)
        where = self.space(h)
        self.plate.observe(a, h, hidden, clear & where)

    def add(self, image, layer, hidden, gone=()):
        """Take in a still: the pixels that are out of place. layer: the last finished
        layer; hidden: the pixels that the toolhead may cover; gone: the parts that aren't
        expected any more."""
        a = ndi.gaussian_filter(np.asarray(image, np.float32), (0.8, 0.8, 0))
        body = self.job.body(layer, gone)
        core = ndi.binary_erosion(body, iterations=4) & ~hidden
        near = ndi.binary_dilation(body, iterations=MARGIN)
        clear = ~near & ~ndi.binary_dilation(hidden, iterations=3)
        if self.empty is None:
            self.empty, self.noise = a.copy(), np.full(self.shape, 0.1, np.float32)
        h = self.job.height(layer)
        self.lower(h)
        where = self.space(h)
        if core.sum() < CORE:
            self.marks = np.zeros(self.shape, bool)
            if self.online:
                self.plate.observe(a, h, hidden, clear & where)
            return self.marks
        off, filament = a - self.empty, np.median(a[core], axis=0)
        share = self.toward(off, filament, clear & where)
        # Not the parts' edges, which change at every layer.
        usual = ndi.maximum_filter(np.where(near, 0, self.noise), 7)
        lift = off.mean(-1)
        limit = self.plate.limit(a, h, hidden, learn=clear & where)
        if limit is not None:
            lift = np.minimum(lift, a.mean(-1) - limit)
        odd = (clear & where & (share > np.maximum(SHARE, NOISE * usual))
               & (lift > LIFT) & (self.count >= LEARNED))
        self.views[odd] = np.minimum(self.views[odd] + 1, 2 * KEEP)
        fade = clear & ~odd
        self.views[fade] = np.maximum(self.views[fade] - 2, 0)
        self.views[near] = 0
        out = patches(self.views >= KEEP)
        learn = clear if not out.any() else clear & ~ndi.binary_dilation(out, iterations=5)
        fresh = clear & (self.count < LEARNED)  # take what was never seen before as it is
        rate = np.where(fresh, 1 / (self.count + 1), np.where(learn, RATE, 0))
        # One still can only teach so much, or a sudden change would raise its own limit
        # before it has held for KEEP views.
        step = np.where(fresh[..., None], off, np.clip(off, -STEP, STEP))
        self.empty += step * rate.astype(np.float32)[..., None]
        seen = np.minimum(np.abs(share), 2.5 * self.noise + 0.02)
        self.noise += (seen - self.noise) * np.where(learn, RATE, 0).astype(np.float32)
        self.count[clear] += 1
        # Grow each patch up to the part it touches, through the margin left out above.
        into = ~body & ~hidden & (share > SHARE) & (lift > LIFT)
        if out.any():
            out = ndi.binary_dilation(out, iterations=MARGIN + 4, mask=into | out)
        if self.online:
            self.plate.observe(a, h, hidden, clear & where, odd=odd)
        self.marks = out
        return out

    def toward(self, off, filament, where):
        """How far each pixel is from the empty scene toward the filament's color (0 to
        1), by the mix of colors that best tells filament from the scene's own changes:
        glitter, shadows, the toolhead's light."""
        # Every 7th pixel is plenty for the color axis and the plate's usual color.
        sample = where.ravel()[::7]
        q = off.reshape(-1, 3)[::7][sample]
        if len(q) > 2000:
            q = q[np.abs(q).max(-1) < 90]
            spread = q.T @ q / len(q) + 4.0 * np.eye(3)
            self.axis = spread if self.axis is None else 0.95 * self.axis + 0.05 * spread
        if self.axis is None:
            return np.zeros(self.shape, np.float32)
        usual = np.median(self.empty.reshape(-1, 3)[::7][sample], axis=0)
        w = np.linalg.solve(self.axis, filament - usual).astype(np.float32)
        return (off @ w) / np.maximum(filament @ w - self.empty @ w, 0.25 * (filament @ w))


def patches(held):
    """The pixels that belong to patches of at least AREA pixels, LONG or more across."""
    if not held.any():
        return np.zeros_like(held)
    lab, _ = ndi.label(ndi.binary_dilation(held, iterations=2))
    out = np.zeros_like(held)
    for i, s in enumerate(ndi.find_objects(lab), 1):
        q = held[s] & (lab[s] == i)
        if q.sum() >= AREA and max(q.shape) >= LONG:
            out[s] |= q
    return out
