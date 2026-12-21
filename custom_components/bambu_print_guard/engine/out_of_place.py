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

The search runs on half-size stills and masks, which are four times smaller. It needs
filament brighter than the plate. It was tested with white filament on the textured plate
only. Bright objects that stay at the same image spot while the bed moves, such as a
plate guide attached to the printer, are learned in the first layers and left out.
"""
import math

import numpy as np
from PIL import Image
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
LOWER_STEP = 0.5  # mm: the learned plate moves down in steps this large
HALF = 2  # the search works at half the camera's width and height
MARGIN_H = max(1, MARGIN // HALF)  # the same margins at half size
AREA_H = max(1, -(-AREA // (HALF * HALF)))  # a patch of AREA pixels at half size
LONG_H = max(1, -(-LONG // HALF))
CORE_H = max(1, -(-CORE // (HALF * HALF)))
FIXED = 0.72  # share of the filament's brightness a fixed bright object must reach
FIXED_MIN = 110.0  # gray level below which a pixel is not a fixed bright object
FIXED_GROW = 2  # px at half size around what was learned as fixed


def _small(image):
    """A still (PIL image or RGB array) at half size, as float32 RGB."""
    if isinstance(image, Image.Image):
        w, h = image.size
        im = image.resize((max(1, w // HALF), max(1, h // HALF)), Image.BOX)
        return np.asarray(im.convert("RGB") if im.mode != "RGB" else im, np.float32)
    a = np.asarray(image, np.float32)
    h, w = a.shape[0] // HALF, a.shape[1] // HALF
    return a[:2 * h, :2 * w].reshape(h, HALF, w, HALF, 3).mean((1, 3))


def _small_mask(mask, shape):
    """A full-size boolean mask at half size: a half-size pixel is set if any of its
    full-size pixels is set."""
    h, w = shape
    m = np.asarray(mask, bool)
    if m.shape == (h, w):
        return m
    return m[:2 * h, :2 * w].reshape(h, HALF, w, HALF).any((1, 3))


def _full(mask, shape):
    """A half-size boolean mask back at full size."""
    h, w = shape
    out = np.zeros((h, w), bool)
    rep = np.repeat(np.repeat(mask, HALF, 0), HALF, 1)
    rep = rep[:h, :w]
    out[:rep.shape[0], :rep.shape[1]] = rep
    return out


class Finder:
    def __init__(self, job, plate=None):
        """plate: the empty_plate.EmptyPlate for the job's plate, if there is one;
        otherwise the plate's brightness is learned online from the running print."""
        self.job, self.cam = job, job.cam
        self.plate = plate if plate is not None else empty_plate.OnlinePlate(job.cam)
        self.online = plate is None
        self.full_shape = self.cam.height, self.cam.width
        self.shape = max(1, self.cam.height // HALF), max(1, self.cam.width // HALF)
        self.empty = self.noise = self.axis = self.down = None
        self.count, self.views = np.zeros((2, *self.shape), np.float32)
        self.marks = np.zeros(self.full_shape, bool)
        v, u = np.mgrid[0:self.shape[0], 0:self.shape[1]]
        self.rays = self.cam.rays(
            u * HALF + 0.5 * HALF, v * HALF + 0.5 * HALF
        ).astype(np.float32)
        self._space = None, None
        self._w = None
        self._geo_key = None
        self._geo_body = self._geo_core = self._geo_near = None
        self.fixed = self._fixed_seen = None

    def space(self, h):
        """Pixels that look into the space over the plate, from the nozzle's plane down h
        mm, at half size. The mask is computed for the next SPACE_STEP up, so nearby
        layers share it and the region is never smaller than the still's."""
        h = round(math.ceil(round(h / SPACE_STEP, 6)) * SPACE_STEP, 2)
        if self._space[0] != h:
            g, z = np.arange(0, PLATE + 0.5, 1.0), np.arange(-h, 0.25, 0.5)
            x, y = np.meshgrid(g, g)
            pts = [np.c_[x.ravel(), y.ravel(), np.full(x.size, -h)]]
            s, t = (a.ravel() for a in np.meshgrid(g, z))
            for side in (0.0, PLATE):
                pts += [np.c_[np.full(s.size, side), s, t], np.c_[s, np.full(s.size, side), t]]
            u, v, depth = self.cam.project(np.concatenate(pts))
            u, v = u / HALF, v / HALF
            sh, sw = self.shape
            k = (depth > 1) & (u >= 0) & (u < sw) & (v >= 0) & (v < sh)
            out = np.zeros(self.shape, bool)
            out[v[k].astype(int), u[k].astype(int)] = True
            out = ndi.binary_closing(np.pad(out, 4), iterations=3)
            self._space = h, fill_holes(out)[4:-4, 4:-4]
        return self._space[1]

    def lower(self, h):
        """Move what was learned about the plate down with it, to h mm below the
        nozzle. Only the nearest LOWER_STEP counts, so nearby layers share the move."""
        step = LOWER_STEP
        h = round(round(float(h) / step) * step, 2)
        if self.down is not None and h != self.down:
            far = (-h - self.cam.z) / np.minimum(self.rays[..., 2], -1e-6)
            x = self.cam.x + far * self.rays[..., 0]
            y = self.cam.y + far * self.rays[..., 1]
            ok = ((self.rays[..., 2] < -1e-4) & (x > -RIM) & (x < PLATE + RIM)
                  & (y > -RIM) & (y < PLATE + RIM))
            u, v, depth = self.cam.project(np.c_[x[ok], y[ok], np.full(ok.sum(), -self.down)])
            at = np.array([v / HALF - 0.5, u / HALF - 0.5])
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
        marks = _small_mask(self.marks, self.shape)
        near = ndi.binary_dilation(marks, iterations=5)
        self.count[near] = self.views[near] = 0
        self.marks[:] = False

    def _geometry(self, layer, gone):
        """The expected parts' masks at half size, reused while the layer is unchanged."""
        key = layer, tuple(sorted(gone))
        if key != self._geo_key:
            body_full = self.job.body(layer, gone)
            body = _small_mask(body_full, self.shape)
            self._geo_key = key
            self._geo_body = body
            self._geo_core = ndi.binary_erosion(body, iterations=MARGIN_H)
            self._geo_near = ndi.binary_dilation(body, iterations=MARGIN_H)
        return self._geo_body, self._geo_core, self._geo_near

    def _learn_fixed(self, a, body, hidden_h):
        """Remember bright pixels that stay at the same image spot while the bed moves:
        things attached to the printer, such as a plate guide, never filament on the plate."""
        inside = ndi.binary_erosion(body, iterations=1) & ~hidden_h
        if inside.sum() < 8:
            inside = body & ~hidden_h
        if inside.sum() < 8:
            return
        filament = float(np.median(a[inside].mean(-1)))
        if filament < FIXED_MIN:
            return
        threshold = max(FIXED_MIN, FIXED * filament)
        free = ~ndi.binary_dilation(body, iterations=MARGIN_H) & ~ndi.binary_dilation(
            hidden_h, iterations=MARGIN_H)
        bright = (a.mean(-1) >= threshold) | ~free
        if self.fixed is None:
            self.fixed, self._fixed_seen = bright.copy(), free.copy()
        else:
            self.fixed &= bright
            self._fixed_seen |= free

    def fixed_mask(self):
        """Half-size pixels that are part of a fixed bright object, or None."""
        if self.fixed is None:
            return None
        mask = self.fixed & self._fixed_seen
        return ndi.binary_dilation(mask, iterations=FIXED_GROW) if mask.any() else None

    def seed(self, image, layer, hidden):
        """Let the online plate map learn from an early still that isn't judged yet."""
        a = ndi.gaussian_filter(_small(image), (0.5, 0.5, 0))
        hidden_h = _small_mask(hidden, self.shape)
        body = _small_mask(self.job.body(layer), self.shape)
        near = ndi.binary_dilation(body, iterations=MARGIN_H)
        clear = ~near & ~ndi.binary_dilation(hidden_h, iterations=MARGIN_H)
        self._learn_fixed(a, body, hidden_h)
        if not self.online:
            return
        h = self.job.height(layer)
        where = self.space(h)
        self.plate.observe_small(a.mean(-1), h, hidden_h, clear & where)

    def add(self, image, layer, hidden, gone=()):
        """Take in a still: the pixels that are out of place. layer: the last finished
        layer; hidden: the pixels that the toolhead may cover; gone: the parts that aren't
        expected any more."""
        a = ndi.gaussian_filter(_small(image), (0.5, 0.5, 0))
        hidden_h = _small_mask(hidden, self.shape)
        body, core0, near = self._geometry(layer, gone)
        core = core0 & ~hidden_h
        clear = ~near & ~ndi.binary_dilation(hidden_h, iterations=MARGIN_H)
        fixed = self.fixed_mask()
        if fixed is not None:
            clear &= ~fixed
        if self.empty is None:
            self.empty, self.noise = a.copy(), np.full(self.shape, 0.1, np.float32)
        h = self.job.height(layer)
        self.lower(h)
        where = self.space(h)
        if core.sum() < CORE_H:
            self.marks = np.zeros(self.full_shape, bool)
            if self.online:
                self.plate.observe_small(a.mean(-1), h, hidden_h, clear & where)
            return self.marks
        off, filament = a - self.empty, np.median(a[core], axis=0)
        share = self.toward(off, filament, clear & where)
        # Not the parts' edges, which change at every layer.
        usual = ndi.maximum_filter(np.where(near, 0, self.noise), 3)
        lift = off.mean(-1)
        limit = self.plate.limit_small(a.mean(-1), h, hidden_h, learn=clear & where)
        if limit is not None:
            lift = np.minimum(lift, a.mean(-1) - limit)
        odd = (clear & where & (share > np.maximum(SHARE, NOISE * usual))
               & (lift > LIFT) & (self.count >= LEARNED))
        self.views[odd] = np.minimum(self.views[odd] + 1, 2 * KEEP)
        fade = clear & ~odd
        self.views[fade] = np.maximum(self.views[fade] - 2, 0)
        self.views[near] = 0
        out = patches(self.views >= KEEP, AREA_H, LONG_H, 1)
        learn = clear if not out.any() else clear & ~ndi.binary_dilation(out, iterations=3)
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
        into = ~body & ~hidden_h & (share > SHARE) & (lift > LIFT)
        if fixed is not None:
            into &= ~fixed
        if out.any():
            out = ndi.binary_dilation(out, iterations=MARGIN_H + 2, mask=into | out)
        if fixed is not None:
            out &= ~fixed
        if self.online:
            self.plate.observe_small(a.mean(-1), h, hidden_h, clear & where, odd=odd)
        self.marks = self._confirm(image, out, limit, filament) if out.any() else np.zeros(
            self.full_shape, bool)
        return self.marks

    def _confirm(self, image, out, limit, filament):
        """Check a half-size candidate patch on the full-size still: a candidate must also
        be clearly brighter than the plate and close to the filament's color there."""
        if self._w is None:
            return _full(out, self.full_shape)
        fh, fw = self.full_shape
        cand = _full(out, self.full_shape)
        ys, xs = np.nonzero(cand)
        if not len(xs):
            return cand
        y0, y1 = max(0, int(ys.min()) - 2), min(fh, int(ys.max()) + 3)
        x0, x1 = max(0, int(xs.min()) - 2), min(fw, int(xs.max()) + 3)
        if isinstance(image, Image.Image):
            rgb = np.asarray(image.convert("RGB"), np.float32)
        else:
            rgb = np.asarray(image, np.float32)
        rgb = rgb[y0:y1, x0:x1]
        empty = np.repeat(np.repeat(self.empty, HALF, 0), HALF, 1)[:fh, :fw]
        empty = empty[y0:y1, x0:x1]
        off = rgb - empty
        w = self._w
        share = (off @ w) / np.maximum(filament @ w - empty @ w, 0.25 * (filament @ w))
        lift = off.mean(-1)
        if limit is not None:
            cap = np.repeat(np.repeat(limit, HALF, 0), HALF, 1)[:fh, :fw]
            lift = np.minimum(lift, rgb.mean(-1) - cap[y0:y1, x0:x1])
        ok = cand[y0:y1, x0:x1] & (share > SHARE) & (lift > LIFT)
        marks = np.zeros(self.full_shape, bool)
        marks[y0:y1, x0:x1] = ok
        return marks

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
        self._w = w
        return (off @ w) / np.maximum(filament @ w - self.empty @ w, 0.25 * (filament @ w))


def patches(held, area=AREA, long=LONG, grow=2):
    """The pixels that belong to patches of at least area pixels, long or more across."""
    if not held.any():
        return np.zeros_like(held)
    lab, _ = ndi.label(ndi.binary_dilation(held, iterations=grow))
    out = np.zeros_like(held)
    for i, s in enumerate(ndi.find_objects(lab), 1):
        q = held[s] & (lab[s] == i)
        if q.sum() >= area and max(q.shape) >= long:
            out[s] |= q
    return out
