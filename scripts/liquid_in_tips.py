#!/usr/bin/env python3
"""Read the liquid in a row of tips from pictures taken before it went in and after.

Nothing is connected to: this reads saved pictures and writes a marked picture
and a JSON report beside them.

Usage:
    python -B scripts/liquid_in_tips.py CAPTURES
    python -B scripts/liquid_in_tips.py CAPTURES --count 16 --pitch-mm 4.5 --fov-deg 81
    python -B scripts/liquid_in_tips.py CAPTURES --camera side --tip-id st_10ul
    python -B scripts/liquid_in_tips.py CAPTURES --self-check

    python -B scripts/liquid_in_tips.py CAPTURES --camera side --tip-id st_10ul --calibrate-ul 5
    python -B scripts/liquid_in_tips.py CAPTURES --camera side --tip-id st_10ul --expect-ul 5
    python -B scripts/liquid_in_tips.py --camera side --tip-id st_10ul --levels
    python -B scripts/liquid_in_tips.py --camera side --tip-id st_10ul --forget-ul 5

CAPTURES holds before_still_*.jpg (the tips empty) and after_still_*.jpg, from
one camera with its exposure held fixed and the head at the same place for
both; --before and --after name them otherwise. Several of each are averaged,
which is quieter than one. Use the camera's larger still where it has one:
the tips need to be about 45 pixels apart or more.

--camera names the camera the pictures came from. The tip view saved for it
(and --tip-id, the kind of tip) on the Vision Calibration page is used when
there is one; it knows where the tips end. Otherwise a tip view is found on
the before pictures, and the tips' ends are looked for in the pictures, which
is less exact.

--self-check reads half the before pictures against the other half. It should
find no liquid; if it finds some, do not trust a reading of these captures.

Volumes. The camera reads millimetres. To read microlitres, measure the kind
of tip first: draw a known volume, take the pictures, and run with
--calibrate-ul and that volume. Do it for several volumes across the tip's
range. After that every reading for the same camera and kind of tip gives
each tip's volume, and --expect-ul says which tips are not within
--within-percent (default 10) of the volume that was meant. --levels lists
what has been measured and --forget-ul forgets the readings of one volume.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pybravo.vision import liquid_level, tip_levels, tip_view, tip_view_store  # noqa: E402


def pictures(folder: Path, pattern: str) -> np.ndarray:
    paths = sorted(folder.glob(pattern))
    if not paths:
        raise ValueError(f"No pictures named {pattern} in {folder}")
    frames = []
    for path in paths:
        frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError(f"Cannot read {path}")
        if frames and frame.shape != frames[0].shape:
            raise ValueError(f"{path.name} is not the size of {paths[0].name}")
        frames.append(frame)
    return np.stack(frames)


def say_levels(catalogue: tip_levels.Catalogue) -> None:
    """Print what has been measured for a camera and a kind of tip."""
    print(f"Levels measured for {catalogue.tip_id} tips with camera {catalogue.camera_id}:")
    steps = catalogue.steps()
    if not steps:
        print("  none yet")
    for volume, height, readings in steps:
        print(f"  {volume:6g} uL stands {height:5.1f} mm up the tip" + (f"  ({readings} readings)" if readings > 1 else ""))
    for problem in catalogue.problems():
        print(f"  Note: {problem}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path, nargs="?", help="Folder holding the pictures")
    parser.add_argument("--before", default="before_still_*.jpg", help="Names of the pictures of the empty tips")
    parser.add_argument("--after", default="after_still_*.jpg", help="Names of the pictures taken afterwards")
    parser.add_argument("--count", type=int, default=16, help="How many tips are in the row facing the camera (default 16)")
    parser.add_argument("--pitch-mm", type=float, default=4.5, help="Millimetres from one tip to the next (default 4.5)")
    parser.add_argument("--fov-deg", type=float, help="The camera's angle of view across the picture, in degrees")
    parser.add_argument("--camera", help="The camera the pictures came from: its saved tip view and measured levels are used")
    parser.add_argument("--tip-id", help="The kind of tip, such as st_10ul")
    parser.add_argument("--output-dir", type=Path, help="Where to write (default: FOLDER/liquid-levels)")
    parser.add_argument("--self-check", action="store_true", help="Read half the before pictures against the other half")
    parser.add_argument("--calibrate-ul", type=float, metavar="UL",
                        help="The volume that was drawn: keep this reading as a measured level")
    parser.add_argument("--note", default="", help="A few words to keep with a measured level")
    parser.add_argument("--expect-ul", type=float, metavar="UL", help="The volume that was meant: say which tips are not near it")
    parser.add_argument("--within-percent", type=float, default=10.0, help="How near counts for --expect-ul (default 10)")
    parser.add_argument("--levels", action="store_true", help="List the levels measured for this camera and kind of tip")
    parser.add_argument("--forget-ul", type=float, metavar="UL", help="Forget the measured readings of this volume")
    args = parser.parse_args(argv)
    if args.fov_deg is not None and not 0 < args.fov_deg < 180:
        parser.error("--fov-deg must be between 0 and 180")
    for name in ("calibrate_ul", "expect_ul", "forget_ul"):
        value = getattr(args, name)
        if value is not None and not (math.isfinite(value) and value > 0):
            parser.error(f"--{name.replace('_', '-')} must be a volume above zero")
    if not (math.isfinite(args.within_percent) and args.within_percent > 0):
        parser.error("--within-percent must be above zero")
    if args.self_check and (args.calibrate_ul is not None or args.expect_ul is not None):
        parser.error("--self-check reads empty tips against empty tips; it has no volume to keep or to expect")

    try:
        if args.forget_ul is not None:
            gone = tip_levels.forget(args.camera, args.tip_id, args.forget_ul)
            print(f"Forgot {gone} reading{'s' if gone != 1 else ''} of {args.forget_ul:g} uL.")
        if args.levels or args.forget_ul is not None:
            say_levels(tip_levels.catalogue(args.camera, args.tip_id))
            if args.folder is None:
                return 0
    except ValueError as problem:
        print(f"Could not read the measured levels: {problem}", file=sys.stderr)
        return 2
    if args.folder is None:
        parser.error("Give the folder holding the pictures")
    if not args.folder.is_dir():
        parser.error(f"No such folder: {args.folder}")

    try:
        empty = pictures(args.folder, args.before)
        if args.self_check:
            if len(empty) < 2:
                raise ValueError("--self-check needs at least two before pictures")
            before, after = empty[0::2], empty[1::2]
        else:
            before, after = empty, pictures(args.folder, args.after)
        view = tip_view_store.view_of(tip_view_store.load(args.camera, args.tip_id)) if args.camera else None
        if view is None:
            if args.camera:
                print(f"No tip view is saved for camera {args.camera}"
                      + (f" and {args.tip_id} tips" if args.tip_id else "") + "; finding one on the before pictures.")
            focal = None if args.fov_deg is None else (before.shape[2] / 2.0) / math.tan(math.radians(args.fov_deg) / 2.0)
            view = tip_view.tip_view(np.clip(empty.mean(axis=0), 0, 255).astype(np.uint8), args.count, args.pitch_mm,
                                     focal)
        found = liquid_level.liquid_levels(before, after, view)
    except (ValueError, OSError, cv2.error) as problem:          # LiquidError and TipViewError are ValueErrors
        print(f"Could not read the liquid: {problem}", file=sys.stderr)
        return 2

    # The measured levels for this camera and kind of tip, and this reading added to them if it is of a known volume.
    status = 0
    try:
        catalogue = tip_levels.catalogue(args.camera, args.tip_id)
        if args.calibrate_ul is not None:
            catalogue = tip_levels.add(tip_levels.level_from(found, args.calibrate_ul, args.note), args.camera, args.tip_id)
            print(f"Kept: {args.calibrate_ul:g} uL stands {found.height_mm:.1f} mm up {catalogue.tip_id} tips, "
                  f"as camera {catalogue.camera_id} sees it.")
        volumes = catalogue.volumes(found) if catalogue.levels and not args.self_check else None
    except ValueError as problem:                               # LevelError is a ValueError
        print(f"Could not use the measured levels: {problem}", file=sys.stderr)
        catalogue, volumes, status = tip_levels.Catalogue(tip_levels.camera_name(args.camera), "?"), None, 2

    output = args.output_dir or args.folder / "liquid-levels"
    output.mkdir(parents=True, exist_ok=True)
    name = "self_check" if args.self_check else "liquid_levels"
    report = found.to_dict()
    report["captures"] = {"folder": str(args.folder.resolve()), "before": int(len(before)), "after": int(len(after)),
                          "self_check": bool(args.self_check), "camera": args.camera, "tip_id": args.tip_id}
    if volumes is not None:
        report["volumes"] = [{"tip": tip.tip, "volume_ul": volume.volume_ul, "how": volume.how, "note": volume.note,
                              "low_ul": volume.low_ul, "high_ul": volume.high_ul}
                             for tip, volume in zip(found.tips, volumes, strict=True)]
        report["measured_levels"] = catalogue.to_dict()["steps"]
    (output / f"{name}.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    sheet = liquid_level.marked(found, volumes_ul=None if volumes is None else [volume.volume_ul for volume in volumes])
    if not cv2.imwrite(str(output / f"{name}.png"), sheet):
        print(f"Could not write {output / (name + '.png')}", file=sys.stderr)
        return 2

    for index, tip in enumerate(found.tips):
        volume = volumes[index] if volumes is not None else None
        if tip.seen:
            height = f"{tip.height_mm:5.1f} mm" if tip.height_mm is not None else "surface seen, height not known"
            said = f"Tip {tip.tip:2d}: {height}"
            if volume is not None:
                said += f"  {volume.volume_ul:5.2f} uL" if volume.volume_ul is not None else f"  no volume: {volume.note}"
            print(said + (f"  ({tip.note})" if tip.note else ""))
        else:
            print(f"Tip {tip.tip:2d}: -" + (f"  ({tip.note})" if tip.note else ""))
    for note in found.notes:
        print(note)
    known = [volume.volume_ul for volume in volumes or [] if volume.volume_ul is not None]
    if known:
        print(f"By the measured levels the tips hold {statistics.median(known):.2f} uL "
              f"({min(known):.2f} to {max(known):.2f} across {len(known)} tips).")
        if len(catalogue.steps()) == 1:
            print("Only one volume has been measured, so these are rough: a tip's volume is known only where it "
                  "stands at that level. Measure more volumes to read between them.")
    for problem in catalogue.problems() if volumes is not None else ():
        print(f"Note on the measured levels: {problem}")
    print(f"Wrote {(output / (name + '.png')).resolve()}")
    print(f"Wrote {(output / (name + '.json')).resolve()}")

    if args.self_check and (found.liquid or any(tip.seen for tip in found.tips)):
        print("The self-check found liquid where there is none. Do not trust a reading of these captures.", file=sys.stderr)
        return 1
    if args.expect_ul is not None and status == 0:
        if not known:
            print(f"The measured levels cannot say whether this is {args.expect_ul:g} uL: "
                  + ("none have been measured for this camera and kind of tip." if not catalogue.levels
                     else "they do not reach this height."), file=sys.stderr)
            return 2
        out = []
        for tip, volume in zip(found.tips, volumes, strict=True):
            if volume.volume_ul is None:
                out.append(f"tip {tip.tip} (no volume read)")
            elif abs(volume.volume_ul - args.expect_ul) > args.within_percent / 100.0 * args.expect_ul:
                out.append(f"tip {tip.tip} ({volume.volume_ul:.2f} uL, {100.0 * (volume.volume_ul / args.expect_ul - 1.0):+.0f}%)")
        if out:
            print(f"Not within {args.within_percent:g}% of {args.expect_ul:g} uL: " + ", ".join(out) + ".", file=sys.stderr)
            return 1
        print(f"Every tip is within {args.within_percent:g}% of {args.expect_ul:g} uL.")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
