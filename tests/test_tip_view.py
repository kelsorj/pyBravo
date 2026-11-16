"""Straightening a camera's view of a row of tips.

Every picture here is drawn: a deck with printed cards on it, as busy a
background as the real one, with a row of clear tips hanging in front
(``tests/fakes/tips.py``). So each test knows exactly where every tip is and
can say how far out the straightened picture is.
"""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from pybravo.vision import tip_view
from tests.fakes import cards, render, tips
from tests.test_card_reader import ORIGINS, PADS
from tests.test_vision_pose import camera_at

COUNT, PITCH_MM = 16, 4.5
# The row of tips hangs over position 5, its ends a few millimetres above the card there.
ROW = tips.tip_row(first=[ORIGINS[5][0] + 40.0, ORIGINS[5][1] + 6.0, ORIGINS[5][2] + 4.0], count=COUNT, pitch_mm=PITCH_MM)
MIDDLE = tips.tip_point(ROW, (COUNT - 1) / 2.0, 8.0)


def camera(side=0.3, up=20.0, away=68.0, width=800, focal=470.0, roll_deg=0.0, mirrored=False):
    """A camera close to the row of tips, a little above and to one side, as the real one is.

    At this distance the sixteen tips fill about six tenths of the picture's width.
    """
    eye = MIDDLE + np.array([-away, side * 20.0, up])
    model = camera_at(eye, MIDDLE, focal=focal, width=width, height=width * 3 // 4, mirrored=mirrored)
    if roll_deg:
        angle = np.radians(roll_deg)
        roll = np.array([[np.cos(angle), -np.sin(angle), 0.0], [np.sin(angle), np.cos(angle), 0.0], [0.0, 0.0, 1.0]])
        model.rotation = roll @ model.rotation
        model.translation = roll @ model.translation
    return model


def picture(model, row=ROW, with_tips=True, backdrop=True, seed=3):
    """The deck with cards on it and the tips in front, with or without a plain dark card behind the tips."""
    boxes = list(PADS)
    if backdrop:
        # A black card standing a little way behind the row, a good deal wider and taller than it.
        first, last = tips.tip_point(row, -7.0, 0.0), tips.tip_point(row, row["count"] + 6.0, 0.0)
        boxes.append(render.box([first[0] + 22.0, min(first[1], last[1]), first[2] - 30.0],
                                [first[0] + 24.0, max(first[1], last[1]), first[2] + row["length_mm"] + 15.0],
                                colour=(20, 18, 22)))
    image = render.render(model, boxes)
    for position in (2, 4, 5, 6, 8):
        image = cards.place_card(image, model, position, ORIGINS[position])
    if backdrop:
        # The card stands in front of whatever was drawn on the deck behind it.
        image = np.where(render.render(model, boxes[-1:], background=255)[..., :1] < 60, render.render(model, boxes[-1:]), image)
    if not with_tips:
        return image
    return tips.draw_tips(image, model, row, body=0.75 if backdrop else 0.3, seed=seed)


def bent(image, strength):
    """The picture as a lens that bends straight lines gives it: squeezed towards the middle, more so further out."""
    height, width = image.shape[:2]
    across, down = np.meshgrid(np.arange(width, dtype=np.float32), np.arange(height, dtype=np.float32))
    u, v = (across - (width - 1) / 2.0) / (width / 2.0), (down - (height - 1) / 2.0) / (width / 2.0)
    grow = 1.0 + strength * (u * u + v * v)                # what is seen at one distance from the middle was further out
    return cv2.remap(image, (u * grow * (width / 2.0) + (width - 1) / 2.0).astype(np.float32),
                     (v * grow * (width / 2.0) + (height - 1) / 2.0).astype(np.float32), cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_REPLICATE)


def bent_place(pixel, strength, width, height):
    """Where a place in the true picture is in the bent one."""
    middle, half = np.array([(width - 1) / 2.0, (height - 1) / 2.0]), width / 2.0
    true = (np.asarray(pixel, float) - middle) / half
    seen = true.copy()
    for _ in range(20):
        seen = true / (1.0 + strength * float(seen @ seen))
    return seen * half + middle


def where(view, model, index, height_mm, row=ROW, bend=0.0):
    """Where a point on a tip lands in the straightened picture."""
    pixel = model.project(tips.tip_point(row, index, height_mm).reshape(1, 3))[0]
    if bend:
        pixel = bent_place(pixel, bend, model.width, model.height)
    scale_x, scale_y = model.width / view.source_width, model.height / view.source_height
    return view.to_straight([[pixel[0] / scale_x, pixel[1] / scale_y]])[0]


def check_straight(view, model, row=ROW, columns_px=2.0, level_mm=0.35, ends_mm=0.6, scale=0.08, bend=0.0):
    """The straightened picture has every tip upright on its own column, the ends level, and a true scale."""
    count = row["count"]
    ends = np.array([where(view, model, k, 0.0, row, bend) for k in range(count)])
    higher = np.array([where(view, model, k, 8.0, row, bend) for k in range(count)])
    expected = np.array([view.tip_column(k) for k in range(count)])
    if np.abs(ends[:, 0] - expected[::-1]).max() < np.abs(ends[:, 0] - expected).max():
        expected = expected[::-1]            # which end of the row is tip 0 cannot be told from a picture
    assert np.abs(ends[:, 0] - expected).max() < columns_px + 1.0           # each tip on its column at its end...
    assert np.abs(higher[:, 0] - expected).max() < columns_px              # ...and 8 mm up: upright
    assert np.ptp(ends[:, 1]) < level_mm * view.px_per_mm                  # the ends are level
    assert abs(float(np.median(ends[:, 1])) - view.end_row) < ends_mm * view.px_per_mm
    seen_scale = float(np.median(ends[:, 1] - higher[:, 1])) / 8.0          # rows to the millimetre along a tip
    assert seen_scale == pytest.approx(view.px_per_mm, rel=scale)
    assert view.pitch_px == pytest.approx(row["pitch_mm"] * view.px_per_mm)


def right_or_refused(image, model, row=ROW, **limits):
    """With something busy behind the tips the finder may give up. What it may not do is give a wrong answer."""
    try:
        view = tip_view.tip_view(image, row["count"], row["pitch_mm"], focal_px=model.focal_px)
    except tip_view.TipViewError:
        return None
    check_straight(view, model, row=row, **limits)
    return view


MODEL = camera()
PICTURE = picture(MODEL)


def test_a_row_of_tips_in_front_of_a_dark_card_is_found_and_straightened():
    view = tip_view.tip_view(PICTURE, COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    check_straight(view, MODEL)
    assert view.count == COUNT and (view.source_width, view.source_height) == (800, 600)
    assert not any("could not be seen plainly" in note for note in view.notes)       # the ends were seen, each one
    straight = tip_view.straighten(PICTURE, view)
    assert straight.shape[:2] == (view.height, view.width)
    assert view.width == pytest.approx((COUNT - 1 + 2 * tip_view.SIDE_MARGIN_PITCHES) * view.pitch_px, abs=1.0)
    assert view.end_row < view.height                                   # a little is kept below the ends
    # It reaches up the tips as far as they can be seen, and no further: not into the blank picture above them.
    assert min(where(view, MODEL, k, 0.8 * ROW["length_mm"])[1] for k in (0, COUNT - 1)) > 0.0
    assert view.height < (ROW["length_mm"] + 8.0) * view.px_per_mm


def test_a_tilted_camera_is_put_level_and_the_tilt_is_reported():
    for roll in (-4.0, 3.0):
        model = camera(roll_deg=roll)
        view = tip_view.tip_view(picture(model), COUNT, PITCH_MM, focal_px=model.focal_px)
        check_straight(view, model)
        # In the picture as taken, the line of the tip ends really was on this slope.
        ends = model.project(np.array([tips.tip_point(ROW, 0, 0.0), tips.tip_point(ROW, COUNT - 1, 0.0)]))
        true_tilt = np.degrees(np.arctan2(ends[1][1] - ends[0][1], ends[1][0] - ends[0][0]))
        assert (view.tilt_deg + 90.0) % 180.0 - 90.0 == pytest.approx((true_tilt + 90.0) % 180.0 - 90.0, abs=0.4)


def test_a_camera_looking_along_the_row_at_an_angle_is_straightened_too():
    for side in (-1.5, 1.8):
        model = camera(side=side)
        view = tip_view.tip_view(picture(model), COUNT, PITCH_MM, focal_px=model.focal_px)
        check_straight(view, model, scale=0.1)
        assert view.fan_deg > 2.0                                       # the tips did fan out in that picture


def test_a_lens_that_bends_straight_lines_still_gets_every_tip_end_onto_one_row():
    """No flat transform can do it: the ends lie on a curve in the picture. Each column is slid by its own amount."""
    bend = 0.08                                                        # a wide lens: lines near the edge bow by 8 %
    image = bent(PICTURE, bend)
    view = tip_view.tip_view(image, COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    check_straight(view, MODEL, bend=bend, columns_px=3.0, level_mm=0.12)
    assert len(view.sag) == COUNT
    # Without the slide the same picture is plainly not level.
    flat = tip_view.TipView.from_dict({**view.to_dict(), "sag": []})
    slid = np.array([where(view, MODEL, k, 0.0, bend=bend)[1] for k in range(COUNT)])
    only_flattened = np.array([where(flat, MODEL, k, 0.0, bend=bend)[1] for k in range(COUNT)])
    assert np.ptp(only_flattened) > 0.15 * view.px_per_mm and np.ptp(only_flattened) > 2.0 * np.ptp(slid)
    # The slide is part of the view: saved with it, undone by it, and applied to the picture.
    again = tip_view.TipView.from_dict(view.to_dict())
    assert again.sag == pytest.approx(view.sag) and np.array_equal(tip_view.straighten(image, again), tip_view.straighten(image, view))
    places = np.array([[view.tip_column(k), view.end_row - 30.0] for k in (0, 7, 15)])
    assert np.allclose(view.to_straight(view.to_picture(places)), places, atol=1e-6)
    straight = tip_view.straighten(image, view)
    assert straight.shape[:2] == (view.height, view.width)
    seen = tip_view.ends_seen(straight, view)
    assert np.isfinite(seen).all() and np.abs(seen - view.end_row).max() < 0.1 * view.px_per_mm


def test_a_tip_that_ends_lower_than_the_rest_is_left_off_the_row_and_pointed_out():
    """A tip not pushed fully on is the tip's doing, not the camera's. Straightening must not hide it."""
    row = tips.tip_row(first=ROW["first"], count=COUNT, pitch_mm=PITCH_MM, lower={5: 0.6})
    view = tip_view.tip_view(picture(MODEL, row=row), COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    check_straight(view, MODEL, row=row)                               # the others are level, where they should be
    odd = [note for note in view.notes if "lower than its neighbours" in note]
    assert len(odd) == 1 and odd[0].startswith(("Tip 6 ", "Tip 11 "))    # counted from either end of the row
    assert "0.6" in odd[0] or "0.5" in odd[0] or "0.7" in odd[0]
    assert where(view, MODEL, 5, -0.6, row)[1] - view.end_row > 0.4 * view.px_per_mm


def test_ends_far_from_one_line_are_refused_rather_than_forced_onto_it():
    """Tips sliding off at one end of the row, each lower than the last, are not a lens bending a line."""
    row = tips.tip_row(first=ROW["first"], count=COUNT, pitch_mm=PITCH_MM, lower={12: 1.0, 13: 2.0, 14: 3.0, 15: 4.0})
    with pytest.raises(tip_view.TipViewError, match="not on one line"):
        tip_view.tip_view(picture(MODEL, row=row), COUNT, PITCH_MM, focal_px=MODEL.focal_px)


def test_a_row_with_tips_missing_at_one_end_is_refused():
    image = PICTURE.copy()
    hidden = MODEL.project(np.array([tips.tip_point(ROW, 11.5, -3.0), tips.tip_point(ROW, 17.0, -3.0),
                                     tips.tip_point(ROW, 17.0, 14.0), tips.tip_point(ROW, 11.5, 14.0)]))
    cv2.fillPoly(image, [np.round(hidden).astype(np.int32)], (20, 18, 22))
    with pytest.raises(tip_view.TipViewError):
        tip_view.tip_view(image, COUNT, PITCH_MM, focal_px=MODEL.focal_px)


def test_a_mirrored_picture_is_straightened_like_any_other():
    model = camera(mirrored=True)
    check_straight(tip_view.tip_view(picture(model), COUNT, PITCH_MM, focal_px=model.focal_px), model)


def test_a_view_found_in_one_size_of_picture_straightens_another_size_of_the_same_view():
    large_model = camera(width=1600, focal=940.0)
    large = picture(large_model)
    view = tip_view.tip_view(large, COUNT, PITCH_MM, focal_px=large_model.focal_px)
    check_straight(view, large_model)
    small_model = camera(width=800, focal=470.0)
    small = picture(small_model)
    from_small = tip_view.straighten(small, view)
    from_large = tip_view.straighten(large, view)
    assert from_small.shape == from_large.shape
    assert float(np.abs(from_small.astype(float) - from_large.astype(float)).mean()) < 12.0   # the same picture, less sharp
    with pytest.raises(tip_view.TipViewError, match="different shape"):
        tip_view.scaled(view, 800, 500)


def test_without_the_cameras_angle_of_view_the_picture_is_still_straight_and_says_what_was_assumed():
    view = tip_view.tip_view(PICTURE, COUNT, PITCH_MM)
    check_straight(view, MODEL, scale=0.25)                              # level and upright do not depend on it
    assert any("angle of view is not known" in note for note in view.notes)


def test_with_a_busy_background_the_answer_is_right_or_there_is_none():
    for model in (MODEL, camera(roll_deg=3.0), camera(side=-1.5)):
        view = right_or_refused(picture(model, backdrop=False), model, level_mm=1.5, ends_mm=1.5, scale=0.12)
        if view is not None:
            assert any("could not be seen plainly" in note for note in view.notes)       # and it says how sure it is


def test_a_picture_with_no_tips_is_refused_rather_than_straightened_by_something_else():
    for image in (picture(MODEL, with_tips=False), picture(MODEL, with_tips=False, backdrop=False),
                  np.full((600, 800, 3), 90, np.uint8),
                  np.random.default_rng(4).integers(0, 255, (600, 800, 3), dtype=np.uint8)):
        with pytest.raises(tip_view.TipViewError):
            tip_view.tip_view(image, COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    with pytest.raises(tip_view.TipViewError, match="At least three"):
        tip_view.find_tips(PICTURE, 2)


def test_the_wrong_number_of_tips_is_not_made_to_fit():
    """Twelve of sixteen tips is not a row of twelve: there is a tip to spare at one end or the other."""
    for wrong in (12, 15):
        with pytest.raises(tip_view.TipViewError):
            tip_view.tip_view(PICTURE, wrong, PITCH_MM, focal_px=MODEL.focal_px)


def test_a_view_survives_being_saved_and_read_back():
    view = tip_view.tip_view(PICTURE, COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    again = tip_view.TipView.from_dict(view.to_dict())
    assert np.allclose(again.matrix, view.matrix) and again.to_dict() == view.to_dict()
    assert np.array_equal(tip_view.straighten(PICTURE, again), tip_view.straighten(PICTURE, view))


def test_noise_and_a_change_of_light_do_not_move_the_answer():
    first = tip_view.tip_view(PICTURE, COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    darker = np.clip(picture(MODEL, seed=11).astype(float) * 0.8, 0, 255).astype(np.uint8)
    second = tip_view.tip_view(darker, COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    check_straight(second, MODEL)
    places = [[200.0, 250.0], [600.0, 250.0], [400.0, 330.0]]
    assert np.abs(first.to_straight(places) - second.to_straight(places)).max() < 0.3 * first.px_per_mm


# Other tips that fit the same head: longer, with a wide body above a narrow nozzle. Their widths are
# given as the tip is seen from the side, in millimetres; the tips are still 4.5 mm apart.
LARGER_TIPS = {
    "30 uL": {"length_mm": 26.0, "top_mm": 3.4, "end_mm": 0.8, "shoulder": (11.0, 1.9)},
    "70 uL": {"length_mm": 38.0, "top_mm": 4.0, "end_mm": 0.9, "shoulder": (15.0, 2.6)},
    "one cone, nearly touching at the top": {"length_mm": 30.0, "top_mm": 4.2, "end_mm": 0.9},
}


@pytest.mark.parametrize("name", LARGER_TIPS)
def test_larger_tips_on_the_same_head_are_straightened_without_being_told_their_shape(name):
    """Nothing is asked about a tip but how many there are and how far apart. The shape is the picture's business."""
    shape = LARGER_TIPS[name]
    row = tips.tip_row(first=ROW["first"], count=COUNT, pitch_mm=PITCH_MM, **shape)
    # Longer tips fill more of the picture; the camera stands back a little so the head is still in it.
    model = camera(up=24.0, away=78.0)
    view = tip_view.tip_view(picture(model, row=row), COUNT, PITCH_MM, focal_px=model.focal_px)
    check_straight(view, model, row=row)
    assert not any("could not be seen plainly" in note for note in view.notes)        # the ends were seen, each one
    assert not any("than its neighbours" in note for note in view.notes)
    # The picture takes in the tip's wide body, where most of the liquid sits, not just the nozzle it was found by...
    well_up = 0.8 * shape["length_mm"]
    assert min(where(view, model, k, well_up, row)[1] for k in (0, COUNT - 1)) > 0.0
    # ...and stops where the tips go up into the head.
    assert view.height < (shape["length_mm"] + 8.0) * view.px_per_mm


def test_larger_tips_seen_at_an_angle_and_through_a_bending_lens_are_straightened_too():
    row = tips.tip_row(first=ROW["first"], count=COUNT, pitch_mm=PITCH_MM, **LARGER_TIPS["70 uL"])
    model = camera(side=1.0, up=24.0, away=78.0, roll_deg=2.5)
    image = bent(picture(model, row=row), 0.05)
    view = tip_view.tip_view(image, COUNT, PITCH_MM, focal_px=model.focal_px)
    check_straight(view, model, row=row, bend=0.05, columns_px=3.0, level_mm=0.2, scale=0.1)


def test_a_row_of_eight_wider_spaced_tips_is_straightened_as_well():
    row = tips.tip_row(first=[ORIGINS[5][0] + 40.0, ORIGINS[5][1] + 6.0, ORIGINS[5][2] + 4.0], count=8, pitch_mm=9.0,
                       length_mm=22.0, top_mm=4.5, end_mm=0.9)
    view = tip_view.tip_view(picture(MODEL, row=row), 8, 9.0, focal_px=MODEL.focal_px)
    check_straight(view, MODEL, row=row)
