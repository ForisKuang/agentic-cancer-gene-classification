"""benchmarks.assessment_arms: three-arm holdout comparison (no live APIs)."""

from __future__ import annotations

from pathlib import Path

import sys

import pytest

from benchmarks import assessment_arms, run_benchmark
from src.config import settings
from src.pipeline import assessments, llm_client

FIXTURE = Path(__file__).parent / "fixtures" / "assessment_mode" / "synthetic_assessments.jsonl"


@pytest.fixture(autouse=True)
def _direct_anthropic(monkeypatch):
    monkeypatch.setattr(settings, "anthropic_sdk_provider", "anthropic")
    monkeypatch.setattr(settings, "synthesis_fast_model", "claude-haiku-4-5-20251001")
    monkeypatch.setattr(settings, "synthesis_model", "claude-opus-4-7")
    # The fixture export is synthetic; the preflight loads it with the run's settings.
    monkeypatch.setattr(settings, "assessment_mode_allow_synthetic", True)
    assessments._INDEX_CACHE.clear()
    yield
    assessments._INDEX_CACHE.clear()


def _holdout(tmp_path, *genes):
    path = tmp_path / "holdout.jsonl"
    path.write_text("".join(
        f'{{"gene": "{gene}", "fusions": ["{gene}"], "cancer_associated": true}}\n' for gene in genes
    ))
    return path


async def _must_not_run(*args, **kwargs):
    raise AssertionError("pipeline ran despite a failed preflight")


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
    assert report["assessment_coverage"]["covered_genes"] == 1
    assert report["assessment_coverage"]["holdout_genes"] == 1
    normal, haiku = report["arms"]["normal"], report["arms"]["assessment-haiku"]
    assert normal["assessment"]["assessed_genes"] == 0
    assert haiku["assessment"] == {"assessed_genes": 1, "disagreements": ["SYNTHGENE1"],
                                   "dropped_pmids": 1, "mean_verified_citations": 1.0}
    assert haiku["latency"]["per_gene_total_ms"]["mean"] == 1500.0
    assert haiku["latency"]["per_gene_llm_ms_mean"] == 900.0
    assert haiku["categorical_metrics"]["citations"]["f1"] == 1.0
    assert normal["effective_rationale_model"] is None
    assert haiku["effective_rationale_model"] == settings.synthesis_fast_model
    assert report["arms"]["assessment-opus"]["effective_rationale_model"] == settings.synthesis_model
    assessment_arms.print_arms_report(report)  # smoke: renders without error


def test_unknown_arm_is_rejected():
    with pytest.raises(ValueError, match="Unknown arm"):
        assessment_arms.arm_settings("assessment-sonnet", FIXTURE)
    with pytest.raises(ValueError, match="distinct values"):
        assessment_arms.validate_arms_request(arms=["normal", "assessment-sonnet"], assessment_file=FIXTURE)


@pytest.mark.parametrize(
    ("fast", "deep", "bedrock", "message"),
    [
        # swapped Haiku/Opus
        ("claude-opus-4-7", "claude-haiku-4-5-20251001", {}, "assessment-haiku must be served by a Haiku"),
        # two distinct IDs from one family
        ("claude-haiku-4-5-20251001", "claude-3-5-haiku-20241022", {}, "assessment-opus must be served by an? Opus"),
        ("claude-sonnet-4-5", "claude-opus-4-7", {}, "assessment-haiku must be served by a Haiku"),
        # a Bedrock purpose mapping that serves the wrong family
        ("claude-haiku-4-5-20251001", "claude-opus-4-7",
         {"bedrock_synthesis_model": "us.anthropic.claude-haiku-4-5-20251001-v1:0"},
         "assessment-opus must be served by an? Opus"),
        # a served ID whose family cannot be told
        ("claude-haiku-4-5-20251001", "claude-opus-4-7",
         {"bedrock_synthesis_model": "arn:aws:bedrock:us-east-1:0:application-inference-profile/x"},
         "unknown family"),
    ],
)
async def test_wrong_model_family_is_rejected_before_any_pipeline_call(
    monkeypatch, tmp_path, fast, deep, bedrock, message
):
    monkeypatch.setattr(settings, "synthesis_fast_model", fast)
    monkeypatch.setattr(settings, "synthesis_model", deep)
    if bedrock:
        monkeypatch.setattr(settings, "anthropic_sdk_provider", "bedrock")
        monkeypatch.setattr(settings, "bedrock_synthesis_fast_model", "")
        monkeypatch.setattr(settings, "bedrock_synthesis_model", "")
        monkeypatch.setattr(llm_client, "_BEDROCK_MODEL_ALIASES", {
            "claude-haiku-4-5-20251001": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
            "claude-opus-4-7": "us.anthropic.claude-opus-4-7-v1:0",
        })
        for key, value in bedrock.items():
            monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    with pytest.raises(ValueError, match=message):
        await assessment_arms.run_assessment_arms(
            holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE
        )


def test_matching_families_pass_including_through_bedrock(monkeypatch):
    monkeypatch.setattr(settings, "anthropic_sdk_provider", "bedrock")
    monkeypatch.setattr(settings, "bedrock_synthesis_fast_model", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
    monkeypatch.setattr(settings, "bedrock_synthesis_model", "us.anthropic.claude-opus-4-7-v1:0")
    preflight = assessment_arms.validate_arms_request(
        arms=assessment_arms.ARMS, assessment_file=FIXTURE, holdout_genes=["SYNTHGENE1", "OTHER"]
    )
    assert preflight.effective == {
        "normal": None,
        "assessment-haiku": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "assessment-opus": "us.anthropic.claude-opus-4-7-v1:0",
    }
    assert preflight.coverage["covered_genes"] == 1 and preflight.coverage["uncovered"] == ["OTHER"]


def _write(tmp_path, name, data: bytes):
    path = tmp_path / name
    path.write_bytes(data)
    return path


@pytest.mark.parametrize(
    ("export", "message"),
    [
        ("corrupt_gzip", "assessment file is unusable"),
        ("invalid_record", "assessment file is unusable"),
        ("only_synthetic", "no usable record"),
        ("no_holdout_gene", "covers none of the 1 holdout genes"),
    ],
)
async def test_unusable_export_is_rejected_before_any_pipeline_call(monkeypatch, tmp_path, export, message):
    import gzip

    good = FIXTURE.read_bytes()
    holdout_gene = "SYNTHGENE1"
    if export == "corrupt_gzip":
        path = _write(tmp_path, "a.jsonl.gz", gzip.compress(good)[:-20])
    elif export == "invalid_record":
        path = _write(tmp_path, "a.jsonl", good + b'{"schema_version": "gene-assessment/1"}\n')
    elif export == "only_synthetic":
        monkeypatch.setattr(settings, "assessment_mode_allow_synthetic", False)
        path = FIXTURE
    else:
        path, holdout_gene = FIXTURE, "NOTASSESSED"
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    with pytest.raises(ValueError, match=message):
        await assessment_arms.run_assessment_arms(
            holdout_path=_holdout(tmp_path, holdout_gene), assessment_file=path
        )


def test_cli_rejects_a_corrupt_export_before_any_pipeline_call(monkeypatch, capsys, tmp_path):
    import gzip

    corrupt = _write(tmp_path, "a.jsonl.gz", gzip.compress(FIXTURE.read_bytes())[:-20])
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    monkeypatch.setattr(sys, "argv", [
        "run_benchmark", "--assessment-file", str(corrupt), "--holdout", str(_holdout(tmp_path, "SYNTHGENE1")),
        "--no-judge",
    ])
    with pytest.raises(SystemExit) as exc:
        run_benchmark.main()
    assert exc.value.code == 2
    assert "assessment file is unusable" in capsys.readouterr().err


def test_cli_rejects_swapped_models_before_any_pipeline_call(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(settings, "synthesis_fast_model", "claude-opus-4-7")
    monkeypatch.setattr(settings, "synthesis_model", "claude-haiku-4-5-20251001")
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    monkeypatch.setattr(sys, "argv", [
        "run_benchmark", "--assessment-file", str(FIXTURE), "--holdout", str(_holdout(tmp_path, "SYNTHGENE1")),
        "--no-judge",
    ])
    with pytest.raises(SystemExit) as exc:
        run_benchmark.main()
    assert exc.value.code == 2
    assert "must be served by a Haiku model" in capsys.readouterr().err


async def test_arm_runner_validates_before_running(monkeypatch, tmp_path):
    async def must_not_run(*args, **kwargs):
        raise AssertionError("pipeline ran for an invalid arm request")

    monkeypatch.setattr(run_benchmark, "_run_pipeline", must_not_run)
    with pytest.raises(ValueError, match="--local"):
        await assessment_arms.run_assessment_arms(
            holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE, local_backend="claude"
        )


async def test_core_mode_is_honoured_in_every_arm(monkeypatch, tmp_path):
    holdout = tmp_path / "holdout.jsonl"
    holdout.write_text('{"gene": "SYNTHGENE1", "fusions": ["SYNTHGENE1"], "cancer_associated": true}\n')
    modes = []

    async def fake_run_pipeline(fusions, local_backend=None, mode="full"):
        modes.append((settings.assessment_mode_enabled, mode))
        return {"annotations": [], "warnings": []}

    monkeypatch.setattr(run_benchmark, "_run_pipeline", fake_run_pipeline)
    report = await assessment_arms.run_assessment_arms(
        holdout_path=holdout, assessment_file=FIXTURE, mode="core"
    )
    assert modes == [(False, "core"), (True, "core"), (True, "core")]
    assert report["mode"] == "core"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--results", "saved.json"], "--results"),
        (["--results-csv", "out.csv"], "--results-csv"),
        (["--route", "local"], "--route local"),
        (["--local"], "--local cannot run assessment arms"),
        (["--assessment-arms", "normal,assessment-sonnet"], "distinct values"),
    ],
)
def test_cli_rejects_unsupported_combinations_before_any_pipeline_call(
    monkeypatch, capsys, extra, message
):
    async def must_not_run(*args, **kwargs):
        raise AssertionError("pipeline ran despite an invalid option combination")

    monkeypatch.setattr(run_benchmark, "_run_pipeline", must_not_run)
    monkeypatch.setattr(run_benchmark, "_run_pipeline_via_local_route", must_not_run)
    monkeypatch.setattr(
        sys, "argv", ["run_benchmark", "--assessment-file", str(FIXTURE), "--no-judge", *extra]
    )
    with pytest.raises(SystemExit) as exc:
        run_benchmark.main()
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_cli_rejects_arms_without_assessment_file(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["run_benchmark", "--assessment-arms", "normal", "--no-judge"])
    with pytest.raises(SystemExit):
        run_benchmark.main()
    assert "--assessment-arms needs --assessment-file" in capsys.readouterr().err


@pytest.mark.parametrize("route", ["direct", "local"])
async def test_standalone_benchmark_forces_assessment_mode_off(monkeypatch, tmp_path, route):
    holdout = tmp_path / "holdout.jsonl"
    holdout.write_text('{"gene": "G", "fusions": ["G"], "cancer_associated": true, "citations": []}\n')
    monkeypatch.setattr(settings, "assessment_mode_enabled", True)  # a deployment's setting
    seen = []

    async def fake(fusions, local_backend=None, mode="full"):
        seen.append(settings.assessment_mode_enabled)
        return {"annotations": [{"gene": "G", "cancer_associated": True, "citations": []}]}

    monkeypatch.setattr(run_benchmark, "_run_pipeline", fake)
    monkeypatch.setattr(run_benchmark, "_run_pipeline_via_local_route", fake)
    await run_benchmark.run_benchmark(holdout_path=holdout, no_judge=True, route=route)
    assert seen == [False]
    assert settings.assessment_mode_enabled is True  # restored
