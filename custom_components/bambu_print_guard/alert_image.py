"""Draw a small alert picture: the camera still with the expected parts outlined in green
(failed parts in red) and whatever is out of place marked in red."""
from __future__ import annotations

import io

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from scipy import ndimage as ndi

GREEN, RED = (0, 230, 70), (255, 30, 30)
HEADER = 34  # pixels


def _font(size: int):
    for name in ("DejaVuSans-Bold.ttf", "DejaVuSans.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:  # older Pillow
        return ImageFont.load_default()


def render_alert(job, look, title: str) -> bytes:
    """A JPEG of the still, marked. job: engine.Job; look: engine.Look."""
    rgb = np.asarray(look.image.convert("RGB")).astype(np.float32).copy()
    h, w = rgb.shape[:2]
    marks = np.asarray(look.marks, bool)
    if marks.shape != (h, w):
        marks = np.zeros((h, w), bool)

    # Expected parts: green outlines; failed ones get a red tint and red outlines.
    try:
        scene = job.scene(look.layer)
    except Exception:  # a drawing problem must not stop the alert itself
        scene = {}
    for name, (cov, _) in scene.items():
        if cov.shape != (h, w):
            continue
        outline = _outline(cov)
        if name in look.gone and name in job.checked:
            rgb[cov] = rgb[cov] * 0.65 + np.array(RED, np.float32) * 0.35
            rgb[outline] = RED
        elif name in job.checked:
            rgb[outline] = GREEN

    if marks.any():
        grown = ndi.binary_dilation(marks, iterations=2)
        edge = grown & ~ndi.binary_erosion(grown, iterations=1)
        rgb[marks] = rgb[marks] * 0.6 + np.array(RED, np.float32) * 0.4
        rgb[edge] = RED

    body = Image.fromarray(rgb.clip(0, 255).astype(np.uint8))
    page = Image.new("RGB", (w, h + HEADER), (18, 18, 18))
    page.paste(body, (0, HEADER))
    draw = ImageDraw.Draw(page)
    draw.text((10, 6), title, fill=(240, 240, 240), font=_font(18))
    out = io.BytesIO()
    page.save(out, "JPEG", quality=88)
    return out.getvalue()


def _outline(mask: np.ndarray) -> np.ndarray:
    inner = mask.copy()
    inner[1:] &= mask[:-1]
    inner[:-1] &= mask[1:]
    inner[:, 1:] &= mask[:, :-1]
    inner[:, :-1] &= mask[:, 1:]
    return mask & ~inner
