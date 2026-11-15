#!/usr/bin/env python3
"""Copy the pictures of recorded runs out with what the software believed about each.

Every run is recorded with pictures and an event log. This puts the two
together as a labelled set: one folder of pictures per run and a
``labels.jsonl`` with one line per picture (the step, whether tips were
believed to be on the head, what a camera check expected and found, what the
operator chose). Use it to tune the camera checks on your own deck or to
train a detector.

    python scripts/export_run_dataset.py --out ~/bravo-dataset --all
    python scripts/export_run_dataset.py --out ~/bravo-dataset 20261114-150200-ab12

The labels are what the software believed, not verified facts. The pictures
may show people and the room: keep an export as private as the run folders.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pybravo.runs.dataset import CAVEAT, run_dataset  # noqa: E402
from pybravo.runs.store import RunStore  # noqa: E402


def export(store: RunStore, run_ids: list[str], out: Path) -> dict[str, int]:
    """Copy the runs' pictures under ``out`` and write ``labels.jsonl``. Returns counts."""
    out.mkdir(parents=True, exist_ok=True)
    counts = {"runs": 0, "pictures": 0, "missing": 0}
    lines = []
    for run_id in run_ids:
        manifest = run_dataset(store, run_id)
        counts["runs"] += 1
        for picture in manifest["pictures"]:
            try:
                source = store.file(run_id, picture["file"])
            except (KeyError, ValueError):
                counts["missing"] += 1
                continue
            target = out / run_id / picture["file"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            counts["pictures"] += 1
            lines.append(json.dumps({"path": f"{run_id}/{picture['file']}", "run": manifest["run"], **picture},
                                    separators=(",", ":")))
    (out / "labels.jsonl").write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    (out / "README.txt").write_text(
        "Pictures from pyBravo runs, with labels.\n\n"
        "labels.jsonl has one JSON object per picture: its path here, the run it is from, and its labels.\n\n"
        + CAVEAT + "\n", encoding="utf-8")
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("runs", nargs="*", help="ids of the runs to export")
    parser.add_argument("--all", action="store_true", help="export every recorded run")
    parser.add_argument("--out", required=True, type=Path, help="folder to write the pictures and labels.jsonl into")
    parser.add_argument("--runs-dir", type=Path, default=None,
                        help="where runs are recorded (default: PYBRAVO_RUNS_DIR or ~/.pybravo/runs)")
    options = parser.parse_args(argv)
    store = RunStore(options.runs_dir)
    run_ids = [record["id"] for record in store.list(limit=100000)] if options.all else list(options.runs)
    if not run_ids:
        print("No runs to export. Name some run ids, or use --all.", file=sys.stderr)
        return 2
    try:
        counts = export(store, run_ids, options.out.expanduser())
    except KeyError as exc:
        print(f"No run {exc.args[0]} in {store.root}", file=sys.stderr)
        return 2
    print(f"Exported {counts['pictures']} picture(s) from {counts['runs']} run(s) to {options.out}"
          + (f"; {counts['missing']} listed picture(s) were not on disk" if counts["missing"] else ""))
    print(CAVEAT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
