#!/usr/bin/env python3
"""Read the liquid in a row of tips from pictures taken before it went in and after.

Nothing is connected to: this reads saved pictures and writes a marked picture
and a JSON report beside them.

Usage:
    python -B scripts/liquid_in_tips.py CAPTURES
    python -B scripts/liquid_in_tips.py CAPTURES --count 16 --pitch-mm 4.5 --fov-deg 81
    python -B scripts/liquid_in_tips.py CAPTURES --camera side --tip-id st_10ul
    python -B scripts/liquid_in_tips.py CAPTURES --self-check

CAPTURES holds before_still_*.jpg (the tips empty) and after_still_*.jpg, from
one camera with its exposure held fixed and the head at the same place for
both; --before and --after name them otherwise. Several of each are averaged,
which is quieter than one. Use the camera's larger still where it has one:
the tips need to be about 45 pixels apart or more.

With --camera, the tip view saved for that camera (and --tip-id, the kind of
tip) on the Vision Calibration page is used; it knows where the tips end.
Otherwise a tip view is found on the before pictures, and the tips' ends are
looked for in the pictures, which is less exact.

--self-check reads half the before pictures against the other half. It should
find no liquid; if it finds some, do not trust a reading of these captures.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pybravo.vision import liquid_level, tip_view, tip_view_store  # noqa: E402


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path, help="Folder holding the pictures")
    parser.add_argument("--before", default="before_still_*.jpg", help="Names of the pictures of the empty tips")
    parser.add_argument("--after", default="after_still_*.jpg", help="Names of the pictures taken afterwards")
    parser.add_argument("--count", type=int, default=16, help="How many tips are in the row facing the camera (default 16)")
    parser.add_argument("--pitch-mm", type=float, default=4.5, help="Millimetres from one tip to the next (default 4.5)")
    parser.add_argument("--fov-deg", type=float, help="The camera's angle of view across the picture, in degrees")
    parser.add_argument("--camera", help="Use the tip view saved for this camera instead of finding one")
    parser.add_argument("--tip-id", help="The kind of tip the saved view is for, such as st_10ul")
    parser.add_argument("--output-dir", type=Path, help="Where to write (default: FOLDER/liquid-levels)")
    parser.add_argument("--self-check", action="store_true", help="Read half the before pictures against the other half")
    args = parser.parse_args(argv)
    if not args.folder.is_dir():
        parser.error(f"No such folder: {args.folder}")
    if args.fov_deg is not None and not 0 < args.fov_deg < 180:
        parser.error("--fov-deg must be between 0 and 180")

    try:
        empty = pictures(args.folder, args.before)
        if args.self_check:
            if len(empty) < 2:
                raise ValueError("--self-check needs at least two before pictures")
            before, after = empty[0::2], empty[1::2]
        else:
            before, after = empty, pictures(args.folder, args.after)
        if args.camera:
            view = tip_view_store.view_of(tip_view_store.load(args.camera, args.tip_id))
            if view is None:
                raise ValueError(f"No tip view is saved for camera {args.camera!r}"
                                 + (f" and tips {args.tip_id!r}" if args.tip_id else ""))
        else:
            focal = None if args.fov_deg is None else (before.shape[2] / 2.0) / math.tan(math.radians(args.fov_deg) / 2.0)
            view = tip_view.tip_view(np.clip(empty.mean(axis=0), 0, 255).astype(np.uint8), args.count, args.pitch_mm,
                                     focal)
        found = liquid_level.liquid_levels(before, after, view)
    except (ValueError, OSError, cv2.error) as problem:          # LiquidError and TipViewError are ValueErrors
        print(f"Could not read the liquid: {problem}", file=sys.stderr)
        return 2

    output = args.output_dir or args.folder / "liquid-levels"
    output.mkdir(parents=True, exist_ok=True)
    name = "self_check" if args.self_check else "liquid_levels"
    report = found.to_dict()
    report["captures"] = {"folder": str(args.folder.resolve()), "before": int(len(before)), "after": int(len(after)),
                          "self_check": bool(args.self_check), "camera": args.camera, "tip_id": args.tip_id}
    (output / f"{name}.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    if not cv2.imwrite(str(output / f"{name}.png"), liquid_level.marked(found)):
        print(f"Could not write {output / (name + '.png')}", file=sys.stderr)
        return 2

    for tip in found.tips:
        if tip.seen:
            height = f"{tip.height_mm:5.1f} mm" if tip.height_mm is not None else "surface seen, height not known"
            print(f"Tip {tip.tip:2d}: {height}" + (f"  ({tip.note})" if tip.note else ""))
        else:
            print(f"Tip {tip.tip:2d}: -" + (f"  ({tip.note})" if tip.note else ""))
    for note in found.notes:
        print(note)
    print(f"Wrote {(output / (name + '.png')).resolve()}")
    print(f"Wrote {(output / (name + '.json')).resolve()}")
    if args.self_check and (found.liquid or any(tip.seen for tip in found.tips)):
        print("The self-check found liquid where there is none. Do not trust a reading of these captures.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
