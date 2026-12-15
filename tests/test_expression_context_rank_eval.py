"""The offline weight evaluation, on invented grades."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from src.expression_context.sample_analysis import rank_eval
from src.expression_context.sample_analysis.config import DEFAULT_CONFIG, RankWeights

DOC = Path(__file__).resolve().parents[1] / "docs" / "rna-sample-analysis.md"


def row(symbol, **values):
    return {"symbol": symbol, "fixed_target": False, "o": 0.5, "a": 0.4, "l": 0.0, "e": 0.9,
            "z": 2.0, **values}


def case(case_id, *, best="TIER"):
    """Two outliers: one stands out by z (o), the other by tier (a)."""
    other = {"TIER": "OUTLIER", "OUTLIER": "TIER"}[best]
    return {"case_id": case_id, "grades": {best: 2, other: 0},
            "candidates": [row("OUTLIER", o=1.0, a=0.15, z=4.0), row("TIER", o=0.25, a=1.0, z=1.0)]}


def write(tmp_path, cases):
    path = tmp_path / "grades.json"
    path.write_text(json.dumps({"schema_version": "1", "cases": cases}))
    return path


def test_grid_is_every_005_step_and_contains_the_defaults():
    grid = rank_eval.weight_grid()
    assert len(grid) == 231 == len({tuple(w.model_dump().values()) for w in grid})
    assert any(rank_eval._distance(w) < 1e-12 for w in grid)


def test_metrics_by_hand(tmp_path):
    cases = rank_eval.load_cases(write(tmp_path, [
        {**case("a"), "grades": {"TIER": 2, "OUTLIER": 1, "ELSEWHERE": 2}}, case("b"), case("c")]))
    outlier_first = RankWeights(outlier=1, actionability=0, lineage=0)
    assert rank_eval.ranked_genes(cases[0], outlier_first) == ["OUTLIER", "TIER"]
    ndcg, recall = rank_eval.metrics(cases[0], outlier_first)
    second, third = 0.6309297535714575, 0.5  # 1/log2(3), 1/log2(4)
    # ELSEWHERE can't be shown, but still counts in the ideal order and in recall.
    assert ndcg == pytest.approx((1 + 3 * second) / (3 + 3 * second + third))
    assert recall == 0.5


def test_leave_one_out_learns_a_consistent_preference_but_changes_nothing(tmp_path):
    cases = rank_eval.load_cases(write(tmp_path, [case(c) for c in "abcd"]))
    before = DEFAULT_CONFIG.model_dump()
    report = rank_eval.evaluate(cases, penalty=0.01)
    assert report["n_cases"] == 4 and report["n_weight_combinations"] == 231
    assert [f["held_out_case"] for f in report["folds"]] == list("abcd")
    assert report["held_out_metrics"]["ndcg_at_15"] == 1
    assert report["default_metrics"]["ndcg_at_15"] < 1
    assert DEFAULT_CONFIG.model_dump() == before and "not changed" in report["note"]
    # A heavy penalty pins the weights to the defaults.
    pinned = rank_eval.evaluate(cases, penalty=1e6)
    assert pinned["weights_fitted_on_all_cases"] == pytest.approx(DEFAULT_CONFIG.weights.model_dump())
    assert pinned["held_out_metrics"] == pinned["default_metrics"]


def test_held_out_case_does_not_influence_its_own_weights(tmp_path):
    cases = [case("a"), case("b"), case("odd", best="OUTLIER")]
    report = rank_eval.evaluate(rank_eval.load_cases(write(tmp_path, cases)), penalty=0.01)
    odd = report["folds"][2]
    assert odd["held_out_case"] == "odd" and odd["held_out"]["ndcg_at_15"] < 1


@pytest.mark.parametrize(
    "cases, message",
    [([case("a"), case("b")], "at least 3"),
     ([case("a"), case("a"), case("b")], "unique"),
     ([{**case("a"), "grades": {"TIER": 3}}] * 3, "grades"),
     ([{**case("a"), "grades": {"TIER": 0}}] * 3, "no gene is graded"),
     ([{**case("a"), "analysis": "x.json"}] * 3, "either analysis or candidates"),
     ([{"case_id": "a", "grades": {"T": 2}, "analysis": "absent.json"}] * 3, "cannot read"),
     ([{**case("a"), "candidates": [row("T"), row("T")]}] * 3, "listed twice"),
     ([{**case("a"), "candidates": [row("T", z=None)]}] * 3, "together")],
)
def test_bad_input_is_refused(tmp_path, capsys, cases, message):
    assert rank_eval.main([str(write(tmp_path, cases))]) == 2
    captured = capsys.readouterr()
    assert message in captured.err and captured.out == ""


SECRET = "SYN-SECRET-7"


@pytest.mark.parametrize(
    "cases",
    [[{"case_id": SECRET, "grades": {SECRET: SECRET}}] * 3,
     [{"case_id": SECRET, "grades": {SECRET: 0}, "candidates": [row(SECRET)]}] * 3,
     [{"case_id": SECRET, "grades": {SECRET: 2}}] * 3,
     [{"case_id": SECRET, "grades": {SECRET: 2}, "analysis": SECRET}] * 3,
     [{"case_id": SECRET, "grades": {SECRET: 2}, "analysis": "result.json"}] * 3,
     [{"case_id": SECRET, "grades": {SECRET: 2}, "candidates": [row(SECRET, z=123.456, o=77.25)]}] * 3,
     [{"case_id": SECRET, "grades": {SECRET: 2}, "candidates": [row(SECRET, z=None, e=0.77)]}] * 3,
     [{"case_id": SECRET, "grades": {SECRET: 2}, "candidates": [row(SECRET)] * 2}] * 3,
     [{"case_id": SECRET, SECRET: 1, "grades": {SECRET: 2}}] * 3,
     [{"case_id": SECRET, "grades": {SECRET: 2}, "candidates": [row(SECRET)]}] * 3],
)
def test_errors_do_not_quote_the_input(tmp_path, capsys, cases):
    """Review round 1: raw validation errors print the offending values."""
    (tmp_path / "result.json").write_text(json.dumps(
        {"result": {"candidates": [row(SECRET, z=SECRET)]}}))
    assert rank_eval.main([str(write(tmp_path, cases))]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("rank_eval: ")
    for value in (SECRET, "123.456", "77.25", "0.77", "Traceback", str(tmp_path)):
        assert value not in captured.err


def test_malformed_files_are_refused_without_quoting(tmp_path, capsys):
    path = tmp_path / "grades.json"
    for content in (f'{{"{SECRET}'.encode(), b"\xff" + SECRET.encode()):
        path.write_bytes(content)
        assert rank_eval.main([str(path)]) == 2
        assert SECRET not in capsys.readouterr().err
    assert rank_eval.main([str(tmp_path / SECRET)]) == 2
    assert SECRET not in capsys.readouterr().err


def test_documented_example_runs(tmp_path, capsys):
    """The example in the docs, whose first case points at a stored result."""
    blocks = re.findall(r"```json\n(.*?)```", DOC.read_text(), re.S)
    example = json.loads(next(b for b in blocks if '"cases"' in b))
    analysis = next(c["analysis"] for c in example["cases"] if "analysis" in c)
    (tmp_path / analysis).write_text(json.dumps({"result": {"candidates": case("x")["candidates"]}}))
    path = tmp_path / "grades.json"
    path.write_text(json.dumps(example))
    assert rank_eval.main([str(path), "--penalty", "0.1"]) == 0
    assert json.loads(capsys.readouterr().out)["n_cases"] == len(example["cases"])
