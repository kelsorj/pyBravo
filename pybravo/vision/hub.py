"""The camera hub: every configured camera, running, in one place."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from pybravo.vision.config import CameraConfig
from pybravo.vision.sources import CameraSource, create_source

logger = logging.getLogger(__name__)


class CameraHub:
    """Owns the camera sources and is the only thing that talks to cameras.

    A camera that cannot be built or will not connect is reported in the
    listing with its error; it never stops the others.
    """

    def __init__(self, configs: list[CameraConfig] | None = None,
                 factory: Callable[[CameraConfig], CameraSource] = create_source) -> None:
        self._factory = factory
        self._lock = threading.RLock()
        self._configs: dict[str, CameraConfig] = {}
        self._sources: dict[str, CameraSource] = {}
        self._errors: dict[str, str] = {}
        self._running = False
        for config in configs or []:
            self._configs[config.id] = config

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            self._running = True
            for config in self._configs.values():
                self._start_camera(config)

    def stop(self) -> None:
        with self._lock:
            self._running = False
            sources = list(self._sources.values())
            self._sources.clear()
        for source in sources:
            source.stop()

    def _start_camera(self, config: CameraConfig) -> None:
        self._errors.pop(config.id, None)
        if not config.enabled:
            return
        try:
            source = self._factory(config)
            source.start()
        except Exception as exc:
            self._errors[config.id] = str(exc)
            logger.warning("Camera %s could not be started: %s", config.id, exc)
            return
        self._sources[config.id] = source

    # -- changes -----------------------------------------------------------

    def configs(self) -> list[CameraConfig]:
        with self._lock:
            return list(self._configs.values())

    def set_configs(self, configs: list[CameraConfig]) -> None:
        """Replace the camera list. Cameras whose entry is unchanged keep running."""
        with self._lock:
            wanted = {config.id: config for config in configs}
            for camera_id in list(self._configs):
                if wanted.get(camera_id) != self._configs[camera_id]:
                    self._remove(camera_id)
            for camera_id, config in wanted.items():
                if camera_id not in self._configs:
                    self._configs[camera_id] = config
                    if self._running:
                        self._start_camera(config)
            # Keep the caller's order.
            self._configs = {camera_id: self._configs[camera_id] for camera_id in wanted}

    def add(self, config: CameraConfig) -> None:
        with self._lock:
            self._remove(config.id)
            self._configs[config.id] = config
            if self._running:
                self._start_camera(config)

    def remove(self, camera_id: str) -> bool:
        with self._lock:
            return self._remove(camera_id)

    def _remove(self, camera_id: str) -> bool:
        source = self._sources.pop(camera_id, None)
        if source is not None:
            source.stop()
        self._errors.pop(camera_id, None)
        return self._configs.pop(camera_id, None) is not None

    # -- reading -----------------------------------------------------------

    def get(self, camera_id: str) -> CameraSource:
        """The running source for a camera. Raises ``KeyError`` if it is not running."""
        with self._lock:
            return self._sources[camera_id]

    def knows(self, camera_id: str) -> bool:
        with self._lock:
            return camera_id in self._configs

    def with_role(self, role: str) -> list[CameraSource]:
        with self._lock:
            return [source for source in self._sources.values() if role in source.roles]

    def list(self) -> list[dict]:
        """Status of every configured camera, running or not."""
        with self._lock:
            items = []
            for camera_id, config in self._configs.items():
                source = self._sources.get(camera_id)
                if source is not None:
                    status = source.status()
                else:
                    status = {
                        "id": camera_id, "name": config.name or camera_id, "kind": config.kind,
                        "roles": list(config.roles), "connected": False, "fps": 0.0, "frames": 0,
                        "last_error": self._errors.get(camera_id) or ("disabled" if not config.enabled else None),
                    }
                status["enabled"] = config.enabled
                items.append(status)
            return items
