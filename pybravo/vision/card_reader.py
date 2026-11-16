"""Reading the printed deck cards in a picture, and placing a camera from them.

A card (``deck_cards.py``) sits on a deck position the way a plate does, so
once its markers are found in a picture every marker corner is a point whose
place on the instrument is known. Enough of them place the camera with no
clicking.

The caller says where each card's A1 corner is in machine millimetres; this
module knows nothing about teachpoints. A card that does not line up with the
others is left out and reported, with a guess at why (turned round, or sitting
on another position), rather than being allowed to bend the result.

Standing markers are read and reported, and never measured from: they are
folded paper, and where exactly one stands is not known.
"""

from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np

from pybravo.vision import deck_cards
from pybravo.vision.pose import CameraModel, PoseError, PoseSolution, rotation_from_vector, solve_camera

# Fewer markers than this cannot place a camera worth keeping.
MIN_MARKERS = 3
# A card whose markers are this far from where the others say they should be,
# on average, is not where the software thinks it is.
OUT_OF_LINE_PX = 8.0
# When cards disagree badly, a camera placed from one card is asked where it
# would put the others. One card says roughly, not exactly, where the rest of
# the deck is, so agreement is judged loosely here and strictly afterwards.
AGREE_PX = 40.0
# A fit that could be this far out somewhere on the deck, for all its points
# can tell, is reported as loose. Checked on the deck and this far above it.
LOOSE_PX = 3.0
PROBE_HEIGHT_MM = 60.0
# A picture is also read enlarged, which finds markers a few pixels across
# that the detector otherwise passes over: twice the size, and for a small
# picture three times as well. Measured on real pictures, this reads more than
# any change to the detector's own settings, and reads nothing that is not there.
ENLARGE_TWICE_BELOW_PX = 2000
ENLARGE_THRICE_BELOW_PX = 1000
# A camera's larger still is used beside its live picture only if the markers
# read in both are in the same place in both, to within this, once the still
# is brought to the live picture's size.
SAME_VIEW_PX = 3.0
_MARKER_NAMES = {"position": "position marker"}


def _detect(grey: np.ndarray) -> dict[int, np.ndarray]:
    """Marker corners by marker number. A number seen twice is ambiguous and is dropped."""
    dictionary = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, deck_cards.DICTIONARY))
    parameters = cv2.aruco.DetectorParameters()
    parameters.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    corners, ids, _ = cv2.aruco.ArucoDetector(dictionary, parameters).detectMarkers(grey)
    found: dict[int, np.ndarray] = {}
    repeated: set[int] = set()
    for marker_id, quad in zip([] if ids is None else ids.ravel().tolist(), corners, strict=False):
        if deck_cards.decode_marker_id(int(marker_id)) is None:
            continue
        if marker_id in found:
            repeated.add(int(marker_id))
        found[int(marker_id)] = np.asarray(quad, dtype=float).reshape(4, 2)
    for marker_id in repeated:
        del found[marker_id]
    return found


def _detect_at_scales(grey: np.ndarray) -> dict[int, np.ndarray]:
    found = _detect(grey)
    longest = max(grey.shape)
    factors = (2, 3) if longest < ENLARGE_THRICE_BELOW_PX else (2,) if longest < ENLARGE_TWICE_BELOW_PX else ()
    for factor in factors:
        enlarged = cv2.resize(grey, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
        for marker_id, quad in _detect(enlarged).items():
            # Pixel centres: a point at x in the picture is at factor * x + (factor - 1) / 2 in the enlarged one.
            found.setdefault(marker_id, (quad - (factor - 1) / 2.0) / factor)
    return found


def read_markers(image: np.ndarray) -> dict[str, Any]:
    """Every card marker in a picture: its number, what it is, and its four corners in pixels.

    Corners are in the order the marker is printed: top left, top right,
    bottom right, bottom left. A camera with a flip setting on sends a mirror
    image, in which no marker can be read; the picture is then read flipped
    and the corners given where they are in the picture as sent.
    """
    grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    found, mirrored = _detect_at_scales(grey), False
    # A few markers read the same in a mirror, so finding some is not proof the
    # picture is the right way round. Read it both ways and believe the fuller one.
    flipped = _detect_at_scales(cv2.flip(grey, 1))
    if len(flipped) > len(found):
        width = grey.shape[1]
        found = {marker_id: np.column_stack([width - 1 - quad[:, 0], quad[:, 1]])
                 for marker_id, quad in flipped.items()}
        mirrored = True
    markers = []
    for marker_id in sorted(found):
        position, role = deck_cards.decode_marker_id(marker_id)
        markers.append({"id": marker_id, "position": position, "role": role,
                        "corners": [[float(x), float(y)] for x, y in found[marker_id]]})
    return {"markers": markers, "mirrored": mirrored}


def add_larger_picture(markers: list[dict[str, Any]], size: tuple[int, int], larger: list[dict[str, Any]],
                       larger_size: tuple[int, int]) -> tuple[list[dict[str, Any]], str]:
    """Add what was read in a larger picture of the same view to what was read in the picture itself.

    A camera's still can be several times the size of its live picture, and
    markers too small to read in one are read in the other. The answer is in
    the smaller picture's pixels, since that is the picture a camera's
    position is used with. Sizes are ``(width, height)``.

    The larger picture is believed only if it shows the same view: the same
    shape, and the markers read in both in the same place in both. A camera
    that crops its still, or that moved between the two, fails that, and the
    larger picture is then left out. So is one with no marker in common, since
    nothing then says the views agree. Returns the markers and a sentence
    about what was done.
    """
    width, height = size
    larger_width, larger_height = larger_size
    scale = width / larger_width
    if not larger or scale >= 1.0:
        return markers, ""
    if abs(height / larger_height - scale) > 0.01 * scale:
        return markers, "The camera's larger picture is a different shape from its live picture, so it was not used."

    def brought_down(marker: dict[str, Any]) -> dict[str, Any]:
        # Pixel centres again: x in the larger picture is at (x + 0.5) * scale - 0.5 in the smaller.
        return {**marker, "corners": [[(x + 0.5) * scale - 0.5, (y + 0.5) * scale - 0.5] for x, y in marker["corners"]]}

    seen = {marker["id"]: marker for marker in markers}
    scaled = {marker["id"]: brought_down(marker) for marker in larger}
    shared = sorted(set(seen) & set(scaled))
    if not shared:
        return markers, ("No marker was read in both the camera's live picture and its larger picture, so nothing "
                         "says they show the same view, and the larger one was not used.")
    apart = [math.dist(a, b) for marker_id in shared
             for a, b in zip(seen[marker_id]["corners"], scaled[marker_id]["corners"], strict=True)]
    if float(np.median(apart)) > SAME_VIEW_PX:
        return markers, ("The camera's larger picture does not show the same view as its live picture, so it was "
                         "not used. Something may have moved between the two.")
    merged = {**seen, **scaled}                 # the larger picture's reading is the finer one
    gained = len(merged) - len(seen)
    note = (f"A larger picture ({larger_width} × {larger_height}) was read as well and gave "
            f"{gained} more marker{'s' if gained != 1 else ''}.")
    return [merged[marker_id] for marker_id in sorted(merged)], note


def _is_flat(marker: dict[str, Any]) -> bool:
    return not str(marker["role"]).startswith("standing")


def marker_points(marker: dict[str, Any], origin: Any, turned: bool = False) -> list[dict[str, Any]]:
    """The four corners of one flat marker as known points, for a card whose A1 corner is at ``origin``.

    ``turned`` places the card half a turn round, as it lies when its black
    corner is put at the front right instead of the back left.
    """
    position = int(marker["position"])
    layout = deck_cards.card_layout(position)
    printed = next(item for item in layout["markers"] if item["id"] == marker["id"])
    ox, oy, oz = (float(value) for value in origin)
    name = _MARKER_NAMES.get(printed["role"], printed["role"].replace("small-", "small marker "))
    points = []
    for index, ((x, y), pixel) in enumerate(zip(deck_cards.marker_corners_mm(printed), marker["corners"], strict=True)):
        if turned:
            x, y = layout["width_mm"] - x, layout["height_mm"] - y
        points.append({"label": f"Card {position}, {name}, corner {index + 1}",
                       "world": [ox + x, oy + y, oz], "pixel": [float(pixel[0]), float(pixel[1])],
                       "card": position, "marker": int(marker["id"])})
    return points


def _rms(model: CameraModel, points: list[dict[str, Any]]) -> float:
    if not points:
        return math.inf
    errors = np.linalg.norm(model.project([point["world"] for point in points])
                            - np.asarray([point["pixel"] for point in points]), axis=1)
    return float(math.sqrt(float(np.nanmean(errors ** 2)))) if np.isfinite(errors).all() else math.inf


def _solve(points: list[dict[str, Any]], width: int, height: int, focal_hint_px: float | None) -> PoseSolution:
    return solve_camera([point["world"] for point in points], [point["pixel"] for point in points],
                        width, height, focal_hint_px)


def _by(points: list[dict[str, Any]], key: str) -> dict[int, list[dict[str, Any]]]:
    groups: dict[int, list[dict[str, Any]]] = {}
    for point in points:
        groups.setdefault(point[key], []).append(point)
    return groups


def _why_out_of_line(model: CameraModel, position: int, markers: list[dict[str, Any]],
                     origins: dict[int, Any]) -> str:
    """The likeliest reason a card does not line up, tested against the camera the other cards gave."""
    def fit(origin: Any, turned: bool) -> float:
        return _rms(model, [point for marker in markers for point in marker_points(marker, origin, turned)])

    if fit(origins[position], True) <= OUT_OF_LINE_PX:
        return "it is turned round. The black corner goes to the back left."
    for other in sorted(origins):
        if other == position:
            continue
        for turned in (False, True):
            if fit(origins[other], turned) <= OUT_OF_LINE_PX:
                return f"it is on position {other}." + (" It is also turned round." if turned else "")
    return "it does not line up with the others. Check that it is seated flat in its position."


def _agreeing_cards(card_points: dict[int, list[dict[str, Any]]], width: int, height: int,
                    focal_hint_px: float | None) -> set[int] | None:
    """The largest set of cards that agree about where the camera is.

    The camera is placed from one card at a time, and each such camera is
    asked where it would put the other cards. Cards on the wrong position
    agree with nobody. None when no two cards agree.
    """
    best: tuple[tuple[int, float], set[int]] | None = None
    for seed in sorted(card_points, key=lambda card: -len(card_points[card])):
        if len(card_points[seed]) < 8:           # one marker cannot say where the rest of the deck is
            continue
        try:
            model = _solve(card_points[seed], width, height, focal_hint_px).model
        except PoseError:
            continue
        errors = {card: _rms(model, group) for card, group in card_points.items()}
        agree = {card for card, error in errors.items() if error <= AGREE_PX}
        if seed not in agree:
            continue
        score = (len(agree), -sum(errors[card] for card in agree))
        if best is None or score > best[0]:
            best = (score, agree)
        if len(agree) > len(card_points) / 2:
            break
    return best[1] if best is not None and len(best[1]) >= 2 else None


def could_be_out_px(model: CameraModel, points: list[dict[str, Any]], probes: Any,
                    focal_fixed: bool = False) -> float:
    """How far the fit could put a place on the instrument from where it really is in the picture.

    A fit can agree with its own points to a fraction of a pixel and still be
    loose elsewhere: three markers in a row say little about the far side of
    the deck. This asks how much the camera could move without the points
    noticing, and what that does at ``probes`` (machine millimetres). The
    answer is one standard deviation in pixels at the worst probe, taking the
    points to be good to one pixel or to the fit's own error if that is larger.
    One pixel, not less: a corner on a small or blurred marker is never found
    better than that, and the lens is not modelled.
    """
    world = np.asarray([point["world"] for point in points], dtype=float)
    pixels = np.asarray([point["pixel"] for point in points], dtype=float)
    probes = np.asarray(probes, dtype=float).reshape(-1, 3)
    count = 6 if focal_fixed else 7
    steps = np.array([1e-5, 1e-5, 1e-5, 1e-2, 1e-2, 1e-2, 1e-5])[:count]

    def project(delta: np.ndarray, target: np.ndarray) -> np.ndarray:
        focal = model.focal_px * (math.exp(delta[6]) if count == 7 else 1.0)
        moved = CameraModel(model.width, model.height, focal, rotation_from_vector(delta[:3]) @ model.rotation,
                            model.translation + delta[3:6])
        return moved.project(target).ravel()

    def jacobian(target: np.ndarray) -> np.ndarray:
        columns = []
        for index in range(count):
            delta = np.zeros(7)
            delta[index] = steps[index]
            columns.append((project(delta, target) - project(-delta, target)) / (2 * steps[index]))
        return np.column_stack(columns)

    at_points = jacobian(world)
    residual = project(np.zeros(7), world) - pixels.ravel()
    if not (np.isfinite(at_points).all() and np.isfinite(residual).all()):
        return math.inf
    variance = max(float(residual @ residual) / max(residual.size - count, 1), 1.0)
    scale = np.linalg.norm(at_points, axis=0)
    if (scale < 1e-12).any():
        return math.inf
    try:
        covariance = variance * np.linalg.inv((at_points / scale).T @ (at_points / scale)) / np.outer(scale, scale)
    except np.linalg.LinAlgError:
        return math.inf
    at_probes = jacobian(probes)
    spread = np.einsum("ij,jk,ik->i", at_probes, covariance, at_probes).reshape(-1, 2).sum(axis=1)
    return float(math.sqrt(max(float(np.nanmax(spread)), 0.0))) if np.isfinite(spread).any() else math.inf


def solve_from_cards(markers: list[dict[str, Any]], origins: dict[int, Any], width: int, height: int,
                     focal_hint_px: float | None = None) -> dict[str, Any]:
    """Place a camera from the cards read in its picture.

    ``origins`` gives, per deck position, where the A1 corner of a card
    seated there is: machine millimetres, Z up, at the card's printed face.
    Returns the cards read, the points used, the fit (None if there is none),
    how far the fit could be out away from the cards, and plain messages about
    anything left out.
    """
    origins = {int(position): [float(value) for value in origin] for position, origin in origins.items()}
    flat = [marker for marker in markers if _is_flat(marker)]
    standing = sorted({int(marker["position"]) for marker in markers if not _is_flat(marker)})
    by_card: dict[int, list[dict[str, Any]]] = {}
    for marker in flat:
        by_card.setdefault(int(marker["position"]), []).append(marker)
    untaught = sorted(position for position in by_card if position not in origins)
    usable = {position: found for position, found in by_card.items() if position in origins}
    card_points = {position: [point for marker in found for point in marker_points(marker, origins[position])]
                   for position, found in usable.items()}
    points = [point for group in card_points.values() for point in group]

    messages: list[str] = []
    left_out: dict[int, str] = {}
    solution: PoseSolution | None = None
    problem = ""
    if not flat:
        problem = "No card was read in the picture."
    elif sum(len(found) for found in usable.values()) < MIN_MARKERS:
        problem = (f"Too few markers were read to place the camera: at least {MIN_MARKERS} are needed, "
                   "and more cards spread over the deck give a steadier result.")
    else:
        try:
            try:
                solution = _solve(points, width, height, focal_hint_px)
            except PoseError:
                solution = None
            if solution is None or solution.rms_px > OUT_OF_LINE_PX:
                # Something is badly out. Find the cards that agree with each other and start from those.
                agree = _agreeing_cards(card_points, width, height, focal_hint_px)
                if agree is None:
                    raise PoseError("The cards read do not agree about where the camera is. Check that each "
                                    "card is on its own position with its black corner at the back left.")
                left_out = {card: "" for card in card_points if card not in agree}
                points = [point for point in points if point["card"] in agree]
                solution = _solve(points, width, height, focal_hint_px)
            # Leave out, one at a time, any card that still stands apart from the rest.
            while len(_by(points, "card")) > 1:
                errors = {card: _rms(solution.model, group) for card, group in _by(points, "card").items()}
                worst = max(errors, key=errors.get)
                typical = float(np.median(list(errors.values())))
                if errors[worst] <= max(OUT_OF_LINE_PX, 3.0 * typical):
                    break
                remaining = [point for point in points if point["card"] != worst]
                if len(_by(remaining, "marker")) < MIN_MARKERS:
                    break
                points, left_out[worst] = remaining, ""
                solution = _solve(points, width, height, focal_hint_px)
            # Then any single marker that does: a corner found on something else.
            errors = {marker: _rms(solution.model, group) for marker, group in _by(points, "marker").items()}
            typical = float(np.median(list(errors.values())))
            stray = {marker for marker, error in errors.items() if error > max(OUT_OF_LINE_PX, 4.0 * typical)}
            if stray and len(errors) - len(stray) >= MIN_MARKERS:
                points = [point for point in points if point["marker"] not in stray]
                solution = _solve(points, width, height, focal_hint_px)
                messages.append("{} did not line up with the rest and {} left out.".format(
                    "One marker" if len(stray) == 1 else f"{len(stray)} markers", "was" if len(stray) == 1 else "were"))
        except PoseError as exc:
            solution, problem = None, str(exc)

    steadiness: dict[str, float] | None = None
    if solution is not None:
        for card in sorted(left_out):
            left_out[card] = _why_out_of_line(solution.model, card, usable[card], origins)
            messages.append(f"Card {card} is left out: {left_out[card]}")
        errors = np.linalg.norm(solution.model.project([point["world"] for point in points])
                                - np.asarray([point["pixel"] for point in points]), axis=1)
        for point, error in zip(points, errors, strict=True):
            point["error_px"] = round(float(error), 2)
        used = _by(points, "card")
        # Asked at two opposite corners of every taught position: the whole deck, not just where cards are.
        across = np.array([deck_cards.CARD_WIDTH_MM, deck_cards.CARD_HEIGHT_MM, 0.0])
        probes = np.array([np.asarray(origin) + offset for origin in origins.values() for offset in (0.0, across)])
        fixed = focal_hint_px is not None
        steadiness = {
            "deck_px": could_be_out_px(solution.model, points, probes, fixed),
            "above_px": could_be_out_px(solution.model, points, probes + [0.0, 0.0, PROBE_HEIGHT_MM], fixed),
            "above_mm": PROBE_HEIGHT_MM,
        }
        if steadiness["deck_px"] > LOOSE_PX:
            messages.append(
                "These cards do not pin the camera down well: somewhere on the deck it could be about {} pixels "
                "out. Cards on more positions, spread over the deck, steady it.".format(_pixels(steadiness["deck_px"])))
        elif steadiness["above_px"] > LOOSE_PX:
            messages.append(
                "On the deck this is steady, but {:.0f} mm above it the fit could be about {} pixels out. Raise a "
                "card to a known height, or add a point on the head.".format(PROBE_HEIGHT_MM, _pixels(steadiness["above_px"])))
        if len(used) == 1:
            messages.append("Only one card was used. Cards on positions far apart, such as the corners of the "
                            "deck, give a steadier result.")
    else:
        points = []
    for position in untaught:
        messages.append(f"Position {position} has no taught location, so its card cannot be used.")
    if standing:
        messages.append("Standing markers seen for position{} {}. They say which position is which and are not "
                        "used to place the camera.".format("s" if len(standing) != 1 else "",
                                                           ", ".join(str(position) for position in standing)))

    used = _by(points, "card")
    cards = []
    for position in sorted(by_card):
        group = used.get(position, [])
        cards.append({
            "position": position, "markers_read": len(by_card[position]),
            "markers_used": len(_by(group, "marker")), "used": bool(group),
            "error_px": round(_rms(solution.model, group), 2) if solution is not None and group else None,
            "note": left_out.get(position) or ("no taught location" if position in untaught else ""),
        })
    return {"cards": cards, "standing": standing, "points": points, "solution": solution,
            "steadiness": steadiness, "problem": problem, "messages": messages}


def _pixels(value: float) -> str:
    return "many" if not math.isfinite(value) or value > 500 else f"{value:.0f}"
