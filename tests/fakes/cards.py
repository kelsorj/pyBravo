"""Deck position cards drawn into a rendered picture, for tests.

A card is drawn from the same layout the printed PDF is drawn from, then laid
into the picture where a camera would see it on the deck. Only the markers and
the paper are drawn: they are all a reader uses.
"""

from __future__ import annotations

import cv2
import numpy as np

from pybravo.vision import deck_cards
from pybravo.vision.pose import CameraModel

PAPER = 236
INK = 22
_MASTER_DOTS_PER_MM = 12.0


def _draw_marker(image: np.ndarray, x: float, y: float, size: float, marker_id: int, dots: float) -> None:
    cells = deck_cards.marker_cells(marker_id)
    cell = size / len(cells)
    for row, values in enumerate(cells):
        for col, black in enumerate(values):
            if black:
                x0, y0 = round((x + col * cell) * dots), round((y + row * cell) * dots)
                x1, y1 = round((x + (col + 1) * cell) * dots), round((y + (row + 1) * cell) * dots)
                image[y0:y1, x0:x1] = INK


def card_image(position: int) -> np.ndarray:
    """A card's markers on white paper, in grey levels, at twelve dots to the millimetre."""
    layout = deck_cards.card_layout(position)
    dots = _MASTER_DOTS_PER_MM
    image = np.full((round(layout["height_mm"] * dots), round(layout["width_mm"] * dots)), PAPER, np.uint8)
    for marker in layout["markers"]:
        _draw_marker(image, marker["x_mm"], marker["y_mm"], marker["size_mm"], marker["id"], dots)
    return image


def standing_face_image(marker_id: int) -> np.ndarray:
    """One face of a standing marker: the marker centred on white paper."""
    dots = _MASTER_DOTS_PER_MM
    width, face, size = deck_cards.STANDING_WIDTH_MM, deck_cards.STANDING_FACE_MM, deck_cards.STANDING_MARKER_MM
    image = np.full((round(face * dots), round(width * dots)), PAPER, np.uint8)
    _draw_marker(image, 12.0, (face - size) / 2, size, marker_id, dots)
    return image


def _lay(picture: np.ndarray, camera: CameraModel, paper: np.ndarray, corners_mm) -> np.ndarray:
    """Draw a flat sheet into a picture. ``corners_mm`` are its corners in machine millimetres, in the
    order top left, top right, bottom right, bottom left as the sheet is printed."""
    pixels = camera.project(np.asarray(corners_mm, dtype=float))
    if not np.isfinite(pixels).all():
        return picture
    # Shrink the sheet to about twice the size it will have in the picture, so its cells do not alias.
    across = max(np.linalg.norm(pixels[1] - pixels[0]), np.linalg.norm(pixels[2] - pixels[3]), 8.0)
    scale = min(1.0, 2.0 * across / paper.shape[1])
    small = cv2.resize(paper, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    height, width = small.shape
    source = np.float32([[0, 0], [width, 0], [width, height], [0, height]])
    transform = cv2.getPerspectiveTransform(source, np.float32(pixels))
    size = (picture.shape[1], picture.shape[0])
    laid = cv2.warpPerspective(small, transform, size, flags=cv2.INTER_LINEAR)
    cover = cv2.warpPerspective(np.full_like(small, 255), transform, size, flags=cv2.INTER_LINEAR)
    weight = (cover.astype(np.float32) / 255.0)[..., None]
    result = picture.astype(np.float32) * (1.0 - weight) + laid.astype(np.float32)[..., None] * weight
    return np.clip(result, 0, 255).astype(np.uint8)


def place_card(picture: np.ndarray, camera: CameraModel, position: int, origin, *, turned: bool = False,
               shown_as: int | None = None) -> np.ndarray:
    """Lay the card for ``shown_as`` (default ``position``) where a card seated at ``origin`` lies.

    ``origin`` is the card's A1 corner in machine millimetres, Z up. ``turned``
    seats it half a turn round.
    """
    ox, oy, oz = (float(value) for value in origin)
    width, height = deck_cards.CARD_WIDTH_MM, deck_cards.CARD_HEIGHT_MM
    corners = [(ox, oy, oz), (ox + width, oy, oz), (ox + width, oy + height, oz), (ox, oy + height, oz)]
    if turned:
        corners = corners[2:] + corners[:2]
    return _lay(picture, camera, card_image(position if shown_as is None else shown_as), corners)


def place_standing_marker(picture: np.ndarray, camera: CameraModel, position: int, foot, *,
                          toward=(0.0, 1.0)) -> np.ndarray:
    """Stand a position's front face up with the middle of its foot at ``foot``, facing along ``toward``."""
    front_id, _ = deck_cards.standing_marker_ids(position)
    width, face, tab = deck_cards.STANDING_WIDTH_MM, deck_cards.STANDING_FACE_MM, deck_cards.STANDING_TAB_MM
    lean = float(np.arccos((tab / 2) / face))
    facing = np.array([toward[0], toward[1], 0.0]) / float(np.hypot(*toward))
    # Seen from the side the face is read from, the printed left edge is on the viewer's left. The
    # machine frame is left-handed, so that is the cross product taken the other way round.
    left = -np.cross(facing, [0.0, 0.0, 1.0])
    foot = np.asarray(foot, dtype=float)
    top = foot - facing * face * np.cos(lean) + np.array([0.0, 0.0, face * np.sin(lean)])
    corners = [top + left * width / 2, top - left * width / 2, foot - left * width / 2, foot + left * width / 2]
    return _lay(picture, camera, standing_face_image(front_id), corners)
