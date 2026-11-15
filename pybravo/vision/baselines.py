"""Reference pictures a camera check compares against.

The main one is the empty deck: one picture per camera, taken by a person who
has just cleared the deck. They are pictures of a lab, so they live in the
untracked ``config/vision_reference/cameras/`` folder (or
``PYBRAVO_VISION_REFERENCE_DIR``) and are never committed.

A reference belongs to one camera position. If the camera's solved position
is newer than the reference, the reference no longer shows what the camera now
sees, and it is reported as stale instead of being used.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
EMPTY_DECK = "empty_deck"


def reference_dir() -> Path:
    configured = os.environ.get("PYBRAVO_VISION_REFERENCE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "config" / "vision_reference" / "cameras"


def _paths(camera_id: str, name: str) -> tuple[Path, Path]:
    if not _NAME.fullmatch(camera_id) or not _NAME.fullmatch(name):
        raise ValueError("Not a camera or reference name")
    folder = reference_dir() / camera_id
    return folder / f"{name}.jpg", folder / f"{name}.json"


def save(camera_id: str, name: str, jpeg: bytes, *, width: int, height: int, captured_at: float,
         calibration_saved_at: float | None) -> dict[str, Any]:
    """Keep a reference picture and what is known about when it was taken."""
    image_path, meta_path = _paths(camera_id, name)
    image_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"camera": camera_id, "name": name, "width": int(width), "height": int(height),
            "captured_at": float(captured_at), "saved_at": time.time(),
            "calibration_saved_at": calibration_saved_at}
    for path, data in ((image_path, jpeg), (meta_path, json.dumps(meta, indent=2).encode("utf-8"))):
        partial = path.with_name(path.name + ".part")
        partial.write_bytes(data)
        partial.replace(path)
    return meta


def load(camera_id: str, name: str = EMPTY_DECK) -> tuple[dict[str, Any], bytes] | None:
    """A reference's record and JPEG bytes, or None if there is none."""
    image_path, meta_path = _paths(camera_id, name)
    try:
        return json.loads(meta_path.read_text(encoding="utf-8")), image_path.read_bytes()
    except (OSError, ValueError):
        return None


def describe(camera_id: str, name: str = EMPTY_DECK, calibration_saved_at: float | None = None) -> dict[str, Any]:
    """Whether a reference exists and whether it still matches the camera's position."""
    found = load(camera_id, name)
    if found is None:
        return {"camera": camera_id, "name": name, "exists": False, "stale": False}
    meta = found[0]
    return {**meta, "exists": True, "stale": is_stale(meta, calibration_saved_at)}


def is_stale(meta: dict[str, Any], calibration_saved_at: float | None) -> bool:
    """True when the camera's position was solved after this reference was taken."""
    if calibration_saved_at is None:
        return False
    return float(calibration_saved_at) > float(meta.get("captured_at") or 0.0)


def delete(camera_id: str, name: str = EMPTY_DECK) -> bool:
    removed = False
    for path in _paths(camera_id, name):
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            pass
    return removed
