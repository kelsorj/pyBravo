"""Settings shared by every test."""

import sys

import pytest


@pytest.fixture(scope="session")
def _session_runs_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("runs")


@pytest.fixture(autouse=True)
def _runs_are_recorded_in_a_temporary_folder(_session_runs_dir, monkeypatch):
    """Starting a workflow records a run. Tests must never write one into the user's home folder."""
    monkeypatch.setenv("PYBRAVO_RUNS_DIR", str(_session_runs_dir))
    server = sys.modules.get("pybravo.web.server")
    if server is not None:
        monkeypatch.setattr(server, "_run_store", None, raising=False)
