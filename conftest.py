"""Resolve the current patched host and isolate host configuration during tests."""
import os
import sys
from pathlib import Path

import pytest

HOST = Path(os.environ.get(
    'PIMC_HOST_ROOT',
    Path(__file__).resolve().parents[1] / 'hermes-agent-sync',
)).resolve()
if HOST.is_dir():
    sys.path[:0] = [str(HOST), str(HOST / 'packages')]


@pytest.fixture(autouse=True)
def _isolated_hermes_home(tmp_path, monkeypatch):
    """Never let tests inherit a real user's Hermes profile/configuration."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'hermes-home'))
    monkeypatch.setenv('HOME', str(tmp_path / 'user-home'))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'localappdata'))
    monkeypatch.setenv('USERPROFILE', str(tmp_path / 'user-home'))
