"""The catalogue of measured levels: how high known volumes stand in a kind of tip.

The tips here are made up, with bores whose volume at each height is known
exactly, so each test can say how far a volume read from the catalogue is
from the truth. Pictures, where a test needs them, are drawn.
"""

from __future__ import annotations

import json
import math

import cv2
import numpy as np
import pytest

from pybravo.vision import liquid_level, tip_levels
from tests import test_liquid_level as drawn
from tests import test_tip_view as straightening


def cone_ul(height_mm, end_mm=0.35, widens=0.045):
    """Microlitres below a height in a bore that widens evenly from its end: a small tip."""
    low, high = end_mm / 2.0, end_mm / 2.0 + widens * height_mm
    return math.pi * height_mm * (low * low + low * high + high * high) / 3.0


def nozzle_and_body_ul(height_mm):
    """A larger tip: a narrow nozzle for six millimetres, then a body that opens out quickly."""
    if height_mm <= 6.0:
        return cone_ul(height_mm, 0.5, 0.04)
    return cone_ul(6.0, 0.5, 0.04) + cone_ul(height_mm - 6.0, 0.98, 0.16)


def height_of(volume_ul, bore):
    low, high = 0.0, 60.0
    for _ in range(60):
        middle = 0.5 * (low + high)
        low, high = (middle, high) if bore(middle) < volume_ul else (low, middle)
    return 0.5 * (low + high)


def measured(volumes, bore=cone_ul, repeats=1):
    return tip_levels.Catalogue("side", "st_10ul", [tip_levels.Level(volume, height_of(volume, bore), seen=16, count=16)
                                                    for volume in volumes for _ in range(repeats)])


@pytest.fixture
def level_file(tmp_path, monkeypatch):
    path = tmp_path / "tip_levels.local.yaml"
    monkeypatch.setenv("PYBRAVO_TIP_LEVEL_FILE", str(path))
    return path


def test_a_height_between_measured_levels_gives_the_volume_without_knowing_the_tips_shape():
    catalogue = measured([1, 2, 3, 5, 7, 10])

    for true_ul in (1.4, 2.5, 4.0, 6.0, 8.5):
        read = catalogue.volume_for(height_of(true_ul, cone_ul))
        assert read.how == "between"
        assert read.volume_ul == pytest.approx(true_ul, rel=0.02)
    assert catalogue.height_for(4.0) == pytest.approx(height_of(4.0, cone_ul), rel=0.01)


def test_a_height_at_a_measured_level_is_that_volume():
    catalogue = measured([1, 2, 5, 10])

    read = catalogue.volume_for(height_of(5.0, cone_ul) + 0.1)

    assert read.how == "measured"
    assert read.volume_ul == pytest.approx(5.0, rel=0.03)
    assert "5 uL" in read.note


def test_a_larger_tip_with_a_nozzle_and_a_body_is_read_from_its_own_levels():
    catalogue = measured([1, 2, 2.6, 3.5, 5, 8, 12, 20, 30, 45, 60, 70], bore=nozzle_and_body_ul)

    for true_ul in (1.5, 3.0, 10.0, 25.0, 50.0, 65.0):
        read = catalogue.volume_for(height_of(true_ul, nozzle_and_body_ul))
        assert read.volume_ul == pytest.approx(true_ul, rel=0.04)


def test_where_a_tip_changes_shape_between_two_levels_the_volume_read_there_is_poorer():
    """The nozzle gives way to the body at 2.7 uL. With no level near it, a reading just past it is well out."""
    sparse = measured([2, 5, 8, 12], bore=nozzle_and_body_ul)
    closer = measured([2, 2.6, 3.5, 5, 8, 12], bore=nozzle_and_body_ul)
    just_past = height_of(3.0, nozzle_and_body_ul)

    assert abs(sparse.volume_for(just_past).volume_ul - 3.0) > 0.15
    assert closer.volume_for(just_past).volume_ul == pytest.approx(3.0, rel=0.03)


def test_a_little_past_the_outermost_levels_is_read_and_said_to_be_and_far_past_is_not_read():
    catalogue = measured([2, 5, 10])
    top = height_of(10.0, cone_ul)

    a_little = catalogue.volume_for(1.05 * top)
    far = catalogue.volume_for(1.5 * top)
    below = catalogue.volume_for(0.5 * height_of(2.0, cone_ul))

    assert a_little.how == "past" and a_little.volume_ul == pytest.approx(cone_ul(1.05 * top), rel=0.05)
    assert "above the highest level" in a_little.note
    assert far.volume_ul is None and "above the highest level measured, 10 uL" in far.note
    assert below.volume_ul is None and "below the lowest level" in below.note
    assert catalogue.height_for(12.0) is None


def test_with_one_level_a_volume_near_it_is_told_roughly_with_its_bounds_and_further_off_not_at_all():
    catalogue = measured([5])
    level = height_of(5.0, cone_ul)

    at = catalogue.volume_for(level + 0.1)
    near = catalogue.volume_for(1.06 * level)
    far = catalogue.volume_for(1.4 * level)

    assert at.how == "measured" and at.volume_ul == pytest.approx(5.0, rel=0.03)
    assert near.how == "one level" and "roughly" in near.note
    assert near.low_ul == pytest.approx(5.0 * 1.06) and near.high_ul == pytest.approx(5.0 * 1.06 ** 3)
    assert near.low_ul < near.volume_ul < near.high_ul
    assert near.low_ul <= cone_ul(1.06 * level) <= near.high_ul           # the truth is within the bounds
    assert far.volume_ul is None
    assert "above the one level measured" in far.note and "Measure more volumes" in far.note
    assert catalogue.height_for(5.0) == pytest.approx(level)
    assert catalogue.height_for(4.0) is None


def test_with_no_levels_nothing_is_told():
    catalogue = tip_levels.Catalogue("side", "st_30ul")

    read = catalogue.volume_for(8.0)

    assert read.volume_ul is None and "No levels have been measured" in read.note
    assert catalogue.volume_for(None).volume_ul is None
    assert catalogue.steps() == [] and catalogue.problems() == []


def test_readings_of_one_volume_stand_at_their_middle_and_disagreeing_ones_are_pointed_out():
    catalogue = measured([2, 5, 10])
    level = height_of(5.0, cone_ul)
    catalogue.levels += [tip_levels.Level(5.0, level + 0.1), tip_levels.Level(5.0, level + 0.9)]

    steps = dict((volume, (height, readings)) for volume, height, readings in catalogue.steps())

    assert steps[5.0] == (pytest.approx(level + 0.1), 3)
    assert any("3 readings of 5 uL differ by 0.9 mm" in problem for problem in catalogue.problems())


def test_levels_out_of_order_are_pointed_out_and_nothing_is_read_from_them():
    catalogue = measured([2, 5, 10])
    catalogue.levels.append(tip_levels.Level(7.0, height_of(4.0, cone_ul)))

    assert any("7 uL reads" in problem and "no higher than 5 uL" in problem for problem in catalogue.problems())
    with pytest.raises(tip_levels.LevelError, match="not in order"):
        catalogue.volume_for(6.0)


def test_levels_measured_two_ways_are_pointed_out():
    catalogue = measured([2, 5])
    catalogue.levels.append(tip_levels.Level(10.0, height_of(10.0, cone_ul), ends_known=False))

    assert any("ends found in the pictures" in problem for problem in catalogue.problems())


def test_levels_are_kept_by_camera_and_kind_of_tip_and_can_be_forgotten(level_file):
    tip_levels.add(tip_levels.Level(5.0, 10.7, spread_mm=0.3, seen=16, count=16, heights_mm=[10.7, None]), "side", "st_10ul")
    tip_levels.add(tip_levels.Level(2.0, 6.1), "side", "st_10ul")
    tip_levels.add(tip_levels.Level(20.0, 9.0), "side", "st_30ul")
    tip_levels.add(tip_levels.Level(5.0, 11.4))

    small = tip_levels.catalogue("side", "st_10ul")

    assert [(volume, height) for volume, height, _ in small.steps()] == [(2.0, 6.1), (5.0, 10.7)]
    assert small.levels[0].heights_mm == [10.7, None] and small.levels[0].spread_mm == 0.3
    assert [volume for volume, _, _ in tip_levels.catalogue("side", "st_30ul").steps()] == [20.0]
    assert tip_levels.catalogue().camera_id == "any" and tip_levels.catalogue().steps() == [(5.0, 11.4, 1)]
    assert tip_levels.catalogue("top", "st_10ul").levels == []
    assert "Not tracked in git" in level_file.read_text()

    assert tip_levels.forget("side", "st_10ul", 2.0) == 1
    assert tip_levels.forget("side", "st_10ul", 2.0) == 0
    assert [volume for volume, _, _ in tip_levels.catalogue("side", "st_10ul").steps()] == [5.0]
    assert tip_levels.forget("side", "st_30ul") == 1
    assert tip_levels.catalogue("side", "st_30ul").levels == []
    with pytest.raises(ValueError, match="tip id"):
        tip_levels.catalogue("side", "../elsewhere")


def test_a_file_that_cannot_be_read_gives_no_levels_rather_than_an_error(level_file):
    level_file.write_text("cameras: [not, a, mapping", encoding="utf-8")
    assert tip_levels.catalogue("side", "st_10ul").levels == []

    level_file.write_text("cameras:\n  side:\n    tips:\n      st_10ul:\n        levels:\n          - {volume_ul: five}\n"
                          "          - {volume_ul: 5, height_mm: 10.7}\n", encoding="utf-8")
    assert [level.volume_ul for level in tip_levels.catalogue("side", "st_10ul").levels] == [5.0]


def test_a_good_reading_becomes_a_level_and_a_doubtful_one_does_not():
    view = drawn.view_of()
    good = drawn.read(view, drawn.all_tips(view, 8.0))

    level = tip_levels.level_from(good, 5.0, note="first try")

    assert level.volume_ul == 5.0 and level.height_mm == pytest.approx(8.0, abs=0.2)
    assert level.seen == 16 and level.count == 16 and level.ends_known and level.note == "first try"
    assert level.heights_mm == pytest.approx([8.0] * 16, abs=0.3)
    assert json.loads(json.dumps(level.to_dict()))["volume_ul"] == 5.0

    with pytest.raises(tip_levels.LevelError, match="above zero"):
        tip_levels.level_from(good, 0.0)
    with pytest.raises(tip_levels.LevelError, match="No liquid was found"):
        tip_levels.level_from(drawn.read(view, None), 5.0)
    half = {index: 8.0 for index in range(0, 16, 2)}
    with pytest.raises(tip_levels.LevelError, match="Only 8 of the 16 tips"):
        tip_levels.level_from(drawn.read(view, half), 5.0)
    eight = drawn.view_of(count=8, ends_seen=False)
    unknown_ends = drawn.read(eight, drawn.all_tips(eight, 6.0))
    if unknown_ends.height_mm is None:
        with pytest.raises(tip_levels.LevelError, match="ends are not known"):
            tip_levels.level_from(unknown_ends, 5.0)


def test_a_reading_is_turned_into_each_tips_volume_and_drawn_with_them():
    view = drawn.view_of()
    catalogue = tip_levels.Catalogue("side", "st_10ul", [tip_levels.Level(2.0, 5.0), tip_levels.Level(5.0, 8.0),
                                                         tip_levels.Level(10.0, 12.0)])
    liquid = drawn.all_tips(view, 8.0)
    del liquid[9]
    found = drawn.read(view, liquid)

    volumes = catalogue.volumes(found)
    sheet = liquid_level.marked(found, width=900, volumes_ul=[volume.volume_ul for volume in volumes])

    assert volumes[9].volume_ul is None
    assert [volume.volume_ul for index, volume in enumerate(volumes) if index != 9] == pytest.approx([5.0] * 15, rel=0.06)
    assert sheet.shape[1] == 900
    assert not np.array_equal(sheet, liquid_level.marked(found, width=900))


@pytest.fixture(scope="module")
def captures(tmp_path_factory):
    """Folders of pictures as a camera would take them: the tips empty, then with 5 mm, 7 mm and 9 mm of liquid."""
    model = drawn.still_camera()
    folders = {}
    for level in (5.0, 7.0, 9.0):
        folder = tmp_path_factory.mktemp(f"level_{int(level)}")
        cv2.imwrite(str(folder / "before_still_1.png"), straightening.picture(model))
        cv2.imwrite(str(folder / "after_still_1.png"), drawn.with_liquid(model, straightening.picture(model, seed=4), level))
        folders[level] = folder
    return folders


def run(folder, *more):
    from scripts import liquid_in_tips

    return liquid_in_tips.main([*([str(folder)] if folder else []), "--before", "before_still_*.png", "--after",
                                "after_still_*.png", "--camera", "side", "--tip-id", "st_10ul", *more])


def test_the_command_measures_levels_then_reads_volumes_and_says_which_tips_are_out(captures, level_file, tmp_path,
                                                                                   monkeypatch, capsys):
    monkeypatch.setenv("PYBRAVO_TIP_VIEW_FILE", str(tmp_path / "tip_views.local.yaml"))

    # Two volumes are measured: 2 uL stands 5 mm up these tips and 6 uL stands 9 mm up.
    assert run(captures[5.0], "--calibrate-ul", "2") == 0
    assert run(captures[9.0], "--calibrate-ul", "6", "--note", "second") == 0
    said = capsys.readouterr().out
    assert "Kept: 2 uL stands" in said and "Kept: 6 uL stands" in said
    assert "finding one on the before pictures" in said
    kept = tip_levels.catalogue("side", "st_10ul")
    assert [volume for volume, _, _ in kept.steps()] == [2.0, 6.0]
    assert kept.steps()[0][1] == pytest.approx(5.0, abs=0.5) and kept.steps()[1][1] == pytest.approx(9.0, abs=0.5)
    between = kept.volume_for(7.0).volume_ul

    # A reading of 7 mm is then a volume between them, the same for every tip.
    assert run(captures[7.0], "--expect-ul", f"{between:.2f}") == 0
    out = capsys.readouterr().out
    assert "Every tip is within 10% of" in out and "By the measured levels the tips hold" in out
    report = json.loads((captures[7.0] / "liquid-levels" / "liquid_levels.json").read_text())
    assert [step["volume_ul"] for step in report["measured_levels"]] == [2.0, 6.0]
    assert report["volumes"][0]["how"] == "between"
    assert report["volumes"][0]["volume_ul"] == pytest.approx(between, rel=0.1)

    # Meant to be 6 uL: every tip is short, and the command says so and fails.
    assert run(captures[7.0], "--expect-ul", "6") == 1
    assert "Not within 10% of 6 uL: tip 1 (" in capsys.readouterr().err

    assert run(None, "--levels") == 0
    listed = capsys.readouterr().out
    assert "Levels measured for st_10ul tips with camera side" in listed and "2 uL stands" in listed
    assert run(None, "--forget-ul", "2") == 0
    assert "Forgot 1 reading of 2 uL" in capsys.readouterr().out
    assert [volume for volume, _, _ in tip_levels.catalogue("side", "st_10ul").steps()] == [6.0]


def test_the_command_keeps_no_level_from_a_reading_with_no_liquid_and_expects_nothing_without_levels(captures, level_file,
                                                                                                    tmp_path, monkeypatch,
                                                                                                    capsys):
    monkeypatch.setenv("PYBRAVO_TIP_VIEW_FILE", str(tmp_path / "tip_views.local.yaml"))
    from scripts import liquid_in_tips

    empty = liquid_in_tips.main([str(captures[5.0]), "--before", "before_still_*.png", "--after", "before_still_*.png",
                                 "--calibrate-ul", "2"])
    assert empty == 2
    assert "No liquid was found" in capsys.readouterr().err
    assert not level_file.exists()

    assert run(captures[5.0], "--expect-ul", "2") == 2
    assert "none have been measured" in capsys.readouterr().err
