"""Runs tests/frontend/test_expression_context_samples.js (the Samples tab of
the Expression stats page) under pytest, like test_expression_context_web.py."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_expression_context_samples_frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")
    result = subprocess.run(
        [node, str(ROOT / "tests" / "frontend" / "test_expression_context_samples.js")],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, (
        f"samples tab tests failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
