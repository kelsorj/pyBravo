"""The printable deck position cards.

The layout is checked as numbers, and then the PDF itself is read back: it is
rendered to a picture and the markers are found with the same detector a
camera would use. If a card comes out of the generator with a marker in the
wrong place or the wrong number on it, these tests see it.
"""

import importlib.util
from pathlib import Path

import pytest

from pybravo.vision import deck_cards

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "make_deck_cards.py"


def _generator():
    spec = importlib.util.spec_from_file_location("make_deck_cards", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_marker_says_which_position_it_is_on_and_no_two_are_alike():
    seen = {}
    for position in deck_cards.POSITIONS:
        layout = deck_cards.card_layout(position)
        assert layout["markers"][0]["id"] == position and layout["markers"][0]["role"] == "position"
        assert len(layout["markers"]) == 1 + deck_cards.SMALL_MARKERS
        for marker in layout["markers"]:
            assert marker["id"] not in seen, f"marker {marker['id']} is on two cards"
            seen[marker["id"]] = position
            assert deck_cards.decode_marker_id(marker["id"]) == (position, marker["role"])
    assert len(seen) == 9 * 7 and max(seen) < 100          # all within the 100-marker family
    for stray in (0, 18, 19, 99, 100, 106, 250):
        assert deck_cards.decode_marker_id(stray) is None, stray
    assert deck_cards.small_marker_id(3, 4) == 34
    for bad in (0, 10, "3"):
        with pytest.raises(ValueError):
            deck_cards.card_layout(bad)
    with pytest.raises(ValueError):
        deck_cards.card_layout(1, "24")
    with pytest.raises(ValueError):
        deck_cards.small_marker_id(1, 6)


@pytest.mark.parametrize("plate_format", deck_cards.PLATE_FORMATS)
def test_nothing_on_a_card_crowds_anything_else(plate_format):
    layout = deck_cards.card_layout(5, plate_format)
    width, height = layout["width_mm"], layout["height_mm"]
    assert (width, height) == (127.76, 85.48)
    ink = []          # where each thing is printed
    keep_clear = []   # the space each needs to itself
    for marker in layout["markers"]:
        # A marker needs a white margin one cell wide all round it to be read.
        margin = marker["size_mm"] / deck_cards.MARKER_CELLS
        box = (marker["x_mm"], marker["y_mm"], marker["x_mm"] + marker["size_mm"], marker["y_mm"] + marker["size_mm"])
        clear = (box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin)
        assert clear[0] >= 0 and clear[1] >= 0 and clear[2] <= width and clear[3] <= height, marker
        ink.append((f"marker {marker['id']}", box))
        keep_clear.append((f"marker {marker['id']}", clear))
    for target in layout["targets"]:
        radius = deck_cards.TARGET_CLEAR_RADIUS_MM
        clear = (target["x_mm"] - radius, target["y_mm"] - radius, target["x_mm"] + radius, target["y_mm"] + radius)
        assert clear[0] >= 0 and clear[1] >= 0 and clear[2] <= width and clear[3] <= height, target
        assert max(deck_cards.TARGET_RING_DIAMETERS_MM) / 2 < radius
        ink.append((f"target {target['name']}", clear))
        keep_clear.append((f"target {target['name']}", clear))
    # Nothing is printed inside the space another thing needs to itself.
    for owner, a in keep_clear:
        for other, b in ink:
            if owner == other:
                continue
            apart = a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]
            assert apart, f"{other} is printed inside the clear space of {owner}"


def test_the_targets_are_at_the_wells_they_are_named_for():
    for plate_format, a1 in (("96", (14.38, 11.24)), ("384", (12.13, 8.99)), ("1536", (11.005, 7.865))):
        first, far = deck_cards.card_layout(1, plate_format)["targets"]
        assert (first["name"], first["x_mm"], first["y_mm"]) == ("A1", *a1)
        # The opposite corner well mirrors A1 across the middle of the plate.
        assert far["x_mm"] == pytest.approx(127.76 - a1[0]) and far["y_mm"] == pytest.approx(85.48 - a1[1])
    assert deck_cards.card_layout(1, "96")["targets"][1]["name"] == "H12"
    assert deck_cards.card_layout(1, "384")["targets"][1]["name"] == "P24"
    # The far well really is (columns - 1) and (rows - 1) pitches from A1.
    first, far = deck_cards.card_layout(1, "384")["targets"]
    assert far["x_mm"] - first["x_mm"] == pytest.approx(23 * 4.5) and far["y_mm"] - first["y_mm"] == pytest.approx(15 * 4.5)
    first, far = deck_cards.card_layout(1, "96")["targets"]
    assert far["x_mm"] - first["x_mm"] == pytest.approx(11 * 9.0) and far["y_mm"] - first["y_mm"] == pytest.approx(7 * 9.0)


def test_marker_corners_are_given_in_the_order_a_detector_reports_them():
    marker = {"x_mm": 10.0, "y_mm": 20.0, "size_mm": 14.0}
    assert deck_cards.marker_corners_mm(marker) == [(10.0, 20.0), (24.0, 20.0), (24.0, 34.0), (10.0, 34.0)]
    cells = deck_cards.marker_cells(5)
    assert len(cells) == 6 and all(len(row) == 6 for row in cells)
    assert all(cells[0]) and all(cells[-1]) and all(row[0] and row[-1] for row in cells)      # the black border


def test_a_pdf_has_two_cards_a_sheet_at_the_paper_size_asked_for():
    generator = _generator()
    for paper, size in (("letter", (612.0, 792.0)), ("a4", (595.276, 841.890))):
        data = generator.make_pdf(list(deck_cards.POSITIONS), "384", paper)
        assert data.startswith(b"%PDF-1.4") and data.rstrip().endswith(b"%%EOF")
        assert data.count(b"/Type /Page ") == 5                     # nine cards, two to a sheet
        assert (b"/MediaBox [0 0 %.3f %.3f]" % size) in data
    assert generator.make_pdf([4], "96", "letter").count(b"/Type /Page ") == 1


def test_the_script_writes_the_file_it_says_and_refuses_a_position_that_does_not_exist(tmp_path, capsys):
    generator = _generator()
    assert generator.main(["--format", "96", "--paper", "a4", "--out", str(tmp_path), "--positions", "1", "2"]) == 0
    written = tmp_path / "deck-cards-96-well-a4.pdf"
    assert written.read_bytes().startswith(b"%PDF") and "Print at 100%" in capsys.readouterr().out
    assert generator.main(["--out", str(tmp_path), "--positions", "12"]) == 2
    assert "1 to 9" in capsys.readouterr().err


@pytest.mark.parametrize("plate_format, paper", [("384", "letter"), ("96", "a4")])
def test_the_printed_page_reads_back_with_every_marker_where_the_layout_says(plate_format, paper):
    """Render the PDF, find the markers with a camera's detector, and measure where they are."""
    pdfium = pytest.importorskip("pypdfium2")
    cv2 = pytest.importorskip("cv2")
    import numpy as np

    generator = _generator()
    positions = [3, 8]
    document = pdfium.PdfDocument(generator.make_pdf(positions, plate_format, paper))
    assert len(document) == 1
    dots_per_mm = 12.0                                              # about 300 dots per inch
    page = np.array(document[0].render(scale=dots_per_mm * 25.4 / 72.0, grayscale=True).to_pil())
    page_width_mm, _ = generator.PAPER_MM[paper]
    assert page.shape[1] == pytest.approx(page_width_mm * dots_per_mm, abs=2)

    dictionary = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, deck_cards.DICTIONARY))
    corners, ids, _ = cv2.aruco.ArucoDetector(dictionary, cv2.aruco.DetectorParameters()).detectMarkers(page)
    found = {int(marker_id): corner.reshape(4, 2) / dots_per_mm for marker_id, corner in zip(ids.ravel(), corners)}

    left = (page_width_mm - deck_cards.CARD_WIDTH_MM) / 2
    expected_ids = set()
    for position, top in zip(positions, generator.CARD_TOPS_MM, strict=True):
        layout = deck_cards.card_layout(position, plate_format)
        for marker in layout["markers"]:
            expected_ids.add(marker["id"])
            assert marker["id"] in found, f"marker {marker['id']} was not read from the page"
            where = [(left + x, top + y) for x, y in deck_cards.marker_corners_mm(marker)]
            # Each corner within a fifth of a millimetre of where the layout puts it.
            assert np.abs(found[marker["id"]] - np.array(where)).max() < 0.2, marker
        for target in layout["targets"]:
            # The centre of a target is paper; the innermost ring, 1 mm out, is ink.
            cx, cy = (left + target["x_mm"]) * dots_per_mm, (top + target["y_mm"]) * dots_per_mm
            assert page[int(round(cy)), int(round(cx))] > 200, target
            ring = [page[int(round(cy + 12 * dy)), int(round(cx + 12 * dx))] for dx, dy in
                    ((0.7071, 0.7071), (-0.7071, 0.7071), (0.7071, -0.7071), (-0.7071, -0.7071))]
            assert max(ring) < 160, (target, ring)
    assert set(found) == expected_ids                              # and nothing else is mistaken for a marker


def test_the_bars_on_the_sheet_are_the_lengths_they_claim():
    pdfium = pytest.importorskip("pypdfium2")
    import numpy as np

    generator = _generator()
    dots_per_mm = 12.0
    document = pdfium.PdfDocument(generator.make_pdf([1], "384", "letter"))
    page = np.array(document[0].render(scale=dots_per_mm * 25.4 / 72.0, grayscale=True).to_pil())
    row = page[int(round(31.0 * dots_per_mm))]                     # the 100 mm bar is drawn at 31 mm from the top
    dark = np.where(row < 128)[0]
    assert (dark[-1] - dark[0]) / dots_per_mm == pytest.approx(100.0, abs=0.3)


def test_a_standing_marker_names_its_position_on_both_faces_and_shares_no_number_with_a_card():
    card_ids = {marker["id"] for position in deck_cards.POSITIONS for marker in deck_cards.card_layout(position)["markers"]}
    standing = set()
    for position in deck_cards.POSITIONS:
        front, back = deck_cards.standing_marker_ids(position)
        assert deck_cards.decode_marker_id(front) == (position, "standing-front")
        assert deck_cards.decode_marker_id(back) == (position, "standing-back")
        standing |= {front, back}
    assert len(standing) == 18 and not standing & card_ids and max(standing) < 100
    with pytest.raises(ValueError):
        deck_cards.standing_marker_ids(0)


def test_the_standing_markers_read_back_from_the_page_whichever_way_up_they_are_printed():
    pdfium = pytest.importorskip("pypdfium2")
    cv2 = pytest.importorskip("cv2")
    import numpy as np

    generator = _generator()
    data = generator.make_tents_pdf(list(deck_cards.POSITIONS), "letter")
    document = pdfium.PdfDocument(data)
    assert len(document) == 5
    dictionary = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, deck_cards.DICTIONARY))
    detector = cv2.aruco.ArucoDetector(dictionary, cv2.aruco.DetectorParameters())
    dots_per_mm = 10.0
    found = {}
    for page in document:
        picture = np.array(page.render(scale=dots_per_mm * 25.4 / 72.0, grayscale=True).to_pil())
        corners, ids, _ = detector.detectMarkers(picture)
        for marker_id, corner in zip(ids.ravel(), corners, strict=True):
            side = float(np.linalg.norm(corner.reshape(4, 2)[1] - corner.reshape(4, 2)[0])) / dots_per_mm
            found[int(marker_id)] = side
    expected = {marker_id for position in deck_cards.POSITIONS for marker_id in deck_cards.standing_marker_ids(position)}
    assert set(found) == expected                                   # the back faces are upside down on the page
    assert all(side == pytest.approx(deck_cards.STANDING_MARKER_MM, abs=0.3) for side in found.values())


@pytest.mark.parametrize("paper", ["letter", "a4"])
def test_two_standing_markers_fit_on_a_sheet_inside_what_a_printer_can_reach(paper):
    generator = _generator()
    strip = 2 * deck_cards.STANDING_FACE_MM + deck_cards.STANDING_TAB_MM
    bottom = 31.0 + 2 * strip + 4.0
    assert bottom <= generator.PAPER_MM[paper][1] - 15.0
    # A marker needs a clear cell of white all round it, and the fold lines are ink.
    cell = deck_cards.STANDING_MARKER_MM / deck_cards.MARKER_CELLS
    assert (deck_cards.STANDING_FACE_MM - deck_cards.STANDING_MARKER_MM) / 2 >= cell


def test_the_script_makes_the_standing_markers_when_asked(tmp_path, capsys):
    generator = _generator()
    assert generator.main(["--standing", "--out", str(tmp_path), "--positions", "4"]) == 0
    assert (tmp_path / "deck-standing-markers-letter.pdf").read_bytes().startswith(b"%PDF")
    assert "1 standing marker(s)" in capsys.readouterr().out
