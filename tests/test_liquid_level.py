"""Reading the liquid in a row of tips from a picture before it went in and one after.

Every picture here is drawn, so each test knows where every surface is. The
scene is the hard one: clear tips in front of a busy background that is not
the same in the two pictures, with the head come back a little way from where
it was. Liquid is drawn as it shows in a real picture: a thin bright bar
across the bore at its surface, and the bore a shade darker from there to the
tip's end.
"""

from __future__ import annotations

import json

import cv2
import numpy as np
import pytest

from pybravo.vision import liquid_level, tip_view
from tests import test_tip_view as straightening
from tests.fakes import tips

PITCH_PX = 60.0
PER_MM = PITCH_PX / 4.5
END_ROW = 250.0
# Outlines: how wide a tip is, in pixels, at each height in millimetres above its end.
SMALL = [(0.0, 7.0), (19.0, 30.0)]
LARGE = [(0.0, 8.0), (6.0, 15.0), (8.5, 44.0), (19.0, 48.0)]         # a narrow nozzle below a wide body


def view_of(count=16, height=300, ends_seen=True):
    """A view of tips already upright. ``ends_seen`` is whether it knows the row the tips end on."""
    width = int(round((count - 1 + 2 * tip_view.SIDE_MARGIN_PITCHES) * PITCH_PX))
    return tip_view.TipView(matrix=np.eye(3), width=width, height=height, count=count, end_row=END_ROW,
                            pitch_px=PITCH_PX, px_per_mm=PER_MM, source_width=width, source_height=height,
                            ends_seen=ends_seen)


def behind(view, arrangement):
    """What is behind the tips: a busy scene out of focus, and a printed card in focus under their ends.

    Each ``arrangement`` puts the out-of-focus things somewhere else and the
    light differently, as a deck looks after things on it have been moved. The
    card stays where it is.
    """
    rng = np.random.default_rng(arrangement)
    scene = np.full((view.height, view.width), 100.0, np.float32)
    for _ in range(45):
        x, y = rng.uniform(0, view.width), rng.uniform(0, view.height)
        w, h = rng.uniform(15, 160), rng.uniform(8, 70)
        cv2.rectangle(scene, (int(x), int(y)), (int(x + w), int(y + h)), float(rng.uniform(30, 200)), -1)
    for _ in range(6):                                           # cables
        start, end = rng.uniform(0, view.width, 2), rng.uniform(0, view.height, 2)
        cv2.line(scene, (int(start[0]), int(end[0])), (int(start[1]), int(end[1])), float(rng.uniform(20, 70)), 5)
    scene = cv2.GaussianBlur(scene, (0, 0), 4.0)
    card = np.random.default_rng(99).uniform(0, 1, (6, 40)) > 0.5
    left, top = int(0.3 * view.width), int(END_ROW - 18)
    for (row, column), dark in np.ndenumerate(card):
        cv2.rectangle(scene, (left + column * 9, top + row * 9), (left + column * 9 + 8, top + row * 9 + 8),
                      40.0 if dark else 215.0, -1)
    return scene * float(rng.uniform(0.9, 1.1))


def wide_at(outline, height_mm):
    return float(np.interp(height_mm, [at for at, _ in outline], [wide for _, wide in outline]))


def drawn(view, scene, *, liquid=None, moved=(0.0, 0.0), slope=0.0, outline=SMALL, frames=4, seed=1,
          line_behind=None):
    """Pictures of the tips in front of a scene. ``liquid`` maps a tip's index to millimetres of liquid in it.

    ``moved`` is how far right and down the tips are from where the view has
    them, ``slope`` how many rows lower each tip's end is than the one before.
    """
    liquid = liquid or {}
    result = scene.copy()
    if line_behind is not None:                                  # something level and in focus behind every tip
        cv2.line(result, (0, int(line_behind)), (view.width, int(line_behind)), 190.0, 1)
        result = cv2.GaussianBlur(result, (0, 0), 0.5)
    fine = 8
    top_mm = (END_ROW + 40) / PER_MM
    heights = sorted({at for at, _ in outline if at < top_mm} | {top_mm})

    def place(column, end, height_mm, across_px):
        return [(column + across_px) * fine, (end - height_mm * PER_MM) * fine]

    for index in range(view.count):
        column = view.tip_column(index) + moved[0]
        end = END_ROW + slope * index + moved[1]
        left = [place(column, end, at, -0.5 * wide_at(outline, at)) for at in heights]
        right = [place(column, end, at, 0.5 * wide_at(outline, at)) for at in heights]
        body = np.zeros(result.shape, np.float32)
        cv2.fillPoly(body, [np.round(np.array(left + right[::-1])).astype(np.int32)], 1.0, cv2.LINE_AA, 3)
        result = result * (1.0 - 0.3 * body) + 205.0 * 0.3 * body          # clear plastic, washed towards pale
        walls = np.zeros(result.shape, np.float32)
        for wall in (left, right):
            # A thin strip, not a drawn line: a line is put on whole pixels, and the tips move by less.
            strip = [[x - 0.5 * fine, y] for x, y in wall] + [[x + 0.5 * fine, y] for x, y in wall[::-1]]
            cv2.fillPoly(walls, [np.round(np.array(strip)).astype(np.int32)], 1.0, cv2.LINE_AA, 3)
        result += 45.0 * cv2.GaussianBlur(walls, (0, 0), 0.8) * np.where(result > 128, -1.0, 1.0)
        level = liquid.get(index)
        if level:
            in_liquid = [at for at in heights if at < level] + [level]
            bore_left = [place(column, end, at, -0.3 * wide_at(outline, at)) for at in in_liquid]
            bore_right = [place(column, end, at, 0.3 * wide_at(outline, at)) for at in in_liquid]
            bore = np.zeros(result.shape, np.float32)
            cv2.fillPoly(bore, [np.round(np.array(bore_left + bore_right[::-1])).astype(np.int32)], 1.0, cv2.LINE_AA, 3)
            result -= 14.0 * bore
            # Liquid in a bore is a lens: it gathers the light into a streak down the middle.
            streak = np.zeros(result.shape, np.float32)
            cv2.line(streak, tuple(np.round(place(column, end, level, 0.0)).astype(int)),
                     tuple(np.round(place(column, end, 0.0, 0.0)).astype(int)), 1.0, 1, cv2.LINE_AA, 3)
            result += 22.0 * cv2.GaussianBlur(streak, (0, 0), 0.7)
            bar = np.zeros(result.shape, np.float32)
            cv2.line(bar, tuple(np.round(bore_left[-1]).astype(int)), tuple(np.round(bore_right[-1]).astype(int)), 1.0, 1,
                     cv2.LINE_AA, 3)
            result += 40.0 * cv2.GaussianBlur(bar, (0, 0), 0.6)
    result = cv2.GaussianBlur(result, (0, 0), 0.7)
    noise = np.random.default_rng(seed).normal(0.0, 2.5, (frames, *result.shape, 3))
    return np.clip(result[None, :, :, None] + noise, 0, 255).astype(np.uint8)


def all_tips(view, level):
    return dict.fromkeys(range(view.count), level)


def read(view, liquid, *, moved=(1.3, -0.6), slope=0.0, outline=SMALL, frames=4, same_scene=False, line_behind=None):
    before = drawn(view, behind(view, 1), slope=slope, outline=outline, frames=frames, seed=1)
    after = drawn(view, behind(view, 1 if same_scene else 2), liquid=liquid, moved=moved, slope=slope, outline=outline,
                  frames=frames, seed=2, line_behind=line_behind)
    return liquid_level.liquid_levels(before, after, view)


def test_every_tip_is_read_on_its_own_though_the_background_changed_and_the_head_came_back_elsewhere():
    view = view_of()

    found = read(view, all_tips(view, 8.0))

    assert found.liquid
    assert [tip.seen for tip in found.tips] == [True] * 16
    assert [tip.height_mm for tip in found.tips] == pytest.approx([8.0] * 16, abs=0.3)
    assert found.height_mm == pytest.approx(8.0, abs=0.2)
    assert found.spread_mm < 0.2
    assert found.moved_right_px == pytest.approx(1.3, abs=0.4)
    # Rows are the after picture's: the surfaces are where they were drawn there.
    rows = [tip.surface_row for tip in found.tips]
    assert float(np.median(rows)) == pytest.approx(END_ROW - 0.6 - 8.0 * PER_MM, abs=1.0)
    assert rows == pytest.approx([END_ROW - 0.6 - 8.0 * PER_MM] * 16, abs=3.0)


def test_empty_tips_show_no_liquid_whatever_changed_behind_them():
    view = view_of()

    found = read(view, None)

    assert not found.liquid
    assert [tip.seen for tip in found.tips] == [False] * 16
    assert found.height_mm is None
    assert any("No liquid surface" in note for note in found.notes)


def test_a_row_that_is_not_level_in_the_picture_is_read_along_its_slope():
    """A view found without a plain card behind the tips is not quite level and does not know the ends."""
    view = view_of(height=360, ends_seen=False)

    found = read(view, all_tips(view, 10.0), slope=3.0)

    assert [tip.seen for tip in found.tips] == [True] * 16
    assert [tip.height_mm for tip in found.tips] == pytest.approx([10.0] * 16, abs=0.3)
    assert found.surface[1] == pytest.approx(3.0, abs=0.15)
    assert found.ends[1] == pytest.approx(3.0, abs=0.15)


def test_ends_the_view_does_not_know_are_found_in_the_pictures_and_said_to_be_less_exact():
    view = view_of(ends_seen=False)

    found = read(view, all_tips(view, 8.0))

    assert [tip.height_mm for tip in found.tips] == pytest.approx([8.0] * 16, abs=0.35)
    assert found.ends[0] == pytest.approx(END_ROW - 0.6, abs=2.5)
    assert any("found in these pictures" in note for note in found.notes)


def test_ends_lost_in_what_is_behind_them_give_no_wrong_heights():
    """Eight tips with a printed card behind most of their ends: the card's edge is plainer than the ends."""
    view = view_of(count=8, ends_seen=False)

    found = read(view, all_tips(view, 6.0))

    assert found.liquid
    if found.height_mm is None:
        assert any("could not be made out" in note for note in found.notes)
    else:
        assert found.height_mm == pytest.approx(6.0, abs=0.4)


def test_a_tip_that_drew_short_is_not_given_the_others_level():
    view = view_of()
    liquid = all_tips(view, 8.0) | {4: 5.0}

    found = read(view, liquid)

    short = found.tips[4]
    assert not short.seen
    assert short.surface_row is None and short.height_mm is None
    assert "where the other tips have theirs" in short.note
    assert sum(tip.seen for tip in found.tips) == 15
    assert found.height_mm == pytest.approx(8.0, abs=0.2)
    assert any("[5]" in note for note in found.notes)


def test_a_tip_that_drew_nothing_is_given_no_level():
    view = view_of()
    liquid = all_tips(view, 8.0)
    del liquid[9]

    found = read(view, liquid)

    empty = found.tips[9]
    assert not empty.seen
    assert empty.surface_row is None and empty.height_mm is None
    assert sum(tip.seen for tip in found.tips) == 15
    assert found.height_mm == pytest.approx(8.0, abs=0.2)
    assert any("[10]" in note and "not proof" in note for note in found.notes)


def test_a_level_line_behind_every_tip_is_not_a_liquid_surface():
    view = view_of()

    found = read(view, None, line_behind=120)

    assert not found.liquid
    assert not any(tip.seen for tip in found.tips)


@pytest.mark.parametrize(("level", "least_seen"), [(4.0, 12), (12.0, 16)], ids=["in the nozzle", "in the body"])
def test_larger_tips_are_read_without_being_told_their_shape(level, least_seen):
    """A narrow nozzle below a wide body. In the nozzle the bore is a few pixels wide and some surfaces are missed."""
    view = view_of()

    found = read(view, all_tips(view, level), outline=LARGE)

    assert sum(tip.seen for tip in found.tips) >= least_seen
    assert [tip.height_mm for tip in found.tips if tip.seen] == pytest.approx([level] * sum(tip.seen for tip in found.tips),
                                                                             abs=0.35)
    assert found.height_mm == pytest.approx(level, abs=0.2)


def test_a_row_of_eight_tips_is_read_as_well():
    view = view_of(count=8)

    found = read(view, all_tips(view, 6.0))

    assert sum(tip.seen for tip in found.tips) >= 6
    assert found.height_mm == pytest.approx(6.0, abs=0.25)


def test_one_picture_each_is_enough():
    view = view_of()

    found = read(view, all_tips(view, 8.0), frames=1)

    assert sum(tip.seen for tip in found.tips) >= 14
    assert found.height_mm == pytest.approx(8.0, abs=0.25)


def test_tips_far_from_where_they_were_are_not_compared():
    view = view_of()

    with pytest.raises(liquid_level.LiquidError, match="not where they were"):
        read(view, all_tips(view, 8.0), moved=(0.45 * PITCH_PX, 0.0))


def test_pictures_with_nothing_in_focus_are_not_compared():
    view = view_of()
    flat = np.full((view.height, view.width, 3), 90, np.uint8)

    with pytest.raises(liquid_level.LiquidError, match="in focus"):
        liquid_level.liquid_levels(flat, flat, view)


def test_pictures_of_another_size_are_refused():
    view = view_of()
    before = drawn(view, behind(view, 1), frames=1)

    with pytest.raises(liquid_level.LiquidError, match="size"):
        liquid_level.liquid_levels(before, before[:, :-10], view)
    with pytest.raises(liquid_level.LiquidError):
        liquid_level.liquid_levels(before, np.zeros((view.height, view.width), np.uint8), view)


def test_the_result_is_plain_data_and_can_be_drawn():
    view = view_of()
    found = read(view, all_tips(view, 8.0))

    told = json.loads(json.dumps(found.to_dict(), allow_nan=False))
    sheet = liquid_level.marked(found, width=900)

    assert told["liquid"] is True and len(told["tips"]) == 16
    assert told["tips"][0]["height_mm"] == pytest.approx(8.0, abs=0.3)
    assert sheet.shape[1] == 900 and sheet.dtype == np.uint8
    # The marks stay clear of the bores, so the surfaces can still be checked by eye.
    unmarked = liquid_level.marked(liquid_level.LiquidLevels(view, [liquid_level.TipLevel(k + 1) for k in range(16)],
                                                             False, None, None, None, None, found.moved_right_px,
                                                             found.columns, before=found.before, after=found.after,
                                                             changed=found.changed), width=900)
    scale = 900 / view.width
    tall = int(round(view.height * scale))
    after_panel = slice(34 + tall + 34, 34 + tall + 34 + tall)
    for column in found.columns:
        bore = slice(int((column - 5) * scale), int((column + 5) * scale))
        assert np.array_equal(sheet[after_panel, bore], unmarked[after_panel, bore])
    assert not np.array_equal(sheet[after_panel], unmarked[after_panel])


def with_liquid(model, picture, level, row=straightening.ROW):
    """A camera's picture of the tips with so many millimetres of liquid drawn into every one of them."""
    after = picture.astype(np.float32)
    for index in range(row["count"]):
        outline = [(0.0, row["end_mm"]), (level, row["end_mm"] + (row["top_mm"] - row["end_mm"]) * level / row["length_mm"])]
        left = model.project(np.array([tips.tip_point(row, index, at, -0.3 * wide) for at, wide in outline]))
        right = model.project(np.array([tips.tip_point(row, index, at, 0.3 * wide) for at, wide in outline]))
        bore = np.zeros(after.shape[:2], np.float32)
        cv2.fillPoly(bore, [np.round(np.vstack([left, right[::-1]]) * 8).astype(np.int32)], 1.0, cv2.LINE_AA, 3)
        bar = np.zeros(after.shape[:2], np.float32)
        cv2.line(bar, tuple(np.round(left[-1] * 8).astype(int)), tuple(np.round(right[-1] * 8).astype(int)), 1.0, 1,
                 cv2.LINE_AA, 3)
        streak = np.zeros(after.shape[:2], np.float32)
        middle = model.project(np.array([tips.tip_point(row, index, at) for at in (0.0, level)]))
        cv2.line(streak, tuple(np.round(middle[0] * 8).astype(int)), tuple(np.round(middle[1] * 8).astype(int)), 1.0, 1,
                 cv2.LINE_AA, 3)
        after += (-14.0 * cv2.GaussianBlur(bore, (0, 0), 0.7) + 22.0 * cv2.GaussianBlur(streak, (0, 0), 0.7)
                  + 40.0 * cv2.GaussianBlur(bar, (0, 0), 0.7))[..., None]
    return np.clip(after, 0, 255).astype(np.uint8)


def still_camera():
    """A camera whose picture is the size of a real camera's larger still."""
    return straightening.camera(width=1600, focal=940.0)


def test_through_a_camera_the_view_found_on_the_empty_tips_reads_the_liquid():
    """The whole chain: a camera's picture, straightened by the view found on it, then read."""
    model = still_camera()
    empty = straightening.picture(model)
    view = tip_view.tip_view(empty, straightening.COUNT, straightening.PITCH_MM, focal_px=model.focal_px)
    level = 7.0
    after = with_liquid(model, straightening.picture(model, seed=4), level)

    found = liquid_level.liquid_levels(empty, after, view)

    assert found.liquid
    assert sum(tip.seen for tip in found.tips) >= 15
    assert found.height_mm == pytest.approx(level, abs=0.5)


def test_the_command_reads_a_folder_of_pictures_and_writes_a_picture_and_a_report(tmp_path, capsys):
    from scripts import liquid_in_tips

    model = still_camera()
    empty = straightening.picture(model)
    for number, seed in enumerate((3, 5), start=1):
        cv2.imwrite(str(tmp_path / f"before_still_{number}.png"), straightening.picture(model, seed=seed))
    cv2.imwrite(str(tmp_path / "after_still_1.png"), straightening.picture(model, seed=4))

    done = liquid_in_tips.main([str(tmp_path), "--before", "before_still_*.png", "--after", "after_still_*.png"])

    said = capsys.readouterr().out
    report = json.loads((tmp_path / "liquid-levels" / "liquid_levels.json").read_text())
    assert done == 0
    assert report["liquid"] is False and report["captures"]["before"] == 2
    assert "No liquid surface was found" in said
    assert cv2.imread(str(tmp_path / "liquid-levels" / "liquid_levels.png")).shape[1] == 1500
    assert empty.shape == (1200, 1600, 3)


def test_the_command_says_plainly_when_there_are_no_pictures(tmp_path, capsys):
    from scripts import liquid_in_tips

    assert liquid_in_tips.main([str(tmp_path)]) == 2
    assert "No pictures named before_still_*.jpg" in capsys.readouterr().err
