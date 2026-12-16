"""benchmarks.assessment_arms: three-arm holdout comparison (no live APIs)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

from benchmarks import assessment_arms, run_benchmark
from src.config import settings
from src.models.schema import ResolvedGene
from src.pipeline import assessments, llm_client, orchestrator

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


# Fake for the pipeline's own resolver (orchestrator.normalize_fusions), so the
# coverage preflight never needs HGNC. symbol -> (canonical symbol, HGNC ID);
# SYNTHGENEn resolve to the fixture's HGNC:99900n by default.
RESOLUTIONS = {f"SYNTHGENE{n}": (f"SYNTHGENE{n}", f"HGNC:99900{n}") for n in range(1, 6)}


class _GeneMap(dict):
    inputs: dict = {}


@pytest.fixture(autouse=True)
def resolver(monkeypatch):
    table = dict(RESOLUTIONS)
    calls = []

    async def fake_normalize_fusions(inputs, **_kwargs):
        calls.append(list(inputs))
        gene_map = _GeneMap()
        for value in inputs:
            for part in value.split("::"):  # fusions: each partner is resolved
                canonical, hgnc_id = table.get(part, (part, None))
                gene_map.setdefault(canonical, (
                    ResolvedGene(input_symbol=part, canonical_symbol=canonical, hgnc_id=hgnc_id,
                                 resolved=hgnc_id is not None),
                    [],
                ))[1].append(value)
        return gene_map

    monkeypatch.setattr(orchestrator, "normalize_fusions", fake_normalize_fusions)
    return table


def _assessed_pipeline(seen=None, gene="SYNTHGENE1", status="complete"):
    """Fake pipeline: one annotation under ``gene``; assessment arms attach an external verdict
    whose rationale ended with ``status``."""
    async def fake_run_pipeline(fusions, local_backend=None, mode="full"):
        if seen is not None:
            seen.append((settings.assessment_mode_enabled, mode))
        annotation = {"gene": gene, "cancer_associated": True, "citations": ["90000001"]}
        if settings.assessment_mode_enabled:
            annotation["external_assessment"] = {
                "disagreement": False, "dropped_pmids": [], "rationale_status": status,
            }
        return {"annotations": [annotation], "warnings": []}

    return fake_run_pipeline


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
        external = {"disagreement": True, "dropped_pmids": [{"pmid": "1", "reason": "retracted"}],
                    "rationale_status": "complete"}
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
    assert report["assessment_coverage"]["assessed_holdout_genes"] == 1
    assert report["valid"] is True and report["invalid_reasons"] == []
    normal, haiku = report["arms"]["normal"], report["arms"]["assessment-haiku"]
    assert normal["assessment"]["assessed_genes"] == 0
    assert haiku["assessment"] == {"assessed_genes": 1, "completed_rationales": 1,
                                   "incomplete_rationales": {}, "disagreements": ["SYNTHGENE1"],
                                   "dropped_pmids": 1, "mean_verified_citations": 1.0,
                                   "pipeline_wide": {"annotations": 1, "assessed_genes": 1,
                                                     "completed_rationales": 1,
                                                     "incomplete_rationales": {}}}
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
    preflight = assessment_arms.validate_arms_request(arms=assessment_arms.ARMS, assessment_file=FIXTURE)
    assert preflight.effective == {
        "normal": None,
        "assessment-haiku": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "assessment-opus": "us.anthropic.claude-opus-4-7-v1:0",
    }
    assert preflight.export["usable_records"] >= 1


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
        ("no_holdout_gene", "would assess none of the 1 holdout genes"),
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

    monkeypatch.setattr(run_benchmark, "_run_pipeline", _assessed_pipeline(modes))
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


# --- coverage uses the pipeline's own resolver and lookup (review round 3) ----


def _export(tmp_path, **changes):
    """The fixture export with SYNTHGENE1's record changed."""
    lines = []
    for line in FIXTURE.read_text().splitlines():
        record = json.loads(line)
        if record["gene"]["symbol"] == "SYNTHGENE1":
            for key, value in changes.items():
                record["gene"][key] = value
        lines.append(json.dumps(record))
    path = tmp_path / "export.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


async def test_alias_only_overlap_is_rejected(monkeypatch, tmp_path, resolver):
    """The export lists ALIASG as a searched alias, but the pipeline resolves ALIASG to another
    HGNC ID, so the runtime lookup (HGNC ID, then canonical symbol) never matches it."""
    resolver["ALIASG"] = ("ALIASG", "HGNC:999300")
    export = _export(tmp_path, aliases_searched=["ALIASG"])
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    with pytest.raises(assessment_arms.ArmsPreflightError, match="would assess none of the 1 holdout genes"):
        await assessment_arms.run_assessment_arms(holdout_path=_holdout(tmp_path, "ALIASG"), assessment_file=export)


async def test_renamed_gene_matching_by_hgnc_id_is_covered(monkeypatch, tmp_path, resolver):
    """Holdout uses an old symbol; the resolver maps it to the export's HGNC ID under a new symbol."""
    resolver["OLDNAME"] = ("NEWNAME", "HGNC:999001")  # the fixture's SYNTHGENE1 ID
    # The pipeline annotates the gene under its resolved symbol in every arm.
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _assessed_pipeline(gene="NEWNAME"))
    holdout = tmp_path / "holdout.jsonl"
    holdout.write_text('{"gene": "OLDNAME", "fusions": ["OLDNAME"], "cancer_associated": true, '
                       '"citations": ["90000001"]}\n')
    report = await assessment_arms.run_assessment_arms(holdout_path=holdout, assessment_file=FIXTURE)
    assert report["holdout_symbol_map"] == {"OLDNAME": "NEWNAME"}
    for arm in assessment_arms.ARMS:  # scored as found, not missing, in all three arms
        row = report["arms"][arm]["per_gene_report"][0]
        assert row["gene"] == "OLDNAME"
        assert row["pred_cancer_associated"] is True and row["citation_tp"] == ["90000001"]
        metrics = report["arms"][arm]["categorical_metrics"]
        assert metrics["cancer_associated"]["accuracy"] == 1.0
        assert metrics["citations"]["f1"] == 1.0
    coverage = report["assessment_coverage"]
    assert coverage["assessed_holdout_genes"] == 1
    assert coverage["assessed_genes"] == [{"gene": "NEWNAME", "hgnc_id": "HGNC:999001",
                                           "assessment_id": "synthetic:SYNTHGENE1:0001",
                                           "holdout_gene": True}]
    assert report["valid"] is True


async def test_symbol_match_with_conflicting_hgnc_id_is_rejected(monkeypatch, tmp_path, resolver):
    resolver["SYNTHGENE1"] = ("SYNTHGENE1", "HGNC:999777")  # same symbol, different gene
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    with pytest.raises(assessment_arms.ArmsPreflightError, match="would assess none"):
        await assessment_arms.run_assessment_arms(
            holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE
        )


async def test_resolver_failure_stops_the_run_with_a_clear_reason(monkeypatch, tmp_path):
    async def offline(inputs, **_kwargs):
        raise httpx.ConnectError("HGNC unreachable")

    monkeypatch.setattr(orchestrator, "normalize_fusions", offline)
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    with pytest.raises(assessment_arms.ArmsPreflightError, match="needs HGNC/Ensembl/NCBI network access"):
        await assessment_arms.run_assessment_arms(
            holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE
        )


async def test_unresolved_genes_are_named_in_the_coverage_failure(monkeypatch, tmp_path, resolver):
    resolver["SYNTHGENE1"] = ("SYNTHGENE1", None)  # resolution failed
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    with pytest.raises(assessment_arms.ArmsPreflightError, match="1 of 1 genes could not be resolved"):
        await assessment_arms.run_assessment_arms(
            holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE
        )


async def _unassessed_pipeline(fusions, local_backend=None, mode="full"):
    """Assessment arms that silently ran the normal pipeline."""
    return {"annotations": [{"gene": "SYNTHGENE1", "cancer_associated": True, "citations": []}],
            "warnings": []}


async def test_zero_assessed_arm_marks_the_comparison_invalid(monkeypatch, tmp_path):
    calls = []

    async def pipeline(fusions, local_backend=None, mode="full"):
        calls.append(settings.assessment_mode_enabled)
        return await _unassessed_pipeline(fusions)

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE
    )
    assert report["valid"] is False
    assert report["invalid_reasons"] == [
        "arm assessment-haiku used no assessment for a scored holdout gene (assessed_genes = 0): it was "
        "a normal-pipeline run, so the comparison is not valid"
    ]
    assert calls == [False, True]  # the Opus arm is not run
    assert report["arms"]["assessment-opus"] == {"skipped": "comparison already invalid"}


def test_cli_exits_nonzero_and_shows_no_comparison_when_an_arm_assessed_nothing(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _unassessed_pipeline)
    output = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", [
        "run_benchmark", "--assessment-file", str(FIXTURE), "--holdout", str(_holdout(tmp_path, "SYNTHGENE1")),
        "--no-judge", "--output", str(output),
    ])
    with pytest.raises(SystemExit) as exc:
        run_benchmark.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Assessment benchmark INVALID" in captured.err
    assert "Assessment-mode benchmark" not in captured.out  # the comparison table is not printed
    assert json.loads(output.read_text())["valid"] is False


def test_cli_turns_a_coverage_failure_into_a_usage_error(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    monkeypatch.setattr(sys, "argv", [
        "run_benchmark", "--assessment-file", str(FIXTURE), "--holdout", str(_holdout(tmp_path, "NOTASSESSED")),
        "--no-judge",
    ])
    with pytest.raises(SystemExit) as exc:
        run_benchmark.main()
    assert exc.value.code == 2
    assert "would assess none of the 1 holdout genes" in capsys.readouterr().err


async def test_arm_with_only_incomplete_rationales_invalidates_the_model_comparison(monkeypatch, tmp_path):
    """Every gene keeps the external verdict, but no rationale was written (all fetches failed)."""
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _assessed_pipeline(status="pmid_fetch_failed"))
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE
    )
    haiku = report["arms"]["assessment-haiku"]["assessment"]
    assert (haiku["assessed_genes"], haiku["completed_rationales"]) == (1, 0)
    assert haiku["incomplete_rationales"] == {"pmid_fetch_failed": 1}
    assert report["valid"] is False
    assert report["invalid_reasons"] == [
        "arm assessment-haiku completed no rationale for a scored holdout gene (1 assessed, incomplete: "
        "{'pmid_fetch_failed': 1}): "
        "its model never wrote a used rationale, so the model comparison is not valid"
    ]
    assert report["arms"]["assessment-opus"] == {"skipped": "comparison already invalid"}


def test_cli_exits_nonzero_when_an_arm_completed_no_rationale(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _assessed_pipeline(status="rationale_failed"))
    monkeypatch.setattr(sys, "argv", [
        "run_benchmark", "--assessment-file", str(FIXTURE), "--holdout", str(_holdout(tmp_path, "SYNTHGENE1")),
        "--no-judge",
    ])
    with pytest.raises(SystemExit) as exc:
        run_benchmark.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "completed no rationale" in captured.err
    assert "Assessment-mode benchmark" not in captured.out


async def test_partly_incomplete_arm_stays_valid_and_reports_counts(monkeypatch, tmp_path):
    async def pipeline(fusions, local_backend=None, mode="full"):
        annotations = [{"gene": g, "cancer_associated": True, "citations": []} for g in ("SYNTHGENE1", "SYNTHGENE2")]
        if settings.assessment_mode_enabled:
            annotations[0]["external_assessment"] = {"rationale_status": "complete"}
            annotations[1]["external_assessment"] = {"rationale_status": "rationale_invalid"}
        return {"annotations": annotations, "warnings": []}

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, "SYNTHGENE1", "SYNTHGENE2"), assessment_file=FIXTURE
    )
    assert report["valid"] is True
    summary = report["arms"]["assessment-opus"]["assessment"]
    assert (summary["assessed_genes"], summary["completed_rationales"]) == (2, 1)
    assert summary["incomplete_rationales"] == {"rationale_invalid": 1}
    assessment_arms.print_arms_report(report)


async def test_only_the_unscored_fusion_partner_completing_leaves_the_arm_invalid(monkeypatch, tmp_path):
    """SYNTHGENE2::SYNTHGENE1 with SYNTHGENE1 scored: the unscored partner's completed rationale
    must not make the arm look valid when every scored gene's rationale failed."""
    holdout = tmp_path / "holdout.jsonl"
    holdout.write_text('{"gene": "SYNTHGENE1", "fusions": ["SYNTHGENE2::SYNTHGENE1"], '
                       '"cancer_associated": true, "citations": []}\n')

    async def pipeline(fusions, local_backend=None, mode="full"):
        annotations = [{"gene": g, "cancer_associated": True, "citations": []} for g in ("SYNTHGENE2", "SYNTHGENE1")]
        if settings.assessment_mode_enabled:
            annotations[0]["external_assessment"] = {"rationale_status": "complete"}  # unscored partner
            annotations[1]["external_assessment"] = {"rationale_status": "pmid_fetch_failed"}  # scored
        return {"annotations": annotations, "warnings": []}

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    report = await assessment_arms.run_assessment_arms(holdout_path=holdout, assessment_file=FIXTURE)
    summary = report["arms"]["assessment-haiku"]["assessment"]
    assert (summary["assessed_genes"], summary["completed_rationales"]) == (1, 0)
    assert summary["incomplete_rationales"] == {"pmid_fetch_failed": 1}
    assert summary["pipeline_wide"] == {"annotations": 2, "assessed_genes": 2, "completed_rationales": 1,
                                        "incomplete_rationales": {"pmid_fetch_failed": 1}}
    assert report["valid"] is False
    assert "completed no rationale for a scored holdout gene" in report["invalid_reasons"][0]


async def test_standalone_benchmark_does_not_map_renamed_symbols(monkeypatch, tmp_path):
    """Pins today's standalone behaviour: no rename map, so a gene the pipeline annotates under a
    new symbol is scored as a missing prediction for its old holdout symbol."""
    holdout = tmp_path / "holdout.jsonl"
    holdout.write_text('{"gene": "OLDNAME", "fusions": ["OLDNAME"], "cancer_associated": true, '
                       '"citations": ["90000001"]}\n')

    async def pipeline(fusions, local_backend=None, mode="full"):
        return {"annotations": [{"gene": "NEWNAME", "cancer_associated": True, "citations": ["90000001"]}]}

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    report = await run_benchmark.run_benchmark(holdout_path=holdout, no_judge=True)
    row = report["per_gene_report"][0]
    assert row["gene"] == "OLDNAME"
    assert row["pred_cancer_associated"] is None and row["citation_tp"] == []
    assert report["categorical_metrics"]["citations"]["recall"] == 0.0
