"""Holdout benchmark for assessment mode, three arms side by side.

  (a) normal            - the independent ACGC pipeline (assessment mode off)
  (b) assessment-haiku  - routed assessment mode, rationale by SYNTHESIS_FAST_MODEL (Haiku)
  (c) assessment-opus   - routed assessment mode, rationale by SYNTHESIS_MODEL (Opus)

"Routed": OncoTagger records go through the class policy the pipeline uses
(src/pipeline/oncotagger_policy.py, with the configured ONCOTAGGER_* floors).
Each holdout gene has one route, fixed before the run and recorded with its
OncoTagger class (report["gene_routes"], and per arm in per_gene_report):

  verdict_reuse  - the verdict is adopted; the arm's model writes the rationale
  evidence_only  - the normal pipeline decides, with OncoTagger's papers added
  ignored        - weak/unknown class, score filter or blinding: normal pipeline
  not_in_export  - no record for the gene: normal pipeline

Every arm, the normal one included, is also scored per route over the same genes
(by_route). Only verdict_reuse genes can differ between Haiku and Opus by
design: the other routes run the same normal pipeline in both arms, so
differences there are run-to-run noise. ``ignored`` and ``not_in_export`` genes
are the normal pipeline in all three arms.

Results are EXPLORATORY: OncoTagger's export does not record its blinding, so
its verdicts may reflect curated (e.g. OncoKB) answers. Production ignores such
records unless ASSESSMENT_MODE_ALLOW_UNKNOWN_BLINDING_PRODUCERS lists the
producer; that default is unchanged. The assessment arms set it to admit
"oncotagger" for their own run only, and the report and the printed output say so.

Each arm runs the same holdout genes through run_pipeline with no run store
(no gene-annotation cache, so every arm computes fresh) and reports wall-clock
and per-gene latency next to ACGC's usual metrics (cancer_associated
accuracy / kappa, citation P/R/F1, optional LLM judge). Only arms (b) and (c)
read the assessment file (always the file, whatever ASSESSMENT_MODE_SOURCE says).

Check coverage, routes and planned paid calls first. This resolves genes
(HGNC/Ensembl/NCBI) but makes no LLM call:

  python -m benchmarks.run_benchmark --assessment-file <file> --assessment-preflight

The run itself makes live NCBI and paid Anthropic/Bedrock calls:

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
- an export with no verdict_reuse holdout gene (neither model would write
  anything, so the Haiku and Opus arms would be the same run), as the PIPELINE
  matches genes: the holdout fusions go through the pipeline's own resolver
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
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any, Dict, Iterable, List, Optional, Sequence

from src.config import settings, settings_override
from src.pipeline.oncotagger_policy import FETCH_FAILED

logger = logging.getLogger(__name__)

ARMS = ("normal", "assessment-haiku", "assessment-opus")

VERDICT_REUSE = "verdict_reuse"
EVIDENCE_ONLY = "evidence_only"
IGNORED = "ignored"
NOT_IN_EXPORT = "not_in_export"
ROUTES = (VERDICT_REUSE, EVIDENCE_ONLY, IGNORED, NOT_IN_EXPORT)
NORMAL_PIPELINE = "normal_pipeline"  # route_taken of a gene no record influenced
# route_taken of an evidence_only gene that got no new OncoTagger paper: a normal run in effect.
EVIDENCE_NO_PAPERS = "evidence_no_papers"
# route_taken of an evidence_only gene whose annotation is an error, whatever its papers.
ANNOTATION_FAILED = "annotation_failed"

EXPLORATORY_NOTE = (
    "EXPLORATORY: OncoTagger's export does not record its blinding mode, so its verdicts may reflect "
    "curated (e.g. OncoKB) answers; agreement with curators is not independent evidence"
)
ROUTE_NOTE = (
    "Only verdict_reuse genes can differ between the Haiku and Opus arms by design; the other routes run "
    "the same normal pipeline in both, so differences there are run-to-run noise"
)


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
    if index.scores_warning:
        # The service runs on with a warning; a paid comparison without its evidence tier should not.
        raise ArmsPreflightError(
            f"{index.scores_warning} Write the scores sidecar (oncotagger_import --write-scores) or unset the filter"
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


def _ignored_reason(record, admitted: bool) -> str:
    """Why the pipeline ignores an export record it would otherwise match."""
    from src.pipeline import oncotagger_policy as policy

    if not admitted:
        return "synthetic" if record.synthetic and not settings.assessment_mode_allow_synthetic else (
            f"blinding_mode:{record.provenance.blinding_mode}"
        )
    final_class = policy.headline(record)
    if final_class is None:
        return "unknown_class"
    unfiltered = policy.tier(
        final_class, None, reuse_min_class=settings.oncotagger_reuse_min_class,
        evidence_min_class=settings.oncotagger_evidence_min_class, evidence_min_score=None,
    )
    return "below_evidence_min_score" if unfiltered != policy.IGNORE else "below_evidence_min_class"


def gene_routes(assessment_file: Path, index, gene_map) -> List[Dict[str, Any]]:
    """The route of every gene the run will annotate (unscored fusion partners included).

    ``index`` is the pipeline's own routed index, so it decides the route; the
    unfiltered records only explain genes it does not match. Call it under the
    arms' settings.
    """
    from src.pipeline import oncotagger_policy as policy
    from src.pipeline.assessment_mode import candidate_pmids
    from src.pipeline.assessments import _index_settings, build_index, read_assessments

    records = read_assessments(assessment_file)
    everything = build_index(records, require_full_blinding=False, allow_synthetic=True)
    admitted = build_index(records, **_index_settings())
    routes = []
    for canonical, (resolved, _inputs) in gene_map.items():
        used = index.lookup(resolved)
        record = used or everything.lookup(resolved)
        if used is not None:
            route = EVIDENCE_ONLY if index.tier(used) == policy.EVIDENCE else VERDICT_REUSE
            reason = None
        elif record is not None:
            route, reason = IGNORED, _ignored_reason(record, admitted.lookup(resolved) is not None)
        else:
            unresolved = not resolved.resolved or resolved.unresolvable
            route, reason = NOT_IN_EXPORT, "gene_not_resolved" if unresolved else "no_record"
        # Papers the pipeline will try to fetch for this route (PubMed may return fewer).
        papers = {VERDICT_REUSE: candidate_pmids, EVIDENCE_ONLY: lambda r: r.supporting_pmids()}.get(route)
        is_oncotagger = record is not None and record.provenance.producer == policy.PRODUCER
        routes.append({
            "gene": canonical,
            "hgnc_id": resolved.hgnc_id,
            "assessment_id": record.assessment_id if record is not None else None,
            "producer": record.provenance.producer if record is not None else None,
            "blinding_mode": record.provenance.blinding_mode if record is not None else None,
            "oncotagger_class": policy.headline(record) if is_oncotagger else None,
            "route": route,
            "reason": reason,
            "candidate_papers": len(papers(record)) if papers else None,
        })
    return routes


def holdout_routes(
    routes: List[Dict[str, Any]], holdout_genes: Sequence[str], symbol_map: Dict[str, str]
) -> List[Dict[str, Any]]:
    """One row per distinct holdout gene: ``gene`` is the holdout symbol, ``resolved_gene`` the pipeline's."""
    by_gene = {route["gene"].upper(): route for route in routes}
    rows = []
    for gene in dict.fromkeys(holdout_genes):
        resolved = symbol_map.get(gene, gene)
        route = by_gene.get(resolved.upper()) or {
            "hgnc_id": None, "assessment_id": None, "producer": None, "blinding_mode": None,
            "oncotagger_class": None, "route": NOT_IN_EXPORT, "reason": "gene_not_resolved",
            "candidate_papers": None,
        }
        rows.append({**route, "gene": gene, "resolved_gene": resolved})
    return rows


def route_counts(rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    rows = list(rows)
    return {route: sum(1 for row in rows if row["route"] == route) for route in ROUTES}


def planned_llm_calls(
    arms: Iterable[str], routes: List[Dict[str, Any]], gene_map, holdout: List[Dict], no_judge: bool
) -> Dict[str, Any]:
    """Planned paid calls per arm: the first call of each step, for every gene that can reach it.

    Calls known to be skipped are left out and named in ``skipped``: the rationale
    of a reused verdict whose record names no paper (assessment_mode returns
    before the model call), and the judge without a reference summary
    (judge._judge_one scores it itself). ``upper_bounds`` says which of the rest
    still depend on the run; PLANNED_CALLS_NOTE says what can add calls.
    """
    unresolvable = {canonical for canonical, (resolved, _inputs) in gene_map.items() if resolved.unresolvable}
    reused = [route for route in routes if route["route"] == VERDICT_REUSE]
    without_papers = [route["gene"] for route in reused if not route["candidate_papers"]]
    without_reference = [row["gene"] for row in holdout if not row.get("gene_summary")]
    judged = 0 if no_judge else len(holdout) - len(without_reference)
    annotated = len(routes) - len(unresolvable)  # unresolvable genes never reach a model
    plan = {}
    for arm in arms:
        assessed = arm != "normal"
        calls = {
            "rationale": len(reused) - len(without_papers) if assessed else 0,
            "synthesis": annotated - (len(reused) if assessed else 0),
            "judge": judged,
        }
        plan[arm] = {**calls, "total": sum(calls.values())}
    return {
        "per_arm": plan,
        "upper_bounds": dict(CALL_UPPER_BOUNDS),
        "skipped": {
            "rationale_without_candidate_papers": without_papers,
            "judge_without_reference_summary": [] if no_judge else without_reference,
        },
        "note": PLANNED_CALLS_NOTE,
    }


# Counts of first calls that the run can only lower, and why.
CALL_UPPER_BOUNDS = {
    "rationale": "no call if PubMed returns none of the record's papers, or the fetch fails",
    "synthesis": "no call if PubMed retrieval fails",
    "judge": "no call if the arm wrote no summary for the gene",
}
PLANNED_CALLS_NOTE = (
    "At most one first call per gene and step. The total is not a spending cap: a synthesis gene can add paper "
    "selection, an agentic PubMed search and an Opus escalation; a rationale can add one retry"
)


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


def assessment_coverage(index, routes: List[Dict[str, Any]], gene_map, holdout_genes: Sequence[str]) -> Dict[str, Any]:
    """Which genes the pipeline will adopt an external verdict for (verdict_reuse), from gene_routes."""
    holdout = {gene.upper() for gene in holdout_genes}
    assessed = []
    for row in routes:
        if row["route"] != VERDICT_REUSE:
            continue
        resolved = gene_map[row["gene"]][0]
        names = {row["gene"].upper(), resolved.input_symbol.upper(), (resolved.canonical_symbol or "").upper()}
        assessed.append({
            "gene": row["gene"],
            "hgnc_id": row["hgnc_id"],
            "assessment_id": row["assessment_id"],
            "holdout_gene": bool(names & holdout),
        })
    unresolved = [
        canonical for canonical, (resolved, _inputs) in gene_map.items()
        if not resolved.resolved or resolved.unresolvable
    ]
    return {
        "usable_records": len(index),
        "ignored": dict(index.ignored),
        "resolved_genes": len(gene_map) - len(unresolved),
        "unresolved_genes": unresolved,
        "assessed_genes": assessed,
        "assessed_holdout_genes": sum(1 for gene in assessed if gene["holdout_gene"]),
    }


def coverage_problem(coverage: Dict[str, Any], rows: List[Dict[str, Any]], n_genes: int) -> Optional[str]:
    """Why the assessment arms would measure no model (None: they would measure one)."""
    if coverage["assessed_holdout_genes"]:
        return None
    unresolved = coverage["unresolved_genes"]
    hint = (
        f"; {len(unresolved)} of {n_genes} genes could not be resolved, so if HGNC is "
        "unreachable retry with network access"
        if unresolved
        else ""
    )
    counts = ", ".join(f"{route} {n}" for route, n in route_counts(rows).items())
    return (
        f"the pipeline would assess none of the {len(rows)} holdout genes with this export "
        f"(resolved HGNC ID / canonical symbol lookup; routes: {counts}){hint}; no verdict would be reused, "
        "so neither model would write anything and the Haiku and Opus arms would be the same run"
    )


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
        with temporary_settings(arm_settings(assessed[0], assessment_file)):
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
        "assessment_mode_source": "file",
        "assessment_mode_file": str(assessment_file),
        "assessment_mode_rationale_model": model,
        "assessment_mode_allow_unknown_blinding_producers": ",".join(_trusted_unknown_blinding()),
    }


def _trusted_unknown_blinding() -> List[str]:
    """The configured list plus "oncotagger": set explicitly, for the assessment arms only."""
    from src.pipeline.oncotagger_policy import PRODUCER

    return list(dict.fromkeys([*settings.assessment_mode_allow_unknown_blinding_producers_list, PRODUCER]))


def blinding_statement(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What the arms did to the blinding gate, for the report and the printed output."""
    from src.pipeline.oncotagger_policy import PRODUCER

    configured = settings.assessment_mode_allow_unknown_blinding_producers_list
    return {
        "allow_unknown_blinding_producers": _trusted_unknown_blinding(),
        "configured": configured,
        "set_by_benchmark": PRODUCER not in configured,
        "holdout_genes_using_unknown_blinding": sum(
            1 for row in rows
            if row["route"] in (VERDICT_REUSE, EVIDENCE_ONLY) and row["blinding_mode"] == "unknown"
        ),
        "note": (
            "The assessment arms ran with ASSESSMENT_MODE_ALLOW_UNKNOWN_BLINDING_PRODUCERS="
            f"{','.join(_trusted_unknown_blinding())} for this benchmark only; the service default is unchanged (empty)"
        ),
    }


def temporary_settings(values: Dict[str, Any]):
    """``values`` for this run only. The shared settings object is never changed, so a pipeline
    run overlapping an arm never sees the arm's settings, the blinding opt-in included."""
    return settings_override(values)


def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return round(ordered[index], 2)


def latency_summary(pipeline_result: Dict, wall_clock_ms: float) -> Dict[str, Any]:
    annotations = pipeline_result.get("annotations", [])
    # An annotation without timings is left out, never averaged in as 0. With timings, a missing
    # LLM step is a step that did not run, so it did take 0.
    timings = [a["timings_ms"] for a in annotations if a.get("timings_ms")]
    totals = [t["total"] for t in timings if t.get("total") is not None]
    llm_ms = [
        sum(t.get(step) or 0.0 for step in ("synthesis", "paper_selection", "assessment_rationale"))
        for t in timings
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


def route_taken(annotation: Dict[str, Any]) -> str:
    """What the run actually did for one annotation, read from its own output."""
    if annotation.get("external_assessment"):
        return VERDICT_REUSE
    evidence = evidence_result(annotation)
    if evidence["evidence_outcome"] is None:
        return NORMAL_PIPELINE
    if evidence["annotation_failed"]:
        return ANNOTATION_FAILED
    return EVIDENCE_ONLY if evidence["oncotagger_papers_added"] else EVIDENCE_NO_PAPERS


def evidence_result(annotation: Dict[str, Any]) -> Dict[str, Any]:
    """What came of an evidence gene's OncoTagger papers, as its flag says; None for any other gene.

    ``evidence_outcome`` is one of oncotagger_policy's outcomes. Papers ACGC's
    own search had also found are counted apart, never as added or cited.
    ``annotation_failed`` (any gene) is separate: the papers of a failed
    annotation influenced no result, so route_taken never calls it EVIDENCE_ONLY.
    """
    from src.pipeline import oncotagger_policy as policy

    flags = annotation.get("quality_flags") or []
    flag = next((flag for flag in flags if flag.get("code") == policy.EVIDENCE_FLAG_CODE), None)
    if flag is None:
        outcome, added, already, cited = None, None, None, None
    else:
        outcome, added, already, cited = policy.evidence_outcome(flag.get("detail") or "")
    return {
        "evidence_outcome": outcome,
        "oncotagger_papers_added": added,
        "oncotagger_papers_already_retrieved": already,
        "oncotagger_papers_cited": cited,
        "annotation_failed": bool(annotation.get("error")),
    }


def _route_mismatches(arm: str, per_gene: List[Dict[str, Any]]) -> List[str]:
    """Genes whose run did not follow the planned route (e.g. a gene missing from the output).

    An evidence gene that got no paper, or whose annotation failed, did follow it;
    evidence_without_papers and evidence_annotation_failed list those."""
    def expected(row):
        influenced = arm != "normal" and row["route"] in (VERDICT_REUSE, EVIDENCE_ONLY)
        return row["route"] if influenced else NORMAL_PIPELINE

    def taken(row):
        evidence_routes = (EVIDENCE_NO_PAPERS, ANNOTATION_FAILED)
        return EVIDENCE_ONLY if row["route_taken"] in evidence_routes else row["route_taken"]

    return [row["gene"] for row in per_gene if taken(row) != expected(row)]


def results_by_route(
    holdout: List[Dict],
    pipeline_result: Dict,
    symbol_map: Dict[str, str],
    rows: List[Dict[str, Any]],
    judge: Optional[Dict],
) -> Dict[str, Any]:
    """The overall metrics again, for each planned route's genes (routes without genes are left out).

    A route can hold one gene or one class, so undefined metrics are None, with
    the number of comparable cancer_associated pairs beside them.
    """
    from benchmarks.metrics import compute_categorical_metrics
    from benchmarks.run_benchmark import _align_predictions

    route_of = {row["gene"]: row["route"] for row in rows}
    results = {}
    for route in ROUTES:
        positions = [i for i, gold in enumerate(holdout) if route_of.get(gold["gene"]) == route]
        if not positions:
            continue
        subset = [holdout[i] for i in positions]
        aligned, gold_rows = _align_predictions(subset, pipeline_result, symbol_map)
        metrics = compute_categorical_metrics(aligned, gold_rows, undefined_as_none=True)
        totals = [a["timings_ms"]["total"] for a in aligned if (a.get("timings_ms") or {}).get("total") is not None]
        # run_judge returns one row per holdout row, in order.
        scores = [judge["per_gene"][i]["score"] for i in positions] if judge else []
        scores = [score for score in scores if score >= 0]
        results[route] = {
            "genes": [gold["gene"] for gold in subset],
            "categorical_metrics": metrics,
            "per_gene_total_ms_mean": round(statistics.fmean(totals), 2) if totals else None,
            "judge_mean_score": round(statistics.fmean(scores), 2) if scores else None,
        }
        if route == EVIDENCE_ONLY:  # all empty in the normal arm, which uses no OncoTagger paper
            taken = {gold["gene"]: route_taken(a) for gold, a in zip(subset, aligned)}
            results[route]["genes_with_oncotagger_papers"] = [g for g, t in taken.items() if t == EVIDENCE_ONLY]
            results[route]["genes_without_oncotagger_papers"] = [
                g for g, t in taken.items() if t == EVIDENCE_NO_PAPERS
            ]
            results[route]["genes_annotation_failed"] = [g for g, t in taken.items() if t == ANNOTATION_FAILED]
    return results


async def build_plan(
    *,
    holdout: List[Dict],
    assessment_file: Path,
    arms: Sequence[str],
    no_judge: bool = True,
    local_backend: Optional[str] = None,
    mode: str = "full",
) -> Dict[str, Any]:
    """Holdout coverage, routes and planned paid calls. Makes no LLM call.

    plan["problem"] says why the arms must not run (None: they may).
    """
    from benchmarks.run_benchmark import _get_fusions_from_holdout

    preflight = validate_arms_request(
        arms=arms, assessment_file=assessment_file, local_backend=local_backend, mode=mode
    )
    # One resolution, shared by the routes, the coverage check and scoring in every arm.
    gene_map = await resolve_with_pipeline(_get_fusions_from_holdout(holdout))
    genes = holdout_gene_symbols(holdout)
    symbol_map = holdout_symbol_map(gene_map, genes)
    plan: Dict[str, Any] = {
        "n_genes": len(holdout),
        "mode": mode,
        "assessment_file": str(assessment_file),
        "exploratory": True,
        "notes": [EXPLORATORY_NOTE, ROUTE_NOTE],
        "effective_rationale_models": preflight.effective,
        "holdout_symbol_map": symbol_map,
        "assessment_coverage": None,
        "class_policy": None,
        "blinding": None,
        "gene_routes": [],
        "route_counts": None,
        "problem": None,
    }
    assessed = [arm for arm in arms if arm != "normal"]
    routes = [{"gene": gene, "route": NOT_IN_EXPORT} for gene in gene_map]
    if assessed:
        with temporary_settings(arm_settings(assessed[0], assessment_file)):
            index = load_export(assessment_file)
            routes = gene_routes(assessment_file, index, gene_map)
        rows = holdout_routes(routes, genes, symbol_map)
        coverage = assessment_coverage(index, routes, gene_map, genes)
        plan.update(
            assessment_coverage=coverage,
            class_policy={
                "reuse_min_class": settings.oncotagger_reuse_min_class,
                "evidence_min_class": settings.oncotagger_evidence_min_class,
                "evidence_min_score": settings.oncotagger_evidence_min_score,
            },
            blinding=blinding_statement(rows),
            gene_routes=rows,
            route_counts=route_counts(rows),
            problem=coverage_problem(coverage, rows, len(gene_map)),
        )
    plan["planned_llm_calls"] = planned_llm_calls(arms, routes, gene_map, holdout, no_judge)
    return plan


async def preflight_assessment_arms(
    *,
    holdout_path: Path,
    assessment_file: Path,
    arms: Iterable[str] = ARMS,
    no_judge: bool = True,
    local_backend: Optional[str] = None,
    max_genes: Optional[int] = None,
    mode: str = "full",
) -> Dict[str, Any]:
    """The plan only: never runs the pipeline, the judge or any LLM call."""
    from benchmarks.run_benchmark import load_holdout

    holdout = load_holdout(holdout_path)[:max_genes]
    plan = await build_plan(
        holdout=holdout, assessment_file=assessment_file, arms=list(arms), no_judge=no_judge,
        local_backend=local_backend, mode=mode,
    )
    return {"preflight_only": True, "holdout_path": str(holdout_path), **plan}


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
    plan = await build_plan(
        holdout=holdout, assessment_file=assessment_file, arms=arms, no_judge=no_judge,
        local_backend=local_backend, mode=mode,
    )
    if plan["problem"]:
        raise ArmsPreflightError(plan["problem"])
    print_preflight(plan)
    effective = plan["effective_rationale_models"]
    symbol_map = plan["holdout_symbol_map"]
    rows = plan["gene_routes"]
    row_of = {row["gene"]: row for row in rows}
    fusions = _get_fusions_from_holdout(holdout)
    report: Dict[str, Any] = {
        "holdout_path": str(holdout_path),
        **{key: value for key, value in plan.items() if key not in ("problem", "effective_rationale_models")},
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
        aligned = _align_predictions(holdout, pipeline_result, symbol_map)[0]
        mismatches: List[str] = []
        without_papers: Dict[str, str] = {}
        if rows:
            for gene_row, annotation in zip(per_gene, aligned):
                planned = row_of[gene_row["gene"]]
                gene_row.update(
                    oncotagger_class=planned["oncotagger_class"],
                    route=planned["route"],
                    route_taken=route_taken(annotation),
                    candidate_papers=planned["candidate_papers"],
                    **evidence_result(annotation),
                )
                if gene_row["route_taken"] == EVIDENCE_NO_PAPERS:
                    without_papers[gene_row["gene"]] = gene_row["evidence_outcome"]
            mismatches = _route_mismatches(arm, per_gene)
            if mismatches:
                logger.warning("Arm %s: planned route not taken for %s", arm, ", ".join(mismatches))
        report["arms"][arm] = {
            "settings": {k: v for k, v in values.items() if k != "assessment_mode_file"},
            "effective_rationale_model": effective[arm],
            "latency": latency_summary(pipeline_result, wall_clock_ms),
            # Counted on the same aligned holdout predictions the metrics are scored on.
            "assessment": assessment_summary(aligned, pipeline_result.get("annotations", [])),
            "by_route": results_by_route(holdout, pipeline_result, symbol_map, rows, judge),
            "route_mismatches": mismatches,
            # evidence_only genes that got no new OncoTagger paper (plain normal pipeline) -> why.
            "evidence_without_papers": without_papers,
            "evidence_fetch_failed": [r["gene"] for r in per_gene if r.get("evidence_outcome") == FETCH_FAILED],
            # evidence_only genes without a result, in neither of the lists of genes with or without papers.
            "evidence_annotation_failed": [
                r["gene"] for r in per_gene if r.get("route_taken") == ANNOTATION_FAILED
            ],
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
    return "n/a" if value is None else format(value, spec)


def _seconds(ms: Optional[float]) -> str:
    return _fmt(None if ms is None else ms / 1000, ".1f")


def print_preflight(plan: Dict[str, Any]) -> None:
    """Coverage, routes and planned paid calls."""
    print(f"\n{'=' * 70}\n  Assessment arms: preflight ({plan['n_genes']} holdout genes, {plan['mode']} mode)\n{'=' * 70}")
    for note in plan["notes"]:
        print(f"  {note}.")
    coverage = plan["assessment_coverage"]
    if coverage is not None:
        policy = plan["class_policy"]
        print(f"  {plan['blinding']['note']}.")
        print(
            f"\n  Export: {coverage['usable_records']} usable records; ignored: {coverage['ignored'] or 'none'}\n"
            f"  Class policy: reuse >= {policy['reuse_min_class']}, evidence >= {policy['evidence_min_class']}, "
            f"evidence min score {policy['evidence_min_score']}\n"
        )
        print(f"  {'gene':<14}{'class':<8}{'route':<16}reason")
        for row in plan["gene_routes"]:
            print(f"  {row['gene']:<14}{row['oncotagger_class'] or '-':<8}{row['route']:<16}{row['reason'] or ''}")
        in_export = sum(1 for row in plan["gene_routes"] if row["route"] != NOT_IN_EXPORT)
        print(f"\n  Holdout coverage: {in_export} of {len(plan['gene_routes'])} genes have a record in the export")
        print("  Routes: " + ", ".join(f"{route} {count}" for route, count in plan["route_counts"].items()))
    planned = plan["planned_llm_calls"]
    print("\n  Planned paid LLM calls, upper bounds on first calls (unscored fusion partners included):")
    for arm, calls in planned["per_arm"].items():
        model = plan["effective_rationale_models"][arm]
        print(
            f"    {arm:<18}<= {calls['total']:<4} (rationale <= {calls['rationale']}, "
            f"synthesis <= {calls['synthesis']}, judge <= {calls['judge']})" + (f"  rationale model {model}" if model else "")
        )
    for step, why in planned["upper_bounds"].items():
        print(f"    {step}: {why}")
    for step, genes in planned["skipped"].items():
        if genes:
            print(f"    not counted, {step.replace('_', ' ')}: {', '.join(genes)}")
    print(f"    {planned['note']}.\n")


def _print_by_route(report: Dict[str, Any], names: List[str], width: int) -> None:
    arms = report["arms"]
    rows = [
        ("comparable pairs", lambda r: str(r["categorical_metrics"]["cancer_associated"]["comparable_pairs"])),
        ("cancer_assoc acc", lambda r: _fmt(r["categorical_metrics"]["cancer_associated"]["accuracy"])),
        ("cancer_assoc kappa", lambda r: _fmt(r["categorical_metrics"]["cancer_associated"]["cohen_kappa"])),
        ("citation P", lambda r: _fmt(r["categorical_metrics"]["citations"]["precision"])),
        ("citation R", lambda r: _fmt(r["categorical_metrics"]["citations"]["recall"])),
        ("citation F1", lambda r: _fmt(r["categorical_metrics"]["citations"]["f1"])),
        ("judge mean (0-4)", lambda r: _fmt(r["judge_mean_score"], ".2f")),
        ("per-gene mean (s)", lambda r: _seconds(r["per_gene_total_ms_mean"])),
    ]
    for route in ROUTES:
        if route not in arms[names[0]]["by_route"]:
            continue
        genes = arms[names[0]]["by_route"][route]["genes"]
        print(f"\n  Route {route} ({len(genes)} genes: {', '.join(genes)})")
        for label, getter in rows:
            print(f"  {label:<22}" + "".join(f"{getter(arms[n]['by_route'][route]):>{width}}" for n in names))
        if route == EVIDENCE_ONLY:
            counts = (str(len(arms[n]["by_route"][route]["genes_with_oncotagger_papers"])) for n in names)
            print(f"  {'genes given papers':<22}" + "".join(f"{count:>{width}}" for count in counts))


def print_arms_report(report: Dict[str, Any]) -> None:
    arms = report["arms"]
    names = list(arms)
    rows = [
        ("wall clock (s)", lambda a: _seconds(a["latency"]["wall_clock_ms"])),
        ("per-gene mean (s)", lambda a: _seconds(a["latency"]["per_gene_total_ms"]["mean"])),
        ("per-gene p90 (s)", lambda a: _seconds(a["latency"]["per_gene_total_ms"]["p90"])),
        ("LLM time/gene (s)", lambda a: _seconds(a["latency"]["per_gene_llm_ms_mean"])),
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
    for note in report["notes"]:
        print(f"  {note}.")
    if report["blinding"]:
        print(f"  {report['blinding']['note']}.")
    print("\n  Overall")
    print(f"  {'':<22}" + "".join(f"{n:>{width}}" for n in names))
    for label, getter in rows:
        print(f"  {label:<22}" + "".join(f"{getter(arms[n]):>{width}}" for n in names))
    _print_by_route(report, names, width)
    for name in names:
        if arms[name]["route_mismatches"]:
            print(f"\n  {name}: planned route not taken for {', '.join(arms[name]['route_mismatches'])}")
        if arms[name]["evidence_without_papers"]:
            genes = ", ".join(f"{gene} ({why})" for gene, why in arms[name]["evidence_without_papers"].items())
            print(f"\n  {name}: evidence_only genes that got no new OncoTagger paper (normal pipeline in effect): {genes}")
        if arms[name]["evidence_annotation_failed"]:
            genes = ", ".join(arms[name]["evidence_annotation_failed"])
            print(f"\n  {name}: evidence_only genes whose annotation failed: {genes}")
    print()
