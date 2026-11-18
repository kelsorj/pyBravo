"""Explicit selection of a local depth converter, without runtime fallback.

Imports stay inside the selected branch so requesting native conversion does
not import or start the Docker implementation.
"""
from __future__ import annotations

import threading
from pathlib import Path

CONVERSION_BACKENDS = ('docker', 'native')


class FrameRejectedError(ValueError):
    """One malformed acquisition was rejected without discarding the engine."""


def validate_backend(backend: str, native_profile_dir: str | Path | None) -> None:
    if backend not in CONVERSION_BACKENDS:
        raise ValueError('Depth conversion backend must be docker or native')
    if backend == 'native' and native_profile_dir is None:
        raise ValueError('Native depth conversion requires a native profile directory')
    if backend == 'docker' and native_profile_dir is not None:
        raise ValueError('A native profile directory requires the native conversion backend')


def create_converter(backend: str, nvram: Path, serial: str, sdk: Path, work: Path,
                     *, mode: str, cancel_event: threading.Event,
                     native_profile_dir: str | Path | None = None):
    validate_backend(backend, native_profile_dir)
    options = {'mode': mode, 'cancel_event': cancel_event}
    if backend == 'native':
        from experimental.femto_macos.native_converter import NativeDepthConverter
        return NativeDepthConverter(nvram, serial, sdk, work,
                                    native_profile_dir=Path(native_profile_dir), **options)
    from experimental.femto_macos.live_converter import LiveDepthConverter
    return LiveDepthConverter(nvram, serial, sdk, work, **options)
