"""Holdout benchmark for assessment mode, three arms side by side.

  (a) normal            - the independent ACGC pipeline (assessment mode off)
  (b) assessment-haiku  - assessment mode, rationale by SYNTHESIS_FAST_MODEL (Haiku)
  (c) assessment-opus   - assessment mode, rationale by SYNTHESIS_MODEL (Opus)

Each arm runs the same holdout genes through run_pipeline with no run store
(no gene-annotation cache, so every arm computes fresh) and reports wall-clock
and per-gene latency next to ACGC's usual metrics (cancer_associated
accuracy / kappa, citation P/R/F1, optional LLM judge).

Normal mode stays the independent benchmark: only arms (b) and (c) read the
assessment file, and holdout genes without a usable assessment fall back to
the normal pipeline inside those arms too (reported as `assessed_genes`).

This makes live NCBI and Anthropic/Bedrock calls; run it only with keys
configured:

  python -m benchmarks.run_benchmark \\
      --assessment-file path/to/oncotagger-assessments-<run_id>-gene-assessment-1.jsonl \\
      --no-judge --output benchmarks/results/assessment_arms.json

Arm order matters for latency: the first arm warms the Redis PubMed cache.
Warm it first (python -m benchmarks.warm_literature_cache) or compare arms
from separate runs with --assessment-arms.

--mode core is honoured: every arm runs core mode, and the assessment arms
use assessment mode's core prompt, tool and output shape.

Rejected before any pipeline call (validate_arms_request, then
assessment_coverage), so no arm can be a mislabelled normal run or the wrong
model family:
- an export that does not load and validate (missing, corrupt, invalid
  records, mixed versions, duplicates) or has no usable record (with the
  current blinding/synthetic settings);
- an export that assesses none of the holdout genes as the PIPELINE matches
  them: the holdout fusions go through the pipeline's own resolver
  (orchestrator.normalize_fusions) and each resolved gene through the
  runtime lookup (AssessmentIndex.lookup: HGNC ID first, then canonical
  symbol, refusing an HGNC conflict). Resolution needs HGNC/Ensembl/NCBI;
  if it fails, the run stops with that reason. Coverage is in the report;
- an assessment-haiku arm whose served model is not a Haiku model, or an
  assessment-opus arm whose served model is not an Opus model (after any
  Bedrock mapping; so two IDs of one family, swapped models, or an ID
  whose family cannot be told are all rejected);
- --local with an assessment arm (local CLI backends ignore the requested
  model, so the Haiku and Opus arms would both be the same backend).
run_benchmark.main also rejects --results, --results-csv and --route local
with --assessment-file.

Every arm is scored with the holdout-symbol -> resolved-symbol map from the
same resolution, so a renamed gene is matched rather than scored as missing.

After the run, every assessment arm must have used at least one assessment
(assessed_genes > 0) and completed at least one model-written rationale
(completed_rationales > 0; incomplete ones are counted per status, e.g.
pmid_fetch_failed). Both are counted on the scored holdout predictions, the
same aligned predictions the metrics use, so an unscored fusion partner does
not count; pipeline-wide counts are reported separately as pipeline_wide.
Otherwise the report is marked invalid
(report["valid"] is False, with report["invalid_reasons"]), the remaining
arms are not run, and run_benchmark.main writes the report but prints no
comparison and exits 1.
"""

from __future__ import annotations

import logging
import re
import statistics
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any, Dict, Iterable, List, Optional, Sequence

from src.config import settings

logger = logging.getLogger(__name__)

ARMS = ("normal", "assessment-haiku", "assessment-opus")


# The model family each assessment arm claims to measure.
ARM_FAMILY = {"assessment-haiku": "haiku", "assessment-opus": "opus"}


class ArmsPreflightError(ValueError):
    """The arms request cannot give a correctly labelled comparison; nothing was run."""


@dataclass(frozen=True)
class ArmsPreflight:
    effective: Dict[str, Optional[str]]  # arm -> effective (served) rationale model
    export: Optional[Dict[str, Any]] = field(default=None)  # None: no assessment arm


def _model_family(model: str) -> Optional[str]:
    found = {family for family in ("haiku", "opus", "sonnet") if re.search(family, model, re.IGNORECASE)}
    return found.pop() if len(found) == 1 else None


def load_export(assessment_file: Path):
    """Load and fully validate the export with the run's settings; return its index."""
    from src.pipeline.assessments import AssessmentFileError, get_assessment_index

    try:
        index = get_assessment_index(str(assessment_file))
    except AssessmentFileError as exc:
        raise ArmsPreflightError(f"assessment file is unusable: {exc}") from exc
    if len(index) == 0:
        raise ArmsPreflightError(
            f"assessment file has no usable record (ignored: {index.ignored or 'none'}); the assessment "
            "arms would run the normal pipeline for every gene"
        )
    return index


async def resolve_with_pipeline(fusions: Sequence[str]):
    """The holdout fusions through the pipeline's own resolver (orchestrator.normalize_fusions)."""
    from src.pipeline import orchestrator

    try:
        return await orchestrator.normalize_fusions(list(fusions))
    except Exception as exc:
        raise ArmsPreflightError(
            "cannot resolve the holdout genes with the pipeline's resolver "
            f"(needs HGNC/Ensembl/NCBI network access): {exc}"
        ) from exc


def holdout_symbol_map(gene_map, holdout_genes: Sequence[str]) -> Dict[str, str]:
    """Holdout symbol -> the symbol the pipeline annotates it under (only where they differ).

    Scoring uses it in every arm, so a renamed gene is matched, not scored as missing.
    """
    by_name: Dict[str, str] = {}
    for canonical, (resolved, _inputs) in gene_map.items():
        for name in (resolved.input_symbol, canonical):
            if name:
                by_name.setdefault(name.upper(), canonical)
    return {
        gene: by_name[gene.upper()]
        for gene in holdout_genes
        if gene.upper() in by_name and by_name[gene.upper()] != gene
    }


def assessment_coverage(index, gene_map, holdout_genes: Sequence[str]) -> Dict[str, Any]:
    """Which holdout genes the pipeline will actually assess, using its runtime lookup.

    AssessmentIndex.lookup is what run_pipeline calls: HGNC ID first, then
    canonical symbol, refusing an HGNC conflict. Raises ArmsPreflightError
    when no holdout gene would be assessed.
    """
    holdout = {gene.upper() for gene in holdout_genes}
    assessed, unresolved = [], []
    for canonical, (resolved, _inputs) in gene_map.items():
        if not resolved.resolved or resolved.unresolvable:
            unresolved.append(canonical)
            continue
        record = index.lookup(resolved)
        if record is None:
            continue
        names = {canonical.upper(), resolved.input_symbol.upper(), (resolved.canonical_symbol or "").upper()}
        assessed.append({
            "gene": canonical,
            "hgnc_id": resolved.hgnc_id,
            "assessment_id": record.assessment_id,
            "holdout_gene": bool(names & holdout),
        })
    coverage = {
        "usable_records": len(index),
        "ignored": dict(index.ignored),
        "resolved_genes": len(gene_map) - len(unresolved),
        "unresolved_genes": unresolved,
        "assessed_genes": assessed,
        "assessed_holdout_genes": sum(1 for gene in assessed if gene["holdout_gene"]),
    }
    if not coverage["assessed_holdout_genes"]:
        hint = (
            f"; {len(unresolved)} of {len(gene_map)} genes could not be resolved, so if HGNC is "
            "unreachable retry with network access"
            if unresolved
            else ""
        )
        raise ArmsPreflightError(
            f"the pipeline would assess none of the {len(holdout)} holdout genes with this export "
            f"(resolved HGNC ID / canonical symbol lookup){hint}; the assessment arms would be normal runs"
        )
    return coverage


def validate_arms_request(
    *,
    arms: Iterable[str],
    assessment_file: Path,
    local_backend: Optional[str] = None,
    mode: str = "full",
) -> ArmsPreflight:
    """Reject requests whose arms would be mislabelled, before any pipeline call (no network)."""
    arms = list(arms)
    unknown = [arm for arm in arms if arm not in ARMS]
    if unknown or not arms or len(set(arms)) != len(arms):
        raise ArmsPreflightError(f"Arms must be distinct values from {', '.join(ARMS)}; got {arms}")
    assessed = [arm for arm in arms if arm != "normal"]
    if assessed and local_backend:
        raise ArmsPreflightError(
            "--local cannot run assessment arms: local CLI backends ignore the requested model, so "
            "the Haiku and Opus arms would both be the same local backend"
        )
    if mode not in ("full", "core"):
        raise ArmsPreflightError(f"--mode must be full or core; got {mode!r}")
    if assessed and not Path(assessment_file).is_file():
        raise ArmsPreflightError(f"assessment file not found: {assessment_file}")
    effective: Dict[str, Optional[str]] = {}
    for arm in arms:
        if arm == "normal":
            effective[arm] = None
            continue
        from src.pipeline.assessment_mode import effective_rationale_model

        with temporary_settings(arm_settings(arm, assessment_file)):
            try:
                effective[arm] = effective_rationale_model()
            except RuntimeError as exc:
                raise ArmsPreflightError(f"arm {arm}: rationale model cannot be resolved: {exc}") from exc
        family = _model_family(effective[arm])
        if family != ARM_FAMILY[arm]:
            raise ArmsPreflightError(
                f"arm {arm} must be served by a {ARM_FAMILY[arm].title()} model, but it resolves to "
                f"{effective[arm]!r} ({family or 'unknown'} family); check SYNTHESIS_FAST_MODEL / "
                "SYNTHESIS_MODEL and BEDROCK_SYNTHESIS_FAST_MODEL / BEDROCK_SYNTHESIS_MODEL"
            )
    export = None
    if assessed:
        index = load_export(assessment_file)
        export = {"usable_records": len(index), "ignored": dict(index.ignored)}
    return ArmsPreflight(effective=effective, export=export)


def holdout_gene_symbols(holdout: List[Dict]) -> List[str]:
    return [str(row["gene"]) for row in holdout if row.get("gene")]


def arm_settings(arm: str, assessment_file: Path) -> Dict[str, Any]:
    if arm == "normal":
        return {"assessment_mode_enabled": False}
    if arm == "assessment-haiku":
        model = settings.synthesis_fast_model
    elif arm == "assessment-opus":
        model = settings.synthesis_model
    else:
        raise ValueError(f"Unknown arm {arm!r}; expected one of {', '.join(ARMS)}")
    return {
        "assessment_mode_enabled": True,
        "assessment_mode_file": str(assessment_file),
        "assessment_mode_rationale_model": model,
    }


@contextmanager
def temporary_settings(values: Dict[str, Any]):
    previous = {key: getattr(settings, key) for key in values}
    try:
        for key, value in values.items():
            setattr(settings, key, value)
        yield
    finally:
        for key, value in previous.items():
            setattr(settings, key, value)


def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return round(ordered[index], 2)


def latency_summary(pipeline_result: Dict, wall_clock_ms: float) -> Dict[str, Any]:
    annotations = pipeline_result.get("annotations", [])
    totals = [a.get("timings_ms", {}).get("total", 0.0) for a in annotations]
    llm_ms = [
        a.get("timings_ms", {}).get("synthesis", 0.0)
        + a.get("timings_ms", {}).get("paper_selection", 0.0)
        + a.get("timings_ms", {}).get("assessment_rationale", 0.0)
        for a in annotations
    ]
    return {
        "wall_clock_ms": round(wall_clock_ms, 2),
        "per_gene_total_ms": {
            "mean": round(statistics.fmean(totals), 2) if totals else None,
            "median": round(statistics.median(totals), 2) if totals else None,
            "p90": _percentile(totals, 90),
        },
        "per_gene_llm_ms_mean": round(statistics.fmean(llm_ms), 2) if llm_ms else None,
    }


def _rationale_counts(annotations: List[Dict]) -> Dict[str, Any]:
    assessed = [a for a in annotations if a.get("external_assessment")]
    statuses = [a["external_assessment"].get("rationale_status") or "unknown" for a in assessed]
    incomplete: Dict[str, int] = {}
    for status in statuses:
        if status != "complete":
            incomplete[status] = incomplete.get(status, 0) + 1
    return {
        "assessed_genes": len(assessed),
        "completed_rationales": statuses.count("complete"),
        "incomplete_rationales": dict(sorted(incomplete.items())),
    }


def assessment_summary(scored: List[Dict], pipeline_annotations: List[Dict]) -> Dict[str, Any]:
    """Assessment counts over the SCORED holdout predictions (what the metrics see).

    ``scored`` is _align_predictions' output (one prediction per holdout row,
    after the rename map), de-duplicated by gene. assessed_genes: an external
    verdict is attached; completed_rationales: the model wrote a rationale
    that was used (rationale_status "complete"); the rest by status. The
    validity check uses these. ``pipeline_wide`` counts every annotation the
    run produced, including unscored fusion partners: for information only.
    """
    unique = list({id(a): a for a in scored}.values())
    by_gene = list({a.get("gene"): a for a in unique}.values())
    assessed = [a for a in by_gene if a.get("external_assessment")]
    return {
        **_rationale_counts(by_gene),
        "disagreements": sorted(
            a["gene"] for a in assessed if a["external_assessment"].get("disagreement")
        ),
        "dropped_pmids": sum(len(a["external_assessment"].get("dropped_pmids", [])) for a in assessed),
        "mean_verified_citations": (
            round(statistics.fmean(len(a.get("citations", [])) for a in by_gene), 2) if by_gene else None
        ),
        "pipeline_wide": {"annotations": len(pipeline_annotations), **_rationale_counts(pipeline_annotations)},
    }


def _invalid_arm_reason(arm: str, summary: Dict[str, Any]) -> Optional[str]:
    """Why an assessment arm cannot stand for its model in the comparison (None: it can)."""
    if arm == "normal":
        return None
    if summary["assessed_genes"] == 0:
        return (
            f"arm {arm} used no assessment for a scored holdout gene (assessed_genes = 0): it was a "
            "normal-pipeline run, so the comparison is not valid"
        )
    if summary["completed_rationales"] == 0:
        return (
            f"arm {arm} completed no rationale for a scored holdout gene ({summary['assessed_genes']} "
            f"assessed, incomplete: "
            f"{summary['incomplete_rationales']}): its model never wrote a used rationale, so the "
            "model comparison is not valid"
        )
    return None


async def run_assessment_arms(
    *,
    holdout_path: Path,
    assessment_file: Path,
    arms: Iterable[str] = ARMS,
    no_judge: bool = True,
    local_backend: Optional[str] = None,
    max_genes: Optional[int] = None,
    mode: str = "full",
) -> Dict[str, Any]:
    from benchmarks.run_benchmark import (
        _align_predictions,
        _get_fusions_from_holdout,
        _run_pipeline,
        load_holdout,
        score_pipeline_result,
    )

    arms = list(arms)
    holdout = load_holdout(holdout_path)
    if max_genes is not None:
        holdout = holdout[:max_genes]
    preflight = validate_arms_request(
        arms=arms, assessment_file=assessment_file, local_backend=local_backend, mode=mode
    )
    effective = preflight.effective
    fusions = _get_fusions_from_holdout(holdout)
    # One resolution, shared by the coverage check and by scoring in every arm.
    gene_map = await resolve_with_pipeline(fusions)
    symbol_map = holdout_symbol_map(gene_map, holdout_gene_symbols(holdout))
    coverage = None
    if preflight.export is not None:
        coverage = assessment_coverage(load_export(assessment_file), gene_map, holdout_gene_symbols(holdout))
    report: Dict[str, Any] = {
        "holdout_path": str(holdout_path),
        "assessment_file": str(assessment_file),
        "n_genes": len(holdout),
        "mode": mode,
        "assessment_coverage": coverage,
        "holdout_symbol_map": symbol_map,
        "valid": True,
        "invalid_reasons": [],
        "arms": {},
    }
    for arm in arms:
        if not report["valid"]:
            report["arms"][arm] = {"skipped": "comparison already invalid"}
            continue
        values = arm_settings(arm, assessment_file)
        logger.info("Benchmark arm %s: %s", arm, values)
        with temporary_settings(values):
            start = perf_counter()
            pipeline_result = await _run_pipeline(fusions, local_backend=local_backend, mode=mode)
            wall_clock_ms = (perf_counter() - start) * 1000
            metrics, per_gene, judge = score_pipeline_result(
                holdout, pipeline_result, no_judge=no_judge, symbol_map=symbol_map
            )
        report["arms"][arm] = {
            "settings": {k: v for k, v in values.items() if k != "assessment_mode_file"},
            "effective_rationale_model": effective[arm],
            "latency": latency_summary(pipeline_result, wall_clock_ms),
            # Counted on the same aligned holdout predictions the metrics are scored on.
            "assessment": assessment_summary(
                _align_predictions(holdout, pipeline_result, symbol_map)[0],
                pipeline_result.get("annotations", []),
            ),
            "categorical_metrics": metrics,
            "judge_aggregate": (judge or {}).get("aggregate"),
            "per_gene_report": per_gene,
            "warnings": pipeline_result.get("warnings", []),
            "pipeline_result": pipeline_result,
        }
        reason = _invalid_arm_reason(arm, report["arms"][arm]["assessment"])
        if reason:
            report["valid"] = False
            report["invalid_reasons"].append(reason)
            logger.error("Assessment benchmark invalid: %s", reason)
    return report


def _fmt(value: Any, spec: str = ".3f") -> str:
    return "-" if value is None else format(value, spec)


def print_arms_report(report: Dict[str, Any]) -> None:
    arms = report["arms"]
    names = list(arms)
    rows = [
        ("wall clock (s)", lambda a: _fmt(a["latency"]["wall_clock_ms"] / 1000, ".1f")),
        ("per-gene mean (s)", lambda a: _fmt((a["latency"]["per_gene_total_ms"]["mean"] or 0) / 1000, ".1f")),
        ("per-gene p90 (s)", lambda a: _fmt((a["latency"]["per_gene_total_ms"]["p90"] or 0) / 1000, ".1f")),
        ("LLM time/gene (s)", lambda a: _fmt((a["latency"]["per_gene_llm_ms_mean"] or 0) / 1000, ".1f")),
        ("cancer_assoc acc", lambda a: _fmt(a["categorical_metrics"]["cancer_associated"]["accuracy"])),
        ("cancer_assoc kappa", lambda a: _fmt(a["categorical_metrics"]["cancer_associated"]["cohen_kappa"])),
        ("citation P", lambda a: _fmt(a["categorical_metrics"]["citations"]["precision"])),
        ("citation R", lambda a: _fmt(a["categorical_metrics"]["citations"]["recall"])),
        ("citation F1", lambda a: _fmt(a["categorical_metrics"]["citations"]["f1"])),
        ("judge mean (0-4)", lambda a: _fmt((a["judge_aggregate"] or {}).get("mean_score"), ".2f")),
        ("assessed genes", lambda a: str(a["assessment"]["assessed_genes"])),
        ("completed rationales", lambda a: str(a["assessment"]["completed_rationales"])),
        ("incomplete rationales", lambda a: str(sum(a["assessment"]["incomplete_rationales"].values()))),
        ("disagreements", lambda a: str(len(a["assessment"]["disagreements"]))),
    ]
    width = max(18, *(len(n) for n in names))
    print(f"\n{'=' * 70}\n  Assessment-mode benchmark ({report['n_genes']} holdout genes)\n{'=' * 70}")
    print(f"  {'':<22}" + "".join(f"{n:>{width}}" for n in names))
    for label, getter in rows:
        print(f"  {label:<22}" + "".join(f"{getter(arms[n]):>{width}}" for n in names))
    print()
