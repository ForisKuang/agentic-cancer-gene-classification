"""benchmarks.assessment_arms: three-arm holdout comparison (no live APIs)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

from benchmarks import assessment_arms, run_benchmark
from src.config import settings
from src.models.schema import LiteratureRecord, ResolvedGene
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


# --- routed OncoTagger arms: routes, per-route results, preflight ----------------

ROUTED_GENES = ("SYNTHGENE1", "SYNTHGENE2", "SYNTHGENE3", "SYNTHGENE4", "SYNTHGENE5", "NOTASSESSED")
_BUCKETS = {"IIb": "II", "IIIa": "III", "IIIc": "III", "IV": "IV", "IIa": "II"}


def _oncotagger_export(tmp_path, classes=("IIb", "IIIa", "IIIc", "IV", None), scores=None, **provenance):
    """The synthetic fixture records re-labelled as OncoTagger's, one class per SYNTHGENEn
    (None: no subtype, i.e. an unknown class)."""
    from src.models.gene_assessment import GeneAssessment
    from src.pipeline.oncotagger_import import write_scores

    records = sorted((json.loads(line) for line in FIXTURE.read_text().splitlines()),
                     key=lambda record: record["gene"]["symbol"])
    for record, final_class in zip(records, classes):
        bucket = record["decisions"]["bucket"]
        bucket["subtypes"] = [final_class] if final_class else []
        bucket["value"] = _BUCKETS.get(final_class, "III")
        record["decisions"]["cancer_relevant"] = bucket["value"] != "IV"
        record["provenance"].update({"producer": "oncotagger", "blinding_mode": "unknown", **provenance})
        GeneAssessment.model_validate(record)
    path = tmp_path / "oncotagger.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    if scores is not None:
        write_scores(zip((record["assessment_id"] for record in records), scores), path)
    return path


def _evidence_flag(record, papers=0, error=None, already=0, pooled=True, citations=()):
    """The flag as the orchestrator itself writes it, so the two cannot drift apart.
    ``papers`` fetched; ACGC's own search had found the first ``already`` of them."""
    fetched = [LiteratureRecord(pmid=str(91000001 + n), title="T", abstract="A") for n in range(papers)]
    added = [paper.pmid for paper in fetched[already:]] if papers and pooled else None
    return orchestrator._oncotagger_evidence_flag(
        record, fetched, error, list(citations), added
    ).model_dump()


@pytest.mark.parametrize(
    ("flag", "route", "outcome", "counts"),
    [
        (dict(papers=3, already=1), "evidence_only", "papers_added", (2, 1, 1)),
        (dict(papers=2, already=2), "evidence_no_papers", "papers_already_retrieved", (0, 2, 0)),
        (dict(papers=2, pooled=False), "evidence_no_papers", "papers_not_used", (0, 0, 0)),
    ],
)
def test_only_papers_new_to_the_pool_count_as_added(tmp_path, flag, route, outcome, counts):
    records = {r.gene.symbol: r for r in assessments.read_assessments(_oncotagger_export(tmp_path))}
    detail = _evidence_flag(records["SYNTHGENE2"], citations=["91000001", "91000003"], **flag)
    annotation = {"quality_flags": [detail]}
    keys = ("oncotagger_papers_added", "oncotagger_papers_already_retrieved", "oncotagger_papers_cited")
    assert assessment_arms.route_taken(annotation) == route
    assert assessment_arms.evidence_result(annotation) == {
        "evidence_outcome": outcome, **dict(zip(keys, counts)), "annotation_failed": False
    }
    failed = {**annotation, "error": "Literature retrieval failed: x"}
    assert assessment_arms.evidence_result(failed) == {
        "evidence_outcome": outcome, **dict(zip(keys, counts)), "annotation_failed": True
    }
    assert assessment_arms.route_taken(failed) == "annotation_failed"


@pytest.fixture
def routed(monkeypatch, resolver):
    """A fake pipeline that routes like the real one: through load_assessment_index_for_run_async
    under the arm's own settings. Normal-pipeline genes are called wrong, reused verdicts right."""
    resolver["NOTASSESSED"] = ("NOTASSESSED", "HGNC:999900")
    monkeypatch.setattr(settings, "assessment_mode_allow_unknown_blinding_producers", "")
    monkeypatch.setattr(settings, "assessment_mode_require_full_blinding", True)
    monkeypatch.setattr(settings, "assessment_mode_source", "mysql")  # arms must still read the file
    monkeypatch.setattr(settings, "oncotagger_reuse_min_class", "IIb")
    monkeypatch.setattr(settings, "oncotagger_evidence_min_class", "IIIb")
    monkeypatch.setattr(settings, "oncotagger_evidence_min_score", None)

    async def pipeline(fusions, local_backend=None, mode="full"):
        index, warning = await assessments.load_assessment_index_for_run_async()
        assert warning is None
        annotations = []
        for gene, (resolved, _inputs) in (await orchestrator.normalize_fusions(fusions)).items():
            record = index.lookup(resolved) if index is not None else None
            annotation = {"gene": gene, "cancer_associated": False, "citations": [], "quality_flags": [],
                          "timings_ms": {"total": 4000.0}}
            if record is not None and index.tier(record) == "evidence":
                annotation["quality_flags"] = [_evidence_flag(record, papers=1)]
            elif record is not None:
                annotation.update(cancer_associated=True, timings_ms={"total": 1000.0},
                                  external_assessment={"rationale_status": "complete"})
            annotations.append(annotation)
        return {"annotations": annotations, "warnings": []}

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)


async def test_each_gene_records_its_class_and_route(tmp_path, routed, capsys):
    export = _oncotagger_export(tmp_path)
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, *ROUTED_GENES), assessment_file=export
    )
    assert [(r["gene"], r["oncotagger_class"], r["route"], r["reason"]) for r in report["gene_routes"]] == [
        ("SYNTHGENE1", "IIb", "verdict_reuse", None),
        ("SYNTHGENE2", "IIIa", "evidence_only", None),
        ("SYNTHGENE3", "IIIc", "ignored", "below_evidence_min_class"),
        ("SYNTHGENE4", "IV", "ignored", "below_evidence_min_class"),
        ("SYNTHGENE5", None, "ignored", "unknown_class"),
        ("NOTASSESSED", None, "not_in_export", "no_record"),
    ]
    assert report["route_counts"] == {
        "verdict_reuse": 1, "evidence_only": 1, "ignored": 3, "not_in_export": 1
    }
    taken = {arm: [row["route_taken"] for row in report["arms"][arm]["per_gene_report"]]
             for arm in assessment_arms.ARMS}
    assert taken["normal"] == ["normal_pipeline"] * 6
    assert taken["assessment-haiku"] == taken["assessment-opus"] == [
        "verdict_reuse", "evidence_only", *["normal_pipeline"] * 4
    ]
    assert all(report["arms"][arm]["route_mismatches"] == [] for arm in assessment_arms.ARMS)
    row = report["arms"]["normal"]["per_gene_report"][0]
    assert (row["oncotagger_class"], row["route"]) == ("IIb", "verdict_reuse")
    json.dumps(report)  # --output can write it


async def test_results_are_reported_per_route_and_overall(tmp_path, routed, capsys):
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, *ROUTED_GENES), assessment_file=_oncotagger_export(tmp_path)
    )
    def accuracy(result):
        return result["categorical_metrics"]["cancer_associated"]["accuracy"]

    normal, haiku = report["arms"]["normal"], report["arms"]["assessment-haiku"]
    assert (accuracy(normal), accuracy(haiku)) == (0.0, round(1 / 6, 4))  # diluted overall
    assert {route: accuracy(result) for route, result in haiku["by_route"].items()} == {
        "verdict_reuse": 1.0, "evidence_only": 0.0, "ignored": 0.0, "not_in_export": 0.0
    }
    assert accuracy(normal["by_route"]["verdict_reuse"]) == 0.0  # the same genes, normal arm
    assert haiku["by_route"]["ignored"]["genes"] == ["SYNTHGENE3", "SYNTHGENE4", "SYNTHGENE5"]
    assert haiku["by_route"]["verdict_reuse"]["per_gene_total_ms_mean"] == 1000.0
    capsys.readouterr()
    assessment_arms.print_arms_report(report)
    printed = capsys.readouterr().out
    assert "Overall" in printed and "EXPLORATORY" in printed
    assert "ASSESSMENT_MODE_ALLOW_UNKNOWN_BLINDING_PRODUCERS=oncotagger for this benchmark only" in printed
    for route in assessment_arms.ROUTES:
        assert f"Route {route} (" in printed


async def test_undefined_route_metrics_are_not_zero(monkeypatch, tmp_path, routed, capsys):
    """One class per route, and one route whose only gene has no prediction."""
    real = run_benchmark._run_pipeline

    async def pipeline(fusions, local_backend=None, mode="full"):
        result = await real(fusions)
        for annotation in result["annotations"]:
            if annotation["gene"] == "NOTASSESSED":
                annotation["cancer_associated"] = None
        return result

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, *ROUTED_GENES), assessment_file=_oncotagger_export(tmp_path)
    )
    haiku = report["arms"]["assessment-haiku"]
    assert {route: result["categorical_metrics"]["cancer_associated"]
            for route, result in haiku["by_route"].items()} == {
        "verdict_reuse": {"accuracy": 1.0, "cohen_kappa": None, "comparable_pairs": 1},
        "evidence_only": {"accuracy": 0.0, "cohen_kappa": None, "comparable_pairs": 1},
        "ignored": {"accuracy": 0.0, "cohen_kappa": None, "comparable_pairs": 3},
        "not_in_export": {"accuracy": None, "cohen_kappa": None, "comparable_pairs": 0},
    }
    assert haiku["categorical_metrics"]["cancer_associated"] == {"accuracy": 0.2, "cohen_kappa": 0.0}
    capsys.readouterr()
    assessment_arms.print_arms_report(report)
    unassessed = capsys.readouterr().out.split("Route not_in_export")[1].splitlines()
    accuracy = next(line for line in unassessed if "cancer_assoc acc" in line)
    assert accuracy.split()[2:] == ["n/a"] * 3


async def test_judge_scores_are_split_by_route(monkeypatch, tmp_path, routed):
    from benchmarks import judge

    monkeypatch.setattr(judge, "run_judge", lambda genes, predicted, reference: {
        "per_gene": [{"gene": g, "score": s, "rationale": ""} for g, s in zip(genes, (4, 1, -1, 2))],
        "aggregate": {"mean_score": 2.33},
    })
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, *ROUTED_GENES[:4]), assessment_file=_oncotagger_export(tmp_path),
        no_judge=False,
    )
    by_route = report["arms"]["assessment-opus"]["by_route"]
    assert {route: result["judge_mean_score"] for route, result in by_route.items()} == {
        "verdict_reuse": 4.0, "evidence_only": 1.0, "ignored": 2.0  # -1: the judge failed, left out
    }


async def test_blinding_opt_in_is_explicit_reported_and_restored(tmp_path, routed):
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, *ROUTED_GENES), assessment_file=_oncotagger_export(tmp_path)
    )
    assert report["exploratory"] is True and "does not record its blinding" in report["notes"][0]
    blinding = report["blinding"]
    assert blinding["set_by_benchmark"] is True and blinding["configured"] == []
    assert blinding["allow_unknown_blinding_producers"] == ["oncotagger"]
    assert blinding["holdout_genes_using_unknown_blinding"] == 2
    key = "assessment_mode_allow_unknown_blinding_producers"
    assert report["arms"]["assessment-haiku"]["settings"][key] == "oncotagger"
    assert key not in report["arms"]["normal"]["settings"]
    assert settings.assessment_mode_allow_unknown_blinding_producers == ""


async def test_overlapping_run_never_sees_an_arms_settings(monkeypatch, tmp_path, routed):
    """A service-style run on the same file, interleaved with every arm: it starts while the arm is
    suspended mid-pipeline, awaits, and reads the settings and the index again."""
    import asyncio

    export = _oncotagger_export(tmp_path)
    monkeypatch.setattr(settings, "assessment_mode_enabled", True)
    monkeypatch.setattr(settings, "assessment_mode_source", "file")
    monkeypatch.setattr(settings, "assessment_mode_file", str(export))
    keys = ("assessment_mode_enabled", "assessment_mode_rationale_model",
            "assessment_mode_allow_unknown_blinding_producers")
    configured = tuple(getattr(settings, key) for key in keys)
    arm_started, overlap_done, stop = asyncio.Event(), asyncio.Event(), False
    overlapping, in_arm = [], []

    async def service():
        while True:
            await arm_started.wait()
            arm_started.clear()
            if stop:
                return
            for _ in range(2):
                index, _warning = await assessments.load_assessment_index_for_run_async()
                overlapping.append((tuple(getattr(settings, key) for key in keys), len(index)))
                await asyncio.sleep(0)
            overlap_done.set()

    real = run_benchmark._run_pipeline

    async def pipeline(fusions, local_backend=None, mode="full"):
        arm_started.set()
        await overlap_done.wait()
        overlap_done.clear()
        # A task started by the arm, like the pipeline's per-gene tasks, has the arm's settings.
        in_arm.append(await asyncio.create_task(_read(keys)))
        return await real(fusions)

    async def _read(names):
        return tuple(getattr(settings, name) for name in names)

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    other = asyncio.create_task(service())
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, *ROUTED_GENES), assessment_file=export
    )
    stop = True
    arm_started.set()
    await other
    # Fully blinded records only, as configured: the benchmark's opt-in never leaked.
    assert configured == (True, configured[1], "")
    assert overlapping == [(configured, 0)] * 6
    assert in_arm == [
        (False, configured[1], ""),
        (True, settings.synthesis_fast_model, "oncotagger"),
        (True, settings.synthesis_model, "oncotagger"),
    ]
    assert report["valid"] is True
    assert report["arms"]["assessment-haiku"]["assessment"]["assessed_genes"] == 1


def test_settings_override_is_scoped_and_rejects_unknown_names():
    from src.config import settings_override

    before = settings.assessment_mode_max_papers
    with pytest.raises(RuntimeError):
        with settings_override({"assessment_mode_max_papers": before + 1}):
            with settings_override({"assessment_mode_enabled": True}):  # nests
                assert (settings.assessment_mode_max_papers, settings.assessment_mode_enabled) == (before + 1, True)
            raise RuntimeError
    assert settings.assessment_mode_max_papers == before
    with pytest.raises(AttributeError):
        with settings_override({"no_such_setting": 1}):
            pass


async def test_explicitly_unblinded_records_stay_ignored(tmp_path, routed):
    export = _oncotagger_export(tmp_path, blinding_mode="unblinded")
    with pytest.raises(assessment_arms.ArmsPreflightError, match="no usable record"):
        await assessment_arms.run_assessment_arms(
            holdout_path=_holdout(tmp_path, *ROUTED_GENES), assessment_file=export
        )


async def test_planned_route_not_taken_is_reported(monkeypatch, tmp_path, routed):
    async def pipeline(fusions, local_backend=None, mode="full"):
        result = await _assessed_pipeline()(fusions)  # SYNTHGENE1 only; SYNTHGENE2 is missing
        return result

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, "SYNTHGENE1", "SYNTHGENE2"),
        assessment_file=_oncotagger_export(tmp_path),
    )
    assert report["arms"]["normal"]["route_mismatches"] == []
    assert report["arms"]["assessment-haiku"]["route_mismatches"] == ["SYNTHGENE2"]


@pytest.mark.parametrize("error", [None, "Synthesis error: x"])
async def test_failed_evidence_fetch_is_reported(monkeypatch, tmp_path, routed, error):
    export = _oncotagger_export(tmp_path)
    record = next(r for r in assessments.read_assessments(export) if r.gene.symbol == "SYNTHGENE2")
    flag = _evidence_flag(record, error="ConnectError")

    async def pipeline(fusions, local_backend=None, mode="full"):
        result = await _assessed_pipeline()(fusions)
        second = {"gene": "SYNTHGENE2", "cancer_associated": True, "citations": []}
        if settings.assessment_mode_enabled:
            second.update(quality_flags=[flag], error=error)
        return {**result, "annotations": [*result["annotations"], second]}

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, "SYNTHGENE1", "SYNTHGENE2"), assessment_file=export
    )
    assert report["arms"]["assessment-haiku"]["evidence_fetch_failed"] == ["SYNTHGENE2"]
    assert report["arms"]["normal"]["evidence_fetch_failed"] == []
    assert report["arms"]["assessment-haiku"]["evidence_annotation_failed"] == (["SYNTHGENE2"] if error else [])
    assert report["arms"]["assessment-haiku"]["route_mismatches"] == []


async def test_evidence_genes_without_a_paper_are_told_apart(monkeypatch, tmp_path, routed, capsys):
    """Five evidence genes: papers added, none usable, none listed, fetch failed, annotation failed."""
    export = _oncotagger_export(tmp_path, classes=("IIb", "IIIa", "IIIa", "IIIb", "IIIb"))
    _without_papers(export, "SYNTHGENE4")
    records = {r.gene.symbol: r for r in assessments.read_assessments(export)}
    flags = {
        "SYNTHGENE2": _evidence_flag(records["SYNTHGENE2"], papers=2),
        # SYNTHGENE3's fixture record names no PMID; SYNTHGENE2's does, and all are dropped here.
        "SYNTHGENE3": _evidence_flag(records["SYNTHGENE2"]),
        "SYNTHGENE4": _evidence_flag(records["SYNTHGENE4"]),
        "SYNTHGENE5": _evidence_flag(records["SYNTHGENE5"], papers=1),
    }

    async def pipeline(fusions, local_backend=None, mode="full"):
        result = await _assessed_pipeline()(fusions)
        for gene, flag in flags.items():
            annotation = {"gene": gene, "cancer_associated": True, "citations": []}
            if settings.assessment_mode_enabled:
                annotation["quality_flags"] = [flag]
            if gene == "SYNTHGENE5":
                annotation.update(cancer_associated=None, error="Synthesis error: x")
            result["annotations"].append(annotation)
        return result

    monkeypatch.setattr(run_benchmark, "_run_pipeline", pipeline)
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, *ROUTED_GENES[:5]), assessment_file=export
    )
    haiku, normal = report["arms"]["assessment-haiku"], report["arms"]["normal"]
    assert [(r["gene"], r["route_taken"], r["evidence_outcome"], r["oncotagger_papers_added"])
            + (("failed",) if r["annotation_failed"] else ())
            for r in haiku["per_gene_report"]] == [
        ("SYNTHGENE1", "verdict_reuse", None, None),
        ("SYNTHGENE2", "evidence_only", "papers_added", 2),
        ("SYNTHGENE3", "evidence_no_papers", "no_usable_papers", 0),
        ("SYNTHGENE4", "evidence_no_papers", "no_papers_listed", 0),
        ("SYNTHGENE5", "annotation_failed", "papers_added", 1, "failed"),
    ]
    assert haiku["per_gene_report"][3]["candidate_papers"] == 0
    assert haiku["evidence_without_papers"] == {
        "SYNTHGENE3": "no_usable_papers", "SYNTHGENE4": "no_papers_listed"
    }
    assert haiku["evidence_annotation_failed"] == ["SYNTHGENE5"]
    assert normal["evidence_annotation_failed"] == []
    assert haiku["evidence_fetch_failed"] == [] and haiku["route_mismatches"] == []
    evidence = haiku["by_route"]["evidence_only"]
    assert evidence["genes_with_oncotagger_papers"] == ["SYNTHGENE2"]
    assert evidence["genes_without_oncotagger_papers"] == ["SYNTHGENE3", "SYNTHGENE4"]
    assert evidence["genes_annotation_failed"] == ["SYNTHGENE5"]
    assert normal["evidence_without_papers"] == {}
    assert {row["route_taken"] for row in normal["per_gene_report"]} == {"normal_pipeline"}
    capsys.readouterr()
    assessment_arms.print_arms_report(report)
    printed = capsys.readouterr().out
    assert "that got no new OncoTagger paper (normal pipeline in effect): SYNTHGENE3 (no_usable_papers)" in printed
    assert "evidence_only genes whose annotation failed: SYNTHGENE5" in printed


async def test_missing_timings_print_as_unavailable(monkeypatch, tmp_path, routed, capsys):
    monkeypatch.setattr(run_benchmark, "_run_pipeline", _assessed_pipeline())  # no timings_ms at all
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=_oncotagger_export(tmp_path)
    )
    latency = report["arms"]["normal"]["latency"]
    assert latency["per_gene_total_ms"] == {"mean": None, "median": None, "p90": None}
    assert latency["per_gene_llm_ms_mean"] is None
    capsys.readouterr()
    assessment_arms.print_arms_report(report)
    lines = [line for line in capsys.readouterr().out.splitlines() if "(s)" in line and "wall clock" not in line]
    assert len(lines) == 4 and all(line.split()[-3:] == ["n/a"] * 3 for line in lines)


def test_missing_timings_are_not_averaged_in_as_zero():
    summary = assessment_arms.latency_summary({"annotations": [
        {"gene": "A", "timings_ms": {"total": 3000.0, "synthesis": 2000.0}},
        {"gene": "B"},
        {"gene": "C", "timings_ms": {}},
        {"gene": "D", "timings_ms": {"total": 1000.0}},  # no LLM step ran: really 0
    ]}, 5000.0)
    assert summary["per_gene_total_ms"]["mean"] == 2000.0
    assert summary["per_gene_llm_ms_mean"] == 1000.0


def _no_paid_calls(monkeypatch):
    from benchmarks import judge
    from src.pipeline import literature, selection, synthesis

    def forbidden(*args, **kwargs):
        raise AssertionError("preflight made a paid call or ran the pipeline")

    monkeypatch.setattr(run_benchmark, "_run_pipeline", _must_not_run)
    monkeypatch.setattr(orchestrator, "run_pipeline", _must_not_run)
    monkeypatch.setattr(judge, "run_judge", forbidden)
    for module in (llm_client, literature, selection, synthesis):
        monkeypatch.setattr(module, "complete_with_tool", forbidden)
    monkeypatch.setattr(llm_client, "make_sync_sdk_client", forbidden)


def _preflight(monkeypatch, export, holdout, *extra):
    monkeypatch.setattr(sys, "argv", [
        "run_benchmark", "--assessment-file", str(export), "--holdout", str(holdout),
        "--assessment-preflight", *extra,
    ])
    run_benchmark.main()


def test_preflight_prints_coverage_routes_and_planned_calls_without_paid_calls(
    monkeypatch, capsys, tmp_path, routed
):
    _no_paid_calls(monkeypatch)
    output = tmp_path / "plan.json"
    _preflight(monkeypatch, _oncotagger_export(tmp_path), _summaries(_holdout(tmp_path, *ROUTED_GENES)),
               "--output", str(output))
    printed = capsys.readouterr().out
    assert "Holdout coverage: 5 of 6 genes have a record in the export" in printed
    assert "Routes: verdict_reuse 1, evidence_only 1, ignored 3, not_in_export 1" in printed
    assert "EXPLORATORY" in printed and "for this benchmark only" in printed
    plan = json.loads(output.read_text())
    assert plan["preflight_only"] is True and plan["problem"] is None and "arms" not in plan
    # The judge runs unless --no-judge, as in the real run.
    assert plan["planned_llm_calls"]["per_arm"] == {
        "normal": {"rationale": 0, "synthesis": 6, "judge": 6, "total": 12},
        "assessment-haiku": {"rationale": 1, "synthesis": 5, "judge": 6, "total": 12},
        "assessment-opus": {"rationale": 1, "synthesis": 5, "judge": 6, "total": 12},
    }


def _summaries(holdout, without=()):
    """Add a reference gene_summary (what the judge needs) to every row except ``without``."""
    rows = [json.loads(line) for line in holdout.read_text().splitlines()]
    for row in rows:
        row["gene_summary"] = None if row["gene"] in without else "SYNTHETIC reference."
    holdout.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return holdout


def _without_papers(export, *genes):
    """Strip every PMID from the records of ``genes`` (trial IDs stay, so decisions keep support)."""
    records = [json.loads(line) for line in export.read_text().splitlines()]

    def strip(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "supporting_ids":
                    node[key] = [{"type": "nct", "id": "NCT90000001"}]
                else:
                    strip(value)
        elif isinstance(node, list):
            for value in node:
                strip(value)

    for record in records:
        if record["gene"]["symbol"] in genes:
            strip(record["decisions"])
            record["provenance"]["pmids_considered"] = []
    export.write_text("".join(json.dumps(record) + "\n" for record in records))
    return export


def test_preflight_leaves_out_calls_known_to_be_skipped(monkeypatch, capsys, tmp_path, routed):
    _no_paid_calls(monkeypatch)
    export = _without_papers(
        _oncotagger_export(tmp_path, classes=("IIb", "IIa", "IIIa", "IV", None)), "SYNTHGENE2"
    )
    output = tmp_path / "plan.json"
    _preflight(monkeypatch, export, _summaries(_holdout(tmp_path, *ROUTED_GENES), without=("SYNTHGENE4",)),
               "--output", str(output))
    planned = json.loads(output.read_text())["planned_llm_calls"]
    # SYNTHGENE1 and 2 are reused, but 2 names no paper: no rationale call, and no synthesis either.
    assert planned["per_arm"] == {
        "normal": {"rationale": 0, "synthesis": 6, "judge": 5, "total": 11},
        "assessment-haiku": {"rationale": 1, "synthesis": 4, "judge": 5, "total": 10},
        "assessment-opus": {"rationale": 1, "synthesis": 4, "judge": 5, "total": 10},
    }
    assert planned["skipped"] == {
        "rationale_without_candidate_papers": ["SYNTHGENE2"],
        "judge_without_reference_summary": ["SYNTHGENE4"],
    }
    assert set(planned["upper_bounds"]) == {"rationale", "synthesis", "judge"}
    printed = capsys.readouterr().out
    assert "upper bounds" in printed and "rationale <= 1, synthesis <= 4, judge <= 5" in printed
    assert "not counted, rationale without candidate papers: SYNTHGENE2" in printed


async def test_the_skipped_calls_really_are_skipped(monkeypatch, tmp_path, routed):
    """What the preflight leaves out matches the code that would have made the call."""
    from benchmarks import judge
    from src.pipeline import assessment_mode

    _no_paid_calls(monkeypatch)
    assert judge._judge_one("G", "a summary", None)["score"] == 2
    export = _without_papers(_oncotagger_export(tmp_path), "SYNTHGENE1")
    record = next(r for r in assessments.read_assessments(export) if r.gene.symbol == "SYNTHGENE1")
    assert assessment_mode.candidate_pmids(record) == []
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=record, in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    assert annotation.external_assessment["rationale_status"] == "no_fetchable_pmids"


def test_preflight_counts_unscored_fusion_partners(monkeypatch, tmp_path, routed):
    _no_paid_calls(monkeypatch)
    holdout = tmp_path / "holdout.jsonl"
    holdout.write_text('{"gene": "SYNTHGENE1", "fusions": ["SYNTHGENE2::SYNTHGENE1"], "cancer_associated": true}\n')
    output = tmp_path / "plan.json"
    _preflight(monkeypatch, _oncotagger_export(tmp_path), holdout, "--no-judge", "--output", str(output))
    plan = json.loads(output.read_text())
    assert [row["gene"] for row in plan["gene_routes"]] == ["SYNTHGENE1"]
    assert plan["planned_llm_calls"]["per_arm"]["assessment-opus"] == {
        "rationale": 1, "synthesis": 1, "judge": 0, "total": 2
    }


def test_no_reusable_verdict_stops_the_run_and_the_preflight_explains_it(monkeypatch, capsys, tmp_path, routed):
    _no_paid_calls(monkeypatch)
    export = _oncotagger_export(tmp_path, classes=("IIIa", "IIIa", "IIIc", "IV", None))
    holdout = _holdout(tmp_path, *ROUTED_GENES)
    with pytest.raises(SystemExit) as exc:
        _preflight(monkeypatch, export, holdout)
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "SYNTHGENE1    IIIa    evidence_only" in captured.out  # the routes are still shown
    assert "would be the same run" in captured.err
    monkeypatch.setattr(sys, "argv", ["run_benchmark", "--assessment-file", str(export), "--holdout", str(holdout)])
    with pytest.raises(SystemExit) as exc:
        run_benchmark.main()
    assert exc.value.code == 2


def test_preflight_score_filter(monkeypatch, capsys, tmp_path, routed):
    _no_paid_calls(monkeypatch)
    monkeypatch.setattr(settings, "oncotagger_evidence_min_score", 0.5)
    holdout = _holdout(tmp_path, *ROUTED_GENES)
    with pytest.raises(SystemExit) as exc:  # no sidecar
        _preflight(monkeypatch, _oncotagger_export(tmp_path), holdout)
    assert exc.value.code == 2 and "ONCOTAGGER_EVIDENCE_MIN_SCORE is set" in capsys.readouterr().err
    output = tmp_path / "plan.json"
    _preflight(monkeypatch, _oncotagger_export(tmp_path, scores=(0.7, 0.4, 0.3, 0.1, 0.2)), holdout,
               "--output", str(output))
    second = json.loads(output.read_text())["gene_routes"][1]
    assert (second["oncotagger_class"], second["route"], second["reason"]) == (
        "IIIa", "ignored", "below_evidence_min_score"
    )


async def test_other_producers_are_reused_without_a_class(tmp_path):
    plan = await assessment_arms.preflight_assessment_arms(
        holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE
    )
    (row,) = plan["gene_routes"]
    assert (row["producer"], row["oncotagger_class"], row["route"]) == ("synthetic-fixture", None, "verdict_reuse")


async def test_normal_arm_alone_needs_no_routes(tmp_path, routed, capsys):
    report = await assessment_arms.run_assessment_arms(
        holdout_path=_holdout(tmp_path, "SYNTHGENE1"), assessment_file=FIXTURE, arms=("normal",)
    )
    assert report["valid"] is True and report["gene_routes"] == [] and report["blinding"] is None
    assessment_arms.print_arms_report(report)


def test_preflight_needs_an_assessment_file(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["run_benchmark", "--assessment-preflight"])
    with pytest.raises(SystemExit):
        run_benchmark.main()
    assert "--assessment-preflight needs --assessment-file" in capsys.readouterr().err
