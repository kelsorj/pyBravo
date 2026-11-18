"""Native wire/dataflow checks with synthetic Metal programs, never camera data."""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'darwin', reason='Native worker requires macOS Metal')
WIDTH = HEIGHT = 512
RAW_BYTES = WIDTH * HEIGHT * 18
PLANE_BYTES = WIDTH * HEIGHT * 2
READY = struct.Struct('<4sIIII')
REQUEST = struct.Struct('<4sIIQ')
RESPONSE = struct.Struct('<4sIQIIf')

# These small programs deliberately differ from any camera conversion algorithm:
# the first stage propagates input to an intermediate texture; the second reads
# it, adds a frame-specific thermal scalar and writes independent output planes.
STAGE_ONE = '''#include <metal_stdlib>
using namespace metal;
kernel void main0(const device ushort *raw [[buffer(0)]],
                  texture2d<float, access::write> intermediate [[texture(0)]],
                  uint2 p [[thread_position_in_grid]]) {
    intermediate.write(float4(float(raw[0]) / 65535.0f, 0, 0, 0), p);
}
'''
STAGE_TWO = '''#include <metal_stdlib>
using namespace metal;
kernel void main0(constant float *thermal [[buffer(0)]],
                  texture2d<float> intermediate [[texture(0)]],
                  texture2d<float, access::write> depth [[texture(1)]],
                  texture2d<float, access::write> amplitude [[texture(2)]],
                  uint2 p [[thread_position_in_grid]]) {
    depth.write(float4(intermediate.read(p).x + thermal[0] / 65535.0f, 0, 0, 0), p);
    amplitude.write(float4(thermal[1] / 65535.0f, 0, 0, 0), p);
}
'''


@pytest.fixture(scope='module')
def native_worker_binary(tmp_path_factory):
    compiler = shutil.which('xcrun')
    if compiler is None:
        pytest.skip('Native worker tests require the macOS developer toolchain')
    root = Path(__file__).resolve().parents[1]
    binary = tmp_path_factory.mktemp('native-metal-worker') / 'native_depth_engine'
    result = subprocess.run(
        [compiler, 'clang++', '-std=c++17', '-fobjc-arc', '-O1',
         str(root / 'experimental/femto_macos/native_depth_engine.mm'),
         '-framework', 'Foundation', '-framework', 'Metal', '-o', str(binary)],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return binary


@pytest.fixture
def synthetic_profile(tmp_path):
    (tmp_path / 'stage1.metal').write_text(STAGE_ONE)
    (tmp_path / 'stage2.metal').write_text(STAGE_TWO)
    profile = {
        'schema_version': 1, 'width': WIDTH, 'height': HEIGHT,
        'raw_buffer_id': 5, 'thermal_buffer_id': 2,
        'depth_texture_id': 6, 'amplitude_texture_id': 7,
        'buffers': {'5': {'length': RAW_BYTES}, '2': {'length': 112}},
        'textures': {
            '4': {'width': WIDTH, 'height': HEIGHT, 'format': 33322},
            '6': {'width': WIDTH, 'height': HEIGHT, 'format': 33322},
            '7': {'width': WIDTH, 'height': HEIGHT, 'format': 33322},
        },
        'stages': [
            {'source': 'stage1.metal', 'groups': [32, 32, 1], 'threads': [16, 16, 1],
             'buffers': [{'id': 5, 'offset': 0, 'index': 0}],
             'textures': [{'id': 4, 'index': 0}]},
            {'source': 'stage2.metal', 'groups': [32, 32, 1], 'threads': [16, 16, 1],
             'buffers': [{'id': 2, 'offset': 0, 'index': 0}],
             'textures': [{'id': 4, 'index': 0}, {'id': 6, 'index': 1}, {'id': 7, 'index': 2}]},
        ],
    }
    (tmp_path / 'profile.json').write_text(json.dumps(profile))
    return tmp_path, profile


def run_worker(binary, directory, data=b''):
    return subprocess.run([str(binary), str(directory)], input=data, capture_output=True, timeout=20)


def frame(sequence=1, raw=123, thermal=2., amplitude=789., *, magic=b'NDP1',
          raw_size=RAW_BYTES, thermal_size=112):
    payload = struct.pack('<H', raw) + bytes(RAW_BYTES - 2)
    thermal_data = struct.pack('<2f', thermal, amplitude) + bytes(104)
    return REQUEST.pack(magic, raw_size, thermal_size, sequence) + payload + thermal_data


def assert_ready(output):
    assert READY.unpack_from(output) == (b'NDR1', WIDTH, HEIGHT, RAW_BYTES, 112)


def test_two_frames_use_current_raw_and_thermal_inputs_and_correlate_response(native_worker_binary, synthetic_profile):
    directory, _ = synthetic_profile
    result = run_worker(native_worker_binary, directory,
                        frame(7, raw=123, thermal=2., amplitude=789.)
                        + frame(2**64 - 1, raw=456, thermal=4., amplitude=321.))
    assert result.returncode == 0, result.stderr
    assert_ready(result.stdout)
    first = RESPONSE.unpack_from(result.stdout, READY.size)
    second_offset = READY.size + RESPONSE.size + 2 * PLANE_BYTES
    second = RESPONSE.unpack_from(result.stdout, second_offset)
    assert first[:5] == (b'NDO1', 0, 7, WIDTH, HEIGHT)
    assert second[:5] == (b'NDO1', 0, 2**64 - 1, WIDTH, HEIGHT)
    assert 0 <= first[5] < 10000 and 0 <= second[5] < 10000
    first_pixels = np.frombuffer(result.stdout, dtype='<u2', count=WIDTH * HEIGHT * 2,
                                 offset=READY.size + RESPONSE.size).reshape(2, HEIGHT, WIDTH)
    second_pixels = np.frombuffer(result.stdout, dtype='<u2', count=WIDTH * HEIGHT * 2,
                                  offset=second_offset + RESPONSE.size).reshape(2, HEIGHT, WIDTH)
    np.testing.assert_array_equal(first_pixels[0], 125)
    np.testing.assert_array_equal(first_pixels[1], 789)
    np.testing.assert_array_equal(second_pixels[0], 460)
    np.testing.assert_array_equal(second_pixels[1], 321)
    assert len(result.stdout) == second_offset + RESPONSE.size + 2 * PLANE_BYTES
    assert b'Native Metal depth ready' in result.stderr


def test_clean_eof_returns_only_identity(native_worker_binary, synthetic_profile):
    directory, _ = synthetic_profile
    result = run_worker(native_worker_binary, directory)
    assert result.returncode == 0, result.stderr
    assert_ready(result.stdout)
    assert len(result.stdout) == READY.size


@pytest.mark.parametrize(('data', 'error'), [
    (b'N', b'Truncated native frame request'),
    (REQUEST.pack(b'NDP1', RAW_BYTES, 112, 1) + b'short', b'Truncated native frame request'),
    (REQUEST.pack(b'NDP1', RAW_BYTES, 112, 1) + bytes(RAW_BYTES) + bytes(111), b'Truncated native frame request'),
    (REQUEST.pack(b'NOPE', RAW_BYTES, 112, 1), b'Invalid native frame request'),
    (REQUEST.pack(b'NDP1', RAW_BYTES - 1, 112, 1), b'Invalid native frame request'),
    (REQUEST.pack(b'NDP1', RAW_BYTES + 1, 112, 1), b'Invalid native frame request'),
    (REQUEST.pack(b'NDP1', RAW_BYTES, 111, 1), b'Invalid native frame request'),
    (REQUEST.pack(b'NDP1', RAW_BYTES, 113, 1), b'Invalid native frame request'),
    (REQUEST.pack(b'NDP1', RAW_BYTES, 112, 0), b'Invalid native frame request'),
], ids=['short-header', 'short-raw', 'short-thermal', 'wrong-magic', 'raw-too-short',
        'raw-too-long', 'thermal-too-short', 'thermal-too-long', 'zero-sequence'])
def test_bad_request_exits_without_depth_payload(native_worker_binary, synthetic_profile, data, error):
    directory, _ = synthetic_profile
    result = run_worker(native_worker_binary, directory, data)
    assert result.returncode == 1
    assert error in result.stderr
    assert_ready(result.stdout)
    assert len(result.stdout) == READY.size


@pytest.mark.parametrize('sequence', [1, 2])
def test_nonadvancing_sequence_rejected_after_first_success(native_worker_binary, synthetic_profile, sequence):
    directory, _ = synthetic_profile
    data = frame(2) + REQUEST.pack(b'NDP1', RAW_BYTES, 112, sequence)
    result = run_worker(native_worker_binary, directory, data)
    assert result.returncode == 1
    assert b'Invalid native frame request' in result.stderr
    assert len(result.stdout) == READY.size + RESPONSE.size + 2 * PLANE_BYTES


@pytest.mark.parametrize('contents', ['{', '[]', 'null', '123', '"profile"'])
def test_malformed_profile_never_announces_readiness(native_worker_binary, tmp_path, contents):
    (tmp_path / 'profile.json').write_text(contents)
    result = run_worker(native_worker_binary, tmp_path)
    assert result.returncode == 1
    assert result.stdout == b''
    assert b'Unsupported native profile' in result.stderr


@pytest.mark.parametrize(('key', 'value', 'error'), [
    ('schema_version', 2, b'Invalid numeric profile field'),
    ('width', 513, b'Unsupported native depth dimensions'),
    ('height', -1, b'Invalid numeric profile field'),
    ('width', 512.5, b'Invalid numeric profile field'),
    ('width', '512', b'Missing numeric profile field'),
    ('buffers', [], b'Invalid native resource set'),
    ('textures', [], b'Invalid native resource set'),
    ('stages', [], b'Native profile requires two compute stages'),
])
def test_profile_shape_errors_fail_before_readiness(native_worker_binary, synthetic_profile, key, value, error):
    directory, profile = synthetic_profile
    profile[key] = value
    (directory / 'profile.json').write_text(json.dumps(profile))
    result = run_worker(native_worker_binary, directory)
    assert result.returncode == 1
    assert result.stdout == b''
    assert error in result.stderr


@pytest.mark.parametrize('name', ['../stage1.metal', '/tmp/stage1.metal', '', '.', '..'])
def test_shader_path_cannot_escape_profile_directory(native_worker_binary, synthetic_profile, name):
    directory, profile = synthetic_profile
    profile['stages'][0]['source'] = name
    (directory / 'profile.json').write_text(json.dumps(profile))
    result = run_worker(native_worker_binary, directory)
    assert result.returncode == 1
    assert result.stdout == b''
    assert b'Invalid native profile resource name' in result.stderr


@pytest.mark.parametrize(('resource', 'size', 'error'), [
    ('5', RAW_BYTES - 1, b'Native dynamic buffer dimensions mismatch'),
    ('2', 111, b'Native dynamic buffer dimensions mismatch'),
    ('2', 0, b'Invalid numeric profile field'),
    ('2', 32 * 1024 * 1024 + 1, b'Invalid numeric profile field'),
])
def test_dynamic_buffer_sizes_are_exact(native_worker_binary, synthetic_profile, resource, size, error):
    directory, profile = synthetic_profile
    profile['buffers'][resource]['length'] = size
    (directory / 'profile.json').write_text(json.dumps(profile))
    result = run_worker(native_worker_binary, directory)
    assert result.returncode == 1
    assert result.stdout == b''
    assert error in result.stderr


def test_static_buffer_file_must_match_declared_length(native_worker_binary, synthetic_profile):
    directory, profile = synthetic_profile
    (directory / 'short.bin').write_bytes(bytes(111))
    profile['buffers']['2']['file'] = 'short.bin'
    (directory / 'profile.json').write_text(json.dumps(profile))
    result = run_worker(native_worker_binary, directory)
    assert result.returncode == 1
    assert result.stdout == b''
    assert b'Native buffer size mismatch' in result.stderr


def test_output_texture_must_match_native_grid(native_worker_binary, synthetic_profile):
    directory, profile = synthetic_profile
    profile['textures']['6']['width'] = 511
    (directory / 'profile.json').write_text(json.dumps(profile))
    result = run_worker(native_worker_binary, directory)
    assert result.returncode == 1
    assert result.stdout == b''
    assert b'Native output texture dimensions mismatch' in result.stderr
