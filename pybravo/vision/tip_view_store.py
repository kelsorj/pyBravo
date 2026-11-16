"""Where each camera's tip views are kept.

A tip view is the transform that straightens one camera's picture of a row of
tips (``pybravo/vision/tip_view.py``). It holds for one camera mount, one
place of the head in front of it, and one kind of tip: a longer tip ends
somewhere else in the picture, and the head is held somewhere else to show
it. So a camera has a view for each kind of tip it has been shown, named by
the tip's id in the tip list (``st_10ul``, ``st_30ul``), or ``any`` when the
kind was not said.

All of it belongs to one lab and is never committed:
``config/tip_views.local.yaml``, or ``PYBRAVO_TIP_VIEW_FILE``. Moving the
camera makes every entry wrong; find the tips again.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from pybravo.vision.tip_view import TipView

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
# The name a view is kept under when the kind of tip was not said.
ANY_TIPS = "any"
_TIP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def tip_view_file() -> Path:
    configured = os.environ.get("PYBRAVO_TIP_VIEW_FILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "config" / "tip_views.local.yaml"


def tip_name(tip_id: Any) -> str:
    """The name a kind of tip's view is kept under. Raises ValueError for a name that could not be one."""
    name = str(tip_id or "").strip() or ANY_TIPS
    if not _TIP_NAME.match(name):
        raise ValueError("The kind of tip must be a tip id: letters, digits, dot, dash and underscore, at most 64")
    return name


def load_all() -> dict[str, dict[str, dict[str, Any]]]:
    """Every saved record, by camera and then by kind of tip."""
    path = tip_view_file()
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Tip view file %s could not be read: %s", path, exc)
        return {}
    cameras = data.get("cameras") if isinstance(data, dict) else None
    found: dict[str, dict[str, dict[str, Any]]] = {}
    for camera_id, entry in (cameras or {}).items() if isinstance(cameras, dict) else ():
        tips = entry.get("tips") if isinstance(entry, dict) else None
        records = {str(name): record for name, record in (tips or {}).items() if isinstance(record, dict)} \
            if isinstance(tips, dict) else {}
        if records:
            found[str(camera_id)] = records
    return found


def load(camera_id: str, tip_id: Any = None) -> dict[str, Any] | None:
    """A camera's saved record for a kind of tip: the view as a dict, the row it was found from, and when."""
    return load_all().get(camera_id, {}).get(tip_name(tip_id))


def saved_for(camera_id: str) -> list[str]:
    """The kinds of tip a camera has a view for, the most recently saved first."""
    records = load_all().get(camera_id, {})
    return sorted(records, key=lambda name: -float(records[name].get("saved_at") or 0.0))


def view_of(record: dict[str, Any] | None) -> TipView | None:
    """The view in a saved record, or None when there is none or it cannot be read."""
    if not record:
        return None
    try:
        return TipView.from_dict(record["view"])
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("A saved tip view could not be read: %s", exc)
        return None


def save(camera_id: str, view: TipView, pitch_mm: float, found_in: str, tip_id: Any = None) -> dict[str, Any]:
    """Keep a camera's view of one kind of tip. ``found_in`` says which picture it was found in, for showing."""
    name = tip_name(tip_id)
    record = {"view": view.to_dict(), "tip_id": name, "count": int(view.count), "pitch_mm": float(pitch_mm),
              "found_in": str(found_in), "saved_at": time.time()}
    with _LOCK:
        cameras = load_all()
        cameras.setdefault(camera_id, {})[name] = record
        _write(cameras)
    return record


def delete(camera_id: str, tip_id: Any = None) -> bool:
    name = tip_name(tip_id)
    with _LOCK:
        cameras = load_all()
        if name not in cameras.get(camera_id, {}):
            return False
        del cameras[camera_id][name]
        _write(cameras)
    return True


def _write(cameras: dict[str, dict[str, dict[str, Any]]]) -> None:
    path = tip_view_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    header = ("# How each camera's picture of the tips is straightened, for each kind of tip. Written by pyBravo;\n"
              "# specific to this lab's camera mounts. Not tracked in git. Delete an entry to forget that view.\n")
    kept = {camera_id: {"tips": records} for camera_id, records in cameras.items() if records}
    partial.write_text(header + yaml.safe_dump({"cameras": kept}, sort_keys=True), encoding="utf-8")
    partial.replace(path)
