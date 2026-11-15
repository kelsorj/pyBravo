"""Machine coordinates to image pixels, with nothing but arithmetic.

A solved camera is a 3x4 matrix. Everything that only needs to *use* a
calibration (drawing the expected deck over the picture, finding the part of
a picture a deck position occupies) works from that matrix and needs no image
library, so the main server can import this module.

Coordinates are machine millimetres with Z up, the frame the collision scene
uses: X and Y as the instrument reports them, Z = -(reported Z).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

Point3 = Sequence[float]
Point2 = tuple[float, float]
Matrix = Sequence[Sequence[float]]


def project_point(matrix: Matrix, point: Point3) -> tuple[float, float, float] | None:
    """A point's pixel position and its depth in front of the camera.

    None when the point is at or behind the camera, where it has no place in
    the picture.
    """
    x, y, z = float(point[0]), float(point[1]), float(point[2])
    u = matrix[0][0] * x + matrix[0][1] * y + matrix[0][2] * z + matrix[0][3]
    v = matrix[1][0] * x + matrix[1][1] * y + matrix[1][2] * z + matrix[1][3]
    w = matrix[2][0] * x + matrix[2][1] * y + matrix[2][2] * z + matrix[2][3]
    if w <= 1e-9:
        return None
    return u / w, v / w, w


def box_corners(lower: Point3, upper: Point3) -> list[tuple[float, float, float]]:
    """The eight corners of an axis-aligned box, bottom face first."""
    (x0, y0, z0), (x1, y1, z1) = lower, upper
    return [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]


# The twelve edges of a box, as pairs of indexes into box_corners().
BOX_EDGES = ((0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6), (6, 7), (7, 4), (0, 4), (1, 5), (2, 6), (3, 7))


def convex_hull(points: Iterable[Point2]) -> list[Point2]:
    """The convex outline of some pixels, counter-clockwise."""
    unique = sorted({(float(x), float(y)) for x, y in points})
    if len(unique) <= 2:
        return unique

    def cross(origin: Point2, a: Point2, b: Point2) -> float:
        return (a[0] - origin[0]) * (b[1] - origin[1]) - (a[1] - origin[1]) * (b[0] - origin[0])

    lower: list[Point2] = []
    for point in unique:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    upper: list[Point2] = []
    for point in reversed(unique):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    return lower[:-1] + upper[:-1]


def project_box(matrix: Matrix, lower: Point3, upper: Point3) -> dict[str, object] | None:
    """Where a box appears in the picture.

    Returns its outline (the convex hull of its corners), the projected
    corners, and its nearest depth. None when any corner is behind the
    camera: a box that straddles the camera has no honest outline.
    """
    projected = [project_point(matrix, corner) for corner in box_corners(lower, upper)]
    if any(point is None for point in projected):
        return None
    pixels = [(point[0], point[1]) for point in projected]
    return {
        "corners": pixels,
        "outline": convex_hull(pixels),
        "depth": min(point[2] for point in projected),
    }


def polygon_area(polygon: Sequence[Point2]) -> float:
    """Area of a simple polygon in square pixels."""
    total = 0.0
    for index, (x0, y0) in enumerate(polygon):
        x1, y1 = polygon[(index + 1) % len(polygon)]
        total += x0 * y1 - x1 * y0
    return abs(total) / 2.0


def clip_polygon(polygon: Sequence[Point2], width: float, height: float) -> list[Point2]:
    """The part of a convex polygon that lies inside the picture."""
    def clip(points: list[Point2], inside, intersect) -> list[Point2]:
        result: list[Point2] = []
        for index, current in enumerate(points):
            previous = points[index - 1]
            if inside(current):
                if not inside(previous):
                    result.append(intersect(previous, current))
                result.append(current)
            elif inside(previous):
                result.append(intersect(previous, current))
        return result

    def at_x(limit: float):
        def cut(a: Point2, b: Point2) -> Point2:
            t = (limit - a[0]) / (b[0] - a[0])
            return limit, a[1] + t * (b[1] - a[1])
        return cut

    def at_y(limit: float):
        def cut(a: Point2, b: Point2) -> Point2:
            t = (limit - a[1]) / (b[1] - a[1])
            return a[0] + t * (b[0] - a[0]), limit
        return cut

    points = [(float(x), float(y)) for x, y in polygon]
    for inside, intersect in (
        (lambda p: p[0] >= 0.0, at_x(0.0)),
        (lambda p: p[0] <= width, at_x(float(width))),
        (lambda p: p[1] >= 0.0, at_y(0.0)),
        (lambda p: p[1] <= height, at_y(float(height))),
    ):
        if not points:
            break
        points = clip(points, inside, intersect)
    return points


def visible_fraction(polygon: Sequence[Point2], width: float, height: float) -> float:
    """How much of a projected outline falls inside the picture, 0 to 1."""
    area = polygon_area(polygon)
    if area <= 0.0:
        return 0.0
    return min(1.0, polygon_area(clip_polygon(polygon, width, height)) / area)
