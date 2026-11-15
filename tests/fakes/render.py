"""Pictures of a known deck from a known camera, for tests.

Nothing here is a photograph. Boxes are drawn through a ``CameraModel`` so a
test knows exactly what is in the picture and where. Sensor noise, a change of
lighting and a small camera shake can be added to check that an analysis
tolerates them.
"""

from __future__ import annotations

import cv2
import numpy as np

from pybravo.vision.pose import CameraModel

_FACES = ((0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7))
_SHADE = (0.45, 1.0, 0.78, 0.62, 0.78, 0.62)

PAD_COLOUR = (150, 150, 158)
PLATE_COLOUR = (215, 220, 225)
TIPBOX_COLOUR = (60, 150, 60)
HEAD_COLOUR = (235, 235, 235)


def box(lower, upper, colour=PLATE_COLOUR, texture=False):
    return {"lower_mm": list(lower), "upper_mm": list(upper), "colour": colour, "texture": texture}


def _corners(lower, upper):
    (x0, y0, z0), (x1, y1, z1) = lower, upper
    return np.array([(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
                     (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)], dtype=float)


def render(camera: CameraModel, boxes, *, background=38, brightness=1.0, noise=0.0, shift=(0.0, 0.0), seed=1):
    """A BGR picture of ``boxes`` as ``camera`` sees them."""
    image = np.full((camera.height, camera.width, 3), background, np.uint8)
    # A floor with some structure, so an empty picture is not featureless.
    for x in range(0, camera.width, 40):
        cv2.line(image, (x, 0), (x, camera.height), (background + 10,) * 3, 1)
    faces = []
    for item in boxes:
        corners = _corners(item["lower_mm"], item["upper_mm"])
        depth = (corners @ camera.rotation.T + camera.translation)[:, 2]
        if (depth <= 1.0).any():
            continue
        pixels = camera.project(corners)
        for face, shade in zip(_FACES, _SHADE, strict=True):
            faces.append((float(depth[list(face)].mean()), pixels[list(face)],
                          np.array(item["colour"], float) * shade, bool(item.get("texture")) and face == (4, 5, 6, 7)))
    for _, polygon, colour, textured in sorted(faces, key=lambda face: -face[0]):
        points = np.round(polygon).astype(np.int32)
        cv2.fillPoly(image, [points], tuple(int(value) for value in colour), lineType=cv2.LINE_AA)
        cv2.polylines(image, [points], True, (25, 25, 25), 1, cv2.LINE_AA)
        if textured:
            # A grid of wells or tips on the top face.
            for a in np.linspace(0.12, 0.88, 8):
                for b in np.linspace(0.12, 0.88, 6):
                    spot = (polygon[0] * (1 - a) + polygon[1] * a) * (1 - b) + (polygon[3] * (1 - a) + polygon[2] * a) * b
                    cv2.circle(image, tuple(int(round(value)) for value in spot), 2,
                               tuple(int(value * 0.45) for value in colour), -1, cv2.LINE_AA)
    result = image.astype(np.float32) * float(brightness)
    if noise:
        result += np.random.default_rng(seed).normal(0.0, noise, result.shape)
    if shift != (0.0, 0.0):
        move = np.float32([[1, 0, shift[0]], [0, 1, shift[1]]])
        result = cv2.warpAffine(result, move, (camera.width, camera.height), borderMode=cv2.BORDER_REPLICATE)
    return np.clip(result, 0, 255).astype(np.uint8)


def jpeg(image) -> bytes:
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
    assert ok
    return encoded.tobytes()
