#!/usr/bin/env bash
# Build the experimental raw recorder locally; never installs into the OS.
set -euo pipefail

task_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
sdk_revision=575347ca742d219ef61b1e214e97043f17f48d23
sdk_dir="$task_root/.venv/src/orbbec-sdk-v2"
build_dir="$task_root/.venv/femto-macos-build"
jobs=4

usage() {
    cat <<'EOF'
Build the experimental native macOS Femto Bolt raw-data recorder.

Usage: scripts/build_femto_macos.sh [--sdk-dir PATH] [--build-dir PATH] [--jobs N]

Requires Xcode command-line tools, Git, and CMake 3.16 or newer.
Downloads the pinned official SDK source if absent. Does not install a system
driver, start cameras, update firmware, or change the running vision service.
Runs tests with synthetic inputs. The resulting tool records raw bytes,
not calibrated depth.
EOF
}

while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --sdk-dir|--build-dir|--jobs)
            if (($# < 2)); then printf 'Missing value for %s\n' "$1" >&2; exit 2; fi
            case "$1" in
                --sdk-dir) sdk_dir="$2" ;;
                --build-dir) build_dir="$2" ;;
                --jobs) jobs="$2" ;;
            esac
            shift 2 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ "$(uname -s)" != Darwin ]]; then
    printf 'This experimental build currently requires macOS.\n' >&2
    exit 2
fi
if [[ ! "$jobs" =~ ^([1-9]|[1-5][0-9]|6[0-4])$ ]]; then
    printf -- '--jobs must be an integer from 1 to 64.\n' >&2
    exit 2
fi
command -v git >/dev/null
xcrun --find clang++ >/dev/null
if [[ -x "$task_root/.venv/bin/cmake" ]]; then
    cmake_bin="$task_root/.venv/bin/cmake"
else
    cmake_bin="$(command -v cmake)"
fi

if [[ ! -e "$sdk_dir" ]]; then
    mkdir -p -- "$(dirname -- "$sdk_dir")"
    git clone --depth 1 --branch v2.10.6 https://github.com/orbbec/OrbbecSDK_v2.git "$sdk_dir"
fi
actual_revision="$(git -C "$sdk_dir" rev-parse HEAD)"
if [[ "$actual_revision" != "$sdk_revision" ]]; then
    printf 'SDK checkout must be %s; found %s. Existing checkout was not changed.\n' "$sdk_revision" "$actual_revision" >&2
    exit 2
fi
if [[ -n "$(git -C "$sdk_dir" status --porcelain --untracked-files=no)" ]]; then
    printf 'SDK source contains local changes; refusing a nonreproducible build.\n' >&2
    exit 2
fi

"$cmake_bin" -S "$task_root/experimental/femto_macos" -B "$build_dir" \
    -DFEMTO_SDK_SOURCE="$sdk_dir" -DCMAKE_BUILD_TYPE=Release \
    -DBUILD_TESTING=ON \
    -DCMAKE_OSX_ARCHITECTURES="$(uname -m)"
"$cmake_bin" --build "$build_dir" --target femto_raw_probe femto_probe_core_tests --parallel "$jobs"
ctest_bin="$(dirname -- "$cmake_bin")/ctest"
"$cmake_bin" -E chdir "$build_dir" "$ctest_bin" --output-on-failure
"$build_dir/bin/femto_raw_probe" --check-build
printf '\nBuilt raw-data recorder: %s/bin/femto_raw_probe\n' "$build_dir"
printf 'Start with --help. Hardware streaming has not been validated by this build.\n'
