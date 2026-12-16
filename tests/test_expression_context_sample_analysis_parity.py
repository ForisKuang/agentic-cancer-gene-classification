"""The ported placement against its original in ``expression_stats/``.

Lives in the application's tests because neither side may import the other:
``src/`` never imports the producer, and nothing under ``expression_stats/``
imports the application. Skips once the producer is removed.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import numpy as np
import pytest

from src.expression_context.sample_analysis import placement as port
from src.expression_context.sample_analysis import reference
from tests.expression_context_analysis_helpers import COHORTS, ne_like_bladder, sample, write_bundle

PRODUCER = Path(__file__).resolve().parents[1] / "expression_stats"
pytestmark = pytest.mark.skipif(not PRODUCER.is_dir(), reason="the producer has been removed")


@pytest.fixture
def producer(monkeypatch):
    monkeypatch.syspath_prepend(str(PRODUCER))
    return lambda name: importlib.import_module(f"sample_reference.{name}")


@pytest.fixture(scope="module")
def bundle_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp("parity") / "v1"
    write_bundle(path)
    return path


def _samples():
    values = {cohort: sample(cohort, seed=40 + i) for i, cohort in enumerate(COHORTS)}
    values["ne_like"] = ne_like_bladder()
    values["mixed"] = {g: (a + b) / 2 for (g, a), b in
                       zip(sample("LUAD").items(), sample("LUSC").values(), strict=True)}
    values["missing_some"] = {g: v for i, (g, v) in enumerate(sample().items()) if i % 9}
    values["low_coverage"] = {g: v for i, (g, v) in enumerate(sample().items()) if i % 3 == 0}
    return values


def test_place_matches_the_original(producer, bundle_dir):
    original = producer("placement")
    model = original.load_model(bundle_dir / "projection.npz")
    ours = reference.load_bundle(bundle_dir).model
    statuses = set()
    for name, values in _samples().items():
        symbols, tpm = list(values), list(values.values())
        for k in (None, 7):
            expected = original.place(symbols, tpm, model, k=k)
            assert port.place(symbols, tpm, ours, k=k) == expected, name
            statuses.add(expected["status"])
    assert statuses == {"ok", "insufficient_coverage"}
    # Duplicates are summed, case is ignored, unknown genes are dropped.
    symbols, tpm = [*values, "zfill0001", "UNKNOWN"], [*values.values(), 5.0, 9.0]
    assert port.place(symbols, tpm, ours) == original.place(symbols, tpm, model)


def test_code_is_the_same_apart_from_the_docstring(producer):
    def code(module):
        tree = ast.parse(Path(module.__file__).read_text())
        return ast.dump(ast.Module(tree.body[1:], []))

    assert code(port) == code(producer("placement"))


def test_both_verifiers_accept_the_bundle(producer, bundle_dir):
    original = producer("bundle")
    manifest = original.verify(bundle_dir)
    assert reference.load_bundle(bundle_dir).bundle_id == manifest["bundle_id"]
    assert reference.REQUIRED == original.REQUIRED
    assert reference.bundle_id(manifest) == original.bundle_id(manifest)
    assert np.array_equal(port.MODEL_KEYS, producer("placement").MODEL_KEYS)
