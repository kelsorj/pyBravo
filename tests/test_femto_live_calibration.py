"""Automatic deck capture uses distinct evidence and reviewable saved results."""
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from experimental.femto_macos import live_calibration as calibration


def snapshot(sequence, *, raw_sha=None, serial='TEST', mode='wfov-binned', generation=1, stream_id=None,
             conversion=None):
    metadata = {'serial': serial, 'depth_mode': mode, 'generation': generation,
                'depth_sequence': sequence, 'raw_sha256': raw_sha or ('raw-%d' % sequence)}
    if stream_id is not None:
        metadata['stream_id'] = stream_id
    if conversion is not None:
        metadata.update(conversion)
    return {'depth_mm': np.ones((2, 3), np.uint16), 'amplitude': np.ones((2, 3), np.uint16),
            'rgb_jpeg': np.array([1, 2, 3], np.uint8),
            'metadata_json': np.frombuffer(json.dumps(metadata).encode(), np.uint8)}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=0.)
    def sleep(duration):
        clock.now += duration
    monkeypatch.setattr(calibration, 'time', SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    thread = Mock()
    thread.is_alive.return_value = False
    thread_factory = Mock(return_value=thread)
    monkeypatch.setattr(calibration.threading, 'Thread', thread_factory)
    analyzer = Mock(return_value={'status': 'limited', 'positions': [3, 6, 9]})
    monkeypatch.setitem(sys.modules, 'experimental.femto_macos.deck_accuracy',
                        SimpleNamespace(analyze_deck_snapshots=analyzer))
    state = SimpleNamespace(snapshot=Mock(return_value={'live': True}),
                            numeric_snapshot=Mock(side_effect=[snapshot(i) for i in range(1, 17)]))
    preview = SimpleNamespace(state=state, nvram=tmp_path / 'nvram')
    job = calibration.DeckCalibration(preview, tmp_path / 'profile.yaml', tmp_path / 'runs')
    return SimpleNamespace(job=job, state=state, analyzer=analyzer, thread=thread,
                           thread_factory=thread_factory, tmp_path=tmp_path, clock=clock)


def run_job(harness):
    result = harness.job.start()
    assert result['status'] == 'running'
    harness.thread_factory.call_args.kwargs['target']()
    return harness.job.status()


def test_completed_capture_saves_all_distinct_frames_and_reviewable_report(harness):
    result = run_job(harness)
    assert result['status'] == 'complete'
    assert result['report']['status'] == 'limited'
    assert len(list((harness.job.directory / result['run_id']).glob('frame-*.npz'))) == 16
    harness.analyzer.assert_called_once()
    assert len(harness.analyzer.call_args.args[0]) == 16
    assert harness.analyzer.call_args.kwargs == {'mode': 'wfov-binned'}
    assert harness.job.status(result['run_id'])['report'] == result['report']
    restored = calibration.DeckCalibration(harness.job.preview, harness.job.profile, harness.job.directory)
    assert restored.status()['run_id'] == result['run_id']


def test_running_job_is_not_launched_twice(harness):
    harness.job.start()
    harness.thread.is_alive.return_value = True
    assert harness.job.start()['status'] == 'running'
    harness.thread_factory.assert_called_once()


def test_stopped_camera_is_refused_before_creating_any_run(harness):
    harness.state.snapshot.return_value = {'live': False}
    with pytest.raises(ValueError, match='fresh RGB and depth'):
        harness.job.start()
    harness.thread_factory.assert_not_called()
    assert not harness.job.directory.exists()


@pytest.mark.parametrize('change', [{'serial': 'OTHER'}, {'mode': 'nfov'}, {'generation': 2}])
def test_camera_identity_mode_or_reconnect_change_invalidates_capture(harness, change):
    harness.state.numeric_snapshot.side_effect = [snapshot(1), snapshot(2, **change)]
    result = run_job(harness)
    assert result['status'] == 'failed'
    assert 'restarted or changed mode' in result['summary']
    harness.analyzer.assert_not_called()
    assert list(harness.job.directory.glob('*/report.json')) == []


@pytest.mark.parametrize('second_stream', ['new-process', None])
def test_calibration_cannot_cross_process_streams_even_if_generation_restarts_at_one(harness, second_stream):
    harness.state.numeric_snapshot.side_effect = [snapshot(1, stream_id='old-process', generation=1),
                                                   snapshot(2, stream_id=second_stream, generation=1)]
    result = run_job(harness)
    assert result['status'] == 'failed'
    assert 'restarted or changed mode' in result['summary']
    harness.analyzer.assert_not_called()


@pytest.mark.parametrize('changed', [
    {'conversion_backend': 'docker'},
    {'native_profile_sha256': 'b' * 64},
    {'native_macos_depth_engine': False},
    {'converter_provenance': {'calibration_sha256': 'changed-unit-calibration', 'program_tables_sha256': 'tables'}},
    {'converter_provenance': {'calibration_sha256': 'unit-calibration', 'program_tables_sha256': 'changed-tables'}},
])
def test_converter_or_native_profile_change_invalidates_same_sensor_stream(harness, changed):
    original = {'conversion_backend': 'native', 'native_profile_sha256': 'a' * 64,
                'native_macos_depth_engine': True,
                'converter_provenance': {'calibration_sha256': 'unit-calibration', 'program_tables_sha256': 'tables'}}
    replacement = {**original, **changed}
    harness.state.numeric_snapshot.side_effect = [snapshot(1, stream_id='same-stream', conversion=original),
                                                   snapshot(2, stream_id='same-stream', conversion=replacement)]
    result = run_job(harness)
    assert result['status'] == 'failed'
    assert 'converter identity changed' in result['summary']
    harness.analyzer.assert_not_called()
    assert list(harness.job.directory.glob('*/report.json')) == []


def test_calibration_report_keeps_native_conversion_identity(harness):
    conversion = {'conversion_backend': 'native', 'native_profile_sha256': 'a' * 64,
                  'native_macos_depth_engine': True,
                  'converter_provenance': {'calibration_sha256': 'unit-calibration', 'program_tables_sha256': 'tables'}}
    harness.state.numeric_snapshot.side_effect = [snapshot(i, conversion=conversion) for i in range(1, 17)]
    result = run_job(harness)
    assert result['status'] == 'complete'
    for key, value in conversion.items():
        assert result['report'][key] == value
        assert harness.job.status(result['run_id'])['report'][key] == value


def test_same_frame_repeated_cannot_satisfy_minimum_evidence(harness):
    harness.state.numeric_snapshot.side_effect = None
    harness.state.numeric_snapshot.return_value = snapshot(1)
    result = run_job(harness)
    assert result['status'] == 'failed'
    assert 'Insufficient distinct' in result['summary']
    harness.analyzer.assert_not_called()
    assert len(list(harness.job.directory.glob('*/frame-*.npz'))) == 1


def test_relabeling_same_raw_payload_cannot_manufacture_independent_frames(harness):
    harness.state.numeric_snapshot.side_effect = [snapshot(i, raw_sha='same-payload') for i in range(1, 201)]
    result = run_job(harness)
    assert result['status'] == 'failed'
    assert 'Insufficient distinct' in result['summary']
    harness.analyzer.assert_not_called()


def test_reused_sequence_with_changed_payload_cannot_count_as_new_frame(harness):
    harness.state.numeric_snapshot.side_effect = [snapshot(1, raw_sha='raw-%d' % i) for i in range(200)]
    result = run_job(harness)
    assert result['status'] == 'failed'
    harness.analyzer.assert_not_called()


@pytest.mark.parametrize('source', ['capture', 'analysis'])
def test_failure_is_reviewable_and_does_not_publish_a_success_report(harness, source):
    if source == 'capture':
        harness.state.numeric_snapshot.side_effect = ValueError('fresh frame unavailable')
    else:
        harness.analyzer.side_effect = ValueError('factory calibration rejected')
    result = run_job(harness)
    assert result['status'] == 'failed'
    assert 'unavailable' in result['summary'] or 'rejected' in result['summary']
    assert list(harness.job.directory.glob('*/report.json')) == []


def test_review_only_accepts_known_run_identifiers(harness):
    with pytest.raises(ValueError, match='Unknown calibration run'):
        harness.job.status('../../profile.yaml')
    with pytest.raises(ValueError, match='Unknown calibration run'):
        harness.job.status('missing')


def test_review_lists_newest_saved_runs_first(harness):
    old = harness.job.directory / '20260101T000000Z'
    new = harness.job.directory / '20260201T000000Z'
    old.mkdir(parents=True)
    new.mkdir()
    (old / 'report.json').write_text('{"status":"limited"}')
    (new / 'report.json').write_text('{"status":"validated"}')
    result = harness.job.status()
    assert result['report']['status'] == 'validated'
    assert result['runs'] == [{'run_id': new.name}, {'run_id': old.name}]
