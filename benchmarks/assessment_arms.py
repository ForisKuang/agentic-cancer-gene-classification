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

Rejected before any pipeline call (validate_arms_request), so no arm can be
a mislabelled normal run or the wrong model family:
- an export that does not load and validate (missing, corrupt, invalid
  records, mixed versions, duplicates) or has no usable record (with the
  current blinding/synthetic settings), and one that covers none of the
  holdout genes (coverage is reported in the output either way);
- an assessment-haiku arm whose served model is not a Haiku model, or an
  assessment-opus arm whose served model is not an Opus model (after any
  Bedrock mapping; so two IDs of one family, swapped models, or an ID
  whose family cannot be told are all rejected);
- --local with an assessment arm (local CLI backends ignore the requested
  model, so the Haiku and Opus arms would both be the same backend).
run_benchmark.main also rejects --results, --results-csv and --route local
with --assessment-file.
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


@dataclass(frozen=True)
class ArmsPreflight:
    effective: Dict[str, Optional[str]]  # arm -> effective (served) rationale model
    coverage: Optional[Dict[str, Any]] = field(default=None)  # None: no assessment arm


def _model_family(model: str) -> Optional[str]:
    found = {family for family in ("haiku", "opus", "sonnet") if re.search(family, model, re.IGNORECASE)}
    return found.pop() if len(found) == 1 else None


def export_coverage(assessment_file: Path, holdout_genes: Optional[Sequence[str]]) -> Dict[str, Any]:
    """Load and fully validate the export; report how many holdout genes it covers.

    Raises ValueError when the export is unusable, has no usable record, or
    (given holdout genes) covers none of them. Coverage is by approved symbol
    or a searched alias, case-insensitive: the pipeline matches on resolved
    HGNC ID first, so this is a pre-run estimate, and the per-arm
    ``assessed_genes`` is the exact count.
    """
    from src.pipeline.assessments import AssessmentFileError, get_assessment_index

    try:
        index = get_assessment_index(str(assessment_file))
    except AssessmentFileError as exc:
        raise ValueError(f"assessment file is unusable: {exc}") from exc
    if len(index) == 0:
        raise ValueError(
            f"assessment file has no usable record (ignored: {index.ignored or 'none'}); the assessment "
            "arms would run the normal pipeline for every gene"
        )
    names = {}
    for record in index.by_symbol.values():
        for name in (record.gene.symbol, *record.gene.aliases_searched):
            names.setdefault(name.upper(), record.gene.symbol)
    coverage: Dict[str, Any] = {"usable_records": len(index), "ignored": dict(index.ignored)}
    if holdout_genes is not None:
        genes = list(dict.fromkeys(holdout_genes))
        covered = [gene for gene in genes if gene.upper() in names]
        coverage.update(
            holdout_genes=len(genes),
            covered_genes=len(covered),
            uncovered=[gene for gene in genes if gene.upper() not in names],
        )
        if not covered:
            raise ValueError(
                f"assessment file covers none of the {len(genes)} holdout genes; the assessment arms "
                "would run the normal pipeline for every gene"
            )
    return coverage


def validate_arms_request(
    *,
    arms: Iterable[str],
    assessment_file: Path,
    local_backend: Optional[str] = None,
    mode: str = "full",
    holdout_genes: Optional[Sequence[str]] = None,
) -> ArmsPreflight:
    """Reject requests whose arms would be mislabelled, before any pipeline call."""
    arms = list(arms)
    unknown = [arm for arm in arms if arm not in ARMS]
    if unknown or not arms or len(set(arms)) != len(arms):
        raise ValueError(f"Arms must be distinct values from {', '.join(ARMS)}; got {arms}")
    assessed = [arm for arm in arms if arm != "normal"]
    if assessed and local_backend:
        raise ValueError(
            "--local cannot run assessment arms: local CLI backends ignore the requested model, so "
            "the Haiku and Opus arms would both be the same local backend"
        )
    if mode not in ("full", "core"):
        raise ValueError(f"--mode must be full or core; got {mode!r}")
    if assessed and not Path(assessment_file).is_file():
        raise ValueError(f"assessment file not found: {assessment_file}")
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
                raise ValueError(f"arm {arm}: rationale model cannot be resolved: {exc}") from exc
        family = _model_family(effective[arm])
        if family != ARM_FAMILY[arm]:
            raise ValueError(
                f"arm {arm} must be served by a {ARM_FAMILY[arm].title()} model, but it resolves to "
                f"{effective[arm]!r} ({family or 'unknown'} family); check SYNTHESIS_FAST_MODEL / "
                "SYNTHESIS_MODEL and BEDROCK_SYNTHESIS_FAST_MODEL / BEDROCK_SYNTHESIS_MODEL"
            )
    coverage = export_coverage(assessment_file, holdout_genes) if assessed else None
    return ArmsPreflight(effective=effective, coverage=coverage)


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


def assessment_summary(pipeline_result: Dict) -> Dict[str, Any]:
    annotations = pipeline_result.get("annotations", [])
    assessed = [a for a in annotations if a.get("external_assessment")]
    return {
        "assessed_genes": len(assessed),
        "disagreements": sorted(
            a["gene"] for a in assessed if a["external_assessment"].get("disagreement")
        ),
        "dropped_pmids": sum(len(a["external_assessment"].get("dropped_pmids", [])) for a in assessed),
        "mean_verified_citations": (
            round(statistics.fmean(len(a.get("citations", [])) for a in annotations), 2)
            if annotations
            else None
        ),
    }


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
        arms=arms,
        assessment_file=assessment_file,
        local_backend=local_backend,
        mode=mode,
        holdout_genes=holdout_gene_symbols(holdout),
    )
    effective = preflight.effective
    fusions = _get_fusions_from_holdout(holdout)
    report: Dict[str, Any] = {
        "holdout_path": str(holdout_path),
        "assessment_file": str(assessment_file),
        "n_genes": len(holdout),
        "mode": mode,
        "assessment_coverage": preflight.coverage,
        "arms": {},
    }
    for arm in arms:
        values = arm_settings(arm, assessment_file)
        logger.info("Benchmark arm %s: %s", arm, values)
        with temporary_settings(values):
            start = perf_counter()
            pipeline_result = await _run_pipeline(fusions, local_backend=local_backend, mode=mode)
            wall_clock_ms = (perf_counter() - start) * 1000
            metrics, per_gene, judge = score_pipeline_result(holdout, pipeline_result, no_judge=no_judge)
        report["arms"][arm] = {
            "settings": {k: v for k, v in values.items() if k != "assessment_mode_file"},
            "effective_rationale_model": effective[arm],
            "latency": latency_summary(pipeline_result, wall_clock_ms),
            "assessment": assessment_summary(pipeline_result),
            "categorical_metrics": metrics,
            "judge_aggregate": (judge or {}).get("aggregate"),
            "per_gene_report": per_gene,
            "warnings": pipeline_result.get("warnings", []),
            "pipeline_result": pipeline_result,
        }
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
        ("disagreements", lambda a: str(len(a["assessment"]["disagreements"]))),
    ]
    width = max(18, *(len(n) for n in names))
    print(f"\n{'=' * 70}\n  Assessment-mode benchmark ({report['n_genes']} holdout genes)\n{'=' * 70}")
    print(f"  {'':<20}" + "".join(f"{n:>{width}}" for n in names))
    for label, getter in rows:
        print(f"  {label:<20}" + "".join(f"{getter(arms[n]):>{width}}" for n in names))
    print()
