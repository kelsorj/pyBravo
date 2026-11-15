"""Finding a camera's position from known points, and using it to place things in the picture.

Every picture here is made by projecting known geometry through a known
camera, so the answer is known exactly.
"""

import math

import numpy as np
import pytest

from pybravo.vision import projection
from pybravo.vision.pose import (
    CameraModel,
    PoseError,
    planarity_mm,
    rotation_from_vector,
    solve_camera,
    vector_from_rotation,
)

WIDTH, HEIGHT = 800, 600


def camera_at(eye, target, focal=700.0, width=WIDTH, height=HEIGHT, mirrored=False):
    """A camera at ``eye`` looking at ``target`` with the picture upright.

    The machine frame (X right, Y toward the operator, Z up) is left-handed,
    so a camera that gives a true picture maps it through a reflection: what
    is on the operator's right is on the right of a picture taken from the
    front. ``mirrored`` gives the picture a flipped camera would send.
    """
    eye, target = np.asarray(eye, float), np.asarray(target, float)
    forward = (target - eye) / np.linalg.norm(target - eye)
    right = np.cross(forward, [0.0, 0.0, 1.0])          # the right-hand rule, wrong way round in this frame
    right /= np.linalg.norm(right)
    down = np.cross(forward, right)
    rotation = np.vstack([right if mirrored else -right, down, forward])
    return CameraModel(width, height, focal, rotation, -rotation @ eye)


def pad_corners(rows=3, cols=3, deck_z=-140.0):
    """The four top corners of each deck pad in a grid, as the collision scene places them."""
    points = []
    for row in range(rows):
        for col in range(cols):
            tx, ty = 10.0 + col * 140.0, 10.0 + row * 100.0
            points += [(tx - 17.12, ty - 13.97, deck_z), (tx + 116.10, ty - 13.97, deck_z),
                       (tx + 116.10, ty + 76.96, deck_z), (tx - 17.12, ty + 76.96, deck_z)]
    return np.array(points)


def head_points(deck_z=-140.0):
    """A few points well above the deck, as a marker on the head would give."""
    return np.array([(60.0, 40.0, deck_z + 90.0), (300.0, 140.0, deck_z + 60.0), (200.0, 250.0, deck_z + 120.0)])


SIDE = camera_at(eye=(200.0, -420.0, -40.0), target=(200.0, 120.0, -140.0), focal=620.0)
TOP = camera_at(eye=(260.0, -150.0, 520.0), target=(210.0, 130.0, -140.0), focal=900.0)


def noisy(pixels, sigma, seed=7):
    return pixels + np.random.default_rng(seed).normal(0.0, sigma, pixels.shape)


@pytest.mark.parametrize("camera", [SIDE, TOP], ids=["side", "top"])
def test_a_camera_is_recovered_from_points_at_more_than_one_height(camera):
    world = np.vstack([pad_corners(), head_points()])
    solution = solve_camera(world, noisy(camera.project(world), 0.5), WIDTH, HEIGHT)
    assert solution.quality == "good" and solution.rms_px < 1.5
    assert np.linalg.norm(solution.model.position - camera.position) < 20.0
    assert solution.model.focal_px == pytest.approx(camera.focal_px, rel=0.05)
    assert float(solution.model.view_direction @ camera.view_direction) > 0.999
    # Points it was never shown land where the true camera puts them.
    unseen = np.array([(120.0, 60.0, -100.0), (330.0, 200.0, -60.0), (40.0, 250.0, -140.0)])
    assert np.abs(solution.model.project(unseen) - camera.project(unseen)).max() < 4.0
    assert not any("one plane" in warning for warning in solution.warnings)


def test_a_camera_in_front_of_the_deck_shows_the_operators_right_on_the_right():
    front = camera_at(eye=(200.0, 700.0, 100.0), target=(200.0, 120.0, -140.0))
    left, right = front.project([(0.0, 100.0, -140.0), (400.0, 100.0, -140.0)])
    near, far = front.project([(200.0, 250.0, -140.0), (200.0, 0.0, -140.0)])
    assert left[0] < right[0]                 # larger X is further right in the picture
    assert near[1] > far[1]                   # nearer the operator is lower in the picture
    assert not front.mirrored


@pytest.mark.parametrize("mirrored", [False, True])
def test_a_mirrored_picture_is_solved_and_called_what_it_is(mirrored):
    camera = camera_at(eye=(200.0, 650.0, 60.0), target=(200.0, 120.0, -140.0), focal=640.0, mirrored=mirrored)
    for world in (np.vstack([pad_corners(), head_points()]), pad_corners()):      # with depth, and flat
        solution = solve_camera(world, noisy(camera.project(world), 0.3), WIDTH, HEIGHT)
        assert solution.rms_px < 1.0 and solution.model.mirrored is mirrored
        assert np.linalg.norm(solution.model.position - camera.position) < 25.0
        assert any("mirror image" in warning for warning in solution.warnings) is mirrored
        assert solution.to_dict()["model"]["mirrored"] is mirrored


def test_deck_corners_alone_place_the_side_camera_and_say_what_they_cannot_promise():
    world = pad_corners()
    assert planarity_mm(world) < 1e-6
    solution = solve_camera(world, noisy(SIDE.project(world), 0.3), WIDTH, HEIGHT)
    assert solution.rms_px < 1.0
    # On the deck plane the fit is trustworthy.
    on_deck = np.array([(100.0, 100.0, -140.0), (350.0, 30.0, -140.0)])
    assert np.abs(solution.model.project(on_deck) - SIDE.project(on_deck)).max() < 2.0
    assert solution.model.position[2] > -140.0                      # not the mirror image under the deck
    assert any("one plane" in warning for warning in solution.warnings)


def test_a_flat_target_seen_from_straight_above_needs_the_focal_length_or_another_height():
    overhead = camera_at(eye=(200.0, 121.0, 700.0), target=(200.0, 120.0, -140.0), focal=1000.0)
    world = pad_corners()
    pixels = overhead.project(world)
    unknown = solve_camera(world, pixels, WIDTH, HEIGHT)
    assert any("cannot be told apart" in warning for warning in unknown.warnings)
    known = solve_camera(world, pixels, WIDTH, HEIGHT, focal_hint_px=1000.0)
    assert known.model.focal_px == 1000.0
    assert np.linalg.norm(known.model.position - overhead.position) < 5.0
    assert not any("cannot be told apart" in warning for warning in known.warnings)


def test_a_point_marked_in_the_wrong_place_shows_in_the_error_and_names_itself():
    world = np.vstack([pad_corners(), head_points()])
    pixels = SIDE.project(world)
    pixels[5] += (60.0, -45.0)                                       # one careless click
    solution = solve_camera(world, pixels, WIDTH, HEIGHT)
    assert int(np.argmax(solution.residuals_px)) == 5
    assert solution.max_px > 4 * float(np.median(solution.residuals_px))
    assert solution.quality != "good"


def test_points_that_cannot_place_a_camera_are_refused_with_the_reason():
    world, pixels = pad_corners()[:4], SIDE.project(pad_corners()[:4])
    for bad_world, bad_pixels, reason in (
        (world[:3], pixels[:3], "At least 4 points"),
        (world, pixels[:3], "exactly one pixel"),
        ([(0, 0, 0), (10, 0, 0), (20, 0, 0), (30, 0, 0)], pixels, "one line"),
        (world, [(10, 10), (20, 20), (30, 30), (40, 40)], "one line"),
        ([(0, 0, 0), (1, 0, 0), (0, 1, 0), (float("nan"), 1, 0)], pixels, "not a number"),
    ):
        with pytest.raises(PoseError, match=reason):
            solve_camera(bad_world, bad_pixels, WIDTH, HEIGHT)
    with pytest.raises(PoseError, match="picture size"):
        solve_camera(world, pixels, 0, HEIGHT)
    with pytest.raises(PoseError, match="not plausible"):
        solve_camera(world, pixels, WIDTH, HEIGHT, focal_hint_px=5.0)


def test_pixels_that_belong_to_no_real_camera_are_reported_not_fitted_quietly():
    world = np.vstack([pad_corners(), head_points()])
    scrambled = SIDE.project(world)[::-1].copy()                     # every pixel on the wrong point
    try:
        solution = solve_camera(world, scrambled, WIDTH, HEIGHT)
    except PoseError:
        return
    assert solution.quality == "poor" and any("wrong place" in warning for warning in solution.warnings)


def test_a_solved_camera_survives_being_saved_and_loaded():
    world = np.vstack([pad_corners(), head_points()])
    solution = solve_camera(world, SIDE.project(world), WIDTH, HEIGHT)
    saved = solution.to_dict()
    assert saved["quality"] == "good" and len(saved["model"]["matrix"]) == 3
    loaded = CameraModel.from_dict(saved["model"])
    assert np.allclose(loaded.project(world), solution.model.project(world))
    assert saved["model"]["position_mm"] == pytest.approx(list(SIDE.position), abs=1.0)
    assert 60.0 < saved["model"]["horizontal_fov_deg"] < 70.0


def test_rotation_vectors_round_trip_including_a_half_turn():
    for vector in ([0.0, 0.0, 0.0], [0.3, -0.2, 0.9], [0.0, math.pi, 0.0], [math.pi / math.sqrt(2)] * 2 + [0.0]):
        rotation = rotation_from_vector(np.array(vector))
        assert np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-9)
        assert np.allclose(rotation_from_vector(vector_from_rotation(rotation)), rotation, atol=1e-6)


# -- using a solved camera without an image library ---------------------------


def test_plain_arithmetic_projection_matches_the_camera_model():
    matrix = SIDE.matrix.tolist()
    world = np.vstack([pad_corners(), head_points()])
    expected = SIDE.project(world)
    for point, pixel in zip(world, expected, strict=True):
        u, v, depth = projection.project_point(matrix, point)
        assert (u, v) == pytest.approx(tuple(pixel), abs=1e-6) and depth > 0
    behind = SIDE.position - 50.0 * SIDE.view_direction
    assert projection.project_point(matrix, behind) is None


def test_a_box_projects_to_its_outline_and_a_box_behind_the_camera_to_nothing():
    matrix = SIDE.matrix.tolist()
    box = projection.project_box(matrix, (-7.12, -3.97, -140.0), (126.10, 86.96, -125.0))
    assert len(box["corners"]) == 8 and 4 <= len(box["outline"]) <= 6
    assert projection.polygon_area(box["outline"]) > 500.0
    xs = [x for x, _ in box["corners"]]
    assert min(x for x, _ in box["outline"]) == pytest.approx(min(xs))
    assert projection.project_box(matrix, (150.0, -900.0, -100.0), (250.0, -300.0, 0.0)) is None


def test_hull_area_and_clipping_are_right_on_shapes_with_known_answers():
    square = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
    assert projection.convex_hull(square + [(5.0, 5.0), (2.0, 8.0)]) == square
    assert projection.polygon_area(square) == 100.0
    assert projection.convex_hull([(1.0, 1.0)]) == [(1.0, 1.0)]
    half_out = [(-10.0, 0.0), (10.0, 0.0), (10.0, 10.0), (-10.0, 10.0)]
    assert projection.visible_fraction(half_out, 100, 100) == pytest.approx(0.5)
    assert projection.visible_fraction(square, 100, 100) == 1.0
    assert projection.visible_fraction([(200.0, 200.0), (300.0, 200.0), (300.0, 300.0)], 100, 100) == 0.0
    assert projection.visible_fraction([(1.0, 1.0), (1.0, 1.0), (1.0, 1.0)], 100, 100) == 0.0
