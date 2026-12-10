import sys
from pathlib import Path

import pytest

FAKE_CLAUDE = [sys.executable, str(Path(__file__).with_name("fake_claude.py"))]


@pytest.fixture
def fake_claude_env(tmp_path, monkeypatch):
    """Environment for the fake CLI; returns the path of its invocation log."""
    log = tmp_path / "claude_calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "echo")
    return log


@pytest.fixture(autouse=True)
def _daemon_over_the_link(monkeypatch):
    """AMPI_TEST_LINK=1: every Daemon the tests build talks to its executor over the link (tests/link_mode.py)."""
    import os
    if os.environ.get("AMPI_TEST_LINK"):
        from link_mode import install
        install(monkeypatch)
