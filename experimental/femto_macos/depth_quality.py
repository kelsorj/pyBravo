"""Depth quality observations with explicit units and uncertainty boundaries."""
from __future__ import annotations

import math
from functools import lru_cache

import numpy as np


@lru_cache(maxsize=4)
def _wide_masks(shape: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    h, w = shape
    y, x = np.indices((h, w))
    radius_squared = ((x + .5 - w / 2) / (w / 2)) ** 2 + ((y + .5 - h / 2) / (h / 2)) ** 2
    footprint, center = radius_squared <= 1, radius_squared <= .25
    footprint.flags.writeable = center.flags.writeable = False
    return footprint, center


def coverage(depth_mm: np.ndarray, mode: str) -> dict:
    valid = depth_mm > 0
    result = {'valid_depth_fraction': float(np.mean(valid))}
    if mode == 'wfov-binned':
        footprint, center = _wide_masks(depth_mm.shape)
        result.update(valid_within_illumination_fraction=float(np.mean(valid[footprint])),
                      illumination_mask='nominal inscribed wide-field circle',
                      valid_center_fraction=float(np.mean(valid[center])))
    return result


def point_quality(x: int, y: int, selected, history, geometry, minimum_range_mm: float) -> dict:
    """Observe a native pixel without filling holes or promising accuracy."""
    depth = selected[1]
    z = int(depth[y, x])
    result = {'depth_quantity': 'axial_z', 'accuracy_mm': None,
              'uncertainty_note': 'Temporal variation is precision, not independently verified absolute accuracy.'}
    patch = depth[max(0, y - 2):y + 3, max(0, x - 2):x + 3]
    positive = patch[patch > 0]
    result['neighborhood_valid_fraction'] = float(np.count_nonzero(positive) / patch.size)
    spread = float(np.ptp(np.percentile(positive, [10, 90]))) if positive.size else None
    result['neighborhood_z_spread_mm'] = spread
    samples = [int(item[1][y, x]) for item in history if 0 <= selected[3] - item[3] <= 2 and item[1][y, x] > 0]
    result['temporal_samples'] = len(samples)
    result['temporal_z_std_mm'] = float(np.std(samples, ddof=1)) if len(samples) >= 3 else None
    result['temporal_z_range_mm'] = max(samples) - min(samples) if samples else None
    if len(selected) > 4 and selected[4] is not None:
        result['amplitude_raw'] = int(selected[4][y, x])
    flags = []
    if not z:
        flags.append('no_depth_return')
    if positive.size < patch.size * .75:
        flags.append('sparse_neighborhood')
    if spread is not None and spread > 10:
        flags.append('surface_boundary_or_local_depth_variation')
    if len(samples) < 3:
        flags.append('insufficient_temporal_samples')
    elif result['temporal_z_std_mm'] > 3:
        flags.append('temporal_variation')
    if geometry is not None and z:
        rays, valid = geometry.rays(np.array([[x, y]], dtype=float))
        if valid[0]:
            xyz = rays[0] * z
            radial = float(np.linalg.norm(xyz))
            result.update(camera_xyz_mm=xyz.tolist(), radial_distance_mm=radial,
                          minimum_specified_radial_distance_mm=minimum_range_mm,
                          below_minimum_specified_range=radial < minimum_range_mm)
            if radial < minimum_range_mm:
                flags.append('below_specified_range')
        else:
            flags.append('invalid_factory_ray')
    elif geometry is None:
        flags.append('factory_geometry_unavailable')
    result['quality_flags'] = flags
    result['stable_local_measurement'] = bool(z and not flags)
    assert all(not isinstance(v, float) or math.isfinite(v) for v in result.values())
    return result
