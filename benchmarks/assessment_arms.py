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

Rejected before any pipeline call (validate_arms_request): --local with an
assessment arm (local CLI backends ignore the requested model, so the Haiku
and Opus arms would both be the same backend), --mode core (assessment mode
serves full-mode requests only, so core arms would silently be normal mode),
arms whose rationale models resolve to the same served model, and a missing
assessment file. run_benchmark.main also rejects --results, --results-csv
and --route local with --assessment-file.
"""

from __future__ import annotations

import logging
import statistics
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter
from typing import Any, Dict, Iterable, List, Optional

from src.config import settings

logger = logging.getLogger(__name__)

ARMS = ("normal", "assessment-haiku", "assessment-opus")


def validate_arms_request(
    *,
    arms: Iterable[str],
    assessment_file: Path,
    local_backend: Optional[str] = None,
    mode: str = "full",
) -> Dict[str, Optional[str]]:
    """Reject requests whose arms would be mislabelled; return arm -> effective rationale model."""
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
    if assessed and mode != "full":
        raise ValueError(
            "assessment arms need --mode full: assessment mode serves full-mode requests only, so "
            "core-mode arms would silently run the normal pipeline"
        )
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
    served = [effective[arm] for arm in assessed]
    if len(set(served)) != len(served):
        raise ValueError(
            f"assessment arms resolve to the same served model ({served}); the Haiku/Opus labels "
            "would be wrong (check BEDROCK_SYNTHESIS_MODEL / BEDROCK_SYNTHESIS_FAST_MODEL)"
        )
    return effective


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
    effective = validate_arms_request(
        arms=arms, assessment_file=assessment_file, local_backend=local_backend, mode=mode
    )
    holdout = load_holdout(holdout_path)
    if max_genes is not None:
        holdout = holdout[:max_genes]
    fusions = _get_fusions_from_holdout(holdout)
    report: Dict[str, Any] = {
        "holdout_path": str(holdout_path),
        "assessment_file": str(assessment_file),
        "n_genes": len(holdout),
        "mode": mode,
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
