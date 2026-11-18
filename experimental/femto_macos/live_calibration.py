"""Automatic capture, analysis and review of deck accuracy measurements."""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


class DeckCalibration:
    def __init__(self, preview, profile: Path, directory: Path):
        self.preview, self.profile, self.directory = preview, profile, directory
        self.lock = threading.RLock()
        self.thread = None
        self.result = {'status': 'idle', 'summary': 'No deck accuracy measurement has been run.'}

    def status(self, run_id: str | None = None) -> dict:
        with self.lock:
            runs = sorted(self.directory.glob('*/report.json'), reverse=True)[:50]
            if run_id is not None:
                allowed = {path.parent.name: path for path in runs}
                if run_id not in allowed:
                    raise ValueError('Unknown calibration run')
                return {'status': 'complete', 'run_id': run_id,
                        'report': json.loads(allowed[run_id].read_text())}
            result = dict(self.result)
            result['runs'] = [{'run_id': path.parent.name} for path in runs]
            if result['status'] == 'idle' and runs:
                result.update(status='complete', run_id=runs[0].parent.name,
                              summary='Latest saved deck accuracy measurement.',
                              report=json.loads(runs[0].read_text()))
            return result

    def start(self) -> dict:
        with self.lock:
            if self.thread and self.thread.is_alive():
                return self.status()
            if not self.preview.state.snapshot(include_images=False)['live']:
                raise ValueError('Start the camera and wait for fresh RGB and depth before measuring')
            self.result = {'status': 'running', 'summary': 'Capturing distinct sensor frames for deck accuracy.',
                           'frames_captured': 0}
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()
            return self.status()

    def review_image(self, run_id: str) -> bytes:
        self.status(run_id)  # The same bounded saved-run allowlist used by review.
        path = self.directory / run_id / 'review.png'
        if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('No review image is available for this measurement')
        return path.read_bytes()

    def _run(self):
        try:
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
            output = self.directory / stamp
            output.mkdir(parents=True, exist_ok=False)
            snapshots, seen_sequences, seen_payloads = [], set(), set()
            identity = None
            deadline = time.monotonic() + 30
            while len(snapshots) < 16 and time.monotonic() < deadline:
                arrays = self.preview.state.numeric_snapshot()
                meta = json.loads(arrays['metadata_json'].tobytes())
                # Freeze the complete converter provenance as well as the
                # sensor stream. A restart can load a different native profile
                # while the USB capture stream continues uninterrupted.
                conversion = {key: meta[key] for key in (
                    'conversion_backend', 'native_macos_depth_engine',
                    'native_profile_sha256', 'converter_provenance') if key in meta}
                current = (meta['serial'], meta['depth_mode'], meta['generation'], meta.get('stream_id'),
                           json.dumps(conversion, sort_keys=True, separators=(',', ':'), allow_nan=False))
                if identity is not None and current != identity:
                    raise ValueError('Camera restarted or changed mode, or depth converter identity changed '
                                     'during calibration; no result accepted')
                identity = current
                sequence, payload = meta['depth_sequence'], meta['raw_sha256']
                if sequence not in seen_sequences and payload not in seen_payloads:
                    seen_sequences.add(sequence)
                    seen_payloads.add(payload)
                    np.savez(output / ('frame-%03d.npz' % len(snapshots)), **arrays)
                    snapshots.append(arrays)
                    with self.lock:
                        self.result['frames_captured'] = len(snapshots)
                time.sleep(.2)
            if len(snapshots) < 8:
                raise ValueError('Insufficient distinct fresh frames for accuracy analysis')
            with self.lock:
                self.result['summary'] = 'Checking factory rays, deck edges and held-out positions.'
            from experimental.femto_macos.deck_accuracy import analyze_deck_snapshots
            report = analyze_deck_snapshots(snapshots, self.profile, self.preview.nvram, mode=identity[1])
            report.update(json.loads(identity[4]))
            alignment = getattr(self.preview.state, 'alignment', None)
            if alignment is not None:
                from experimental.femto_macos.factory_alignment import validate_registration
                report['rgb_registration'] = validate_registration(snapshots, report, alignment)
            (output / 'report.json').write_text(json.dumps(report, indent=2, allow_nan=False))
            try:
                from experimental.femto_macos.deck_accuracy import render_deck_review
                render_deck_review(snapshots[0]['amplitude'], report, output / 'review.png')
            except Exception as exc:
                logger.warning('Deck report saved but review image could not be rendered: %s', exc)
            with self.lock:
                self.result = {'status': 'complete', 'run_id': stamp, 'report': report,
                               'summary': 'Deck accuracy analysis finished: %s.' % report.get('status', 'review required')}
        except Exception as exc:
            logger.exception('Automatic deck accuracy measurement failed')
            with self.lock:
                self.result = {'status': 'failed', 'summary': str(exc)}
