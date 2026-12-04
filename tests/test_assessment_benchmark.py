"""benchmarks.assessment_arms: three-arm holdout comparison (no live APIs)."""

from __future__ import annotations

from pathlib import Path

from benchmarks import assessment_arms, run_benchmark
from src.config import settings

FIXTURE = Path(__file__).parent / "fixtures" / "assessment_mode" / "synthetic_assessments.jsonl"


async def test_runs_three_arms_with_their_settings_and_restores_them(monkeypatch, tmp_path):
    holdout = tmp_path / "holdout.jsonl"
    holdout.write_text(
        '{"gene": "SYNTHGENE1", "fusions": ["SYNTHGENE1"], "cancer_associated": true, '
        '"citations": ["90000001"]}\n'
    )
    seen = []

    async def fake_run_pipeline(fusions, local_backend=None, mode="full"):
        seen.append((settings.assessment_mode_enabled, settings.assessment_mode_rationale_model,
                     settings.assessment_mode_file))
        external = {"disagreement": True, "dropped_pmids": [{"pmid": "1", "reason": "retracted"}]}
        annotation = {"gene": "SYNTHGENE1", "cancer_associated": True, "citations": ["90000001"],
                      "timings_ms": {"total": 1500.0, "assessment_rationale": 900.0}}
        if settings.assessment_mode_enabled:
            annotation["external_assessment"] = external
        return {"annotations": [annotation], "warnings": []}

    monkeypatch.setattr(run_benchmark, "_run_pipeline", fake_run_pipeline)
    before = (settings.assessment_mode_enabled, settings.assessment_mode_rationale_model,
              settings.assessment_mode_file)

    report = await assessment_arms.run_assessment_arms(
        holdout_path=holdout, assessment_file=FIXTURE, no_judge=True
    )

    assert seen == [
        (False, before[1], before[2]),
        (True, settings.synthesis_fast_model, str(FIXTURE)),
        (True, settings.synthesis_model, str(FIXTURE)),
    ]
    assert (settings.assessment_mode_enabled, settings.assessment_mode_rationale_model,
            settings.assessment_mode_file) == before
    assert list(report["arms"]) == list(assessment_arms.ARMS)
    normal, haiku = report["arms"]["normal"], report["arms"]["assessment-haiku"]
    assert normal["assessment"]["assessed_genes"] == 0
    assert haiku["assessment"] == {"assessed_genes": 1, "disagreements": ["SYNTHGENE1"],
                                   "dropped_pmids": 1, "mean_verified_citations": 1.0}
    assert haiku["latency"]["per_gene_total_ms"]["mean"] == 1500.0
    assert haiku["latency"]["per_gene_llm_ms_mean"] == 900.0
    assert haiku["categorical_metrics"]["citations"]["f1"] == 1.0
    assessment_arms.print_arms_report(report)  # smoke: renders without error


def test_unknown_arm_is_rejected():
    import pytest

    with pytest.raises(ValueError, match="Unknown arm"):
        assessment_arms.arm_settings("assessment-sonnet", FIXTURE)
