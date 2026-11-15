"""Working out where a camera is from points whose positions are known.

Given some points on the instrument in machine millimetres and where each
appears in a picture, this finds the camera's position, direction and focal
length. With that, anything the software knows the place of can be drawn over
the picture, and any deck position can be found in it.

The camera model is the simplest one that works: a pinhole with square pixels
and its centre in the middle of the picture. Lens distortion is not modelled.
A wide-angle lens bends straight lines near the edge of the frame, so expect
overlays to drift there by a few pixels; the reported error says how much.

Coordinates are machine millimetres with Z up (see ``projection.py``). That
frame is left-handed: X to the operator's right, Y toward the operator, Z up.
A real camera therefore maps it to the picture through a rotation combined
with a reflection. The solver tries both senses and lets the points decide,
which also reveals a camera whose picture is mirrored by a flip setting.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

try:  # only used to find a starting guess; the fit itself is in this file
    import cv2
except Exception:  # pragma: no cover - exercised only where OpenCV is absent
    cv2 = None

MIN_POINTS = 4
# A fit worse than this is not a calibration, it is a mistake in the points.
MAX_USABLE_RMS_PX = 12.0
GOOD_RMS_PX = 3.0


class PoseError(ValueError):
    """The points given cannot place the camera."""


@dataclass
class CameraModel:
    """A solved camera: where it is, which way it looks, and how wide it sees."""

    width: int
    height: int
    focal_px: float
    rotation: np.ndarray        # 3x3 orthogonal, machine frame to camera frame; a reflection for a true picture
    translation: np.ndarray     # 3, machine frame to camera frame

    @property
    def mirrored(self) -> bool:
        """Whether the picture is a mirror image of the scene (a flip setting on the camera)."""
        return float(np.linalg.det(self.rotation)) > 0.0

    @property
    def intrinsics(self) -> np.ndarray:
        return np.array([[self.focal_px, 0.0, self.width / 2.0],
                         [0.0, self.focal_px, self.height / 2.0],
                         [0.0, 0.0, 1.0]])

    @property
    def matrix(self) -> np.ndarray:
        """The 3x4 matrix that takes machine millimetres to pixels."""
        return self.intrinsics @ np.hstack([self.rotation, self.translation.reshape(3, 1)])

    @property
    def position(self) -> np.ndarray:
        """Where the camera is, in machine millimetres."""
        return -self.rotation.T @ self.translation

    @property
    def view_direction(self) -> np.ndarray:
        """The direction the camera looks, as a unit vector in the machine frame."""
        return self.rotation.T @ np.array([0.0, 0.0, 1.0])

    @property
    def horizontal_fov_deg(self) -> float:
        return math.degrees(2.0 * math.atan((self.width / 2.0) / self.focal_px))

    def project(self, points: Any) -> np.ndarray:
        """Pixels for an N x 3 array of machine points. Points behind the camera give NaN."""
        points = np.asarray(points, dtype=float).reshape(-1, 3)
        camera = points @ self.rotation.T + self.translation
        depth = camera[:, 2]
        with np.errstate(divide="ignore", invalid="ignore"):
            u = self.focal_px * camera[:, 0] / depth + self.width / 2.0
            v = self.focal_px * camera[:, 1] / depth + self.height / 2.0
        pixels = np.column_stack([u, v])
        pixels[depth <= 1e-9] = np.nan
        return pixels

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": int(self.width), "height": int(self.height), "focal_px": float(self.focal_px),
            "rotation": [[float(value) for value in row] for row in self.rotation],
            "translation": [float(value) for value in self.translation],
            "matrix": [[float(value) for value in row] for row in self.matrix],
            "position_mm": [float(value) for value in self.position],
            "view_direction": [float(value) for value in self.view_direction],
            "horizontal_fov_deg": float(self.horizontal_fov_deg),
            "mirrored": bool(self.mirrored),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CameraModel:
        return cls(
            width=int(data["width"]), height=int(data["height"]), focal_px=float(data["focal_px"]),
            rotation=np.asarray(data["rotation"], dtype=float).reshape(3, 3),
            translation=np.asarray(data["translation"], dtype=float).reshape(3),
        )


@dataclass
class PoseSolution:
    """A fitted camera and how well it fits the points it was fitted to."""

    model: CameraModel
    rms_px: float
    max_px: float
    residuals_px: list[float]
    warnings: list[str] = field(default_factory=list)

    @property
    def quality(self) -> str:
        """``good``, ``usable`` or ``poor``, from the fit error alone."""
        if self.rms_px <= GOOD_RMS_PX:
            return "good"
        return "usable" if self.rms_px <= MAX_USABLE_RMS_PX else "poor"

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model.to_dict(), "rms_px": float(self.rms_px), "max_px": float(self.max_px),
            "residuals_px": [float(value) for value in self.residuals_px],
            "quality": self.quality, "warnings": list(self.warnings),
        }


def rotation_from_vector(vector: np.ndarray) -> np.ndarray:
    """A rotation matrix from an axis-angle vector (Rodrigues' formula)."""
    angle = float(np.linalg.norm(vector))
    if angle < 1e-12:
        return np.eye(3)
    axis = vector / angle
    cross = np.array([[0.0, -axis[2], axis[1]], [axis[2], 0.0, -axis[0]], [-axis[1], axis[0], 0.0]])
    return np.eye(3) + math.sin(angle) * cross + (1.0 - math.cos(angle)) * (cross @ cross)


def vector_from_rotation(rotation: np.ndarray) -> np.ndarray:
    """The axis-angle vector of a rotation matrix."""
    cosine = max(-1.0, min(1.0, (np.trace(rotation) - 1.0) / 2.0))
    angle = math.acos(cosine)
    if angle < 1e-9:
        return np.zeros(3)
    if math.pi - angle < 1e-6:
        # Near a half turn the usual formula divides by zero; take the axis
        # from the largest diagonal term instead.
        diagonal = np.diag(rotation)
        index = int(np.argmax(diagonal))
        axis = np.zeros(3)
        axis[index] = math.sqrt(max(0.0, (diagonal[index] + 1.0) / 2.0))
        for other in range(3):
            if other != index and axis[index] > 1e-9:
                axis[other] = (rotation[index, other] + rotation[other, index]) / (4.0 * axis[index])
        return axis / (np.linalg.norm(axis) or 1.0) * angle
    axis = np.array([rotation[2, 1] - rotation[1, 2], rotation[0, 2] - rotation[2, 0],
                     rotation[1, 0] - rotation[0, 1]]) / (2.0 * math.sin(angle))
    return axis * angle


def planarity_mm(points: np.ndarray) -> float:
    """How far the points stray from the best plane through them, in millimetres."""
    centred = points - points.mean(axis=0)
    return float(np.linalg.svd(centred, compute_uv=False)[-1] / math.sqrt(len(points)))


# The machine frame with Z up is left-handed. Negating Z gives a right-handed
# frame, in which a camera's orientation is an ordinary rotation.
_TO_RIGHT_HANDED = np.diag([1.0, 1.0, -1.0])


def _unpack(parameters: np.ndarray, width: int, height: int) -> CameraModel:
    # Points that contradict each other can send a trial step's focal length
    # out of range. Keep it a number: the step then costs too much and is refused.
    log_focal = min(max(float(parameters[6]), -40.0), 40.0)
    return CameraModel(width, height, float(math.exp(log_focal)),
                       rotation_from_vector(parameters[:3]), parameters[3:6].copy())


def _residuals(parameters: np.ndarray, world: np.ndarray, pixels: np.ndarray, width: int, height: int,
               fixed_focal: float | None) -> np.ndarray:
    if fixed_focal is not None:
        parameters = np.concatenate([parameters[:6], [math.log(fixed_focal)]])
    model = _unpack(parameters, width, height)
    camera = world @ model.rotation.T + model.translation
    depth = np.where(np.abs(camera[:, 2]) < 1e-6, 1e-6, camera[:, 2])
    u = model.focal_px * camera[:, 0] / depth + width / 2.0
    v = model.focal_px * camera[:, 1] / depth + height / 2.0
    residual = np.column_stack([u, v]) - pixels
    # A point behind the camera projects to somewhere plausible by accident;
    # make it expensive instead.
    behind = camera[:, 2] <= 0.0
    residual[behind] += np.sign(residual[behind] + 1e-9) * 1e4
    return residual.ravel()


def _refine(parameters: np.ndarray, world: np.ndarray, pixels: np.ndarray, width: int, height: int,
            fixed_focal: float | None, iterations: int = 80) -> tuple[np.ndarray, float]:
    """Levenberg-Marquardt on rotation, translation and (unless fixed) focal length."""
    count = 6 if fixed_focal is not None else 7
    current = parameters[:count].astype(float).copy()
    residual = _residuals(_full(current, fixed_focal), world, pixels, width, height, fixed_focal)
    cost = float(residual @ residual)
    damping = 1e-3
    steps = np.array([1e-6, 1e-6, 1e-6, 1e-4, 1e-4, 1e-4, 1e-6])[:count]
    for _ in range(iterations):
        jacobian = np.empty((residual.size, count))
        for index in range(count):
            shifted = current.copy()
            shifted[index] += steps[index]
            ahead = _residuals(_full(shifted, fixed_focal), world, pixels, width, height, fixed_focal)
            shifted[index] -= 2 * steps[index]
            behind = _residuals(_full(shifted, fixed_focal), world, pixels, width, height, fixed_focal)
            jacobian[:, index] = (ahead - behind) / (2 * steps[index])
        normal = jacobian.T @ jacobian
        gradient = jacobian.T @ residual
        improved = False
        for _ in range(12):
            try:
                step = np.linalg.solve(normal + damping * np.diag(np.diag(normal) + 1e-12), -gradient)
            except np.linalg.LinAlgError:
                damping *= 10.0
                continue
            candidate = current + step
            candidate_residual = _residuals(_full(candidate, fixed_focal), world, pixels, width, height, fixed_focal)
            candidate_cost = float(candidate_residual @ candidate_residual)
            if candidate_cost < cost:
                converged = cost - candidate_cost < 1e-10 * max(cost, 1e-12)
                current, residual, cost = candidate, candidate_residual, candidate_cost
                damping = max(damping / 3.0, 1e-9)
                improved = True
                if converged:
                    return _full(current, fixed_focal), cost
                break
            damping *= 4.0
        if not improved:
            break
    return _full(current, fixed_focal), cost


def _full(parameters: np.ndarray, fixed_focal: float | None) -> np.ndarray:
    if fixed_focal is None:
        return parameters
    return np.concatenate([parameters[:6], [math.log(fixed_focal)]])


def _starting_guesses(world: np.ndarray, pixels: np.ndarray, width: int, height: int,
                      focals: list[float], up: np.ndarray) -> list[np.ndarray]:
    """Rough camera positions to refine from, one or two per plausible focal length."""
    guesses: list[np.ndarray] = []
    planar = planarity_mm(world) < 1.0
    for focal in focals:
        intrinsics = np.array([[focal, 0.0, width / 2.0], [0.0, focal, height / 2.0], [0.0, 0.0, 1.0]])
        found: list[tuple[np.ndarray, np.ndarray]] = []
        if cv2 is not None:
            try:
                if planar:
                    # A flat target has two mirror-image answers; try both.
                    count, rvecs, tvecs, _ = cv2.solvePnPGeneric(world, pixels, intrinsics, None,
                                                                 flags=cv2.SOLVEPNP_IPPE)
                    found += [(rvecs[index].ravel(), tvecs[index].ravel()) for index in range(count)]
                elif len(world) >= 6:
                    ok, rvec, tvec = cv2.solvePnP(world, pixels, intrinsics, None, flags=cv2.SOLVEPNP_ITERATIVE)
                    if ok:
                        found.append((rvec.ravel(), tvec.ravel()))
                ok, rvec, tvec = cv2.solvePnP(world, pixels, intrinsics, None, flags=cv2.SOLVEPNP_EPNP)
                if ok:
                    found.append((rvec.ravel(), tvec.ravel()))
            except cv2.error:
                pass
        if not found:
            found.append(_guess_looking_at(world, focal, width, up))
        for rvec, tvec in found:
            guesses.append(np.concatenate([rvec, tvec, [math.log(focal)]]))
    return guesses


def _guess_looking_at(world: np.ndarray, focal: float, width: int,
                      up: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """A camera above and in front of the points, looking at their middle."""
    centre = world.mean(axis=0)
    spread = float(np.linalg.norm(world - centre, axis=1).max()) or 100.0
    distance = spread * focal / (width / 3.0)
    eye = centre + np.array([0.0, distance * 0.8, 0.0]) + up * distance * 0.6
    forward = (centre - eye) / np.linalg.norm(centre - eye)
    right = np.cross(forward, up)
    right /= np.linalg.norm(right)
    down = np.cross(forward, right)
    rotation = np.vstack([right, down, forward])
    return vector_from_rotation(rotation), -rotation @ eye


def solve_camera(world_points: Any, pixel_points: Any, width: int, height: int,
                 focal_hint_px: float | None = None) -> PoseSolution:
    """Fit a camera to points known in machine millimetres and in pixels.

    ``focal_hint_px`` fixes the focal length when it is known, which is
    needed when the camera looks straight down at a flat target: from there
    distance and focal length cannot be told apart.
    """
    world = np.asarray(world_points, dtype=float).reshape(-1, 3)
    pixels = np.asarray(pixel_points, dtype=float).reshape(-1, 2)
    if len(world) != len(pixels):
        raise PoseError("Each known point needs exactly one pixel position")
    if len(world) < MIN_POINTS:
        raise PoseError(f"At least {MIN_POINTS} points are needed; {len(world)} given")
    if not (np.isfinite(world).all() and np.isfinite(pixels).all()):
        raise PoseError("A point or pixel position is not a number")
    if width <= 0 or height <= 0:
        raise PoseError("The picture size is not known")
    spread = np.linalg.svd(world - world.mean(axis=0), compute_uv=False)
    if spread[1] < 1e-6 * max(spread[0], 1.0) or spread[0] < 1e-6:
        raise PoseError("The points lie on one line; spread them over an area")
    pixel_spread = np.linalg.svd(pixels - pixels.mean(axis=0), compute_uv=False)
    if pixel_spread[1] < 1.0:
        raise PoseError("The pixel positions lie on one line; spread them over the picture")

    warnings: list[str] = []
    flat = planarity_mm(world) < 1.0
    if focal_hint_px is not None:
        if not (0.2 * width <= focal_hint_px <= 20.0 * width):
            raise PoseError("The focal length given is not plausible for this picture size")
        focals = [float(focal_hint_px)]
    else:
        focals = [width * factor for factor in (0.5, 0.7, 0.9, 1.2, 1.6, 2.2, 3.0)]

    best: tuple[float, CameraModel] | None = None
    # Try the scene as it is (a true picture) and as its mirror image.
    for frame in (_TO_RIGHT_HANDED, np.eye(3)):
        solved_in = world @ frame.T
        up = frame @ np.array([0.0, 0.0, 1.0])
        for guess in _starting_guesses(solved_in, pixels, width, height, focals, up):
            refined, cost = _refine(guess, solved_in, pixels, width, height, focal_hint_px)
            internal = _unpack(refined, width, height)
            model = CameraModel(width, height, internal.focal_px, internal.rotation @ frame, internal.translation)
            depth = (world @ model.rotation.T + model.translation)[:, 2]
            if (depth <= 0).any() or not (0.2 * width <= model.focal_px <= 20.0 * width):
                continue
            if flat and model.position[2] < world[:, 2].mean():
                # A flat target cannot tell a camera above it from the mirror
                # image of one below. A camera cannot be under the deck.
                continue
            if best is None or cost < best[0]:
                best = (cost, model)
    if best is None:
        raise PoseError("No camera position fits these points; check that each pixel is on the right point")

    model = best[1]
    if focal_hint_px is not None:
        model.focal_px = float(focal_hint_px)     # exactly what was given, not its logarithm's round trip
    errors = np.linalg.norm(model.project(world) - pixels, axis=1)
    rms = float(math.sqrt(float(np.mean(errors ** 2))))
    if model.mirrored:
        warnings.append("The picture is a mirror image of the scene. Outlines still line up, but check the "
                        "camera's flip setting.")

    if len(world) < 6:
        warnings.append("Only a few points were used. Six or more, spread over the picture, give a steadier result.")
    if flat:
        warnings.append("Every point is in one plane, so positions above or below that plane are less certain. "
                        "Add a point at another height, such as one on the head.")
        if focal_hint_px is None and abs(float(model.view_direction @ _plane_normal(world))) > 0.94:
            warnings.append("The camera looks almost straight at a flat set of points. Its distance and focal "
                            "length cannot be told apart from here; add points at another height.")
    if rms > MAX_USABLE_RMS_PX:
        warnings.append(f"The fit is {rms:.1f} pixels out on average. A point is probably marked in the wrong place.")
    return PoseSolution(model, rms, float(errors.max()), [float(value) for value in errors], warnings)


def _plane_normal(points: np.ndarray) -> np.ndarray:
    _, _, axes = np.linalg.svd(points - points.mean(axis=0))
    return axes[-1]
