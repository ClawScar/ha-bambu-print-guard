"""The checks that need no AI, on every still of a print: whether each part still stands
(part_check.py), and whether there is filament where none should be (out_of_place.py).

They rest on the bed being where the layer says it is. It isn't during a pause or while
the nozzle heats again after one, nor once the last layer is done, so a still is judged
only while the stage is "printing", and after a pause only from the next layer on. Nor is
it during a filament change, when the printer lowers the bed and still reports the stage
as "printing": a still isn't judged while the toolhead is away from the layer's moves.
"""
from dataclasses import dataclass, field

import numpy as np
from scipy import ndimage as ndi

from . import calibration
from . import compare
from . import out_of_place
from . import part_check
from . import toolhead

FIRST = 10  # the first layer judged: before it, there is too little to see
HOLD = 5  # stills in a row with something out of place before it counts
NEW = 25  # px from anything already reported for something to count as new
# Looks with scoreable outlines at which the camera alignment is measured: the first
# three, so a different camera mount can be corrected before a part could fail, then
# the same three later looks as before.
ALIGN_LOOKS = (1, 2, 3, 12, 30, 60)


@dataclass
class Look:
    """What the checks made of one still."""
    time: float
    layer: int  # the last finished one
    image: object  # a PIL image
    hidden: np.ndarray  # pixels that the toolhead may cover
    scores: dict  # part: share of its outline seen, or None
    gone: frozenset  # parts that failed or were skipped
    skipped: frozenset
    marks: np.ndarray  # pixels that are out of place
    failed: set = field(default_factory=set)  # parts that failed with this still
    strange: bool = False  # something new out of place has held for HOLD stills
    unclear: bool = False  # outlines visible, but the camera alignment is not clean

    @property
    def problem(self):
        return bool(self.failed or self.strange)


class Checks:
    def __init__(self, job, lib=None, plate=None):
        """lib: an optional custom toolhead.Library; without it the toolhead mask is
        computed from the G-code and camera model (no calibration run needed). plate:
        an optional custom empty_plate.EmptyPlate; without it the plate's brightness is
        learned online while the print runs."""
        self.job, self.lib = job, lib
        self.path = toolhead.PathMask(lib, job.path) if lib is not None else None
        self.head = None if lib is not None else toolhead.GcodeHead(job.cam, job.path)
        self.parts = part_check.Standing()
        self.finder = out_of_place.Finder(job, plate)
        self.paused, self.held = None, 0  # paused: the layer of a pause, until it is over
        self.known = np.zeros((job.cam.height, job.cam.width), bool)  # where reported
        self.alignment = None  # latest camera alignment summary of this print
        self._alignments: list = []
        self.valid_looks = 0
        self.scored_looks = 0

    def toolhead(self, image, layer, skip=(), elapsed=None):
        """Pixels that the toolhead may cover in a still, or None while it is away from
        the layer's moves, as during a filament change. elapsed: seconds since the
        printer reported this layer (from the printer's layer change)."""
        if self.path is None:
            return self.head.mask(layer, elapsed, image.size, skip)
        stretches = self.path.of_layer(layer, skip)
        if stretches is None:  # no moves to go by
            return compare.toolhead_mask(self.lib, self.job.tp, layer, image)
        return self.path.mask(image, stretches, image.size)

    def add(self, image, time, layer, status, stage, skip=(), elapsed=None):
        """Take in a still: a Look, or None if it can't be judged. layer, status, and
        stage are the printer's; skip holds the label IDs of the objects being skipped;
        elapsed is the time since the printer reported this layer."""
        if status == "pause":
            self.paused = layer
        if (status, stage) != ("running", "printing"):
            return None
        if layer < FIRST:
            # Let the online plate map see the early stills before judging starts.
            if layer >= 1 and (layer - 1) in self.job.tp.layer_z:
                try:
                    hidden = self.toolhead(image, layer, skip, elapsed)
                    if hidden is not None:
                        self.finder.seed(image, layer - 1, hidden)
                except Exception:  # learning early stills must never stop a print
                    pass
            return None
        if layer not in self.job.tp.layer_z or self.paused == layer:
            return None
        if self.paused is not None:
            self.paused, self.held = None, 0
            self.parts.restart()
            self.finder.forget()
            self.known[:] = False
        done, skip = layer - 1, [i for i in skip if i in self.job.names]
        skipped = frozenset(self.job.names[i] for i in skip)
        hidden = self.toolhead(image, layer, skip, elapsed)
        if hidden is None:  # the toolhead is away, and the bed may be lowered
            return None
        offset = calibration.checked_offset(self._alignments)
        raw = part_check.score(self.job, done, image, hidden, offset or (0.0, 0.0))
        scoreable = any(value is not None for value in raw.values())
        if scoreable:
            self.scored_looks += 1
        if (scoreable and len(self._alignments) < len(ALIGN_LOOKS)
                and self.scored_looks in ALIGN_LOOKS):
            try:
                found = calibration.measure_alignment(self.job, done, image, hidden)
            except Exception:
                found = None
            if found:
                self._alignments.append(found)
                self.alignment = calibration.combine_alignments(self._alignments)
        if offset is None:
            # Not a clean camera alignment: shifted outlines must not read as a fallen
            # part. Treat the part view as unclear and forget earlier part scores.
            self.parts.restart()
            scores, failed = {}, set()
        else:
            scores = raw
            failed = self.parts.add(scores, skipped)
        unclear = offset is None and scoreable
        gone = frozenset(self.parts.failed) | skipped
        marks = self.finder.add(image, done, hidden, gone)
        # What was reported moves down with the plate, or hangs from the toolhead, so
        # each still widens the known area around whatever touches it.
        new = out_of_place.patches(marks & ~self.known)
        self.held = self.held + 1 if new.any() else 0
        strange = self.held >= HOLD
        if strange or failed:
            self.known |= ndi.binary_dilation(marks, iterations=NEW)
            self.held = 0
        elif marks.any() and not new.any():
            self.known |= ndi.binary_dilation(marks, iterations=NEW)
        self.valid_looks += 1
        return Look(time, done, image, hidden, scores, gone, skipped, marks, failed, strange,
                    unclear)
