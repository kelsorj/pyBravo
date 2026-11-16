"""Straightening a camera's view of the tips.

A row of tips hangs in one plane: they are parallel, evenly spaced, and their
ends lie on one straight line square to them. A camera that is not square to
that plane shows them fanned out and on a slope. Because the truth is known,
the picture can be put right: this finds the tips, works out the one transform
that makes them upright, evenly spaced and level, and applies it. In the
straightened picture every tip is a vertical strip and a row of pixels is one
height above the tip ends in every tip, at a known number of pixels to the
millimetre. That is the picture the liquid checks want.

How it is done, and why this way:

- The tips are found as a set, not one by one. Any single tip is faint and
  easy to confuse with a line on whatever lies behind it; a comb of the right
  number of upright things, each two walls with nothing between, the same row
  after row, is not. The comb is spaced as evenly spaced things look to a
  camera, which is not evenly when it looks along the row at an angle.
- Their axes are fitted together as one family of evenly spaced parallel
  lines seen in perspective. That family has only five numbers in it, so
  sixteen tips over many rows pin it down far better than any one tip. With
  the camera's angle of view it also gives the plane the tips hang in, and
  so a picture in which they are upright and evenly spaced.
- Which way is level is then read from the tips themselves. With a plain
  card behind them each tip's end can be seen: the line through the ends is
  level, and what a lens leaves of a curve in that line is taken out by
  sliding each tip's column onto it. Without one the ends cannot be seen one
  by one, and level comes from the tips' taper, less exactly; the notes say
  so.
- A tip that ends away from where its neighbours do is not straightened
  away. It is left off the line and named: that is something wrong with the
  tip, and the picture is there to show it.

Nothing here needs the camera's solved position or the instrument's. It needs
the number of tips, their spacing in millimetres, and the camera's focal
length in pixels (its angle of view).

Coordinates in the straightened picture: x runs along the row of tips, y runs
down a tip, and the tip ends are on the row ``end_row``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

# The straightened picture: the margin either side of the row of tips and how
# much is kept below the tip ends, both in tip spacings.
SIDE_MARGIN_PITCHES = 0.75
BELOW_ENDS_PITCHES = 0.6
# A lens of unknown angle of view is taken to see this much across. It sets
# the scale along the tips to within a few percent; a camera whose position
# has been solved supplies its own.
DEFAULT_FIELD_OF_VIEW_DEG = 80.0


class TipViewError(ValueError):
    """The tips could not be found well enough to straighten the picture."""


@dataclass
class TipsFound:
    """A row of tips found in a picture, as one family of lines.

    Tip ``k`` (0 at one end of the row) runs along the line
    ``line0 + (k - (count - 1) / 2) * line1`` in picture pixels, each line a
    triple (a, b, c) with a*x + b*y + c = 0.
    """

    count: int
    line0: np.ndarray
    line1: np.ndarray
    rows: np.ndarray            # the picture rows the tips were followed over
    teeth: np.ndarray           # rows x count, where each tip was in each of those rows
    misfit_px: float            # how far the tips seen are from the family fitted, typically
    pitch_px: float             # distance between tips where they were found best
    notes: list[str] = field(default_factory=list)

    def line(self, index: float) -> np.ndarray:
        return self.line0 + (index - (self.count - 1) / 2.0) * self.line1

    def column(self, index: float, row: float) -> float:
        """Where tip ``index`` crosses picture row ``row``."""
        a, b, c = self.line(index)
        return float(-(b * row + c) / a)

    def to_dict(self) -> dict[str, Any]:
        return {"count": self.count, "rows": [int(self.rows.min()), int(self.rows.max())],
                "misfit_px": round(self.misfit_px, 2), "pitch_px": round(self.pitch_px, 2),
                "axes": [[[round(self.column(k, float(y)), 1), float(y)] for y in (self.rows.min(), self.rows.max())]
                         for k in range(self.count)],
                "notes": list(self.notes)}


# The row of tips is what the camera is pointed at: it is taken to span at least this share of the
# picture's width. Without a floor, any fine regular pattern behind the tips would pass for them.
LEAST_SPAN_OF_WIDTH = 0.3
# Between two tips there is nothing upright. A comb whose gaps hold more than this share of what its
# teeth hold is a texture, not a row of tips.
LEAST_CONTRAST = 0.6
# Contrast below this many grey levels is noise, not an edge.
EDGE_FLOOR = 4.0


def _upright(grey: np.ndarray, run: int) -> np.ndarray:
    """How strongly each pixel is an upright edge, whatever its direction of contrast.

    A tip against a dark background is lighter than it, and against a white
    one darker, so the sign of the contrast is thrown away. Averaging down a
    column over ``run`` rows keeps what runs on vertically and loses what
    does not.
    """
    smooth = cv2.GaussianBlur(grey.astype(np.float32), (0, 0), max(1.0, grey.shape[1] / 1300.0))
    across = np.abs(cv2.Sobel(smooth, cv2.CV_32F, 1, 0, ksize=3))
    return cv2.blur(across, (1, max(3, run | 1)))


def _walls(edges: np.ndarray, centre: float, pitch: float) -> tuple[float, float] | None:
    """A tip's two walls in one row: where each is, left then right.

    One wall of a tip may stand against black and the other against white,
    and then the strong wall counts for many times the faint one: taken as
    one lump, the tip would seem to sit to one side of itself. So the walls
    are found one each side, however unequal. None when two walls a tip's
    width apart are not there.
    """
    reach = int(0.45 * pitch)
    low, high = int(round(centre)) - reach, int(round(centre)) + reach + 1
    if low < 1 or high > len(edges) - 1:
        return None
    window = edges[low:high]
    strongest = float(window.max())
    if strongest < EDGE_FLOOR:
        return None
    peaks = [i for i in range(1, len(window) - 1)
             if window[i] >= 0.3 * strongest and window[i] >= window[i - 1] and window[i] > window[i + 1]]
    if len(peaks) < 2:
        return None
    left, right = peaks[0], peaks[-1]
    if not 0.05 * pitch <= right - left <= 0.7 * pitch:
        return None

    def top(i: int) -> float:
        a, b, c = float(window[i - 1]), float(window[i]), float(window[i + 1])
        bend = a - 2.0 * b + c
        return i + (0.5 * (a - c) / bend if bend < 0 else 0.0)

    return low + top(left), low + top(right)


def _between_walls(edges: np.ndarray, centre: float, pitch: float) -> float | None:
    """The middle of a tip in one row: halfway between its two walls."""
    found = _walls(edges, centre, pitch)
    return None if found is None else (found[0] + found[1]) / 2.0


# How wide a tip may be where it is seen, as a share of the distance between tips.
TIP_WIDTHS_OF_PITCH = (0.1, 0.18, 0.26, 0.34, 0.42, 0.5, 0.58)
# A camera that looks along the row at an angle sees the tips further apart at the near end than at
# the far end. The "lean" of a row is the log of that ratio, first gap to last; these are tried.
LEANS = np.linspace(-0.7, 0.7, 11)


def _places(index: Any, pitch: float, lean: float, count: int) -> Any:
    """How far along a row of the picture the tip at ``index`` is from tip 0.

    The tips are evenly spaced in the world, so in a picture they follow the
    one-dimensional perspective rule: ``pitch`` is the average distance
    between neighbours and ``lean`` says how unequal the first and last gaps
    are. ``index`` may be fractional (half way between two tips) or outside
    the row (where a tip would be if there were one more).
    """
    last = count - 1
    bend = (math.exp(0.5 * lean) - 1.0) / last
    return pitch * index * (1.0 + bend * last) / (1.0 + bend * index)


def _local_pitch(index: Any, pitch: float, lean: float, count: int) -> Any:
    """The distance between neighbouring tips around ``index`` in such a row."""
    last = count - 1
    bend = (math.exp(0.5 * lean) - 1.0) / last
    return pitch * (1.0 + bend * last) / (1.0 + bend * index) ** 2


def _index_at(offset: float, pitch: float, lean: float, count: int) -> float | None:
    """Which (fractional) tip of such a row is ``offset`` along from tip 0; None when no tip could be there."""
    last = count - 1
    bend = (math.exp(0.5 * lean) - 1.0) / last
    under = pitch * (1.0 + bend * last) - bend * offset
    return offset / under if under > 1e-6 else None


def _best_combs(rows: np.ndarray, count: int, pitches: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The best row of ``count`` tips in each row of an edge map: score, pitch, lean and tip 0's column, a row each.

    A tip is two walls with nothing between them, and between one tip and the
    next there is nothing either. Every tip must be there, both walls of it
    (the weakest one counts), and so must the emptiness: between tips, and
    one place outside each end of the row. A row of tips that fits with a tip
    to spare is the wrong row. Those outside places have to be in the
    picture, so the whole row of tips and a little either side of it must be
    in view.
    """
    many, width = rows.shape
    best, best_pitch = np.zeros(many, np.float32), np.zeros(many)
    best_lean, best_first = np.zeros(many), np.zeros(many)
    # A tip is both its walls. One edge by itself, such as the side of a card stood behind the tips,
    # is not a tip. So what is looked up is the weaker of two edges a tip's width apart.
    widest = 0.5 * max(TIP_WIDTHS_OF_PITCH)
    most = int(math.ceil(1.3 * widest * float(pitches.max()))) + 1
    pairs = [np.zeros_like(rows)]
    for half in range(1, most + 1):
        pair = np.zeros_like(rows)
        if width > 2 * half:
            pair[:, half:width - half] = np.minimum(rows[:, :width - 2 * half], rows[:, 2 * half:])
        pairs.append(pair)
    places = np.arange(-1, count + 1, dtype=float)                   # one outside each end as well
    every = np.arange(many)
    for pitch in pitches:
        for lean in LEANS:
            offsets = _places(places, pitch, lean, count)
            # Nearer tips are further apart and wider, but less so: width goes with distance, spacing with its square.
            wider = np.sqrt(_local_pitch(places, pitch, lean, count) / pitch)
            reach = np.minimum(most, np.ceil(widest * pitch * wider)).astype(int)
            low = int(math.floor(offsets[0])) - int(reach[0]) - 1
            high = int(math.ceil(offsets[-1])) + int(reach[-1]) + 1
            starts = width - (high - low)
            if starts < 1:
                continue
            base = -low                                               # tip 0's column at the first start
            columns = base + np.rint(offsets).astype(int)
            gaps = np.zeros((many, starts), np.float32)
            for between in base + np.rint(_places(np.arange(count - 1) + 0.5, pitch, lean, count)).astype(int):
                gaps += rows[:, between:between + starts]
            gaps /= count - 1
            for share in TIP_WIDTHS_OF_PITCH:
                if 0.5 * share * pitch < 1.0:
                    continue
                halves = np.clip(np.rint(0.5 * share * pitch * wider), 1, most).astype(int)
                total = np.zeros((many, starts), np.float32)
                weakest = np.full((many, starts), np.inf, np.float32)
                for k in range(1, count + 1):
                    tip = pairs[halves[k]][:, columns[k]:columns[k] + starts]
                    total += tip
                    np.minimum(weakest, tip, out=weakest)
                total /= count
                outside = np.maximum(pairs[halves[0]][:, columns[0]:columns[0] + starts],
                                     pairs[halves[-1]][:, columns[-1]:columns[-1] + starts])
                score = total + 0.5 * weakest - gaps - outside
                score[gaps > LEAST_CONTRAST * total] = 0.0
                offset = np.argmax(score, axis=1)
                found = score[every, offset]
                better = found > best
                best[better] = found[better]
                best_pitch[better], best_lean[better] = pitch, lean
                best_first[better] = base + offset[better]
    return best, best_pitch, best_lean, best_first


def _row_fit(row: np.ndarray, count: int, pitch: float, lean: float, first: float) -> tuple[float, np.ndarray, float]:
    """How well a row of tips fits one row of the edge map near a given place: score, each tip's column, tip width.

    Tip 0 may be a little either side of ``first``. The tip width is the one
    that fits best there.
    """
    k = np.arange(-1, count + 1, dtype=float)                     # one place outside each end as well
    centres = first + _places(k, pitch, lean, count)
    wider = np.sqrt(_local_pitch(k, pitch, lean, count) / pitch)
    between = first + _places(np.arange(count - 1) + 0.5, pitch, lean, count)
    grid = np.arange(len(row))
    best = (0.0, centres[1:-1], 0.0)
    widest = 0.5 * max(TIP_WIDTHS_OF_PITCH) * pitch
    for nudge in np.linspace(-0.15, 0.15, 7) * pitch:
        if centres[0] + nudge - widest * wider[0] < 1 or centres[-1] + nudge + widest * wider[-1] > len(row) - 2:
            continue
        gaps = float(np.interp(between + nudge, grid, row).mean())
        for share in TIP_WIDTHS_OF_PITCH:
            halves = 0.5 * share * pitch * wider
            left, right = np.interp(centres + nudge - halves, grid, row), np.interp(centres + nudge + halves, grid, row)
            both = np.minimum(left, right)
            tips, outside = both[1:-1], float(max(both[0], both[-1]))
            score = float(tips.mean()) + 0.5 * float(tips.min()) - gaps - outside
            if gaps <= LEAST_CONTRAST * float(tips.mean()) and score > best[0]:
                best = (score, centres[1:-1] + nudge, share * pitch)
    return best


def find_tips(image: np.ndarray, count: int) -> TipsFound:
    """Find a row of ``count`` tips in a picture.

    Raises TipViewError when no such row is in the picture, or it is too
    indistinct to trust.
    """
    if count < 3:
        raise TipViewError("At least three tips are needed to straighten a picture by them")
    grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    height, width = grey.shape

    # First, roughly, on a small copy of the picture: which rows hold a row of tips, and where.
    shrink = max(1, int(round(width / 400.0)))
    small = cv2.resize(grey, (width // shrink, height // shrink), interpolation=cv2.INTER_AREA) if shrink > 1 else grey
    small_height, small_width = small.shape
    walls = _upright(small, small_height // 48)
    least, most = LEAST_SPAN_OF_WIDTH * small_width / (count - 1), (small_width - 4.0) / (count + 1)
    pitches = np.arange(least, most, 0.5)
    step = max(1, small_height // 80)
    looked = np.arange(step, small_height - step, step)
    looked = looked[walls[looked].max(axis=1) >= EDGE_FLOOR]         # a row with no edges in it holds no tips
    if len(looked) < 6 or len(pitches) == 0:
        raise TipViewError(f"No row of {count} evenly spaced tips was found in the picture")
    rows = list(zip(looked.tolist(), *(found.tolist() for found in _best_combs(walls[looked], count, pitches)), strict=True))

    # The tips are the same distance apart row after row. A printed pattern behind them can make a
    # better comb than they do in a row or two, but not all the way down.
    scored = [row for row in rows if row[1] > 0]                     # each: row, score, pitch, lean, tip 0's column
    if len(scored) < 6:
        raise TipViewError(f"No row of {count} evenly spaced tips was found in the picture")
    strongest = sorted(scored, key=lambda item: -item[1])[:max(6, len(scored) // 4)]
    pitch_small = float(np.median([item[2] for item in strongest]))
    lean_usual = float(np.median([item[3] for item in strongest]))
    band = [row for row in scored if abs(row[2] - pitch_small) <= 0.06 * pitch_small
            and abs(row[3] - lean_usual) <= 1.5 * float(LEANS[1] - LEANS[0]) and row[1] >= 0.15 * strongest[0][1]]
    if len(band) < 6:
        raise TipViewError(f"A row of {count} tips was seen in too few rows of the picture to be sure of it")
    band_rows = np.array([row[0] for row in band])
    middle_row = float(np.median(band_rows))
    band = [row for row in band if abs(row[0] - middle_row) <= 3.0 * float(np.median(np.abs(band_rows - middle_row))) + step]

    # Edges alone cannot always say, in one row, whether the tips start here or one place along, nor
    # whether a pair of walls is a tip or the gap between two tips. Taken over all the rows they can:
    # the true start is the one that fits best down the whole run, and a tip narrows going down while
    # the gap between two tips widens.
    # In any one row the comb found may sit part of a tip to one side, with a spacing and lean that
    # are only the nearest of those tried. What the rows agree on is better: the lean most of them
    # have, and a spacing that changes steadily from row to row as the tips fan out.
    band_rows = np.array([row[0] for row in band], float)
    drift, level = _robust_line(band_rows, np.array([row[2] for row in band]))
    pitch_at = {row[0]: drift * row[0] + level for row in band}
    top = band[0]
    candidates = []
    for halves_along in range(-2 * count, 2 * count + 1):
        place = 0.5 * halves_along
        if 1.0 + (math.exp(0.5 * lean_usual) - 1.0) / (count - 1) * place > 0.05:
            candidate = top[4] + float(_places(place, pitch_at[top[0]], lean_usual, count))
            if 0.0 <= candidate <= small_width - 1.0:
                candidates.append(candidate)
    best_fit: tuple[float, list[tuple[int, np.ndarray, float]]] | None = None
    for candidate in candidates:
        first, fits, total = candidate, [], 0.0
        for y, _, _, _, _ in band:
            score, columns_here, width_here = _row_fit(walls[y], count, pitch_at[y], lean_usual, first)
            if score > 0:
                fits.append((y, columns_here, width_here))
                total += score
                first = float(columns_here[0])                      # a tip leans a little; follow it down
        narrowing = len(fits) >= 6 and np.polyfit([f[0] for f in fits], [f[2] for f in fits], 1)[0] < 0
        if narrowing and (best_fit is None or total > best_fit[0]):
            best_fit = (total, fits)
    if best_fit is None:
        raise TipViewError(f"No row of {count} tips that narrow towards their ends was found in the picture")

    # Back at full size: each tip's rough place in each of those rows.
    fits = best_fit[1]
    ys = np.array([(y + 0.5) * shrink for y, _, _ in fits], float)
    pitch = pitch_small * shrink
    xs = np.array([(columns_here + 0.5) * shrink for _, columns_here, _ in fits])

    # That placed every tip to within part of its own width, taking them to be evenly spaced in each
    # row. Now place each one exactly, in every row it can be seen in, by its two walls, and fit all
    # of them together. Seen at an angle the tips are not evenly spaced, and the first placing is
    # then out towards the ends of the row; fitting again from where the last fit put them closes in.
    line0, line1, misfit = _line_family(np.repeat(ys, count), xs.ravel(), np.tile(np.arange(count), len(ys)), count)
    edges = _upright(grey, max(3, height // 240))
    span = float(max(ys.max() - ys.min(), pitch))
    first_row, last_row = int(max(1, ys.min() - 0.5 * span)), int(min(height - 2, ys.max() + 0.75 * span))
    for _ in range(4):
        placed = TipsFound(count=count, line0=line0, line1=line1, rows=ys, teeth=xs, misfit_px=misfit, pitch_px=pitch)
        seen_y, seen_x, seen_k = [], [], []
        for y in range(first_row, last_row, max(1, height // 400)):
            for k in range(count):
                apart = abs(placed.column(k + 0.5, float(y)) - placed.column(k - 0.5, float(y)))
                middle = _between_walls(edges[y], placed.column(k, float(y)), apart)
                if middle is not None:
                    seen_y.append(float(y))
                    seen_x.append(middle)
                    seen_k.append(k)
        if len(seen_x) < 6 * count:
            raise TipViewError(f"The walls of the {count} tips could not be made out well enough to place them")
        # Every tip has to be there. A row placed a few tips along from the truth has tips at one end
        # that nothing was seen of.
        times = np.bincount(np.array(seen_k), minlength=count)
        if times.min() < 0.2 * float(np.median(times)):
            missing = int((times < 0.2 * float(np.median(times))).sum())
            raise TipViewError(f"Only {count - missing} of the {count} tips could be made out. Is the whole row in the "
                               "picture, and is that how many tips there are?")
        before = np.array([placed.column(k, y) for k in (0, count - 1) for y in (float(first_row), float(last_row))])
        line0, line1, misfit = _line_family(np.array(seen_y), np.array(seen_x), np.array(seen_k), count)
        after = TipsFound(count=count, line0=line0, line1=line1, rows=ys, teeth=xs, misfit_px=misfit, pitch_px=pitch)
        moved = np.abs(before - np.array([after.column(k, y) for k in (0, count - 1) for y in (float(first_row), float(last_row))]))
        if moved.max() < 0.25:
            break
    notes = []
    if misfit > max(1.5, 0.04 * pitch):
        notes.append(f"The tips seen are {misfit:.1f} pixels from a set of evenly spaced straight lines, more than "
                     "is usual. A bent tip, or something behind the tips, may be confusing the picture.")
    return TipsFound(count=count, line0=line0, line1=line1, rows=ys, teeth=xs, misfit_px=misfit, pitch_px=pitch,
                     notes=notes)


def _line_family(y: np.ndarray, x: np.ndarray, index: np.ndarray, count: int) -> tuple[np.ndarray, np.ndarray, float]:
    """Evenly spaced parallel lines, seen in perspective, through places where the tips were seen.

    Each place is a row ``y``, a column ``x`` and which tip it is, ``index``.
    Such lines in a picture are ``line0 + k * line1``: every one of them is
    fixed by the same six numbers (five, as their overall size means
    nothing). The places seen make that a plain least-squares problem. Places
    well off the family are left out and it is fitted again.
    """
    k = index - (count - 1) / 2.0
    centre, size = np.array([x.mean(), y.mean()]), float(max(np.ptp(x), np.ptp(y), 1.0))
    u, v = (x - centre[0]) / size, (y - centre[1]) / size
    keep = np.ones(len(x), bool)
    family = np.zeros(6)
    off = np.zeros(len(x))
    for _ in range(6):
        design = np.column_stack([u, v, np.ones_like(u), k * u, k * v, k])[keep]
        family = np.linalg.svd(design, full_matrices=False)[2][-1]
        lines = family[:3][None, :] + k[:, None] * family[3:][None, :]
        off = np.abs(lines[:, 0] * u + lines[:, 1] * v + lines[:, 2]) / np.hypot(lines[:, 0], lines[:, 1]) * size
        limit = max(1.0, 2.5 * float(np.median(off[keep])))
        if (off[keep] <= limit).all():
            break
        keep = off <= limit
    # Back to picture pixels: a line (a, b, c) on (u, v) is (a, b, c * size - a * cx - b * cy) on (x, y), times 1/size.
    def to_pixels(line: np.ndarray) -> np.ndarray:
        return np.array([line[0], line[1], line[2] * size - line[0] * centre[0] - line[1] * centre[1]])
    line0, line1 = to_pixels(family[:3]), to_pixels(family[3:])
    if line0[0] < 0:                                   # so that x = -(b*y + c) / a reads naturally
        line0, line1 = -line0, -line1
    return line0, line1, float(np.median(off[keep]))


@dataclass
class TipView:
    """The transform that straightens a camera's view of a row of tips."""

    matrix: np.ndarray          # 3 x 3, picture pixels to straightened pixels
    width: int
    height: int
    count: int
    end_row: float              # the row of the straightened picture the tip ends are on
    pitch_px: float             # pixels from one tip to the next in the straightened picture
    px_per_mm: float            # the same scale along the tips and across them
    source_width: int
    source_height: int
    tilt_deg: float = 0.0       # how far from level the tip ends were in the picture, at the middle of the row
    fan_deg: float = 0.0        # how much the tips fanned out in the picture, end tip to end tip
    # How many rows below ``end_row`` each tip's end would be if the picture were only flattened: what
    # a lens, which bends straight lines a little, leaves behind. Each column is slid by its own
    # amount to take it out. Empty when there is nothing to take out.
    sag: list[float] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Whether ``end_row`` was measured from tip ends plain to see, or, with a busy background, worked out
    # from the tips' taper, which is good enough to straighten by and not to measure from.
    ends_seen: bool = True

    def tip_column(self, index: int) -> float:
        """The column of the straightened picture that tip ``index`` runs down."""
        return (SIDE_MARGIN_PITCHES + index) * self.pitch_px

    def _sag(self, column: Any) -> Any:
        """How many rows a column is slid up: each tip's own amount at its column, and between tips in proportion."""
        column = np.asarray(column, float)
        if not self.sag:
            return np.zeros_like(column)
        return np.interp(column, [self.tip_column(index) for index in range(self.count)], self.sag)

    def to_straight(self, points: Any) -> np.ndarray:
        """Where places in the picture (N x 2, in the picture's own pixels) are in the straightened picture."""
        points = np.asarray(points, float).reshape(-1, 2)
        moved = np.column_stack([points, np.ones(len(points))]) @ self.matrix.T
        flat = moved[:, :2] / moved[:, 2:]
        flat[:, 1] -= self._sag(flat[:, 0])
        return flat

    def to_picture(self, points: Any) -> np.ndarray:
        """Where places in the straightened picture (N x 2) are in the picture it was made from."""
        points = np.asarray(points, float).reshape(-1, 2).copy()
        points[:, 1] += self._sag(points[:, 0])
        moved = np.column_stack([points, np.ones(len(points))]) @ np.linalg.inv(self.matrix).T
        return moved[:, :2] / moved[:, 2:]

    def to_dict(self) -> dict[str, Any]:
        return {"matrix": [[float(v) for v in row] for row in self.matrix], "width": self.width, "height": self.height,
                "count": self.count, "end_row": float(self.end_row), "pitch_px": float(self.pitch_px),
                "px_per_mm": float(self.px_per_mm), "source_width": self.source_width,
                "source_height": self.source_height, "tilt_deg": float(self.tilt_deg), "fan_deg": float(self.fan_deg),
                "sag": [float(v) for v in self.sag], "notes": list(self.notes), "ends_seen": bool(self.ends_seen)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TipView:
        return cls(matrix=np.asarray(data["matrix"], float).reshape(3, 3), width=int(data["width"]),
                   height=int(data["height"]), count=int(data["count"]), end_row=float(data["end_row"]),
                   pitch_px=float(data["pitch_px"]), px_per_mm=float(data["px_per_mm"]),
                   source_width=int(data["source_width"]), source_height=int(data["source_height"]),
                   tilt_deg=float(data.get("tilt_deg", 0.0)), fan_deg=float(data.get("fan_deg", 0.0)),
                   sag=[float(v) for v in data.get("sag", [])], notes=list(data.get("notes", [])),
                   # A view saved before this was recorded says it in its notes.
                   ends_seen=bool(data.get("ends_seen", not any("could not be seen plainly" in str(note)
                                                                  for note in data.get("notes", [])))))


def default_focal_px(width: int) -> float:
    return (width / 2.0) / math.tan(math.radians(DEFAULT_FIELD_OF_VIEW_DEG) / 2.0)


def tip_plane(found: TipsFound, size: tuple[int, int], pitch_mm: float, focal_px: float) -> np.ndarray:
    """The 3 x 3 matrix taking a place on the plane of the tips, in millimetres, to picture pixels.

    On the plane, x is across the tips (tip ``k`` is at ``(k - (count - 1) / 2) * pitch_mm``)
    and y is down a tip from an arbitrary start. Both are true millimetres:
    the tips' direction and the direction across them are at right angles in
    the world, and with the camera's focal length that fixes how the plane
    lies and so what a millimetre along a tip comes to in the picture.
    """
    width, height = size
    centre = np.array([width / 2.0, height / 2.0])
    scale = width / 2.0
    focal = focal_px / scale

    def centred(line: np.ndarray) -> np.ndarray:
        # (a, b, c) on pixels becomes (a, b, (c + a*cx + b*cy) / scale) on centred, scaled coordinates, times scale.
        return np.array([line[0], line[1], (line[2] + line[0] * centre[0] + line[1] * centre[1]) / scale])

    line0, line1 = centred(found.line0), centred(found.line1)
    along_point = np.cross(line0, line1)                       # where the tips' direction vanishes
    along = np.array([along_point[0] / focal, along_point[1] / focal, along_point[2]])
    if np.linalg.norm(along) < 1e-12:
        raise TipViewError("The tips found do not make a picture that can be straightened")
    along /= np.linalg.norm(along)
    # The direction across the tips vanishes on the plane's horizon (line1), at the point square to "along".
    square_to_along = np.array([along_point[0] / focal ** 2, along_point[1] / focal ** 2, along_point[2]])
    across_point = np.cross(line1, square_to_along)
    across = np.array([across_point[0] / focal, across_point[1] / focal, across_point[2]])
    if np.linalg.norm(across) < 1e-12:
        raise TipViewError("The tips found do not make a picture that can be straightened")
    across /= np.linalg.norm(across)

    def place(across_direction: np.ndarray) -> np.ndarray:
        # A point start + x*across + y*along must lie on tip k's line for x = k * pitch: one equation a tip.
        k = np.arange(found.count) - (found.count - 1) / 2.0
        lines = line0[None, :] + k[:, None] * line1[None, :]
        normals = np.column_stack([focal * lines[:, 0], focal * lines[:, 1], lines[:, 2]])
        return np.linalg.lstsq(normals, -(k * pitch_mm) * (normals @ across_direction), rcond=None)[0]

    start = place(across)
    if start[2] < 0:                                           # the plane is in front of the camera, not behind it
        across = -across
        start = place(across)
    # "Down a tip" is down the picture where the tips are.
    middle = np.array([focal * start[0] / start[2], focal * start[1] / start[2]])
    step = start + along
    if step[2] <= 0 or focal * step[1] / step[2] < middle[1]:
        along = -along
    plane = np.diag([focal, focal, 1.0]) @ np.column_stack([across, along, start])
    to_pixels = np.array([[scale, 0.0, centre[0]], [0.0, scale, centre[1]], [0.0, 0.0, 1.0]])
    return to_pixels @ plane


# A tip stands out from a plain background by at least this many grey levels where it is seen at all.
LEAST_TIP_CONTRAST = 12.0
# Tip ends seen directly are believed when they lie on one line to within this, in tip spacings.
ENDS_AGREE_WITHIN_PITCHES = 0.06


def _ends_seen(straight_grey: np.ndarray, count: int, pitch_px: float, first_column: float,
               surely_tip: int, from_row: int | None = None) -> np.ndarray:
    """The row each tip ends on in an upright picture, where its end can be plainly seen; NaN where it cannot.

    Every tip is taken to be there from ``from_row`` (half way to
    ``surely_tip`` when not given) down to ``surely_tip``, and its end is
    looked for below that.

    Against a plain background a tip is a stripe lighter or darker than what
    is either side of it, all the way down, and then it stops and the
    background carries on. That is asked of each tip strictly: the stripe
    must be unbroken down to its end, and below the end there must be nothing
    for a little way. A tip in front of a printed pattern fails that, and is
    left out rather than guessed at.
    """
    grey = cv2.GaussianBlur(straight_grey.astype(np.float32), (0, 0), 1.0)
    height, width = grey.shape
    core = max(1, int(round(0.05 * pitch_px)))
    flank = int(round(0.5 * pitch_px))
    astray = max(1, int(round(0.15 * pitch_px)))
    ends = np.full(count, np.nan)
    for index in range(count):
        column = int(round(first_column + index * pitch_px))
        if column - flank - core < 0 or column + flank + core >= width:
            continue
        beside = 0.5 * (grey[:, column - flank - core:column - flank + core + 1].mean(axis=1)
                        + grey[:, column + flank - core:column + flank + core + 1].mean(axis=1))
        # A tip's end is narrow, and the tip may be a pixel or two off its column by then (a lens bends
        # the outer tips most). Read just on the column, such a tip would seem to stop short. So the
        # tip is whatever stands out most within a little way of the column.
        near = cv2.blur(grey[:, column - astray - core:column + astray + core + 1], (2 * core + 1, 1))[:, core:-core]
        stands_out = np.abs(near - beside[:, None]).max(axis=1)
        start = max(1, surely_tip // 2 if from_row is None else min(from_row, surely_tip - 1))
        typical = float(np.median(stands_out[start:surely_tip + 1]))
        if typical < LEAST_TIP_CONTRAST:
            continue
        there = stands_out >= 0.35 * typical
        if not there[start:surely_tip + 1].all():
            continue                                           # the stripe is broken: something is behind the tip
        gone = np.where(~there[surely_tip:])[0]
        if len(gone) == 0:
            continue                                           # it never ends in the picture
        last = surely_tip + int(gone[0])
        clear = int(round(0.25 * pitch_px))
        if last + clear >= height or (stands_out[last:last + clear] >= 0.35 * typical).mean() > 0.2:
            continue                                           # something carries on below it
        # Between the last row it is there and the first it is not, where it crosses the line.
        above, below = float(stands_out[last - 1]), float(stands_out[last])
        ends[index] = (last - 1) + (above - 0.35 * typical) / max(above - below, 1e-6)
    return ends


def _level_from_taper(straight_grey: np.ndarray, count: int, pitch_px: float, first_column: float,
                      last_row: int) -> tuple[float, float, int, float]:
    """How far from level the tips still are in a roughly straightened picture, from their taper.

    Every tip is the same cone: its walls close in at the same rate and would
    meet at the same distance past its end. Where a tip's walls would meet
    can be worked out from the stretch of it that is plain to see, with no
    need to see its faint end. Those meeting points, one a tip, lie on a line
    parallel to the line of the ends; its slope is how far from level the
    picture still is.

    Only the rows down to ``last_row`` are used: the stretch the tips were
    followed over, where they are certainly tips and not something behind
    them. Returns that slope (rows per column), the row the meeting points
    are on at the middle of the picture, how many tips it was measured from,
    and how far the points are from their line, typically.
    """
    height = int(min(straight_grey.shape[0], last_row))
    edges = _upright(straight_grey, max(3, height // 30))
    samples: list[tuple[int, np.ndarray, np.ndarray]] = []
    for k in range(count):
        column = first_column + k * pitch_px
        rows, widths = [], []
        for y in range(1, height - 1, 2):
            walls = _walls(edges[y], column, pitch_px)
            if walls is not None:
                rows.append(float(y))
                widths.append(walls[1] - walls[0])
        if len(rows) >= 8:
            samples.append((k, np.array(rows), np.array(widths)))
    if len(samples) < max(3, count // 3):
        raise TipViewError("Too few tips show both walls clearly enough to tell which way is level")

    # The rate at which the walls close in is one number for all the tips.
    rates = []
    for _, rows, widths in samples:
        rate, _ = _robust_line(rows, widths)
        rates.append(rate)
    rate = float(np.median(rates))
    if rate >= -1e-3:
        raise TipViewError("The tips do not narrow towards their ends in the picture, so level cannot be told from them")
    columns = np.array([first_column + k * pitch_px for k, _, _ in samples])
    meet = np.array([float(np.median(rows - widths / rate)) for _, rows, widths in samples])      # where width reaches zero
    slope, intercept = _robust_line(columns, meet)
    off = np.abs(meet - (slope * columns + intercept))
    middle = straight_grey.shape[1] / 2.0
    return slope, slope * middle + intercept, len(samples), float(np.median(off))


def _robust_line(x: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    """y = slope * x + intercept through points, leaving out the few that are off the line."""
    keep = np.ones(len(x), bool)
    slope, intercept = 0.0, float(np.median(y))
    for _ in range(5):
        if keep.sum() < 2 or np.ptp(x[keep]) == 0:
            break
        slope, intercept = np.polyfit(x[keep], y[keep], 1)
        off = np.abs(y - (slope * x + intercept))
        limit = max(0.75, 2.5 * float(np.median(off[keep])))
        if (off[keep] <= limit).all():
            break
        keep = off <= limit
    return float(slope), float(intercept)


def _ends_at(straight_grey: np.ndarray, count: int, pitch_px: float, first_column: float, surely_tip: int,
             no_further: float) -> tuple[float, list[str]]:
    """The row a straightened, levelled picture's tips end on, read from all the tips together.

    Each tip's lower end is faint, and against a pale background fainter
    still. But they all end on the same row, so the tips are laid over one
    another: the middle one of them at each row is what a tip looks like
    there, whatever is behind any one. ``surely_tip`` is a row the tips
    certainly reach; ``no_further`` is the row their walls would meet on,
    which is past their ends.
    """
    walls = _upright(straight_grey, max(3, straight_grey.shape[0] // 80))
    reach = int(round(0.5 * pitch_px))
    profiles = []
    for index in range(count):
        column = int(round(first_column + index * pitch_px))
        strip = walls[:, max(0, column - reach):column + reach + 1]
        if strip.shape[1] < 2 * reach + 1:
            continue
        middle = strip[:, reach - reach // 2:reach + reach // 2 + 1].max(axis=1)
        beside = np.concatenate([strip[:, :max(1, reach // 4)], strip[:, -max(1, reach // 4):]], axis=1).mean(axis=1)
        profiles.append(middle - beside)                       # the tip, less whatever runs across the whole strip
    limit = int(min(len(walls) - 1, max(surely_tip + 1, round(no_further))))
    if not profiles:
        return float(limit), ["The tip ends could not be seen; they are placed where the tips' walls would meet."]
    typical = np.convolve(np.median(np.array(profiles), axis=0), np.ones(5) / 5.0, mode="same")
    strength = float(np.median(typical[:max(1, surely_tip)]))
    if strength <= 0:
        return float(limit), ["The tip ends could not be seen; they are placed where the tips' walls would meet."]
    gone = np.where(typical[surely_tip:limit + 1] < 0.25 * strength)[0]
    if len(gone) == 0:
        return float(limit), []
    return float(surely_tip + int(gone[0])), []


# An end this far from where its neighbours say it should be, in tip spacings, is that tip's own
# business (a hanging drop, a tip not pushed fully on) and not the camera's: it is left where it is.
ODD_END_PITCHES = 0.03
# ...but never less than this many rows of the straightened picture: an end cannot be read finer.
ODD_END_LEAST_PX = 1.5
# A lens bends a straight line by a part of a tip spacing. Ends further than this from a straight
# line are not on one line at all.
MOST_SAG_PITCHES = 0.5
# Sliding columns by less than this many rows is not worth the loss of sharpness.
LEAST_SAG_PX = 0.4


def _sag_of_ends(off: np.ndarray, pitch_px: float) -> tuple[np.ndarray, list[int]]:
    """How far each tip's column has to be slid to bring its end onto the line, and which tips are odd.

    ``off`` is how far below the straight line through the ends each tip's
    end was seen (NaN where it was not seen). What the camera does to the
    line is gradual: it carries on from one tip to the next. So each tip is
    compared with its neighbours. One that agrees with them is slid by
    exactly what was seen of it; one that does not is slid by what its
    neighbours say, which leaves it visibly off the line, as it really is.
    """
    count = len(off)
    seen = np.isfinite(off)
    usual = np.full(count, np.nan)

    def beside(index: int, step: int) -> list[int]:
        """The tips seen on one side of a tip, nearest first, up to four of them."""
        found: list[int] = []
        at = index + step
        while 0 <= at < count and len(found) < 4:
            if seen[at]:
                found.append(at)
            at += step
        return found

    for index in range(count):
        before, after = beside(index, -1), beside(index, 1)
        if before and after:
            # Between its nearest neighbour either side, in proportion to how far off each is.
            low, high = before[0], after[0]
            usual[index] = off[low] + (off[high] - off[low]) * (index - low) / (high - low)
        elif len(before or after) >= 2:
            # At the end of the row: carried on from the tips next to it, along the line through them.
            near = np.array(before or after)
            slope, start = np.polyfit(near, off[near], 1)
            usual[index] = slope * index + start
        elif before or after:
            usual[index] = off[(before or after)[0]]
    limit = max(ODD_END_PITCHES * pitch_px, ODD_END_LEAST_PX)
    odd = [index for index in range(count)
           if seen[index] and np.isfinite(usual[index]) and abs(off[index] - usual[index]) > limit]
    sag = np.where(seen, off, np.nan)
    sag[odd] = usual[odd]
    known = np.isfinite(sag)
    if not known.any():
        return np.zeros(count), []
    sag = np.interp(np.arange(count), np.flatnonzero(known), sag[known])
    return sag, odd


# The straightened picture reaches up from the tip ends as far as the tips can be seen, and no further
# than this many tip spacings above where they were followed.
MOST_ABOVE_PITCHES = 12.0
# A row still shows the tips while it repeats, tip to tip, at least this strongly beside where they are plain.
STILL_TIPS = 0.15


def _rows_above(grey: np.ndarray, matrix: np.ndarray, width: int, count: int, pitch_px: float, first_column: float,
                followed_to: int) -> int:
    """How many rows above the top of a straightened picture still show the tips.

    The tips were followed where they are slim enough to tell apart, which
    for a large tip is only its nozzle: the wide body above, where most of
    the liquid sits, is tip as well. What marks a row as tips is that it
    repeats from one tip to the next. That holds for bodies that nearly
    touch, and stops where the tips go up into the head or out of the
    picture.
    """
    most = int(round(MOST_ABOVE_PITCHES * pitch_px))
    lifted = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, float(most)], [0.0, 0.0, 1.0]]) @ matrix
    size = (width, most + max(2, followed_to))
    tall = cv2.warpPerspective(grey, lifted, size, flags=cv2.INTER_LINEAR).astype(np.float32)
    inside = cv2.warpPerspective(np.full(grey.shape[:2], 255, np.uint8), lifted, size, flags=cv2.INTER_NEAREST)
    left = max(0, int(round(first_column - 0.5 * pitch_px)))
    right = min(width, int(round(first_column + (count - 0.5) * pitch_px)))
    band = tall[:, left:right]
    wave = np.exp(-2j * np.pi * (np.arange(left, right) - first_column) / pitch_px)
    repeats = np.abs((band - band.mean(axis=1, keepdims=True)) @ wave) / max(1, right - left)
    repeats[inside[:, left:right].min(axis=1) < 255] = 0.0            # a row partly outside the camera's picture
    span = max(3, int(round(0.1 * pitch_px)) | 1)
    repeats = np.convolve(repeats, np.ones(span) / span, mode="same")
    usual = float(np.median(repeats[most + int(0.2 * followed_to):most + max(1, int(0.8 * followed_to)) + 1]))
    if usual <= 0.0:
        return 0
    gone = np.flatnonzero(repeats[:most][::-1] < STILL_TIPS * usual)   # walking up from where the tips were followed
    return int(gone[0]) if len(gone) else most


# How far either side of the row the upright picture reaches when the ends are looked for, in tip
# spacings: far enough to see a tip the row was not supposed to have.
LOOK_BESIDE_PITCHES = 3.0
LOOK_BESIDE_TIPS = 2


def _shifted(found: TipsFound, by: int) -> TipsFound:
    """The same family of lines, counted from ``by`` tips further along."""
    return TipsFound(count=found.count, line0=found.line0 + by * found.line1, line1=found.line1, rows=found.rows,
                     teeth=found.teeth, misfit_px=found.misfit_px, pitch_px=found.pitch_px, notes=list(found.notes))


def tip_view(image: np.ndarray, count: int, pitch_mm: float, focal_px: float | None = None,
             found: TipsFound | None = None) -> TipView:
    """Find a row of tips in a picture and work out the transform that straightens it.

    ``pitch_mm`` is the distance between neighbouring tips. ``focal_px`` is
    the camera's focal length in pixels of this picture; left out, a lens of
    ordinary angle of view is assumed and the scale along the tips is a few
    percent less sure.

    With a plain card behind the tips every tip's end is seen and the result
    is exact: the ends are put on one row, tip by tip. With something busy
    behind them the ends cannot be seen one by one; the picture is still
    straightened, from the tips' taper, and the notes say it is less sure.
    """
    height, width = image.shape[:2]
    grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    found = found if found is not None else find_tips(image, count)
    notes = list(found.notes)
    if focal_px is None:
        focal_px = default_focal_px(width)
        notes.append(f"The camera's angle of view is not known and was taken to be {DEFAULT_FIELD_OF_VIEW_DEG:.0f} degrees; "
                     "the scale along the tips is good to a few percent. Solving the camera's position gives the real one.")

    # The scale of the straightened picture: as fine as the camera saw the tips where it saw them best.
    px_per_mm = found.pitch_px / pitch_mm
    pitch_px = pitch_mm * px_per_mm
    middle = (count - 1) / 2.0
    out_width = int(round((count - 1 + 2 * SIDE_MARGIN_PITCHES) * pitch_px))
    first_column = SIDE_MARGIN_PITCHES * pitch_px
    centre_column = out_width / 2.0
    columns = first_column + pitch_px * np.arange(count)

    for _ in range(3):
        plane = tip_plane(found, (width, height), pitch_mm, focal_px)
        to_plane = np.linalg.inv(plane)

        def on_plane(x: float, y: float, to_plane: np.ndarray = to_plane) -> np.ndarray:
            point = to_plane @ np.array([x, y, 1.0])
            return point[:2] / point[2]

        top_row, bottom_row = float(found.rows.min()), float(found.rows.max())
        first_mm = float(on_plane(found.column(middle, top_row), top_row)[1])
        seen_mm = float(on_plane(found.column(middle, bottom_row), bottom_row)[1])
        last_mm = seen_mm + 1.2 * (seen_mm - first_mm) + pitch_mm          # far enough down to pass the ends
        rough_height = int(round((last_mm - first_mm) * px_per_mm))
        followed_to = int(round((seen_mm - first_mm) * px_per_mm))

        def upright_from(left_pitches: float, to_plane: np.ndarray = to_plane, first_mm: float = first_mm) -> np.ndarray:
            left_mm = -(middle + left_pitches) * pitch_mm
            return np.array([[px_per_mm, 0.0, -left_mm * px_per_mm],
                             [0.0, px_per_mm, -first_mm * px_per_mm], [0.0, 0.0, 1.0]]) @ to_plane

        # Upright and evenly spaced, from the lines the tips lie on. Looked at wider than the row, to
        # see each tip's end and whether there are tips where the row was not supposed to have any.
        wide_width = int(round((count - 1 + 2 * LOOK_BESIDE_PITCHES) * pitch_px))
        wide = cv2.warpPerspective(grey, upright_from(LOOK_BESIDE_PITCHES), (wide_width, rough_height), flags=cv2.INTER_LINEAR)
        # The tips were followed down to about their ends, so a row part of the way there is surely tip.
        beside = LOOK_BESIDE_TIPS
        ends_wide = _ends_seen(wide, count + 2 * beside, pitch_px, (LOOK_BESIDE_PITCHES - beside) * pitch_px,
                               int(0.6 * followed_to))
        plain_wide = np.isfinite(ends_wide)
        if plain_wide.sum() >= max(4, int(math.ceil(0.7 * count))):
            # The ends that are plain to see say which tips there are. They all end on one line; anything
            # that does not is not a tip.
            places = np.arange(-beside, count + beside)
            slope, intercept = _robust_line(places[plain_wide].astype(float), ends_wide[plain_wide])
            on_line = plain_wide & (np.abs(ends_wide - (slope * places + intercept)) <= 2.0 * ENDS_AGREE_WITHIN_PITCHES * pitch_px)
            if on_line.sum() > count:
                raise TipViewError(f"There are more than {count} tips in the row: {int(on_line.sum())} can be seen. "
                                   "Say how many there are.")
            counts = {shift: int(on_line[beside + shift:beside + shift + count].sum()) for shift in range(-beside, beside + 1)}
            best_shift = max(counts, key=lambda shift: (counts[shift], -abs(shift)))
            if best_shift != 0 and counts[best_shift] > counts[0]:
                found = _shifted(found, best_shift)                # the row starts a tip or two along from where it was put
                continue
        break

    upright = upright_from(SIDE_MARGIN_PITCHES)
    rough = cv2.warpPerspective(grey, upright, (out_width, rough_height), flags=cv2.INTER_LINEAR)

    # Level, from the tips themselves. Geometry alone says which way level is only roughly: it has to
    # be read off a faint change in the tips' spacing.
    ends = _ends_seen(rough, count, pitch_px, first_column, int(0.6 * followed_to))
    plain = np.isfinite(ends)
    ends_seen = False
    sag: list[float] = []
    if plain.sum() >= max(4, int(math.ceil(0.7 * count))):
        slope, intercept = _robust_line(columns[plain], ends[plain])
        apart = float(np.median(np.abs(ends[plain] - (slope * columns[plain] + intercept))))
        ends_seen = apart <= ENDS_AGREE_WITHIN_PITCHES * pitch_px
    if ends_seen:
        # Best of all: the ends can be seen, each one. They are on a line, which is level. What is
        # left is small and gradual, a lens bending a straight line, and is taken out tip by tip.
        end_row = slope * centre_column + intercept
        slide, odd = _sag_of_ends(ends - (slope * columns + intercept), pitch_px)
        if float(np.abs(slide).max()) > MOST_SAG_PITCHES * pitch_px:
            raise TipViewError(f"The tip ends are not on one line: some are {float(np.abs(slide).max()) / px_per_mm:.1f} mm "
                               "from it. Are the tips all the same, and all pushed fully on?")
        if float(np.abs(slide).max()) >= LEAST_SAG_PX:
            sag = [float(value) for value in slide]
        for index in odd:
            lower = (ends[index] - (slope * columns[index] + intercept) - slide[index]) / px_per_mm
            notes.append(f"Tip {index + 1} ends {abs(lower):.2f} mm {'lower' if lower > 0 else 'higher'} than its neighbours. "
                         "A hanging drop, or a tip not pushed fully on?")
        if plain.sum() < count:
            notes.append(f"The ends of {int(plain.sum())} of the {count} tips were plain to see; the line is through those.")
    else:
        # Otherwise the tips' taper says which way is level, less exactly, and the ends are read from
        # all the tips laid over one another.
        slope, meet_row, used, scatter = _level_from_taper(rough, count, pitch_px, first_column, followed_to)
        notes.append("The tip ends could not be seen plainly against what is behind them, so level was worked out "
                     "from the tips' taper and may be a degree out. A plain dark or pale card behind the tips makes it exact.")
        if scatter > 0.08 * pitch_px:
            notes.append(f"The tips disagree about where level is by {scatter / px_per_mm:.1f} mm, more than is usual.")
    level = np.array([[1.0, 0.0, 0.0], [-slope, 1.0, slope * centre_column], [0.0, 0.0, 1.0]])
    matrix = level @ upright
    if not ends_seen:
        levelled = cv2.warpPerspective(grey, matrix, (out_width, rough_height), flags=cv2.INTER_LINEAR)
        end_row, end_notes = _ends_at(levelled, count, pitch_px, first_column, followed_to // 2, meet_row)
        notes += end_notes
    # Up as far as the tips can be seen, which for a large tip is well above where it was followed.
    above = _rows_above(grey, matrix, out_width, count, pitch_px, first_column, followed_to)
    matrix = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, float(above)], [0.0, 0.0, 1.0]]) @ matrix
    end_row += above
    out_height = int(round(end_row + BELOW_ENDS_PITCHES * pitch_px))

    view = TipView(matrix=matrix, width=out_width, height=out_height, count=count, end_row=float(end_row),
                   pitch_px=float(pitch_px), px_per_mm=float(px_per_mm), source_width=width, source_height=height,
                   sag=sag, notes=notes, ends_seen=bool(ends_seen))
    # What was wrong with the picture, for showing: the slope of the end line and the fan of the tips.
    last_column = first_column + (count - 1) * pitch_px
    corners = view.to_picture([[first_column, end_row], [last_column, end_row], [first_column, 0.0], [last_column, 0.0]])
    view.tilt_deg = math.degrees(math.atan2(corners[1][1] - corners[0][1], corners[1][0] - corners[0][0]))
    leans = [math.degrees(math.atan2(corners[i][0] - corners[i + 2][0], corners[i][1] - corners[i + 2][1])) for i in (0, 1)]
    view.fan_deg = float(abs(leans[0] - leans[1]))
    return view


def scaled(view: TipView, width: int, height: int) -> TipView:
    """The same view for a picture of the same scene at another size, such as a camera's larger still."""
    sx, sy = view.source_width / float(width), view.source_height / float(height)
    if abs(sx - sy) > 0.01 * sx:
        raise TipViewError("That picture is a different shape from the one the view was found in")
    # A pixel centre at x in the other picture is at (x + 0.5) * sx - 0.5 in the view's own.
    to_own = np.array([[sx, 0.0, 0.5 * sx - 0.5], [0.0, sy, 0.5 * sy - 0.5], [0.0, 0.0, 1.0]])
    return TipView(matrix=view.matrix @ to_own, width=view.width, height=view.height, count=view.count,
                   end_row=view.end_row, pitch_px=view.pitch_px, px_per_mm=view.px_per_mm, source_width=int(width),
                   source_height=int(height), tilt_deg=view.tilt_deg, fan_deg=view.fan_deg, sag=list(view.sag),
                   notes=list(view.notes), ends_seen=view.ends_seen)


def straighten(image: np.ndarray, view: TipView) -> np.ndarray:
    """The picture with the tips upright, evenly spaced and level."""
    if (image.shape[1], image.shape[0]) != (view.source_width, view.source_height):
        view = scaled(view, image.shape[1], image.shape[0])
    if not view.sag:
        return cv2.warpPerspective(image, view.matrix, (view.width, view.height), flags=cv2.INTER_LINEAR,
                                   borderMode=cv2.BORDER_REPLICATE)
    # With columns to slide, each by its own amount: still one pass, from the picture itself.
    columns, rows = np.meshgrid(np.arange(view.width, dtype=np.float64), np.arange(view.height, dtype=np.float64))
    places = view.to_picture(np.column_stack([columns.ravel(), rows.ravel()]))
    return cv2.remap(image, places[:, 0].reshape(view.height, view.width).astype(np.float32),
                     places[:, 1].reshape(view.height, view.width).astype(np.float32), cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_REPLICATE)


def ends_off_row(image: np.ndarray, view: TipView) -> float | None:
    """How far, in millimetres, the tip ends in a picture are from where a view says they are, typically.

    None when the ends cannot be plainly seen in it. A view found in one
    picture can be tried on another this way: a camera's live picture against
    its larger still, or today's picture against the one the view was found
    in, which shows whether the camera or the head has moved since.
    """
    ends = ends_seen(straighten(image, view), view)
    plain = np.isfinite(ends)
    if plain.sum() < max(4, int(math.ceil(0.7 * view.count))):
        return None
    return float(np.median(np.abs(ends[plain] - view.end_row))) / view.px_per_mm


def ends_seen(straight: np.ndarray, view: TipView) -> np.ndarray:
    """The row each tip is seen to end on in a picture already straightened by a view; NaN where it cannot be seen.

    Each tip is looked for over the last two tip spacings above where the
    view says it ends, where every kind of tip is slim, and its end below
    that. With a plain card behind the tips this reads each end to a
    fraction of a row.
    """
    grey = cv2.cvtColor(straight, cv2.COLOR_BGR2GRAY) if straight.ndim == 3 else straight
    surely = int(view.end_row - 0.5 * view.pitch_px)
    return _ends_seen(grey, view.count, view.pitch_px, view.tip_column(0), surely,
                      from_row=max(1, int(view.end_row - 2.0 * view.pitch_px)))


def marked(straight: np.ndarray, view: TipView) -> np.ndarray:
    """A straightened picture with the row the tips end on and each tip's column marked, for showing."""
    picture = straight.copy() if straight.ndim == 3 else cv2.cvtColor(straight, cv2.COLOR_GRAY2BGR)
    row = int(round(view.end_row))
    cv2.line(picture, (0, row), (picture.shape[1] - 1, row), (0, 255, 0), 1)
    tick = max(3, int(round(0.12 * view.pitch_px)))
    for index in range(view.count):
        column = int(round(view.tip_column(index)))
        cv2.line(picture, (column, 0), (column, tick), (0, 255, 0), 1)
    return picture


def as_jpeg(picture: np.ndarray, quality: int = 90) -> bytes:
    """A picture as JPEG bytes, kept sharp: the straightened picture is looked at closely."""
    done, data = cv2.imencode(".jpg", picture, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    if not done:
        raise TipViewError("The straightened picture could not be made into a JPEG")
    return data.tobytes()
