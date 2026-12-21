"""Camera alignment and calibration pack import/export, without the command line.

The built-in P1S camera model is fitted to one printer; mounts and lenses differ a
little. During a print the expected part outlines can be compared with the camera still
to measure a small pixel offset. When it is clear, the offset can be stored as
``shift_u`` / ``shift_v`` in camera.json. Calibration data can be exchanged as one ZIP.
"""
from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path

import numpy as np
from scipy import ndimage as ndi

from . import compare

ALIGN_REACH = 10  # px searched either side of an expected edge
ALIGN_OK = 5.0  # px systematic offset that still counts as aligned
ALIGN_FIT = 2.0  # px leftover misfit of a plain shift that still counts as one
ALIGN_USE = 10.0  # px largest offset the checks correct for (the search reach)
MIN_EDGES = 12  # outline pixels needed to measure an offset
MAX_PACK = 64 << 20  # bytes: refuse absurdly large calibration packs
PACK_NAMES = ("camera.json", "toolhead-library.npz", "alignment.json")


def measure_alignment(job, layer, image, hidden, reach=ALIGN_REACH):
    """Measure how far the still's outlines sit from the rendered ones.

    Returns a dict with offset_x/y in pixels, shift, residual, score, the number of
    edges, and ok; None when too little outline is visible.
    """
    xs, ys, nx, ny = [], [], [], []
    for name, (_, (ex, ey, enx, eny)) in job.scene(layer).items():
        if name not in job.checked:
            continue
        keep = ~hidden[ey, ex]
        xs.append(ex[keep])
        ys.append(ey[keep])
        nx.append(enx[keep])
        ny.append(eny[keep])
    if not xs:
        return None
    xs, ys = np.concatenate(xs), np.concatenate(ys)
    nx, ny = np.concatenate(nx), np.concatenate(ny)
    if len(xs) < MIN_EDGES:
        return None
    rgb = np.asarray(image.convert("RGB"))
    h, w = rgb.shape[:2]
    pad = reach + 3
    x0, x1 = max(0, int(xs.min()) - pad), min(w, int(xs.max()) + pad + 1)
    y0, y1 = max(0, int(ys.min()) - pad), min(h, int(ys.max()) + pad + 1)
    gx, gy = compare.gradient(rgb[y0:y1, x0:x1])
    xs, ys = xs - x0, ys - y0
    limit = compare.CONTRAST * np.median(np.hypot(gx, gy))
    best = np.zeros(len(xs), np.float32)
    off = np.zeros(len(xs), np.float32)
    for o in range(-reach, reach + 1):
        sx = ndi.map_coordinates(gx, [ys + o * ny, xs + o * nx], order=1, mode="nearest")
        sy = ndi.map_coordinates(gy, [ys + o * ny, xs + o * nx], order=1, mode="nearest")
        value = np.abs(sx * nx + sy * ny)
        win = value > best
        best[win] = value[win]
        off[win] = o
    seen = best > limit
    if int(seen.sum()) < MIN_EDGES:
        return None
    a = np.c_[nx[seen], ny[seen]]
    dx, dy = np.linalg.lstsq(a, off[seen], rcond=None)[0]
    along = np.clip(dx * nx[seen] + dy * ny[seen], -reach, reach)
    residual = float(np.median(np.abs(off[seen] - along)))
    shift = float(np.hypot(dx, dy))
    score = float(seen.mean())
    return {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "offset_x": round(float(dx), 2),
        "offset_y": round(float(dy), 2),
        "shift": round(shift, 2),
        "residual": round(residual, 2),
        "score": round(score, 3),
        "edges": int(seen.sum()),
        "ok": bool(shift <= ALIGN_OK and score >= 0.5 and residual <= ALIGN_FIT),
    }


def _plain_shifts(items):
    """Measurements that fit a plain image shift well."""
    return [x for x in items if x and x.get("score", 0) >= 0.5
            and x.get("shift", ALIGN_USE + 1) <= ALIGN_USE
            and x.get("residual", ALIGN_FIT + 1) <= ALIGN_FIT]


def usable_offset(items):
    """The (dx, dy) in pixels to move the expected outlines by, from a print's camera
    alignment measurements: the median of those that fit a plain image shift well. A
    different camera mount shifts the whole picture a little; correcting that keeps a
    healthy print from scoring low. (0, 0) until at least two measurements agree."""
    good = _plain_shifts(items)
    if len(good) < 2:
        return 0.0, 0.0
    dx = float(np.median([x["offset_x"] for x in good]))
    dy = float(np.median([x["offset_y"] for x in good]))
    if max(max(abs(x["offset_x"] - dx), abs(x["offset_y"] - dy)) for x in good) > 2.5:
        return 0.0, 0.0
    return dx, dy


def checked_offset(items):
    """The (dx, dy) in pixels to score the parts with, or None while the camera
    alignment is not clean.

    Clean means at least one measurement fits a plain image shift well and the expected
    outlines sit close to the camera image after the automatic correction. While the
    alignment is not clean, the part check must not judge: shifted outlines would look
    like a fallen part. None is the unclear state.
    """
    good = _plain_shifts(items)
    if not good:
        return None
    dx, dy = usable_offset(items)
    if dx or dy:  # the automatic correction is in use
        last = good[-1]
        if np.hypot(last["offset_x"] - dx, last["offset_y"] - dy) <= ALIGN_OK:
            return dx, dy
        return None
    # No correction in use: the raw outlines themselves must sit close and agree.
    if max(x["shift"] for x in good) > ALIGN_OK:
        return None
    mx = float(np.median([x["offset_x"] for x in good]))
    my = float(np.median([x["offset_y"] for x in good]))
    if max(max(abs(x["offset_x"] - mx), abs(x["offset_y"] - my)) for x in good) > 2.5:
        return None
    return 0.0, 0.0


def combine_alignments(items):
    """One summary from several measurements of one print."""
    items = [x for x in items if x]
    if not items:
        return None
    dx = float(np.median([x["offset_x"] for x in items]))
    dy = float(np.median([x["offset_y"] for x in items]))
    shift = float(np.hypot(dx, dy))
    score = float(np.median([x["score"] for x in items]))
    last = items[-1]
    return {
        "time": last["time"],
        "offset_x": round(dx, 2),
        "offset_y": round(dy, 2),
        "shift": round(shift, 2),
        "residual": last.get("residual", 0.0),
        "score": round(score, 3),
        "edges": last.get("edges", 0),
        "count": len(items),
        "ok": bool(shift <= ALIGN_OK and score >= 0.5
                   and last.get("residual", ALIGN_FIT + 1) <= ALIGN_FIT),
    }


def alignment_file(base_dir):
    return Path(base_dir) / "alignment.json"


def save_alignment(base_dir, result):
    if not result:
        return
    path = alignment_file(base_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def load_alignment(base_dir):
    try:
        return json.loads(alignment_file(base_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def apply_alignment(base_dir, default_camera, alignment=None):
    """Add the measured offset to camera.json (copying the built-in model first)."""
    alignment = alignment if alignment is not None else load_alignment(base_dir)
    if not alignment:
        raise ValueError("no alignment measured yet")
    base_dir = Path(base_dir)
    cam_path = base_dir / "camera.json"
    source = cam_path if cam_path.is_file() else Path(default_camera)
    data = json.loads(source.read_text(encoding="utf-8"))
    data["shift_u"] = round(float(data.get("shift_u", 0.0)) + alignment["offset_x"], 2)
    data["shift_v"] = round(float(data.get("shift_v", 0.0)) + alignment["offset_y"], 2)
    base_dir.mkdir(parents=True, exist_ok=True)
    tmp = cam_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(cam_path)
    return {"shift_u": data["shift_u"], "shift_v": data["shift_v"]}


def export_pack(base_dir, alerts_dir):
    """Write camera, toolhead, plate, alignment and capture data into one ZIP that the
    static HTTP path serves as /bambu_print_guard/calibration.zip."""
    base_dir, alerts_dir = Path(base_dir), Path(alerts_dir)
    alerts_dir.mkdir(parents=True, exist_ok=True)
    target = alerts_dir / "calibration.zip"
    tmp = target.with_suffix(".tmp")
    added = []
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for name in PACK_NAMES:
            path = base_dir / name
            if path.is_file():
                z.write(path, name)
                added.append(name)
        plates = base_dir / "plates"
        if plates.is_dir():
            for path in sorted(plates.glob("*.npz")):
                if path.is_file():
                    z.write(path, f"plates/{path.name}")
                    added.append(f"plates/{path.name}")
        capture = base_dir / "capture"
        if capture.is_dir():
            for path in sorted(capture.rglob("*")):
                if path.is_file() and path.stat().st_size <= 8 << 20:
                    rel = path.relative_to(base_dir).as_posix()
                    z.write(path, rel)
                    added.append(rel)
        z.writestr(
            "README.txt",
            "Bambu Print Guard calibration pack\n"
            "Import through the integration options. Built-in P1S defaults are used\n"
            "automatically; files here override them.\n",
        )
    tmp.replace(target)
    return target, added


def _allowed(name):
    if name == "README.txt" or name in PACK_NAMES:
        return True
    if name.startswith("plates/") and name.endswith(".npz") and "/" not in name[7:]:
        return True
    if name.startswith("capture/") and ".." not in Path(name).parts:
        return True
    return False


def import_pack(base_dir, zip_path):
    """Extract the allowed calibration files of a ZIP into base_dir. Returns the names
    imported; raises ValueError for a bad or unsafe archive."""
    base_dir = Path(base_dir)
    zip_path = Path(str(zip_path).strip())
    if not zip_path.is_file():
        raise ValueError("file not found")
    try:
        with zipfile.ZipFile(zip_path) as z:
            infos = z.infolist()
            if sum(i.file_size for i in infos) > MAX_PACK:
                raise ValueError("pack is too large")
            names = []
            for info in infos:
                name = info.filename
                if info.is_dir() or name == "README.txt":
                    continue
                if name.startswith("/") or ".." in Path(name).parts or not _allowed(name):
                    raise ValueError(f"unexpected file in pack: {name}")
                names.append(name)
            if not names:
                raise ValueError("pack holds no calibration files")
            base_dir.mkdir(parents=True, exist_ok=True)
            for name in names:
                target = base_dir / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as src, open(target, "wb") as dst:
                    while chunk := src.read(1 << 20):
                        dst.write(chunk)
            return names
    except zipfile.BadZipFile as error:
        raise ValueError("not a ZIP file") from error
