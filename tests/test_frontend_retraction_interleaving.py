"""Runs tests/frontend/test_retraction_interleaving.js under pytest.

Seeded random interleavings of saved-run opens, job polls, enrichment statuses,
curator saves and failed submissions or reruns, checking after every step that
the run on screen shows and exports no paper confirmed retracted for that run,
every other paper the server supplied for it, and the latest curator version.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_TEST_SCRIPT = Path(__file__).parent / "frontend" / "test_retraction_interleaving.js"


def test_retraction_interleavings():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")

    result = subprocess.run([node, str(_TEST_SCRIPT)], capture_output=True, text=True, timeout=300)

    assert result.returncode == 0, (
        f"retraction interleaving tests failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
