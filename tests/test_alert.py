"""The alert picture is a JPEG and marks parts and out-of-place pixels."""
from __future__ import annotations

import io
from types import SimpleNamespace

import numpy as np
from PIL import Image

from custom_components.bambu_print_guard.alert_image import render_alert


def test_render_alert_returns_jpeg_and_marks_red():
    h, w = 120, 160
    cov = np.zeros((h, w), bool)
    cov[40:80, 50:90] = True
    marks = np.zeros((h, w), bool)
    marks[10:14, 10:60] = True
    scene = {"post": (cov, (np.array([0]), np.array([0]), np.array([1.0]), np.array([0.0])))}
    job = SimpleNamespace(
        checked=["post"], gone=frozenset({"post"}),
        scene=lambda layer: scene,
    )
    look = SimpleNamespace(
        image=Image.new("RGB", (w, h), (100, 100, 100)),
        layer=5, marks=marks, gone=frozenset({"post"}),
    )
    data = render_alert(job, look, "Test: Teil umgefallen")
    img = Image.open(io.BytesIO(data)).convert("RGB")
    assert img.size == (w, h + 34)
    arr = np.asarray(img)
    assert data[:2] == b"\xff\xd8"
    # The part is tinted red, and the marked strip at the top left has a red edge.
    assert arr[34 + 60, 70, 0] > arr[34 + 60, 70, 2] + 20
    assert arr[34 + 10, 10, 0] > arr[34 + 10, 10, 2] + 20
