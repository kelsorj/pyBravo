"""Printed cards that tell a camera which deck position it is looking at.

A card is the size of a plate footprint, so a plate pad locates it the way it
locates a plate. On it:

- one large square marker whose number is the deck position (1 to 9);
- six small markers, each numbered ``position * 10 + index``, spread over the
  card so its place and tilt can be found from any one of them and found well
  from several;
- a ringed target at the A1 well of the plate format the card is printed for,
  for lining a tip up by eye or by camera, and another at the opposite corner
  well. (A taught location is the A1 position of a 96-well plate for every
  head, so it is the 96-well card whose ring lies under a taught location.)
- the position number in plain figures, and a scale bar to check the print.

A camera has to look down at a flat card by twenty degrees or more to read
it. For a camera lower than that there is a second print: a marker that folds
into a little tent and stands on the card, saying which position it is.

This module is the one description of that layout. The PDF generator
(``scripts/make_deck_cards.py``) draws from it and anything that reads a card
back must use the same numbers, so they live here and nowhere else.

Coordinates are millimetres on the card: x along the long edge, y along the
short edge, from the corner nearest A1. On the deck that corner goes to the
back left, so card x runs the same way as machine X and card y the same way
as machine Y.
"""

from __future__ import annotations

from typing import Any

# The plate footprint the cards are cut to.
CARD_WIDTH_MM = 127.76
CARD_HEIGHT_MM = 85.48

# Where the centre of well A1 is from the card's A1 corner, by plate format.
A1_OFFSETS_MM = {"96": (14.38, 11.24), "384": (12.13, 8.99), "1536": (11.005, 7.865)}
# The well in the opposite corner, which mirrors A1 across the card's centre.
FAR_WELL_NAMES = {"96": "H12", "384": "P24", "1536": "AF48"}
PLATE_FORMATS = tuple(A1_OFFSETS_MM)

# The marker family. Each marker is 4 x 4 data cells inside a one-cell black
# border, so six cells across; a white margin of one cell must surround it.
DICTIONARY = "DICT_4X4_100"
MARKER_CELLS = 6
POSITION_MARKER_MM = 36.0
SMALL_MARKER_MM = 14.0
SMALL_MARKERS = 6

# Rings drawn round each target, by diameter, and the space kept clear of
# everything else round its centre.
TARGET_RING_DIAMETERS_MM = (2.0, 5.0, 9.0)
TARGET_CLEAR_RADIUS_MM = 5.5

# A folded marker that stands up on a card, for a camera too low to read a
# card lying flat. Its two faces are numbered position * 10 + 6 and + 7.
STANDING_FRONT = 6
STANDING_BACK = 7
STANDING_MARKER_MM = 30.0
STANDING_WIDTH_MM = 100.0
STANDING_FACE_MM = 42.0
STANDING_TAB_MM = 28.0

POSITIONS = tuple(range(1, 10))


def position_marker_id(position: int) -> int:
    """The number on a card's large marker: the deck position itself."""
    _check_position(position)
    return position


def small_marker_id(position: int, index: int) -> int:
    """The number on one of a card's small markers: ``position * 10 + index``."""
    _check_position(position)
    if not 0 <= index < SMALL_MARKERS:
        raise ValueError(f"A card has small markers 0 to {SMALL_MARKERS - 1}")
    return position * 10 + index


def standing_marker_ids(position: int) -> tuple[int, int]:
    """The numbers on the two faces of a position's standing marker: front, then back."""
    _check_position(position)
    return position * 10 + STANDING_FRONT, position * 10 + STANDING_BACK


def decode_marker_id(marker_id: int) -> tuple[int, str] | None:
    """Which deck position a marker belongs to and which marker it is.

    Returns ``(position, role)`` where role is ``"position"``, ``"small-<index>"``,
    ``"standing-front"`` or ``"standing-back"``, or None for a number nothing
    printed here carries, so a stray marker in view is ignored.

    The standing markers say which position is which and no more. They are
    folded paper: where exactly they stand is not known well enough to
    measure anything from them.
    """
    if marker_id in POSITIONS:
        return marker_id, "position"
    position, index = divmod(int(marker_id), 10)
    if position not in POSITIONS:
        return None
    if 0 <= index < SMALL_MARKERS:
        return position, f"small-{index}"
    if index == STANDING_FRONT:
        return position, "standing-front"
    if index == STANDING_BACK:
        return position, "standing-back"
    return None


def _check_position(position: int) -> None:
    if position not in POSITIONS:
        raise ValueError(f"Deck positions are 1 to 9, not {position!r}")


def card_layout(position: int, plate_format: str = "384") -> dict[str, Any]:
    """Everything on the card for one deck position, with its place in card millimetres.

    ``markers`` have ``id``, ``role``, the top-left corner ``x_mm`` / ``y_mm`` and
    ``size_mm``. ``targets`` have ``name`` and the centre ``x_mm`` / ``y_mm``.
    """
    _check_position(position)
    if plate_format not in A1_OFFSETS_MM:
        raise ValueError(f"Plate format must be one of {', '.join(PLATE_FORMATS)}")
    width, height, small = CARD_WIDTH_MM, CARD_HEIGHT_MM, SMALL_MARKER_MM
    ax, ay = A1_OFFSETS_MM[plate_format]
    big = POSITION_MARKER_MM
    markers = [{
        "id": position_marker_id(position), "role": "position",
        "x_mm": (width - big) / 2, "y_mm": (height - big) / 2, "size_mm": big,
    }]
    # Two small markers flank each target, so the card's scale is known right
    # where a tip is lined up; two more sit in the remaining corners for spread.
    places = [
        (24.0, 5.0),                                     # 0: beside A1
        (5.0, 22.0),                                     # 1: below A1
        (width - 5.0 - small, 5.0),                      # 2: back right corner
        (5.0, height - 5.0 - small),                     # 3: front left corner
        (width - 24.0 - small, height - 5.0 - small),    # 4: beside the far well
        (width - 5.0 - small, height - 22.0 - small),    # 5: above the far well
    ]
    for index, (x, y) in enumerate(places):
        markers.append({"id": small_marker_id(position, index), "role": f"small-{index}",
                        "x_mm": x, "y_mm": y, "size_mm": small})
    return {
        "position": position, "plate_format": plate_format,
        "width_mm": width, "height_mm": height, "dictionary": DICTIONARY,
        "markers": markers,
        "targets": [
            {"name": "A1", "x_mm": ax, "y_mm": ay},
            {"name": FAR_WELL_NAMES[plate_format], "x_mm": width - ax, "y_mm": height - ay},
        ],
        "numeral": {"text": str(position), "x_mm": 7.0, "baseline_y_mm": 62.0, "height_mm": 22.0},
        "scale_bar": {"x_mm": 26.0, "y_mm": 75.0, "length_mm": 50.0},
    }


def marker_corners_mm(marker: dict[str, Any]) -> list[tuple[float, float]]:
    """A marker's four corners on the card, in the order a detector reports them.

    Top left, top right, bottom right, bottom left, as the marker is printed.
    """
    x, y, size = float(marker["x_mm"]), float(marker["y_mm"]), float(marker["size_mm"])
    return [(x, y), (x + size, y), (x + size, y + size), (x, y + size)]


def marker_cells(marker_id: int) -> list[list[int]]:
    """A marker's pattern as rows of cells, 1 for black, including its black border."""
    import cv2

    dictionary = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, DICTIONARY))
    image = cv2.aruco.generateImageMarker(dictionary, int(marker_id), MARKER_CELLS, borderBits=1)
    return [[1 if value < 128 else 0 for value in row] for row in image.tolist()]
