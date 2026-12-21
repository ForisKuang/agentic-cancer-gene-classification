"""Runs tests/frontend/test_curator_edit_protection.js under pytest.

A curator's version of an ordinary gene stays on screen when an automated
response behind it arrives late or partial (an older version, or none without a
confirmed revert); a confirmed revert still shows the pipeline version; and
"Re-check no-result genes" is offered only where the server's recheck_allowed
allows it, never for a curator's gene, even one with no citations.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_TEST_SCRIPT = Path(__file__).parent / "frontend" / "test_curator_edit_protection.js"


def test_curator_edit_protection_frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")

    result = subprocess.run(
        [node, str(_TEST_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, (
        f"frontend curator edit protection tests failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
