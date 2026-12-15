"""Runs tests/frontend/test_oncotagger_ui.js under pytest.

Uses the node + vm harness in tests/frontend/curation_harness.js to render
app.js's real Results and No result cards for every OncoTagger display state
(verdict reused, ACGC disagrees, not checked, curator override, papers only),
for genes and saved runs without the records, and for hostile text.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_TEST_SCRIPT = Path(__file__).parent / "frontend" / "test_oncotagger_ui.js"


def test_oncotagger_ui_frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")

    result = subprocess.run([node, str(_TEST_SCRIPT)], capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, (
        f"frontend OncoTagger UI tests failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
