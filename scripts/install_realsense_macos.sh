#!/usr/bin/env bash
# Build the optional RealSense SDK for this checkout's Python environment.
# Camera access is tested separately; this does not change USB permissions.
set -euo pipefail

if [[ "$(uname -s)" != Darwin ]]; then
    echo 'This installer is for macOS. Use the pyrealsense2 Python package on supported Linux/Windows systems.' >&2
    exit 1
fi

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
python="$repo_root/.venv/bin/python"
if [[ ! -x "$python" ]]; then
    echo 'Create the project .venv and install the vision extra first.' >&2
    exit 1
fi
if ! command -v brew >/dev/null; then
    echo 'Install Homebrew and its libusb and pkgconf packages first.' >&2
    exit 1
fi

brew install libusb pkgconf
"$python" -m pip install 'cmake<4' ninja
export PATH="$repo_root/.venv/bin:$PATH"
sdk_source="$repo_root/.venv/src/librealsense"
sdk_revision=e535e2445cfd00c31f67761ec13e0f99cb31c2dc
if [[ ! -d "$sdk_source" ]]; then
    git clone --depth 1 --branch v2.59.2 https://github.com/realsenseai/librealsense.git "$sdk_source"
fi
if [[ "$(git -C "$sdk_source" rev-parse HEAD)" != "$sdk_revision" ]]; then
    echo "The SDK checkout at $sdk_source is a different revision; leaving it untouched." >&2
    exit 1
fi
python_packages="$("$python" -c 'import sysconfig; print(sysconfig.get_path("platlib"))')"
cmake -S "$sdk_source" -B "$sdk_source/build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_MAKE_PROGRAM="$repo_root/.venv/bin/ninja" \
    -DCMAKE_INSTALL_PREFIX="$repo_root/.venv" \
    -DCMAKE_INSTALL_RPATH="$repo_root/.venv/lib" \
    -DCMAKE_PREFIX_PATH="$(brew --prefix)" \
    -DBUILD_PYTHON_BINDINGS=ON -DPYTHON_EXECUTABLE="$python" \
    -DPYTHON_INSTALL_DIR="$python_packages/pyrealsense2" \
    -DFORCE_RSUSB_BACKEND=ON -DBUILD_EXAMPLES=OFF \
    -DBUILD_GRAPHICAL_EXAMPLES=OFF -DBUILD_TOOLS=OFF \
    -DBUILD_GLSL_EXTENSIONS=OFF -DBUILD_ROSBAG2=OFF \
    -DCHECK_FOR_UPDATES=OFF -DENABLE_AI_ASSISTANT=OFF -DENABLE_STATS=OFF \
    -DBUILD_WITH_DDS=OFF
cmake --build "$sdk_source/build" --parallel 8
cmake --install "$sdk_source/build"
"$python" -c 'import pyrealsense2 as rs; print("RealSense SDK import succeeded:", rs.__file__)'
