"""Mode-specific camera rays from this Bolt's verified factory geometry.

Depth is axial Z, not ray length. The 1024-square factory image uses pixel
corners; public images use zero-based pixel centers. Binning and crop follow
the published mode-specific calibration mapping. No deck dimensions enter
these calculations and no camera/controller is opened.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from experimental.femto_macos.depth_modes import get_mode
from experimental.femto_macos.unit_calibration import GEOMETRY_FIELDS, inspect_nvram_capture

MODE_MAPPING_SOURCE = (
    "https://github.com/microsoft/Azure-Kinect-Sensor-SDK/blob/develop/"
    "src/transformation/mode_specific_calibration.c"
)


@dataclass(frozen=True)
class FactoryGeometry:
    """Verified record fields and explicit output-grid interpretation."""

    mode: str
    serial: str
    calibration_sha256: str
    parameters: tuple[float, ...]
    record_offset: int = 0

    def __post_init__(self) -> None:
        get_mode(self.mode)
        if len(self.parameters) != 14 or not np.isfinite(self.parameters).all():
            raise ValueError("Factory geometry needs 14 finite coefficients")
        if min(self.parameters[:2]) <= 0:
            raise ValueError("Factory focal lengths must be positive")
        if not self.serial or not self.calibration_sha256:
            raise ValueError("Factory geometry must identify its camera and calibration")

    @property
    def image_shape(self) -> tuple[int, int]:
        mode = get_mode(self.mode)
        return mode.height, mode.width

    @property
    def binning(self) -> float:
        return 2.0 if self.mode == "wfov-binned" else 1.0

    @property
    def crop(self) -> np.ndarray:
        return np.array([0., 0.]) if self.mode == "wfov-binned" else np.array([192., 180.])

    def _distort(self, xy: np.ndarray, jacobian: bool = False):
        _, _, _, _, _, _, k1, k2, k3, k4, k5, k6, p2, p1 = self.parameters
        x, y = xy[..., 0], xy[..., 1]
        r2 = x * x + y * y
        numerator = 1 + r2 * (k1 + r2 * (k2 + r2 * k3))
        denominator = 1 + r2 * (k4 + r2 * (k5 + r2 * k6))
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            radial = numerator / denominator
            result = np.stack([x * radial + 2 * p1 * x * y + p2 * (r2 + 2 * x * x),
                               y * radial + p1 * (r2 + 2 * y * y) + 2 * p2 * x * y], axis=-1)
            if not jacobian:
                return result
            derivative = ((k1 + r2 * (2 * k2 + 3 * k3 * r2)) * denominator
                          - numerator * (k4 + r2 * (2 * k5 + 3 * k6 * r2))) / denominator ** 2
            a = radial + 2 * x * x * derivative + 2 * p1 * y + 6 * p2 * x
            b = 2 * x * y * derivative + 2 * p1 * x + 2 * p2 * y
            c = radial + 2 * y * y * derivative + 6 * p1 * y + 2 * p2 * x
        return result, a, b, c

    def rays(self, pixels: Any) -> tuple[np.ndarray, np.ndarray]:
        """Return axial rays and a valid inversion mask; failed rays are NaN.

        Newton inversion is bounded and its forward residual is checked. Rays
        outside the output image, beyond 85 degrees, or with a non-positive
        local projection Jacobian are rejected rather than extrapolated.
        """
        uv = np.asarray(pixels, dtype=float)
        if uv.ndim < 1 or uv.shape[-1] != 2:
            raise ValueError("Pixels must end in an x,y coordinate pair")
        fx, fy, cx, cy, codx, cody = self.parameters[:6]
        distorted = ((uv + .5) * self.binning + self.crop - [cx, cy]) / [fx, fy] - [codx, cody]
        xy = np.nan_to_num(distorted, nan=0., posinf=0., neginf=0.).copy()
        for _ in range(50):
            projected, a, b, c = self._distort(xy, True)
            error = projected - distorted
            determinant = a * c - b * b
            safe = np.where(abs(determinant) > 1e-12, determinant, np.nan)
            step = np.stack([(c * error[..., 0] - b * error[..., 1]) / safe,
                             (a * error[..., 1] - b * error[..., 0]) / safe], axis=-1)
            step = np.clip(np.nan_to_num(step, nan=0., posinf=0., neginf=0.), -.5, .5)
            xy -= step
            if np.max(abs(step), initial=0) < 1e-11:
                break
        projected, a, b, c = self._distort(xy, True)
        h, w = self.image_shape
        valid = (np.isfinite(uv).all(axis=-1) & (uv[..., 0] >= 0) & (uv[..., 0] <= w - 1)
                 & (uv[..., 1] >= 0) & (uv[..., 1] <= h - 1)
                 & (np.linalg.norm(projected - distorted, axis=-1) < 1e-8)
                 & (a > 0) & (a * c - b * b > 1e-8) & (np.linalg.norm(xy, axis=-1) < 11.43))
        rays = np.concatenate([xy + [codx, cody], np.ones((*xy.shape[:-1], 1))], axis=-1)
        return np.where(valid[..., None], rays, np.nan), valid

    def ray_grid(self) -> tuple[np.ndarray, np.ndarray]:
        y, x = np.indices(self.image_shape)
        return self.rays(np.stack([x, y], axis=-1))

    def project(self, camera_xyz_mm: Any) -> tuple[np.ndarray, np.ndarray]:
        points = np.asarray(camera_xyz_mm, dtype=float)
        if points.ndim < 1 or points.shape[-1] != 3:
            raise ValueError("Camera points must end in an X,Y,Z coordinate triple")
        fx, fy, cx, cy, codx, cody = self.parameters[:6]
        with np.errstate(divide="ignore", invalid="ignore"):
            xy = points[..., :2] / points[..., 2:] - [codx, cody]
        distorted, a, b, c = self._distort(xy, True)
        pixels = ((distorted + [codx, cody]) * [fx, fy] + [cx, cy] - self.crop) / self.binning - .5
        valid = (np.isfinite(points).all(axis=-1) & np.isfinite(pixels).all(axis=-1)
                 & (points[..., 2] > 0) & (a > 0) & (a * c - b * b > 1e-8)
                 & (np.linalg.norm(xy, axis=-1) < 11.43))
        return np.where(valid[..., None], pixels, np.nan), valid

    def provenance(self) -> dict:
        return {"serial": self.serial, "calibration_blob_sha256": self.calibration_sha256,
                "mode": self.mode, "record_offset": self.record_offset,
                "image_shape": list(self.image_shape), "source_grid": [1024, 1024],
                "binning": self.binning, "crop_full_sensor_px": self.crop.tolist(),
                "pixel_center_convention": "full_sensor = binning * (pixel + 0.5) + crop",
                "projection": "rational Brown-Conrady about center of distortion; p1=Ty, p2=Tx",
                "mapping_source": MODE_MAPPING_SOURCE,
                "depth_units": "axial Z millimeters; Euclidean range = Z * norm(ray)"}


def load_factory_geometry(nvram_path: str | Path, mode: str = "wfov-binned") -> FactoryGeometry:
    inventory = inspect_nvram_capture(nvram_path)
    records = [item for item in inventory["records"] if "documented_geometry" in item]
    if len(records) != 1:
        raise ValueError("Expected one unambiguous factory geometry record")
    record = records[0]
    geometry = record["documented_geometry"]
    if (geometry["grid"] != {"width": 1024, "height": 1024, "crop_row": 0, "crop_column": 0}
            or geometry["pixel_binning"] != 0 or geometry["camera_model_raw"] != 2):
        raise ValueError("Unsupported factory geometry grid or optical model")
    device = inventory["provenance"]["device"]
    return FactoryGeometry(mode, device["serial"], inventory["blob_sha256"],
                           tuple(geometry["fields"][key] for key in GEOMETRY_FIELDS), record["offset"])


def check_axial_radial(geometry: FactoryGeometry, axial_mm: Any, radial_mm: Any) -> dict:
    """Check mode/ray interpretation against two outputs of the same engine.

    This is a software consistency check, explicitly not independent accuracy.
    One-millimeter quantization of both engine outputs is included in bounds.
    """
    axial, radial = np.asarray(axial_mm), np.asarray(radial_mm)
    if axial.shape != radial.shape or axial.shape[-2:] != geometry.image_shape:
        raise ValueError("Axial/radial arrays must have the selected mode's shape")
    rays, valid = geometry.ray_grid()
    norm = np.linalg.norm(rays, axis=-1)
    selected = (axial > 0) & (radial > 0) & valid
    selected[..., -1, -160:] = False
    error = (axial * norm - radial)[selected]
    quantization = np.broadcast_to(norm + 1.0, axial.shape)[selected]
    passed = bool(error.size >= 1000 and np.mean(abs(error) <= quantization) >= .99)
    return {"status": "passed" if passed else "failed", "samples": int(error.size),
            "radial_error_rms_mm": float(np.sqrt(np.mean(error ** 2))) if error.size else None,
            "radial_error_median_abs_mm": float(np.median(abs(error))) if error.size else None,
            "fraction_within_quantization": float(np.mean(abs(error) <= quantization)) if error.size else None,
            "independent_physical_accuracy": False,
            "method": "Z times factory-ray norm versus official radial output; <=1 mm quantization per output"}
