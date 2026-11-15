#!/usr/bin/env python3
"""Make the printable deck position cards.

One card per deck position, the size of a plate footprint. Each carries a
large marker whose number is the deck position, six small markers, a ringed
target at the A1 well and at the opposite corner well, the position number in
plain figures and a scale bar. The layout is described in
``pybravo/vision/deck_cards.py``.

    python scripts/make_deck_cards.py --format 384 --paper letter --out docs/printables
    python scripts/make_deck_cards.py --format 96 --paper a4 --positions 1 2 3 --out ~/Desktop

The PDF is drawn as shapes, not as a picture, so it is exact at any printer
resolution. Print it at 100% ("actual size", no "fit to page") and check the
100 mm bar on each sheet with a ruler before trusting the cards.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pybravo.vision import deck_cards  # noqa: E402

MM = 72.0 / 25.4                      # PDF points in a millimetre
PAPER_MM = {"letter": (215.9, 279.4), "a4": (210.0, 297.0)}
CARD_TOPS_MM = (44.0, 152.0)          # where the two cards on a sheet start, from the top edge
CAP_HEIGHT = 0.718                    # Helvetica capital height as a share of the font size


class Sheet:
    """One page, drawn in millimetres from its top-left corner."""

    def __init__(self, width_mm: float, height_mm: float) -> None:
        self.width_mm, self.height_mm = width_mm, height_mm
        self._ops: list[str] = []

    def _point(self, x_mm: float, y_mm: float) -> str:
        return f"{x_mm * MM:.3f} {(self.height_mm - y_mm) * MM:.3f}"

    def box(self, x: float, y: float, width: float, height: float, grey: float = 0.0) -> None:
        """A filled rectangle with its top-left corner at (x, y)."""
        self._ops.append(f"{grey:.2f} g {x * MM:.3f} {(self.height_mm - y - height) * MM:.3f} "
                         f"{width * MM:.3f} {height * MM:.3f} re f")

    def outline(self, x: float, y: float, width: float, height: float, line: float = 0.2, grey: float = 0.0) -> None:
        self._ops.append(f"{grey:.2f} G {line * MM:.3f} w {x * MM:.3f} {(self.height_mm - y - height) * MM:.3f} "
                         f"{width * MM:.3f} {height * MM:.3f} re S")

    def line(self, x1: float, y1: float, x2: float, y2: float, line: float = 0.25, grey: float = 0.0) -> None:
        self._ops.append(f"{grey:.2f} G {line * MM:.3f} w {self._point(x1, y1)} m {self._point(x2, y2)} l S")

    def ring(self, x: float, y: float, radius: float, line: float = 0.25) -> None:
        """A circle drawn as four curves, which is as round as PDF gets."""
        k = 0.5522847498 * radius
        r = radius
        path = (f"{self._point(x + r, y)} m "
                f"{self._point(x + r, y + k)} {self._point(x + k, y + r)} {self._point(x, y + r)} c "
                f"{self._point(x - k, y + r)} {self._point(x - r, y + k)} {self._point(x - r, y)} c "
                f"{self._point(x - r, y - k)} {self._point(x - k, y - r)} {self._point(x, y - r)} c "
                f"{self._point(x + k, y - r)} {self._point(x + r, y - k)} {self._point(x + r, y)} c")
        self._ops.append(f"0 G {line * MM:.3f} w {path} S")

    def triangle(self, points: list[tuple[float, float]]) -> None:
        (a, b, c) = points
        self._ops.append(f"0 g {self._point(*a)} m {self._point(*b)} l {self._point(*c)} l f")

    def text(self, x: float, baseline_y: float, text: str, capital_height_mm: float, bold: bool = False,
             grey: float = 0.0) -> None:
        """Text whose capitals are ``capital_height_mm`` tall, starting at x on the given baseline."""
        size = capital_height_mm / CAP_HEIGHT * MM
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        self._ops.append(f"{grey:.2f} g BT /{'F2' if bold else 'F1'} {size:.2f} Tf "
                         f"{self._point(x, baseline_y)} Td ({escaped}) Tj ET")

    def upside_down(self, x: float, y: float) -> None:
        """Turn everything drawn from here to ``upright()`` half a turn about a point."""
        cx, cy = x * MM, (self.height_mm - y) * MM
        self._ops.append(f"q -1 0 0 -1 {2 * cx:.3f} {2 * cy:.3f} cm")

    def upright(self) -> None:
        self._ops.append("Q")

    def dashes(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self._ops.append(f"0.45 G {0.2 * MM:.3f} w [{2 * MM:.2f} {1.5 * MM:.2f}] 0 d "
                         f"{self._point(x1, y1)} m {self._point(x2, y2)} l S [] 0 d")

    def stream(self) -> bytes:
        return "\n".join(self._ops).encode("latin-1")


def draw_marker(sheet: Sheet, x: float, y: float, size: float, marker_id: int) -> None:
    cells = deck_cards.marker_cells(marker_id)
    cell = size / len(cells)
    for row, values in enumerate(cells):
        column = 0
        while column < len(values):
            if not values[column]:
                column += 1
                continue
            end = column
            while end < len(values) and values[end]:
                end += 1
            # One rectangle per run of black cells, slightly overlapped so no
            # hairline of white shows between neighbours.
            sheet.box(x + column * cell, y + row * cell, (end - column) * cell + 0.01, cell + 0.01)
            column = end


def draw_target(sheet: Sheet, x: float, y: float, name: str, label_above: bool) -> None:
    for diameter in deck_cards.TARGET_RING_DIAMETERS_MM:
        sheet.ring(x, y, diameter / 2)
    inner, outer = 1.4, 5.2
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        sheet.line(x + dx * inner, y + dy * inner, x + dx * outer, y + dy * outer, line=0.15)
    # Labels sit outside the rings and clear of the white margin every marker needs.
    if label_above:
        sheet.text(x - 3.4, y - 6.0, name, 2.2, bold=True)
    else:
        sheet.text(x - 2.0, y + 8.0, name, 2.2, bold=True)


def draw_card(sheet: Sheet, layout: dict, left: float, top: float) -> None:
    """One card with its A1 corner at (left, top) on the sheet."""
    width, height = layout["width_mm"], layout["height_mm"]
    sheet.outline(left, top, width, height, line=0.2, grey=0.45)
    for dx, dy in ((0, 0), (width, 0), (0, height), (width, height)):          # marks to cut to
        x, y = left + dx, top + dy
        sx, sy = (-1 if dx == 0 else 1), (-1 if dy == 0 else 1)
        sheet.line(x + sx * 2.0, y, x + sx * 6.0, y, line=0.15)
        sheet.line(x, y + sy * 2.0, x, y + sy * 6.0, line=0.15)
    sheet.triangle([(left, top), (left + 3.0, top), (left, top + 3.0)])        # the A1 corner
    for marker in layout["markers"]:
        draw_marker(sheet, left + marker["x_mm"], top + marker["y_mm"], marker["size_mm"], marker["id"])
    first, far = layout["targets"]
    draw_target(sheet, left + first["x_mm"], top + first["y_mm"], first["name"], label_above=False)
    draw_target(sheet, left + far["x_mm"], top + far["y_mm"], far["name"], label_above=True)

    numeral = layout["numeral"]
    sheet.text(left + numeral["x_mm"], top + numeral["baseline_y_mm"], numeral["text"], numeral["height_mm"], bold=True)
    sheet.text(left + 42.0, top + 9.0, f"pyBravo deck position {layout['position']}", 2.6, bold=True)
    sheet.text(left + 42.0, top + 13.2, f"{layout['plate_format']}-well A1 target", 2.0)
    sheet.text(left + 42.0, top + 16.8, "This corner goes to the back left", 2.0)

    bar = layout["scale_bar"]
    x0, y0, length = left + bar["x_mm"], top + bar["y_mm"], bar["length_mm"]
    sheet.line(x0, y0, x0 + length, y0, line=0.25)
    for step in range(0, int(length) + 1, 10):
        tick = 1.6 if step in (0, int(length)) else 0.9
        sheet.line(x0 + step, y0 - tick, x0 + step, y0 + tick, line=0.25)
    sheet.text(x0 + length / 2 - 4.5, y0 - 2.6, f"{length:.0f} mm", 2.0)


def draw_sheet(sheet: Sheet, layouts: list[dict], number: int, total: int) -> None:
    left = (sheet.width_mm - deck_cards.CARD_WIDTH_MM) / 2
    sheet.text(left, 13.0, "pyBravo deck position cards", 3.4, bold=True)
    sheet.text(left, 19.0, "Print at 100% (actual size). Do not use fit to page.", 2.4)
    sheet.text(left, 23.6, "The bar below must measure exactly 100 mm. If it does not, the cards are the wrong size.", 2.4)
    bar_left = (sheet.width_mm - 100.0) / 2
    sheet.line(bar_left, 31.0, bar_left + 100.0, 31.0, line=0.3)
    for step in range(0, 101, 10):
        tick = 2.0 if step % 50 == 0 else 1.0
        sheet.line(bar_left + step, 31.0 - tick, bar_left + step, 31.0 + tick, line=0.3)
    sheet.text(bar_left + 43.5, 36.5, "100 mm", 2.4)
    for layout, top in zip(layouts, CARD_TOPS_MM, strict=False):
        draw_card(sheet, layout, left, top)
    foot = sheet.height_mm - 26.0
    sheet.text(left, foot, "Cut on the grey outline. Stick each card to something flat and rigid, matte side up.", 2.2)
    sheet.text(left, foot + 4.4, "Seat it on its deck position like a plate, with the black corner at the back left.", 2.2)
    sheet.text(left, foot + 8.8, f"Sheet {number} of {total}", 2.0, grey=0.4)


def draw_face(sheet: Sheet, left: float, top: float, position: int, marker_id: int) -> None:
    """One face of a standing marker: the marker, and the position in figures beside it."""
    size = deck_cards.STANDING_MARKER_MM
    face = deck_cards.STANDING_FACE_MM
    draw_marker(sheet, left + 12.0, top + (face - size) / 2, size, marker_id)
    sheet.text(left + 58.0, top + 30.0, str(position), 22.0, bold=True)
    sheet.text(left + 56.0, top + 36.5, "deck position", 2.2)


def draw_tent(sheet: Sheet, position: int, left: float, top: float) -> None:
    """A strip that folds into a standing marker: back face, front face, then the tab that goes underneath."""
    width, face, tab = deck_cards.STANDING_WIDTH_MM, deck_cards.STANDING_FACE_MM, deck_cards.STANDING_TAB_MM
    front_id, back_id = deck_cards.standing_marker_ids(position)
    sheet.outline(left, top, width, 2 * face + tab, line=0.2, grey=0.45)
    sheet.dashes(left, top + face, left + width, top + face)               # the ridge
    sheet.dashes(left, top + 2 * face, left + width, top + 2 * face)       # where the tab turns under
    # The back face is printed upside down so that it reads the right way up once folded over the ridge.
    sheet.upside_down(left + width / 2, top + face / 2)
    draw_face(sheet, left, top, position, back_id)
    sheet.upright()
    draw_face(sheet, left, top + face, position, front_id)
    sheet.text(left + 6.0, top + 2 * face + 8.0, f"Tab for position {position}: fold under and tape to the other edge.", 2.2)
    sheet.text(left + 6.0, top + 2 * face + 13.0, "Says which position this is. Not for measuring from.", 2.2)
    sheet.text(left + 6.0, top + 2 * face + 18.0, "Take it off the deck before anything moves.", 2.2, bold=True)
    sheet.text(left + 6.0, top + 2 * face + 23.0, "The software does not know it is there.", 2.2)


def draw_tent_sheet(sheet: Sheet, positions: list[int], number: int, total: int) -> None:
    left = (sheet.width_mm - deck_cards.STANDING_WIDTH_MM) / 2
    sheet.text(left, 11.0, "pyBravo standing markers", 3.4, bold=True)
    sheet.text(left, 16.4, "For a camera too low to read a card lying flat. Print at 100% (actual size).", 2.4)
    sheet.text(left, 21.0, "Cut out each strip. Fold on both dashed lines so the two marker faces lean together, tuck the", 2.2)
    sheet.text(left, 25.0, "tab underneath and tape it. Stand it on its deck position with a marker facing the camera.", 2.2)
    height = 2 * deck_cards.STANDING_FACE_MM + deck_cards.STANDING_TAB_MM
    for index, position in enumerate(positions):
        draw_tent(sheet, position, left, 31.0 + index * (height + 4.0))
    sheet.text(left, sheet.height_mm - 8.0, f"Sheet {number} of {total}", 2.0, grey=0.4)


def make_tents_pdf(positions: list[int], paper: str) -> bytes:
    """The standing markers for the given deck positions, two to a sheet."""
    width, height = PAPER_MM[paper]
    for position in positions:
        deck_cards.standing_marker_ids(position)
    groups = [positions[index:index + 2] for index in range(0, len(positions), 2)]
    sheets = []
    for number, group in enumerate(groups, 1):
        sheet = Sheet(width, height)
        draw_tent_sheet(sheet, group, number, len(groups))
        sheets.append(sheet)
    return pdf_bytes(sheets)


def pdf_bytes(sheets: list[Sheet]) -> bytes:
    """A PDF with one page per sheet, using only the two built-in Helvetica fonts."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog = add(b"")                      # filled in once the page tree's number is known
    pages = add(b"")
    regular = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    bold = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    kids = []
    for sheet in sheets:
        stream = sheet.stream()
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        kids.append(add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.3f %.3f] /Contents %d 0 R "
            b"/Resources << /Font << /F1 %d 0 R /F2 %d 0 R >> >> >>"
            % (pages, sheet.width_mm * MM, sheet.height_mm * MM, content, regular, bold)))
    objects[catalog - 1] = b"<< /Type /Catalog /Pages %d 0 R >>" % pages
    objects[pages - 1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % kid for kid in kids), len(kids))

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, catalog, xref)
    return bytes(out)


def make_pdf(positions: list[int], plate_format: str, paper: str) -> bytes:
    """The cards for the given deck positions, two to a sheet."""
    width, height = PAPER_MM[paper]
    layouts = [deck_cards.card_layout(position, plate_format) for position in positions]
    groups = [layouts[index:index + len(CARD_TOPS_MM)] for index in range(0, len(layouts), len(CARD_TOPS_MM))]
    sheets = []
    for number, group in enumerate(groups, 1):
        sheet = Sheet(width, height)
        draw_sheet(sheet, group, number, len(groups))
        sheets.append(sheet)
    return pdf_bytes(sheets)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--format", default="384", choices=deck_cards.PLATE_FORMATS,
                        help="the plate format whose A1 well the target marks (default: 384)")
    parser.add_argument("--paper", default="letter", choices=sorted(PAPER_MM), help="paper size (default: letter)")
    parser.add_argument("--positions", nargs="*", type=int, default=list(deck_cards.POSITIONS),
                        help="deck positions to make cards for (default: all nine)")
    parser.add_argument("--standing", action="store_true",
                        help="make the fold-up standing markers instead of the flat cards")
    parser.add_argument("--out", type=Path, default=Path("."), help="folder to write the PDF into")
    options = parser.parse_args(argv)
    try:
        if options.standing:
            data, name = make_tents_pdf(options.positions, options.paper), f"deck-standing-markers-{options.paper}.pdf"
        else:
            data = make_pdf(options.positions, options.format, options.paper)
            name = f"deck-cards-{options.format}-well-{options.paper}.pdf"
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    out = options.out.expanduser()
    out.mkdir(parents=True, exist_ok=True)
    target = out / name
    target.write_bytes(data)
    if options.standing:
        print(f"Wrote {target} ({len(options.positions)} standing marker(s)). Print at 100%.")
    else:
        print(f"Wrote {target} ({len(options.positions)} card(s)). Print at 100% and check the 100 mm bar.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
