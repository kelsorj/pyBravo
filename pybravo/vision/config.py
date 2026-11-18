"""The list of cameras this installation uses.

The list lives in ``config/cameras.local.yaml``, which is not tracked: it
names one lab's devices and addresses. It is deliberately not part of the
instrument profile. The whole profile is hashed into protocol approvals, and
a camera's address changing must not invalidate an approved protocol.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

KINDS = ("mjpeg_http", "uvc", "orbbec", "realsense", "femto_bridge", "static", "replay", "synthetic")

_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_RESERVED = {"id", "kind", "name", "roles", "enabled"}
_DEFAULT_FILE = Path(__file__).resolve().parents[2] / "config" / "cameras.local.yaml"


@dataclass
class CameraConfig:
    """One camera: what it is, what it is for, and how to reach it."""

    id: str
    kind: str
    name: str = ""
    roles: list[str] = field(default_factory=list)
    enabled: bool = True
    options: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"id": self.id, "kind": self.kind}
        if self.name:
            data["name"] = self.name
        if self.roles:
            data["roles"] = list(self.roles)
        if not self.enabled:
            data["enabled"] = False
        data.update(self.options)
        return data


def camera_config_from_dict(data: Any) -> CameraConfig:
    """Validate one camera entry. Raises ``ValueError`` naming what is wrong."""
    if not isinstance(data, dict):
        raise ValueError("A camera entry must be a mapping")
    camera_id = str(data.get("id") or "")
    if not _ID.fullmatch(camera_id):
        raise ValueError(
            f"Camera id {camera_id!r} must be 1-32 lower-case letters, digits, '-' or '_', starting with a letter or digit"
        )
    kind = str(data.get("kind") or "")
    if kind not in KINDS:
        raise ValueError(f"Camera {camera_id}: kind must be one of {', '.join(KINDS)}")
    roles = data.get("roles") or []
    if isinstance(roles, str):
        roles = [roles]
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        raise ValueError(f"Camera {camera_id}: roles must be a list of names")
    return CameraConfig(
        id=camera_id,
        kind=kind,
        name=str(data.get("name") or ""),
        roles=list(roles),
        enabled=bool(data.get("enabled", True)),
        options={key: value for key, value in data.items() if key not in _RESERVED},
    )


def cameras_file() -> Path:
    """Where the camera list is kept: ``PYBRAVO_CAMERAS_FILE``, or the default."""
    override = os.environ.get("PYBRAVO_CAMERAS_FILE")
    return Path(override).expanduser() if override else _DEFAULT_FILE


def load_camera_configs(path: Path | None = None) -> list[CameraConfig]:
    """The configured cameras. No file means no cameras, not an error."""
    path = path or cameras_file()
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    entries = raw.get("cameras") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected a 'cameras' list")
    configs = [camera_config_from_dict(entry) for entry in entries]
    seen: set[str] = set()
    for config in configs:
        if config.id in seen:
            raise ValueError(f"{path}: camera id {config.id!r} is used more than once")
        seen.add(config.id)
    return configs


def save_camera_configs(configs: list[CameraConfig], path: Path | None = None) -> Path:
    path = path or cameras_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write("# Cameras used by this installation. Not tracked by git.\n")
        yaml.safe_dump({"cameras": [config.to_dict() for config in configs]}, handle, sort_keys=False)
    temporary.replace(path)
    return path
