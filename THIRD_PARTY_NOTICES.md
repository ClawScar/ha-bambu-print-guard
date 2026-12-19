# Third-party notices

The checks without AI in `custom_components/bambu_print_guard/engine/` are adapted from
[3d-print-monitor](https://github.com/kdmukAI-bot/3d-print-monitor) by kdmukai, MIT
License, Copyright (c) 2026 kdmukai. The following files were copied and changed only
where this integration needed it (package-relative imports; the toolhead library is
optional; the finder is skipped without it):

- `engine/camera.py`, `engine/toolpath.py`, `engine/moves.py`, `engine/render_layer.py`,
  `engine/compare.py`, `engine/toolhead.py`, `engine/job.py`, `engine/part_check.py`,
  `engine/out_of_place.py`, `engine/empty_plate.py`, `engine/checks.py`

`cameras/p1s.json` is one P1S camera fit from that project, used as the built-in default.

`certs/bambu-ca.pem` holds Bambu Lab's public certificate authorities, from the same
project, needed to verify the printer's TLS certificate.

The MIT license text is in [LICENSE](LICENSE).
