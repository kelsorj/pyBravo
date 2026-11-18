"""Estimate a pad's XY position from observed boundaries at its known height.

This is optical geometry under an existing provisional camera model. It never
decodes depth, measures a free pad height, or writes a robot calibration.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

import numpy as np
from scipy.optimize import least_squares

from experimental.femto_macos.metric_reference import project_model


def fit_pad_position(model: dict, center_world_mm: Any, observations: list[dict],
                     max_translation_mm: float = 60.0) -> dict:
    """Fit XY translation using edge-normal errors, with equal total edge weight.

    Each observation contains ``world_mm``, ``pixel_px``, ``normal_px``,
    ``edge_id`` and ``sigma_px``. World points identify the corresponding
    location along each nominal edge. Normal-only residuals avoid inventing
    measured along-edge coordinates from the model's sampling grid.
    """
    center = np.asarray(center_world_mm, dtype=float)
    if center.shape != (3,) or not np.isfinite(center).all():
        raise ValueError("Pad center must contain three finite coordinates")
    if not math.isfinite(max_translation_mm) or not 0 < max_translation_mm <= 100:
        raise ValueError("Translation bound must be positive and at most 100 mm")
    if len(observations) < 4:
        raise ValueError("At least four boundary observations are required")
    world = np.asarray([item['world_mm'] for item in observations], dtype=float)
    pixels = np.asarray([item['pixel_px'] for item in observations], dtype=float)
    normals = np.asarray([item['normal_px'] for item in observations], dtype=float)
    sigma = np.asarray([item.get('sigma_px', 1.0) for item in observations], dtype=float)
    edge_ids = [item['edge_id'] for item in observations]
    if (world.shape != (len(observations), 3) or pixels.shape != (len(observations), 2)
            or normals.shape != pixels.shape or sigma.shape != (len(observations),)):
        raise ValueError("Boundary coordinate dimensions are invalid")
    if not all(np.isfinite(value).all() for value in (world, pixels, normals, sigma)) or np.any(sigma <= 0):
        raise ValueError("Boundary data must be finite with positive uncertainty scales")
    if np.any(pixels < 0) or np.any(pixels >= [640, 576]):
        raise ValueError("Observed boundary samples must lie inside the native image")
    if not np.allclose(world[:, 2], center[2], rtol=0, atol=1e-5):
        raise ValueError("Boundary points must lie at the configured pad height")
    if any(not isinstance(edge, str) or not edge for edge in edge_ids) or len(set(edge_ids)) < 2:
        raise ValueError("Two distinct observed edges are required")
    if np.any(np.linalg.norm(normals, axis=1) < 1e-8):
        raise ValueError("Edge normals must be nonzero")
    normals = normals / np.linalg.norm(normals, axis=1, keepdims=True)
    counts = Counter(edge_ids)
    # Many samples of one edge are correlated, not independent range evidence.
    weights = 1.0 / (sigma * np.sqrt([counts[edge] for edge in edge_ids]))

    def residual(shift: np.ndarray) -> np.ndarray:
        moved = world + np.r_[shift, 0.0]
        predicted = project_model(model, moved)
        return np.sum((predicted - pixels) * normals, axis=1) * weights

    base = residual(np.zeros(2))
    initial_jacobian = np.column_stack([(residual(np.eye(2)[axis] * 1e-3) - base) / 1e-3 for axis in range(2)])
    singular = np.linalg.svd(initial_jacobian, compute_uv=False)
    if singular[-1] < 1e-8 or singular[0] / singular[-1] > 100:
        raise ValueError("Observed edges do not independently constrain both planar coordinates")
    try:
        fit = least_squares(residual, np.zeros(2), bounds=(-max_translation_mm, max_translation_mm),
                            max_nfev=300, ftol=1e-10, xtol=1e-10, gtol=1e-10)
    except ValueError as exc:
        raise ValueError(f"Pad translation leaves the camera model's valid domain: {exc}") from exc
    if not fit.success or not np.isfinite(fit.x).all():
        raise ValueError("Pad position fit did not converge")
    singular = np.linalg.svd(fit.jac, compute_uv=False)
    if singular[-1] < 1e-8 or singular[0] / singular[-1] > 100:
        raise ValueError("The fitted planar position is geometrically underconstrained")
    if np.any(np.abs(fit.x) >= max_translation_mm - 1e-4):
        raise ValueError("Pad translation reached the allowed search bound")
    shift = np.r_[fit.x, 0.0]
    observed_center = center + shift
    errors = residual(fit.x) / weights
    transform = np.asarray(model['machine_to_camera'])
    translation = np.asarray(model['translation_mm'])
    camera = transform @ observed_center + translation
    nominal = transform @ center + translation
    if camera[2] <= 0:
        raise ValueError("The estimated center is behind the candidate camera")
    edge_residuals = []
    for edge in sorted(counts):
        selected = np.asarray([value == edge for value in edge_ids])
        edge_residuals.append({'edge_id': edge, 'samples': int(selected.sum()),
                               'normal_rms_px': float(np.sqrt(np.mean(errors[selected] ** 2)))})
    return {
        'kind': 'planar_optical_pad_position', 'status': 'provisional',
        'center_world_mm': observed_center.tolist(), 'nominal_center_world_mm': center.tolist(),
        'translation_world_mm': shift.tolist(), 'range_mm': float(np.linalg.norm(camera)),
        'nominal_range_mm': float(np.linalg.norm(nominal)), 'axial_z_mm': float(camera[2]),
        'normal_residual_rms_px': float(np.sqrt(np.mean(errors ** 2))),
        'jacobian_condition': float(singular[0] / singular[-1]), 'edges': edge_residuals,
        'sensor_depth_measured': False, 'sensor_calibrated': False,
        'height_measured': False, 'production_calibration_written': False,
        'assumptions': ['Pad height is fixed to the configured deck surface; only XY translation is fitted',
                        'Camera pose and lens model are provisional and fixed for this comparison',
                        'Boundary samples constrain position normal to each edge, not along it',
                        'Each edge has equal total weight; densely sampled edges do not gain independent evidence'],
    }
