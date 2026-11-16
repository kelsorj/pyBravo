"""Where the liquid stands in each tip, from a picture before it went in and one after.

A camera looking across the tips is focused on them: the tips are sharp and
what is behind them is blurred. Liquid changes the sharp part of the picture
in two ways, and only inside a tip. A thin bar appears across the bore at the
liquid's surface, and from there down to the tip's end the bore no longer looks
like the empty bore it was. What is behind the tips can change as much as it
likes between the two pictures: it is out of focus, and it is not confined to
a tip.

Every channel of the head draws the same volume, so the surfaces lie on one
line across the row. That line is looked for first, using all the tips at
once, and each tip is then read on its own beside it. A tip with no surface
of its own beside the line is reported as such, and that is the purpose: a
tip that drew short, or drew nothing, stands out from its neighbours. Its own
level, if it has one somewhere else, is not given.

No tip's dimensions are used, so any kind of tip that fits the head can be
read. Heights are in the straightened picture's millimetres (see
:mod:`pybravo.vision.tip_view`). Turning a height into a volume needs levels
measured for that kind of tip; this module does not hold them.

Cameras are assistive. Nothing here permits, starts or resumes a motion.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any

import cv2
import numpy as np

from pybravo.vision import tip_view as tv

logger = logging.getLogger(__name__)


class LiquidError(ValueError):
    """Two pictures that cannot be compared: wrong sizes, nothing in focus, or the tips not where they were."""


# What counts as in focus: detail finer than this share of the tip spacing.
IN_FOCUS_PITCHES = 0.03
# The least fine detail, in grey levels, for the tips to count as in focus at all.
LEAST_IN_FOCUS = 0.15
# Half the width of the strip down each tip's middle in which liquid is looked for.
BORE_PITCHES = 0.1
# A row's mean across a strip is taken over the clear bore, but over no less than this share of the strip:
# a few clear pixels between two walls say too little to be made much of.
LEAST_CLEAR = 0.6
# Half the width of the strip midway between two tips, where there can be no liquid.
GAP_PITCHES = 0.08
# The head never comes back to exactly where it was. Further than this and the pictures are not compared.
MOVED_MOST_PITCHES = 0.2
# The least likeness between a stretch of a tip in the two pictures for it to say where the tip now is.
LEAST_LIKENESS = 0.3
# How many stretches of the tips, and what share of those that could be matched, must agree about how
# far the tips moved. Tips that are somewhere else altogether match here and there and agree on nothing.
LEAST_AGREEING = 4
LEAST_SHARE_AGREEING = 0.25
# This share of the tips must be found near where they were, by their walls.
LEAST_SHARE_OF_TIPS = 0.6
# Half the width, about each tip's middle, that takes in the whole of a wide tip's bore.
WHOLE_TIP_PITCHES = 0.38
# A tip's walls are the strongest detail by the tips: this share of what is there is fainter than they are.
# Detail as strong as a wall halves what a change at the same place counts for.
FAINTER_THAN_A_WALL = 90.0
# Pixels of give when one picture is laid over the other. There is more give up and down: how far up or
# down the tips came back is not measured, and since a tip's walls run that way it costs next to nothing.
SLACK_PX = 1
SLACK_DOWN_PX = 2
# A column of liquid starts at a row when this many millimetres below it have changed and as many above have not.
COLUMN_MM = 1.5
# A tip, or the liquid in it, ends at a row when it is there over this many millimetres above and gone below.
END_MM = 0.4
# The line of ends found in the pictures must run with the line of surfaces to within this, a tip.
ENDS_RUN_WITH_SURFACES_MM = 0.05
# Ends found in the pictures further than this from where the tip view has them are worth a word.
ENDS_AGREE_MM = 0.5
# How plainly what the tips share must stop for that to be their ends.
LEAST_END = 0.7
# A bar is measured against the tip's own quiet rows, but never against less than this share of a wall's
# strength: in a clean picture next to nothing would otherwise count as a bar.
FAINTEST_BAR_OF_WALL = 0.06
# A surface bar counts for no more than this many times the tip's own quiet level.
BAR_MOST = 8.0
# How much a column starting at a row counts beside the bar across it.
COLUMN_WEIGHT = 4.0
# The steepest the surfaces' line may lie across the straightened row, in tip spacings per tip.
STEEPEST_PITCHES = 0.1
# A tip's own surface is looked for this far either side of the line the row shares.
BESIDE_LINE_MM = 0.6
# The least evidence for a tip's own surface beside the line the row shares. A tip is not read anywhere
# else: one bar somewhere along one tip is too easily something behind it. Set where, in drawn scenes
# with a busy background, an empty tip among full ones is never taken for a full one: calling an empty
# tip full is the worse mistake, and a full tip left unread is only asked about.
SEEN_BESIDE_LINE = 6.0
# Tips closer together than this in the straightened picture are too small in it to be read well.
SMALL_PITCH_PX = 45.0
# The surfaces make a line when this share of the tips, and at least this many, have their own on it.
LEAST_SHARE_ON_LINE = 0.4
LEAST_ON_LINE = 3
# A tip stands apart from the others when its surface is this far from their line.
APART_MM = 0.5


@dataclass
class TipLevel:
    """What one tip shows. ``tip`` counts from 1, in the order the tips run across the straightened picture."""

    tip: int
    seen: bool = False
    surface_row: float | None = None
    strength: float = 0.0
    off_line_mm: float | None = None
    end_row: float | None = None
    height_mm: float | None = None
    note: str = ""


@dataclass
class LiquidLevels:
    """The liquid found across a row of tips. Rows and columns are in the straightened "after" picture."""

    view: tv.TipView
    tips: list[TipLevel]
    liquid: bool
    surface: tuple[float, float] | None       # row = start + slope * index, index counting from 0
    ends: tuple[float, float] | None
    height_mm: float | None
    spread_mm: float | None
    moved_right_px: float
    columns: list[float]
    notes: list[str] = field(default_factory=list)
    before: np.ndarray | None = field(default=None, repr=False)
    after: np.ndarray | None = field(default=None, repr=False)
    changed: np.ndarray | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {"liquid": self.liquid, "height_mm": self.height_mm, "spread_mm": self.spread_mm,
                "surface": [float(value) for value in self.surface] if self.surface else None,
                "ends": [float(value) for value in self.ends] if self.ends else None,
                "moved_right_px": float(self.moved_right_px), "columns": [float(column) for column in self.columns],
                "tips": [asdict(tip) for tip in self.tips], "notes": list(self.notes),
                "view": self.view.to_dict()}


def _one_picture(frames: Any, which: str) -> np.ndarray:
    """One picture from one or several taken of the same thing: their mean, which is quieter than any of them."""
    try:
        stack = np.asarray(frames, dtype=np.float32)
    except (ValueError, TypeError) as problem:
        raise LiquidError(f"The {which} pictures are not all the same size") from problem
    if stack.ndim == 3:
        stack = stack[None]
    if stack.ndim != 4 or stack.shape[0] < 1 or stack.shape[3] != 3:
        raise LiquidError(f"The {which} picture must be a colour picture, or several of one size")
    if not np.isfinite(stack).all():
        raise LiquidError(f"The {which} picture holds values that are not numbers")
    return stack.mean(axis=0)


def _grey(picture: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(np.clip(picture, 0, 255).astype(np.float32), cv2.COLOR_BGR2GRAY)


def _in_focus(grey: np.ndarray, pitch_px: float) -> np.ndarray:
    """The picture less its own blur: what is sharp in it."""
    return grey - cv2.GaussianBlur(grey, (0, 0), max(1.0, IN_FOCUS_PITCHES * pitch_px))


def _slid(picture: np.ndarray, right: float, down: float) -> np.ndarray:
    """The picture with everything in it moved right and down by so many pixels."""
    move = np.float32([[1, 0, right], [0, 1, down]])
    return cv2.warpAffine(picture, move, (picture.shape[1], picture.shape[0]), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_REPLICATE)


def _peak(values: np.ndarray, at: int) -> float:
    """Where a peak lies between samples, from the sample at its top and the one each side."""
    if at <= 0 or at >= len(values) - 1:
        return float(at)
    left, top, right = (float(values[at - 1]), float(values[at]), float(values[at + 1]))
    bend = left - 2.0 * top + right
    return float(at) if bend >= 0 else at + float(np.clip(0.5 * (left - right) / bend, -0.5, 0.5))


def _moved(sharp_before: np.ndarray, sharp_after: np.ndarray, view: tv.TipView) -> float:
    """How far to the right the tips are, in the after picture, of where they were, in pixels.

    Each stretch of each tip is matched on its own, by its walls, and they
    vote. A wall is matched as a wall whether it shows light or dark, since
    which it is depends on what is behind it. Something sharp behind the tips
    has not moved and says the tips have not either; so where two groups of
    stretches disagree, the group that says the tips moved is the tips, since
    nothing else can have.

    How far up or down the tips came back is not looked for. A tip's walls
    run that way and cannot say, and the head returns to a height far more
    closely than it does across; a few rows of give cover it.
    """
    height, width = sharp_before.shape
    reach = int(np.ceil(MOVED_MOST_PITCHES * view.pitch_px)) + 1
    half, tall = int(round(0.35 * view.pitch_px)), int(round(view.pitch_px))
    # Walls run down the picture: what changes fastest from one column to the next is mostly wall.
    across = np.float32([[1.0, -2.0, 1.0]])
    walls_before = np.abs(cv2.filter2D(sharp_before, -1, across))
    walls_after = np.abs(cv2.filter2D(sharp_after, -1, across))
    rights, of_tip, in_focus = [], [], 0
    for k in range(view.count):
        centre = int(round(view.tip_column(k)))
        left, right = centre - half, centre + half + 1
        if left - reach < 0 or right + reach > width:
            continue
        for top in range(0, height - tall + 1, tall):
            if float(np.abs(sharp_before[top:top + tall, left:right]).mean()) < LEAST_IN_FOCUS:
                continue
            in_focus += 1
            likeness = cv2.matchTemplate(walls_after[top:top + tall, left - reach:right + reach],
                                         walls_before[top:top + tall, left:right], cv2.TM_CCOEFF_NORMED).ravel()
            column = int(np.argmax(likeness))
            if likeness[column] >= LEAST_LIKENESS and 0 < column < 2 * reach:
                rights.append(_peak(likeness, column) - reach)
                of_tip.append(k)
    if not in_focus:
        raise LiquidError("Nothing by the tips is in focus in the before picture, so the two cannot be compared")
    far = "The tips are not where they were when the before picture was taken"
    least = max(LEAST_AGREEING, LEAST_SHARE_AGREEING * len(rights))
    rights, of_tip = np.array(rights), np.array(of_tip)
    together = np.abs(rights[:, None] - rights[None, :]) <= 0.5 if len(rights) else np.zeros((0, 0), bool)
    sizes = together.sum(axis=1) if len(rights) else np.zeros(0)
    if not len(rights) or sizes.max() < least:
        most = int(sizes.max()) if len(rights) else 0
        raise LiquidError(f"{far}, or these are not the same tips: only {most} of {in_focus} stretches of the "
                          "tips agree about where they are")
    centres = np.array([np.median(rights[group]) for group in together])
    moved = (sizes >= least) & (np.abs(centres) > 0.5)
    pick = int(np.argmax(np.where(moved, sizes, 0))) if moved.any() else int(np.argmax(sizes))
    agreeing = together[pick]
    tips_agreeing = len(set(of_tip[agreeing].tolist()))
    if tips_agreeing < LEAST_SHARE_OF_TIPS * view.count:
        raise LiquidError(f"{far}: only {tips_agreeing} of the {view.count} tips are found near where they were")
    return float(np.median(rights[agreeing]))


def _changed(sharp_before: np.ndarray, sharp_after: np.ndarray, right: float,
             wall: float) -> tuple[np.ndarray, np.ndarray]:
    """What is sharp in the after picture and was not there before, however the two are laid together.

    The tips moved a little between the pictures and what is behind them did
    not, so no one way of laying the before picture over the after one suits
    both. Each point of the after picture is compared with the before picture
    laid every plausible way, and what is left is the least of the
    differences: something new stays, something that only moved goes.

    Returned with it is how much each point counts, between 0 and 1.
    """
    ways = {(float(right), 0.0)}
    for about in (0, int(round(right))):
        for give_x in range(-SLACK_PX, SLACK_PX + 1):
            for give_y in range(-SLACK_DOWN_PX, SLACK_DOWN_PX + 1):
                ways.add((float(about + give_x), float(give_y)))
    least, was_there = None, None
    for way_x, way_y in sorted(ways):
        laid = _slid(sharp_before, way_x, way_y)
        difference = sharp_after - laid
        least = difference if least is None else np.where(np.abs(difference) < np.abs(least), difference, least)
        was_there = np.abs(laid) if was_there is None else np.maximum(was_there, np.abs(laid))
    # Liquid shows as detail where the empty tip had none: a bar across a bore that was clear. Where there
    # was detail already, a tip's wall or print behind it, a change of light or of what the wall is seen
    # against alters it without anything new being there, so a change counts for less the more was there.
    return least, 1.0 / (1.0 + (was_there / max(wall, LEAST_IN_FOCUS)) ** 2)


def _strip(picture: np.ndarray, centre: float, half: int) -> np.ndarray | None:
    low, high = int(round(centre)) - half, int(round(centre)) + half + 1
    return picture[:, low:high] if low >= 0 and high <= picture.shape[1] else None


def _spread(profile: np.ndarray, rows: int) -> np.ndarray:
    return cv2.dilate(profile.reshape(-1, 1).astype(np.float32), np.ones((2 * rows + 1, 1), np.uint8)).ravel()


def _quiet(profile: np.ndarray) -> float:
    """The size of a profile's noise, judged from its quieter rows: liquid may fill most of a tip, never all."""
    return float(np.percentile(profile, 25)) / 0.32


def _either_side(profile: np.ndarray, above_reach: int, below_reach: int,
                 gap: int = 2) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The profile's mean over the rows just above each row, over those just below, and whether both are whole enough."""
    count = len(profile)
    total = np.concatenate([[0.0], np.cumsum(profile, dtype=np.float64)])
    row = np.arange(count)
    below_from, below_to = np.clip(row + gap, 0, count), np.clip(row + gap + below_reach, 0, count)
    above_from, above_to = np.clip(row - gap - above_reach + 1, 0, count), np.clip(row - gap + 1, 0, count)
    below = (total[below_to] - total[below_from]) / np.maximum(below_to - below_from, 1)
    above = (total[above_to] - total[above_from]) / np.maximum(above_to - above_from, 1)
    whole = (below_to - below_from >= max(1, below_reach // 2)) & (above_to - above_from >= max(1, above_reach // 2))
    return above, below, whole


def _stops(profile: np.ndarray, floor: float, view: tv.TipView) -> np.ndarray:
    """How plainly something that runs down a tip stops at each row: there just above it, gone for a stretch below."""
    short = max(3, int(round(END_MM * view.px_per_mm)))
    long = max(4, int(round(COLUMN_MM * view.px_per_mm)))
    above, below, whole = _either_side(profile, short, long, gap=1)
    return np.clip(np.where(whole, np.log((above + floor) / (below + floor)), 0.0), 0.0, 2.0)


def _thin(profile: np.ndarray) -> np.ndarray:
    """How far each row of a profile stands from the rows a little above and a little below it.

    A liquid's surface is a line a row or two thick. A change that runs on
    down a tip for many rows, as a wall seen against something new does, is
    not one, however strong.
    """
    count = len(profile)
    total = np.concatenate([[0.0], np.cumsum(profile, dtype=np.float64)])
    row = np.arange(count)

    def mean(first: np.ndarray, last: np.ndarray) -> np.ndarray:
        low, high = np.clip(first, 0, count), np.clip(last + 1, 0, count)
        return (total[high] - total[low]) / np.maximum(high - low, 1)

    return np.abs(profile - 0.5 * (mean(row - 7, row - 3) + mean(row + 3, row + 7)))


def _across(changed: np.ndarray, counts: np.ndarray, centre: float, half: int) -> tuple[np.ndarray, np.ndarray] | None:
    """Row by row over a strip: the mean change, and the mean size of change, over the places that count.

    Where a tip is narrow its walls stand inside the strip, and they do not
    count. The mean is over what is left, the clear bore, so that a bar across
    a narrow bore is as strong as one across a wide one.
    """
    strip, weight = _strip(changed, centre, half), _strip(counts, centre, half)
    if strip is None:
        return None
    share = np.maximum(weight.sum(axis=1), LEAST_CLEAR * weight.shape[1])
    return (strip * weight).sum(axis=1) / share, (np.abs(strip) * weight).sum(axis=1) / share


def _tip_profiles(changed: np.ndarray, counts: np.ndarray, column: float, view: tv.TipView,
                  wall: float) -> dict[str, np.ndarray] | None:
    """Row by row down one tip: the bar across its bore, and how much the bore has changed, each beyond the gaps beside it."""
    bore = max(2, int(round(BORE_PITCHES * view.pitch_px)))
    gap = max(2, int(round(GAP_PITCHES * view.pitch_px)))
    inside = _across(changed, counts, column, bore)
    if inside is None:
        return None
    bar, much = _thin(inside[0]), inside[1]
    beside_bars, beside_much = [], np.zeros_like(much)
    for side in (-0.5, 0.5):
        between = _across(changed, counts, column + side * view.pitch_px, gap)
        if between is None:
            continue
        beside_bars.append(_thin(between[0]))
        beside_much = beside_much + between[1]
    if not beside_bars:
        return None
    sides = len(beside_bars)
    # A line behind the tips carries on either side of one, so it is in both gaps; what is in one gap
    # only stops behind the tip and is no reason to doubt a bar across it.
    beside_bar = np.minimum.reduce(beside_bars)
    # A line that carries on between the tips is behind them, not in them.
    bar_in_tip = np.clip(bar - _spread(beside_bar, 1), 0.0, None)
    much_in_tip = np.clip(much - beside_much / sides, 0.0, None)
    floor = max(_quiet(much), LEAST_IN_FOCUS)
    reach = max(4, int(round(COLUMN_MM * view.px_per_mm)))
    above, below, whole = _either_side(much_in_tip, reach, reach)
    starts = np.where(whole, np.log((below + floor) / (above + floor)), 0.0)
    # A slim tip's liquid lies within the strip. A wide tip's reaches well beyond it, and its edges, where
    # most of the change is, are only caught by looking across the whole tip. Whichever shows more counts.
    across = _across(changed, counts, column, int(round(WHOLE_TIP_PITCHES * view.pitch_px)))
    if across is not None:
        wide = np.clip(across[1] - beside_much / sides, 0.0, None)
        wide_floor = max(_quiet(across[1]), LEAST_IN_FOCUS)
        above, below, whole = _either_side(wide, reach, reach)
        starts = np.maximum(starts, np.where(whole, np.log((below + wide_floor) / (above + wide_floor)), 0.0))
    bar_times_quiet = bar_in_tip / max(_quiet(bar), FAINTEST_BAR_OF_WALL * wall, LEAST_IN_FOCUS)
    # A surface is a bar. A column starting under it makes it surer, and a column that stops at it (the
    # liquid's lower end, at the tip's) rules it out, but a column with no bar across its top is not a surface.
    bar_counts = np.minimum(bar_times_quiet, BAR_MOST)
    column = COLUMN_WEIGHT * np.clip(starts, -2.0, 2.0)
    surface = bar_counts + np.where(column > 0, column * np.minimum(1.0, bar_counts / (0.5 * BAR_MOST)), column)
    return {"surface": surface, "bar": bar_in_tip, "much": much_in_tip}


def _tip_shows(sharp: np.ndarray, columns: list[float], view: tv.TipView) -> np.ndarray:
    """Tip by tip and row by row, how much is in focus down the tip's middle: its walls, where they close in on its end."""
    bore = max(2, int(round(BORE_PITCHES * view.pitch_px)))
    return np.array([np.abs(_strip(sharp, column, bore)).mean(axis=1) for column in columns])


def _half_way(profile: np.ndarray, row: int, view: tv.TipView) -> float:
    """Where a profile that stops near a row is half way down from what it was to what it becomes.

    Nothing in a picture stops within one row. Where it has wholly gone is
    lower than the end by the picture's own blur; half way down is the end.
    """
    short = max(3, int(round(END_MM * view.px_per_mm)))
    long = max(4, int(round(COLUMN_MM * view.px_per_mm)))
    top = max(0, row - 2 * short)
    at = top + int(np.argmax(profile[top:row + 1]))
    becomes = float(np.mean(profile[row + 2:row + 2 + long])) if row + 2 < len(profile) else 0.0
    half = 0.5 * (float(profile[at]) + becomes)
    while at < len(profile) - 1 and profile[at + 1] >= half:
        at += 1
    if at >= len(profile) - 1:
        return float(at)
    return at + float(np.clip((profile[at] - half) / max(profile[at] - profile[at + 1], 1e-6), 0.0, 1.0))


def _ends_line(shows: list[np.ndarray], view: tv.TipView, steepest: float,
               below: tuple[float, float] | None) -> tuple[float, float] | None:
    """The line the tips' ends lie on: the row tip 0 ends at, and how many rows lower each next tip ends.

    One tip's end is hard to tell from what is behind it. But every tip in the
    row is the same shape and something different is behind each, so laid
    side by side along the right line the tips agree with one another and
    what is behind them does not. The line is the one along which what the
    tips share stops most plainly.
    """
    count, height = shows[0].shape
    index = np.arange(count)
    rows = np.arange(height)
    step = 0.5 / max(1, count - 1)
    best = (LEAST_END, 0.0, 0.0)
    for slope in np.arange(-steepest, steepest + step, step):
        lag = slope * (index - (count - 1) / 2.0)
        shared = np.zeros(height)
        for picture in shows:
            aligned = np.array([np.interp(rows + lag[k], rows, picture[k]) for k in range(count)])
            shared += np.median(aligned, axis=0)
        stops = _stops(shared, max(float(np.percentile(shared, 25)), LEAST_IN_FOCUS), view)
        # Where the rows run off the picture for some tip, there is no telling.
        reach = int(np.ceil(np.abs(lag).max())) + 2
        stops[:reach] = 0.0
        stops[height - reach:] = 0.0
        if below is not None:
            least = below[0] + below[1] * (count - 1) / 2.0
            stops[:max(0, int(np.ceil(least)))] = 0.0
        row = int(np.argmax(stops))
        if stops[row] > best[0]:
            best = (float(stops[row]), _half_way(shared, row, view) - slope * (count - 1) / 2.0, float(slope))
    if best[0] <= LEAST_END:
        return None
    # That line is about right but not sharply placed: what the tips share stops nearly as plainly along a
    # line a few rows out at either end. So each tip's own end is now read beside it, and a line put through
    # those. A tip whose end is lost in what is behind it reads anywhere and is left out by the fit.
    start, slope = best[1], best[2]
    beside = max(3, int(round(BESIDE_LINE_MM * view.px_per_mm)))
    short = max(3, int(round(END_MM * view.px_per_mm)))
    own = np.full(count, np.nan)
    together = sum(shows)
    for k in range(count):
        expected = int(round(start + slope * k))
        low, high = expected - beside - short, expected + beside
        if low < 0 or high + 2 >= height:
            continue
        row = low + int(np.argmax(together[k, low:high + 1]))
        own[k] = _half_way(together[k], min(height - 1, row + short), view)
    read = np.isfinite(own) & (np.abs(own - (start + slope * index)) <= beside + 1)
    if read.sum() >= max(3, count // 2):
        slope, start = tv._robust_line(index[read].astype(float), own[read])
    return float(start), float(slope)


def _shared_line(scores: np.ndarray, steepest: float, within: int = 2) -> tuple[float, float, float]:
    """The straight line across the tips with the most on it: its slope in rows a tip, the row it starts at, and what stands on it.

    Every slope and every starting row is tried. Each tip adds what it shows
    within a few rows of the line, and the scores are capped beforehand, so no
    one tip can carry a line the others do not share.
    """
    count, height = scores.shape
    near = cv2.dilate(np.clip(scores, 0.0, None).astype(np.float32), np.ones((1, 2 * within + 1), np.uint8))
    index = np.arange(count)
    step = 0.5 / max(1, count - 1)
    best = (0.0, 0.0, 0.0)
    starts = np.arange(height, dtype=np.float32)
    for slope in np.arange(-steepest, steepest + step, step):
        rows = np.rint(starts[:, None] + slope * index[None, :]).astype(np.int32)
        inside = ((rows >= 0) & (rows < height)).all(axis=1)
        if not inside.any():
            continue
        totals = near[index[None, :], np.clip(rows, 0, height - 1)].sum(axis=1)
        totals[~inside] = -1.0
        top = int(np.argmax(totals))
        if totals[top] > best[2]:
            best = (float(slope), float(starts[top]), float(totals[top]))
    return best


def _bar_row(bar: np.ndarray, surface: np.ndarray, low: int, high: int, least: float) -> float:
    """The row of a tip's surface between two rows: the strongest bar among the rows with evidence enough."""
    counts = np.where(surface[low:high] >= least, bar[low:high], -1.0)
    row = low + int(np.argmax(counts))
    around = np.arange(max(0, row - 2), min(len(bar), row + 3))
    weight = bar[around] + 1e-6
    return float((around * weight).sum() / weight.sum())


def liquid_levels(before: Any, after: Any, view: tv.TipView) -> LiquidLevels:
    """Read the liquid in a row of tips from pictures taken before it went in and after.

    ``before`` and ``after`` are each one colour picture or several of the
    same scene, from one camera with its exposure held fixed and the head at
    the same place for both: a little to one side is allowed for, higher or
    lower is not. ``view`` is the tip view for that camera and head position
    (:func:`pybravo.vision.tip_view.tip_view`, or one saved from the Vision
    Calibration page). One found with a plain card behind the tips knows where
    the tips end, and heights are measured from there; otherwise the ends are
    looked for in these pictures, less exactly.

    Rows and columns in the result are the straightened after picture's.

    Raises :class:`LiquidError` when the two cannot be compared. Finding no
    liquid is not an error: ``liquid`` is false and no tip is ``seen``.
    """
    first, second = _one_picture(before, "before"), _one_picture(after, "after")
    if first.shape != second.shape:
        raise LiquidError("The before and after pictures are not the same size")
    try:
        if first.shape[:2] != (view.source_height, view.source_width):
            view = tv.scaled(view, first.shape[1], first.shape[0])
    except tv.TipViewError as problem:
        raise LiquidError("The pictures are not the shape of the one the tip view was found in") from problem
    if view.count < 2 or view.pitch_px < 12 or view.px_per_mm <= 0:
        raise LiquidError("The tip view does not describe a row of tips that can be read")
    straight_before, straight_after = tv.straighten(first, view), tv.straighten(second, view)
    sharp_before = _in_focus(_grey(straight_before), view.pitch_px)
    sharp_after = _in_focus(_grey(straight_after), view.pitch_px)
    right = _moved(sharp_before, sharp_after, view)
    across = np.arange(view.width)
    by_the_tips = np.min([np.abs(across - view.tip_column(k)) for k in range(view.count)], axis=0) < 0.35 * view.pitch_px
    wall = float(np.percentile(np.abs(sharp_before[:, by_the_tips[:sharp_before.shape[1]]]), FAINTER_THAN_A_WALL))
    changed, counts = _changed(sharp_before, sharp_after, right, wall)
    height = changed.shape[0]
    per_mm = view.px_per_mm
    columns = [view.tip_column(k) + right for k in range(view.count)]
    tips = [TipLevel(k + 1) for k in range(view.count)]
    found = LiquidLevels(view, tips, False, None, None, None, None, float(right), columns,
                         before=np.clip(straight_before, 0, 255).astype(np.uint8),
                         after=np.clip(straight_after, 0, 255).astype(np.uint8), changed=changed * counts)
    found.notes.append(f"The tips came back {abs(right) / per_mm:.2f} mm to one side of where they were.")
    if view.pitch_px < SMALL_PITCH_PX:
        found.notes.append(f"The tips are small in these pictures, {view.pitch_px:.0f} pixels apart: surfaces may be "
                           "missed. The camera's larger still reads better.")

    profiles = [_tip_profiles(changed, counts, column, view, wall) for column in columns]
    if any(profile is None for profile in profiles):
        raise LiquidError("A tip is too near the picture's edge to be read")
    # Rows at the very top and bottom have no rows above or below to be compared with.
    margin = max(3, int(round(0.2 * per_mm)))
    surface = np.array([profile["surface"] for profile in profiles])
    surface[:, :margin] = 0.0
    surface[:, height - margin:] = 0.0

    index = np.arange(view.count)
    steepest = STEEPEST_PITCHES * view.pitch_px
    slope, start, _ = _shared_line(np.minimum(surface, BAR_MOST + COLUMN_WEIGHT), steepest)
    beside = max(3, int(round(BESIDE_LINE_MM * per_mm)))
    rows, strengths = np.full(view.count, np.nan), np.zeros(view.count)
    for k in range(view.count):
        expected = int(round(start + slope * k))
        low, high = max(margin, expected - beside), min(height - margin, expected + beside + 1)
        if high <= low:
            continue
        strengths[k] = float(surface[k, low:high].max())
        if strengths[k] >= SEEN_BESIDE_LINE:
            rows[k] = _bar_row(profiles[k]["bar"], surface[k], low, high, SEEN_BESIDE_LINE)
    on_line = np.isfinite(rows)
    enough = max(LEAST_ON_LINE, int(np.ceil(LEAST_SHARE_ON_LINE * view.count)))
    found.liquid = bool(on_line.sum() >= min(enough, view.count))

    for k, tip in enumerate(tips):
        tip.strength = float(strengths[k])
    if not found.liquid:
        found.notes.append("No liquid surface was found across the tips.")
        return found

    line_slope, line_start = tv._robust_line(index[on_line].astype(float), rows[on_line]) if on_line.sum() >= 2 \
        else (slope, start)
    found.surface = (float(line_start), float(line_slope))
    for k, tip in enumerate(tips):
        if on_line[k]:
            tip.seen, tip.surface_row = True, float(rows[k])
        else:
            tip.note = "No surface was seen where the other tips have theirs"

    # The tips' ends. A tip view found with the ends plain to see has them on its end row, exactly, so long
    # as the head is where it was then. They are also looked for in these pictures, below the surfaces,
    # which is less exact; and since every tip holds the same, a line of ends that does not run with the
    # line of surfaces is not the ends at all.
    laid_before = _slid(sharp_before, right, 0.0)
    looked = _ends_line([_tip_shows(laid_before, columns, view), _tip_shows(sharp_after, columns, view)], view,
                        steepest, below=(line_start + 1.0 * per_mm, line_slope))
    if looked is not None and abs(looked[1] - line_slope) / per_mm > ENDS_RUN_WITH_SURFACES_MM:
        looked = None
    if view.ends_seen:
        found.ends = (float(view.end_row), 0.0)
        if looked is not None:
            middle = (view.count - 1) / 2.0
            out = (looked[0] + looked[1] * middle - view.end_row) / per_mm
            if abs(out) > ENDS_AGREE_MM:
                found.notes.append(f"The tips' ends look to be {abs(out):.1f} mm {'lower' if out > 0 else 'higher'} in "
                                   "these pictures than the tip view has them. If the head is not where it was when "
                                   "the view was found, the heights are out by as much.")
    elif looked is not None:
        found.ends = looked
        found.notes.append("The tips' ends were found in these pictures, which is good to a few tenths of a "
                           "millimetre. A tip view found with a plain card behind the tips knows them exactly.")
    else:
        found.notes.append("The tips' ends could not be made out in these pictures, so heights are not given. "
                           "A tip view found with a plain card behind the tips knows where they are.")
    if found.ends is not None:
        end_start, end_slope = found.ends

    for k, tip in enumerate(tips):
        if found.ends is not None:
            tip.end_row = float(end_start + end_slope * k)
        if not tip.seen:
            continue
        tip.off_line_mm = float((tip.surface_row - (line_start + line_slope * k)) / per_mm)
        if tip.end_row is not None:
            tip.height_mm = float((tip.end_row - tip.surface_row) / per_mm)
        if abs(tip.off_line_mm) > APART_MM:
            way = "lower" if tip.off_line_mm > 0 else "higher"
            tip.note = f"Stands {abs(tip.off_line_mm):.1f} mm {way} than the others"

    together = [tip for tip in tips if tip.seen and abs(tip.off_line_mm) <= APART_MM]
    apart = [tip.tip for tip in tips if tip.seen and abs(tip.off_line_mm) > APART_MM]
    unseen = [tip.tip for tip in tips if not tip.seen]
    found.spread_mm = float(max(abs(tip.off_line_mm) for tip in together)) if together else None
    heights = [tip.height_mm for tip in together if tip.height_mm is not None]
    if heights:
        found.height_mm = float(np.median(heights))
        found.notes.append(f"Liquid stands {found.height_mm:.1f} mm up {len(together)} of the {view.count} tips, "
                           f"their surfaces within {found.spread_mm:.2f} mm of one line.")
    else:
        found.notes.append(f"A liquid surface shows in {len(together)} of the {view.count} tips, "
                           f"within {found.spread_mm:.2f} mm of one line.")
    if apart:
        found.notes.append(f"Tips {apart} stand apart from the others.")
    if unseen:
        found.notes.append(f"No surface was seen in tips {unseen} where the others have theirs. That is not proof "
                           "they are empty, and not proof they are full.")
    logger.debug("liquid levels: %d of %d tips seen, height %s mm", len(together) + len(apart), view.count,
                 found.height_mm)
    return found


SURFACE_COLOUR = (40, 220, 255)
END_COLOUR = (90, 230, 90)
UNSEEN_COLOUR = (90, 90, 255)


def marked(found: LiquidLevels, width: int = 1500, volumes_ul: list[float | None] | None = None) -> np.ndarray:
    """A picture of the result: the tips before, the tips after with each surface marked, and what changed.

    The marks are drawn either side of each tip and never across its bore, so
    the surface itself stays in view to be checked by eye. With ``volumes_ul``,
    one for each tip from a catalogue of measured levels, each tip is labelled
    with its volume, and with its height where the catalogue has no volume for it.
    """
    if found.after is None or found.before is None or found.changed is None:
        raise LiquidError("This result does not hold its pictures")
    scale = width / found.after.shape[1]

    def sized(picture: np.ndarray) -> np.ndarray:
        return cv2.resize(picture, (width, int(round(picture.shape[0] * scale))), interpolation=cv2.INTER_CUBIC)

    def titled(text: str) -> np.ndarray:
        bar = np.full((34, width, 3), 28, np.uint8)
        cv2.putText(bar, text, (10, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (235, 235, 235), 1, cv2.LINE_AA)
        return bar

    after = sized(found.after)
    reach, clear = 0.36 * found.view.pitch_px * scale, 0.16 * found.view.pitch_px * scale
    for tip, column in zip(found.tips, found.columns, strict=True):
        x = column * scale
        for row, colour, thick in ((tip.surface_row if tip.seen else None, SURFACE_COLOUR, 2),
                                   (tip.end_row, END_COLOUR, 1)):
            if row is None:
                continue
            y = int(round(row * scale))
            for side in (-1, 1):
                cv2.line(after, (int(round(x + side * clear)), y), (int(round(x + side * reach)), y), colour, thick,
                         cv2.LINE_AA)
    # What changed in focus, shown bright on dark: each column of liquid shows as a wedge.
    glow = np.clip(np.abs(found.changed) * 26.0, 0, 255).astype(np.uint8)
    glow = cv2.applyColorMap(sized(glow), cv2.COLORMAP_INFERNO)

    numbers = np.full((52, width, 3), 28, np.uint8)
    for index, (tip, column) in enumerate(zip(found.tips, found.columns, strict=True)):
        x = int(round(column * scale))
        volume = volumes_ul[index] if volumes_ul is not None and index < len(volumes_ul) else None
        if tip.seen:
            if volume is not None:
                text = f"{volume:.1f}"
            elif tip.height_mm is not None:
                text = f"{tip.height_mm:.1f}" + ("mm" if volumes_ul is not None else "")
            else:
                text = "seen"
            colour = SURFACE_COLOUR
        else:
            text, colour = "?", UNSEEN_COLOUR
        size = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)[0][0]
        cv2.putText(numbers, text, (x - size // 2, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, colour, 1, cv2.LINE_AA)
        size = cv2.getTextSize(str(tip.tip), cv2.FONT_HERSHEY_SIMPLEX, 0.42, 1)[0][0]
        cv2.putText(numbers, str(tip.tip), (x - size // 2, 42), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (170, 170, 170), 1,
                    cv2.LINE_AA)
    measure = ("Microlitres in each tip, from the measured levels (mm where they do not reach)" if volumes_ul is not None
               else "Millimetres of liquid above each tip's end")
    seen = sum(tip.seen for tip in found.tips)
    summary = (f"After: a surface seen in {seen} of {len(found.tips)} tips"
               + (f", {found.height_mm:.1f} mm above the tip ends" if found.height_mm is not None else "")
               + ". Yellow = surface, green = tip end") if found.liquid else "After: no liquid surface found"
    return np.vstack([titled("Before: the tips empty"), sized(found.before),
                      titled(summary), after,
                      titled(f"{measure}; tip number beneath; ? = no surface seen"),
                      numbers,
                      titled("What changed in focus between the two: each column of liquid shows as a wedge"), glow])
