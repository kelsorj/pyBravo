"""Run the offline review's real browser validation against synthetic drafts."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "tests" / "fixtures" / "femto_deck_reference_ui.cjs"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def test_deck_reference_frontend_validates_and_exports_synthetic_observations():
    result = subprocess.run(["node", "--test", "--test-reporter=tap", str(SUITE)], cwd=ROOT,
                            capture_output=True, text=True, timeout=20)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "# tests 29" in result.stdout
    assert "# pass 29" in result.stdout
    assert "# skipped 0" in result.stdout
