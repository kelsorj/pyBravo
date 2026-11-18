"""Camera sources: one class per way of getting frames from a camera."""

from __future__ import annotations

from pybravo.vision.sources.base import CameraError, CameraSource


def create_source(config) -> CameraSource:
    """Build the source a camera's configuration describes.

    Imports are per kind so that a network camera does not need the image
    libraries a USB or depth camera does.
    """
    common = {"name": config.name, "roles": config.roles}
    options = dict(config.options)
    if config.kind == "mjpeg_http":
        from pybravo.vision.sources.mjpeg_http import MjpegHttpSource

        url = options.pop("url", None)
        if not url:
            raise ValueError(f"Camera {config.id}: a network camera needs a url")
        return MjpegHttpSource(config.id, url, **options, **common)
    if config.kind == "uvc":
        from pybravo.vision.sources.uvc import UvcSource

        return UvcSource(config.id, **options, **common)
    if config.kind == "orbbec":
        from pybravo.vision.sources.orbbec import OrbbecSource

        return OrbbecSource(config.id, **options, **common)
    if config.kind == "realsense":
        from pybravo.vision.sources.realsense import RealSenseSource

        return RealSenseSource(config.id, **options, **common)
    if config.kind == "femto_bridge":
        from pybravo.vision.sources.femto_bridge import FemtoBridgeSource

        return FemtoBridgeSource(config.id, **options, **common)
    if config.kind in ("static", "replay"):
        from pybravo.vision.sources.playback import ReplaySource, StaticSource

        path = options.pop("path", None)
        if not path:
            raise ValueError(f"Camera {config.id}: a {config.kind} camera needs a path")
        source = StaticSource if config.kind == "static" else ReplaySource
        return source(config.id, path, **options, **common)
    if config.kind == "synthetic":
        from pybravo.vision.sources.playback import SyntheticSource

        return SyntheticSource(config.id, **options, **common)
    raise ValueError(f"Camera {config.id}: unknown kind {config.kind!r}")


__all__ = ["CameraError", "CameraSource", "create_source"]
