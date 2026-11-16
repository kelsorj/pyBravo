"""How high a known volume stands in a kind of tip: a catalogue measured with the camera.

The camera reads how many millimetres of liquid stand above a tip's end
(``pybravo/vision/liquid_level.py``). What volume that is depends on the
tip's bore, which no drawing of a tip gives well enough. So it is measured:
a known volume is drawn into the tips, the camera reads the height, and the
pair is kept. Enough pairs across a tip's range make a catalogue that turns
any height read later into a volume.

Between two measured levels the volume is taken to grow as a power of the
height, which is how a tapering bore fills, and which needs no knowledge of
the tip's shape. Nothing is assumed beyond the levels that were measured,
except for a short way past the outermost ones, and that is said.

A catalogue belongs to one camera mount and one kind of tip. The camera's
millimetres are good to a few percent and the same from one day to the next,
so a volume read against a catalogue made with the same camera is better than
that. All of it belongs to one lab and is never committed:
``config/tip_levels.local.yaml``, or ``PYBRAVO_TIP_LEVEL_FILE``.

Cameras are assistive. A volume read here is a check on what was meant to
happen; it permits, starts and resumes nothing.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from pybravo.vision.liquid_level import LiquidLevels
from pybravo.vision.tip_view_store import tip_name

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
# The name a catalogue is kept under when the pictures came from no named camera.
ANY_CAMERA = "any"
# A reading goes into the catalogue only when this share of the tips showed a surface on the shared line.
LEAST_SHARE_SEEN = 0.75
# Readings of one volume that differ by more than this are worth a word: something changed between them.
REPEATS_AGREE_MM = 0.4
# A height this close to a measured level is that level's volume, however few levels there are.
SAME_LEVEL_MM = 0.25
# How far past the outermost measured levels a height is still turned into a volume, as a share of that
# level; and how far from the only level, when one is all there is.
PAST_THE_ENDS = 0.15


class LevelError(ValueError):
    """A reading that cannot go into the catalogue, or a catalogue that cannot be read from."""


@dataclass
class Level:
    """One measurement: a known volume and how high the camera saw it stand."""

    volume_ul: float
    height_mm: float                 # the row's typical height above the tips' ends
    spread_mm: float | None = None   # how far the tips' surfaces lay from one line
    seen: int = 0                    # how many tips showed a surface
    count: int = 0                   # how many tips were in the row
    ends_known: bool = True          # whether the tip view knew where the tips end, or they were found in the pictures
    heights_mm: list[float | None] = field(default_factory=list)
    measured_at: float = 0.0
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Level:
        heights = [None if value is None else float(value) for value in data.get("heights_mm") or []]
        spread = data.get("spread_mm")
        return cls(volume_ul=float(data["volume_ul"]), height_mm=float(data["height_mm"]),
                   spread_mm=None if spread is None else float(spread), seen=int(data.get("seen", 0)),
                   count=int(data.get("count", 0)), ends_known=bool(data.get("ends_known", True)), heights_mm=heights,
                   measured_at=float(data.get("measured_at", 0.0)), note=str(data.get("note", "")))


@dataclass
class Volume:
    """A height turned into a volume. ``how`` says on what grounds, and ``volume_ul`` is None when there are none.

    ``low_ul`` and ``high_ul`` are given when the grounds leave the volume
    open between two bounds, as one measured level alone does.
    """

    volume_ul: float | None
    how: str            # "measured", "between", "past", "one level" or "unknown"
    note: str = ""
    low_ul: float | None = None
    high_ul: float | None = None


def level_from(found: LiquidLevels, volume_ul: float, note: str = "") -> Level:
    """A catalogue entry from a reading of a known volume, or :class:`LevelError` saying why it will not do.

    A level is what every tip in the row agreed on. A reading in which the
    tips did not agree is a reading of something having gone wrong, and is
    not a measurement of the tip.
    """
    if not isinstance(volume_ul, (int, float)) or not math.isfinite(volume_ul) or volume_ul <= 0:
        raise LevelError("The volume must be a number of microlitres above zero")
    if not found.liquid:
        raise LevelError("No liquid was found in these pictures, so there is no level to keep")
    if found.height_mm is None:
        raise LevelError("The tips' ends are not known in these pictures, so there is no height to keep. "
                         "Find the tips with a plain card behind them and use that tip view")
    together = [tip for tip in found.tips if tip.seen and tip.height_mm is not None and not tip.note]
    if len(together) < LEAST_SHARE_SEEN * len(found.tips):
        raise LevelError(f"Only {len(together)} of the {len(found.tips)} tips show a surface on the line the row "
                         "shares. A level is kept only when most of the tips agree on it")
    return Level(volume_ul=float(volume_ul), height_mm=float(found.height_mm), spread_mm=found.spread_mm,
                 seen=len(together), count=len(found.tips), ends_known=bool(found.view.ends_seen),
                 heights_mm=[tip.height_mm if tip.seen else None for tip in found.tips], measured_at=time.time(),
                 note=str(note))


@dataclass
class Catalogue:
    """The levels measured for one kind of tip with one camera."""

    camera_id: str
    tip_id: str
    levels: list[Level] = field(default_factory=list)

    def steps(self) -> list[tuple[float, float, int]]:
        """Each volume measured, the height it stands at, and how many times it was measured, smallest first.

        A volume measured more than once stands at the middle of its readings.
        """
        by_volume: dict[float, list[float]] = {}
        for level in self.levels:
            by_volume.setdefault(round(level.volume_ul, 3), []).append(level.height_mm)
        return [(volume, float(np.median(heights)), len(heights)) for volume, heights in sorted(by_volume.items())]

    def problems(self) -> list[str]:
        """What is wrong with the catalogue, in words. Empty when it can be read from."""
        said = []
        steps = self.steps()
        for (lower, low_height, _), (higher, high_height, _) in zip(steps, steps[1:], strict=False):
            if high_height <= low_height:
                said.append(f"{higher:g} uL reads {high_height:.1f} mm, no higher than {lower:g} uL at "
                            f"{low_height:.1f} mm. Measure one of them again, or forget it.")
        by_volume: dict[float, list[float]] = {}
        for level in self.levels:
            by_volume.setdefault(round(level.volume_ul, 3), []).append(level.height_mm)
        for volume, heights in sorted(by_volume.items()):
            if max(heights) - min(heights) > REPEATS_AGREE_MM:
                said.append(f"The {len(heights)} readings of {volume:g} uL differ by {max(heights) - min(heights):.1f} mm. "
                            "Something changed between them: the camera, the tips, or how the tips' ends were found.")
        if len({level.ends_known for level in self.levels}) > 1:
            said.append("Some levels were measured from tip ends the tip view knew and some from ends found in the "
                        "pictures. The two can differ by a few tenths of a millimetre.")
        return said

    def _in_order(self) -> list[tuple[float, float, int]]:
        steps = self.steps()
        if any(high[1] <= low[1] for low, high in zip(steps, steps[1:], strict=False)):
            raise LevelError("The catalogue's levels are not in order: a larger volume reads no higher than a smaller "
                             "one. " + " ".join(note for note in self.problems() if "no higher" in note))
        return steps

    def height_for(self, volume_ul: float) -> float | None:
        """The height a volume should stand at, or None when the catalogue does not reach it."""
        steps = self._in_order()
        if not steps or volume_ul <= 0:
            return None
        volumes = np.array([step[0] for step in steps])
        heights = np.array([step[1] for step in steps])
        if len(steps) == 1:
            return float(heights[0]) if math.isclose(volume_ul, volumes[0], rel_tol=1e-6) else None
        if not volumes[0] <= volume_ul <= volumes[-1]:
            return None
        return float(np.exp(np.interp(np.log(volume_ul), np.log(volumes), np.log(heights))))

    def volume_for(self, height_mm: float | None) -> Volume:
        """The volume that stands at a height."""
        if height_mm is None or not math.isfinite(height_mm) or height_mm <= 0:
            return Volume(None, "unknown", "No height was read")
        steps = self._in_order()
        if not steps:
            return Volume(None, "unknown", "No levels have been measured for this kind of tip with this camera")
        volumes = np.array([step[0] for step in steps])
        heights = np.array([step[1] for step in steps])
        nearest = int(np.argmin(np.abs(heights - height_mm)))
        if len(steps) == 1:
            # One level says what volume stands there, and not how fast the volume grows with height. A
            # bore that tapers fills somewhere between in step with the height, as a straight bore does,
            # and as its cube, as a cone does from its point. Near the level that is close enough to say
            # roughly, with the bounds; further off it is not.
            ratio = height_mm / heights[0]
            if abs(ratio - 1.0) > PAST_THE_ENDS:
                way = "above" if height_mm > heights[0] else "below"
                return Volume(None, "unknown", f"{abs(height_mm - heights[0]):.1f} mm {way} the one level measured, "
                                               f"{volumes[0]:g} uL. Measure more volumes to read between them")
            bounds = sorted((float(volumes[0] * ratio), float(volumes[0] * ratio ** 3)))
            near = abs(heights[0] - height_mm) <= SAME_LEVEL_MM
            return Volume(float(volumes[0] * ratio ** 2), "measured" if near else "one level",
                          (f"At the level measured for {volumes[0]:g} uL" if near else
                           f"Near the one level measured, {volumes[0]:g} uL: roughly, until more volumes are measured"),
                          low_ul=bounds[0], high_ul=bounds[1])
        log_volumes, log_heights = np.log(volumes), np.log(heights)
        if heights[0] <= height_mm <= heights[-1]:
            volume = float(np.exp(np.interp(np.log(height_mm), log_heights, log_volumes)))
            if abs(heights[nearest] - height_mm) <= SAME_LEVEL_MM:
                return Volume(volume, "measured", f"By the level measured for {volumes[nearest]:g} uL")
            below = int(np.searchsorted(heights, height_mm)) - 1
            return Volume(volume, "between", f"Between the levels measured for {volumes[below]:g} and "
                                             f"{volumes[below + 1]:g} uL")
        # Past the outermost levels the nearest stretch is carried on, a short way only.
        end, inner = (0, 1) if height_mm < heights[0] else (len(steps) - 1, len(steps) - 2)
        if abs(height_mm - heights[end]) > PAST_THE_ENDS * heights[end]:
            way = "below" if end == 0 else "above"
            return Volume(None, "unknown", f"{abs(height_mm - heights[end]):.1f} mm {way} the "
                                           f"{'lowest' if end == 0 else 'highest'} level measured, {volumes[end]:g} uL")
        power = (log_volumes[end] - log_volumes[inner]) / (log_heights[end] - log_heights[inner])
        volume = float(volumes[end] * (height_mm / heights[end]) ** power)
        return Volume(volume, "past", f"A little {'below' if end == 0 else 'above'} the "
                                      f"{'lowest' if end == 0 else 'highest'} level measured, {volumes[end]:g} uL")

    def volumes(self, found: LiquidLevels) -> list[Volume]:
        """Each tip's volume in a reading, tip by tip. A tip with no surface seen has none."""
        return [self.volume_for(tip.height_mm) if tip.seen else Volume(None, "unknown", tip.note or "No surface seen")
                for tip in found.tips]

    def to_dict(self) -> dict[str, Any]:
        return {"camera": self.camera_id, "tip_id": self.tip_id,
                "steps": [{"volume_ul": volume, "height_mm": height, "readings": readings}
                          for volume, height, readings in self.steps()],
                "problems": self.problems(), "levels": [level.to_dict() for level in self.levels]}


def tip_level_file() -> Path:
    configured = os.environ.get("PYBRAVO_TIP_LEVEL_FILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "config" / "tip_levels.local.yaml"


def camera_name(camera_id: Any) -> str:
    return str(camera_id or "").strip() or ANY_CAMERA


def load_all() -> dict[str, dict[str, list[Level]]]:
    """Every level kept, by camera and then by kind of tip."""
    path = tip_level_file()
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Tip level file %s could not be read: %s", path, exc)
        return {}
    cameras = data.get("cameras") if isinstance(data, dict) else None
    found: dict[str, dict[str, list[Level]]] = {}
    for camera_id, entry in (cameras or {}).items() if isinstance(cameras, dict) else ():
        tips = entry.get("tips") if isinstance(entry, dict) else None
        for name, kept in (tips or {}).items() if isinstance(tips, dict) else ():
            levels = []
            for record in (kept.get("levels") if isinstance(kept, dict) else None) or []:
                try:
                    levels.append(Level.from_dict(record))
                except (KeyError, TypeError, ValueError) as exc:
                    logger.warning("A kept tip level for %s, %s could not be read: %s", camera_id, name, exc)
            if levels:
                found.setdefault(str(camera_id), {})[str(name)] = levels
    return found


def catalogue(camera_id: Any = None, tip_id: Any = None) -> Catalogue:
    """The catalogue for a camera and a kind of tip. It has no levels when none have been measured."""
    camera, name = camera_name(camera_id), tip_name(tip_id)
    return Catalogue(camera, name, list(load_all().get(camera, {}).get(name, [])))


def add(level: Level, camera_id: Any = None, tip_id: Any = None) -> Catalogue:
    """Keep a measured level, and return the catalogue it is now part of."""
    camera, name = camera_name(camera_id), tip_name(tip_id)
    with _LOCK:
        cameras = load_all()
        cameras.setdefault(camera, {}).setdefault(name, []).append(level)
        _write(cameras)
        return Catalogue(camera, name, list(cameras[camera][name]))


def forget(camera_id: Any = None, tip_id: Any = None, volume_ul: float | None = None) -> int:
    """Forget the levels kept for one volume, or every level for the kind of tip. Says how many went."""
    camera, name = camera_name(camera_id), tip_name(tip_id)
    with _LOCK:
        cameras = load_all()
        kept = cameras.get(camera, {}).get(name, [])
        stay = [] if volume_ul is None else [level for level in kept
                                             if not math.isclose(level.volume_ul, volume_ul, abs_tol=5e-4)]
        if len(stay) == len(kept):
            return 0
        cameras[camera][name] = stay
        _write(cameras)
    return len(kept) - len(stay)


def _write(cameras: dict[str, dict[str, list[Level]]]) -> None:
    path = tip_level_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    header = ("# How high known volumes stand in each kind of tip, as each camera sees them. Written by pyBravo;\n"
              "# measured in this lab with this lab's cameras. Not tracked in git.\n")
    kept = {camera: {"tips": {name: {"levels": [level.to_dict() for level in levels]}
                              for name, levels in tips.items() if levels}}
            for camera, tips in cameras.items() if any(tips.values())}
    partial.write_text(header + yaml.safe_dump({"cameras": kept}, sort_keys=True), encoding="utf-8")
    partial.replace(path)
