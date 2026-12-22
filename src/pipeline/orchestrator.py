"""
M0 pipeline orchestrator.
Coordinates normalization → DB lookups → literature retrieval → LLM synthesis
for each gene derived from an input gene/fusion list.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

import httpx

from src.config import settings
from src.models.schema import (
    AnnotationMode,
    AnnotationResult,
    FusionInput,
    GeneAnnotation,
    LiteratureRecord,
    PMIDEvidenceRecord,
    QualityFlag,
    ResolvedGene,
    ResolvedInput,
)
from src.observability import distribution, gene_latency_tag, increment, trace
from src.pipeline.curation import apply_current_gene_overrides, has_curation_unavailable
from src.pipeline.db_lookups import OncoKBGeneLookup, check_oncokb_membership, get_msk_genie_prevalence
from src.pipeline.literature import (
    LiteratureRetrievalError,
    rank_literature_for_synthesis,
    retrieve_literature,
    search_recent_pubmed_pmids,
)
from src.pipeline.llm_client import resolve_local_backend
from src.pipeline.normalization import (
    gene_tumor_types,
    is_fusion_input,
    normalize_fusions,
    split_input_tumor_types,
    unparsed_fusion_warnings,
)
from src.pipeline.pmid_distillation import distill_and_save_pmid_evidence
from src.pipeline.result_sanitizer import find_retracted_annotation_pmids
from src.pipeline.selection import select_papers_for_synthesis
from src.pipeline.synthesis import build_gene_annotation, synthesize_gene_annotation

if TYPE_CHECKING:  # assessment mode is imported lazily, only when enabled
    from src.models.external_assessment import ExternalEvidence
    from src.models.gene_assessment import GeneAssessment
    from src.pipeline.assessments import AssessmentIndex

logger = logging.getLogger(__name__)
AnnotationProgressCallback = Callable[[GeneAnnotation], Union[Awaitable[None], None]]
AnnotationTotalCallback = Callable[[int], Union[Awaitable[None], None]]

# asyncio.create_task() only keeps a weak reference via the event loop — an
# unreferenced task can be garbage-collected mid-execution. This set holds a
# strong reference for the life of each fire-and-forget pmid_evidence
# distillation task (see _annotate_gene), with the done-callback removing it
# once finished so the set doesn't grow unbounded.
_pmid_distillation_tasks: set[asyncio.Task] = set()


def _track_pmid_distillation_task(coro) -> None:
    task = asyncio.create_task(coro)
    _pmid_distillation_tasks.add(task)
    task.add_done_callback(_pmid_distillation_tasks.discard)


def _elapsed_ms(start: float) -> float:
    return round((perf_counter() - start) * 1000, 2)


async def _maybe_call_progress(
    callback: Optional[AnnotationProgressCallback],
    annotation: GeneAnnotation,
) -> None:
    if callback is None:
        return
    result = callback(annotation)
    if inspect.isawaitable(result):
        await result


async def _maybe_call_total(
    callback: Optional[AnnotationTotalCallback],
    total: int,
) -> None:
    if callback is None:
        return
    result = callback(total)
    if inspect.isawaitable(result):
        await result


async def _timed(name: str, timings: Dict[str, float], awaitable):
    start = perf_counter()
    try:
        return await awaitable
    finally:
        timings[name] = _elapsed_ms(start)


async def _fetch_pmid_evidence(
    run_store: Any, pmids: List[str]
) -> Dict[str, PMIDEvidenceRecord]:
    """Look up permanently-cached abstract distillations for `pmids` (see
    run_store.py's pmid_evidence table), so synthesis can inject a short
    distilled_takeaway instead of the full raw abstract for any paper that
    has already been distilled once (see synthesis.py's _build_user_prompt).

    Fails open: returns {} (never raises) when PMID distillation is disabled,
    run_store is None, or the lookup itself fails — this is a token-savings
    optimization, never something that should block or degrade a core
    annotation run.
    """
    if not settings.pmid_distillation_enabled or run_store is None or not pmids:
        return {}
    try:
        return await run_store.get_pmid_evidence_batch(pmids)
    except Exception:
        logger.warning("pmid_evidence cache lookup failed; using raw abstracts", exc_info=True)
        return {}


def _isoformat(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _cache_window_days(annotation: GeneAnnotation) -> tuple[int, str]:
    if annotation.in_oncokb is True:
        return settings.gene_cache_oncokb_check_days, "oncokb_cached_annotation"
    if (
        annotation.insufficient_evidence
        or annotation.evidence_support_score < settings.gene_cache_medium_support_threshold
    ):
        return settings.gene_cache_low_support_days, "low_support_or_insufficient_evidence"
    if annotation.evidence_support_score >= settings.gene_cache_high_support_threshold:
        return settings.gene_cache_high_support_days, "fresh_high_evidence_support"
    return settings.gene_cache_medium_support_days, "fresh_medium_evidence_support"


def _final_annotation_cache_days(annotation: GeneAnnotation) -> int:
    if annotation.error:
        return 0
    return max(0, settings.gene_cache_final_annotation_days)


def _cached_annotation_for_request(
    annotation_payload: dict,
    fusions: List[str],
    reason: str,
    updated_at: Optional[datetime],
    last_pubmed_checked_at: Optional[datetime],
) -> GeneAnnotation:
    annotation = GeneAnnotation(**annotation_payload)
    annotation.fusions = list(dict.fromkeys(fusions))
    annotation.cache_status = "reused"
    annotation.cache_reason = reason
    annotation.cached_at = _isoformat(updated_at)
    annotation.last_pubmed_checked_at = _isoformat(last_pubmed_checked_at)
    return annotation


async def _maybe_reuse_cached_annotation(
    *,
    gene: str,
    fusions: List[str],
    tumor_type: Optional[str],
    now: datetime,
    run_store: Any = None,
    force_refresh: bool = False,
    local_mode: bool = False,
) -> Optional[GeneAnnotation]:
    if (
        not settings.gene_cache_enabled
        or run_store is None
        or force_refresh
        or local_mode
    ):
        return None

    cached = await run_store.get_gene_annotation(gene, tumor_type=tumor_type)
    if cached is None:
        return None

    async def mark_checked(reused: GeneAnnotation) -> None:
        await run_store.mark_gene_pubmed_checked(gene, now, reused, tumor_type=tumor_type)

    return await _reuse_if_fresh(
        cached, gene=gene, fusions=fusions, tumor_type=tumor_type, now=now, mark_checked=mark_checked
    )


async def _reuse_if_fresh(
    cached: Dict[str, Any],
    *,
    gene: str,
    fusions: List[str],
    tumor_type: Optional[str],
    now: datetime,
    mark_checked: Callable[[GeneAnnotation], Awaitable[None]],
) -> Optional[GeneAnnotation]:
    """The cached annotation, or None if a cited or retrieved paper is retracted, or
    it is past its age windows and PubMed has new papers. ``mark_checked`` records a
    PubMed check that found none."""
    annotation = GeneAnnotation(**cached["annotation"])
    annotation.quality_flags = [
        flag for flag in annotation.quality_flags if flag.code != "retraction_check_unavailable"
    ]
    retraction_reason = None
    try:
        retracted_pmids = await find_retracted_annotation_pmids(annotation)
    except Exception:
        logger.exception("Retraction validation unavailable for cached annotation %s", gene)
        retracted_pmids = set()
        retraction_reason = "retraction_check_failed"
        annotation.quality_flags.append(QualityFlag(
            code="retraction_check_unavailable", label="Retraction check unavailable",
            severity="warning", detail="PubMed retraction validation failed; normal cache freshness checks still apply.",
        ))
    if retracted_pmids:
        logger.info(
            "Refreshing cached annotation for %s because referenced PMID(s) are retracted: %s",
            gene,
            ", ".join(sorted(retracted_pmids)),
        )
        return None

    cached = {**cached, "annotation": annotation.model_dump()}
    updated_at = cached.get("updated_at")
    if updated_at is None:
        return None
    last_pubmed_checked_at = cached.get("last_pubmed_checked_at") or updated_at
    window_days, reason = _cache_window_days(annotation)
    age = now - updated_at

    if age <= timedelta(days=window_days):
        return _cached_annotation_for_request(
            cached["annotation"],
            fusions,
            retraction_reason or reason,
            updated_at,
            last_pubmed_checked_at,
        )

    final_cache_days = _final_annotation_cache_days(annotation)
    if final_cache_days and age <= timedelta(days=final_cache_days):
        return _cached_annotation_for_request(
            cached["annotation"],
            fusions,
            retraction_reason or "fresh_final_annotation",
            updated_at,
            last_pubmed_checked_at,
        )

    try:
        recent_pmids = await search_recent_pubmed_pmids(
            gene,
            fusions,
            since=last_pubmed_checked_at,
            tumor_type=tumor_type,
        )
    except httpx.HTTPError:
        # The probe could not run, so it proves nothing about new papers: serve
        # the cached annotation but keep last_pubmed_checked_at unchanged (no
        # mark_gene_pubmed_checked) so the next request probes again.
        logger.warning("PubMed freshness check failed for cached annotation %s", gene, exc_info=True)
        reused = _cached_annotation_for_request(
            cached["annotation"],
            fusions,
            "pubmed_freshness_check_failed",
            updated_at,
            last_pubmed_checked_at,
        )
        reused.quality_flags.append(QualityFlag(
            code="pubmed_freshness_check_unavailable", label="PubMed freshness check unavailable",
            severity="warning",
            detail="PubMed could not be checked for new papers; this cached annotation was not re-validated.",
        ))
        return reused
    if recent_pmids:
        logger.info(
            "Refreshing cached annotation for %s because %d recent PMID(s) were found since %s",
            gene,
            len(recent_pmids),
            _isoformat(last_pubmed_checked_at),
        )
        return None

    reused = _cached_annotation_for_request(
        cached["annotation"],
        fusions,
        retraction_reason or "no_new_pubmed_pmids_since_last_check",
        updated_at,
        now,
    )
    await mark_checked(reused)
    return reused


def _format_gene_identity(resolved_gene: ResolvedGene) -> Optional[str]:
    """Return concise HGNC identity context for retrieval-grounded LLM prompts."""
    if not resolved_gene.resolved:
        return None

    parts = []
    if resolved_gene.symbol_source == "ensembl_id":
        parts.append(f"Ensembl gene ID (no HGNC symbol or Ensembl name): {resolved_gene.canonical_symbol}")
        if resolved_gene.biotype:
            parts.append(f"Ensembl biotype: {resolved_gene.biotype}")
        if resolved_gene.description:
            parts.append(f"Ensembl description: {resolved_gene.description}")
    if resolved_gene.name:
        parts.append(f"HGNC name: {resolved_gene.name}")
    if resolved_gene.hgnc_id:
        parts.append(f"HGNC ID: {resolved_gene.hgnc_id}")
    if resolved_gene.locus_type:
        parts.append(f"Locus type: {resolved_gene.locus_type}")
    if resolved_gene.alias_symbols:
        aliases = ", ".join(resolved_gene.alias_symbols[:8])
        parts.append(f"Accepted aliases: {aliases}")
    return "; ".join(parts) if parts else None


def _oncokb_literature_skipped_annotation(
    *,
    gene: str,
    fusions: List[str],
    cancer_type_prevalence: Optional[str],
) -> GeneAnnotation:
    return GeneAnnotation(
        gene=gene,
        fusions=list(dict.fromkeys(fusions)),
        in_oncokb=True,
        cancer_associated=True,
        cancer_association_rationale=(
            "Gene is present in OncoKB; PubMed retrieval and LLM synthesis were "
            "skipped by request to save compute."
        ),
        cancer_type_prevalence=cancer_type_prevalence,
        gene_summary=(
            f"{gene} is present in OncoKB. Literature retrieval was skipped by "
            "the request, so this result does not include retrieved PMIDs or a "
            "literature-grounded summary."
        ),
        citations=[],
        retrieval_count=0,
        retrieved_pmids=[],
        insufficient_evidence=False,
        evidence_support_score=0.0,
        evidence_support_explanation=(
            "Evidence support score 0.00: literature retrieval was skipped for "
            "an OncoKB-positive gene, so no PMID-grounded evidence support was calculated."
        ),
        quality_flags=[
            QualityFlag(
                code="literature_retrieval_skipped",
                label="Literature retrieval skipped",
                severity="info",
                detail="OncoKB membership was confirmed and the request opted out of PubMed retrieval.",
            )
        ],
        cache_status="bypassed",
        cache_reason="oncokb_literature_skip",
    )


def _record_annotation_duration(
    annotation: GeneAnnotation,
    gene: str,
    fusions: List[str],
    metric_tags: List[str],
) -> None:
    """Emit gene.annotation.duration_ms with the same per-gene tags as gene.total_duration_ms."""
    distribution(
        "gene.annotation.duration_ms",
        annotation.timings_ms["total"],
        tags=metric_tags
        + [
            f"cache_status:{annotation.cache_status or 'unknown'}",
            f"is_fusion:{bool(fusions)}",
            gene_latency_tag(gene),
        ],
    )


async def _retrieve_literature_or_error(
    retrieval: Awaitable[tuple],
) -> tuple[list, int, Optional[LiteratureRetrievalError]]:
    """Await retrieve_literature, returning a failed search as a value so the
    concurrent OncoKB lookup still completes and the caller can report it."""
    try:
        records, tier = await retrieval
    except LiteratureRetrievalError as exc:
        return [], 0, exc
    return records, tier, None


async def _annotate_gene(
    gene: str,
    fusions: List[str],
    resolved_gene: ResolvedGene,
    unresolvable: bool,
    tumor_type: Optional[str] = None,
    local_mode: bool = False,
    local_backend: Optional[str] = None,
    mode: AnnotationMode = "full",
    oncokb_lookup: Optional[OncoKBGeneLookup] = None,
    skip_literature_for_oncokb: bool = False,
    run_store: Any = None,
    extra_records: Optional[List[LiteratureRecord]] = None,
) -> GeneAnnotation:
    """Run the full annotation pipeline for a single gene.

    ``extra_records`` (the OncoTagger EVIDENCE tier, see
    src/pipeline/oncotagger_policy.py) join the retrieved records before
    ranking: they are candidates like any other paper, not pinned, and ACGC
    still selects papers and decides the verdict itself.
    """
    total_start = perf_counter()
    timings: Dict[str, float] = {}
    metric_tags = [
        f"mode:{mode}",
        f"local_backend:{local_backend or 'sdk'}",
        f"tumor_type_present:{bool(tumor_type)}",
        f"skip_literature_for_oncokb:{skip_literature_for_oncokb}",
    ]
    if unresolvable:
        logger.info("Gene %s is unresolvable (bare Ensembl / unannotated locus)", gene)
        annotation = GeneAnnotation(
            gene=gene,
            fusions=list(dict.fromkeys(fusions)),
            in_oncokb=False,
            cancer_associated=None,
            insufficient_evidence=True,
            evidence_support_score=0.0,
            evidence_support_explanation=(
                "Evidence support score 0.00: the gene symbol was unresolvable, "
                "so no literature-grounded annotation was generated."
            ),
            cache_status="bypassed",
            cache_reason="unresolvable_gene",
            error=(
                f"Unresolvable gene symbol — {resolved_gene.resolution_error}"
                if resolved_gene.resolution_error
                else "Unresolvable gene symbol — bare Ensembl ID or unannotated locus"
            ),
        )
        annotation.timings_ms["total"] = _elapsed_ms(total_start)
        _record_annotation_duration(annotation, gene, fusions, metric_tags)
        return annotation

    with trace(
        "acgc.gene.annotate",
        resource="annotate_gene",
        tags={
            "acgc.gene": gene,
            "acgc.fusions_for_gene": len(fusions),
            "acgc.mode": mode,
            "acgc.local_backend": local_backend or "sdk",
            "acgc.tumor_type_present": bool(tumor_type),
            "acgc.skip_literature_for_oncokb": skip_literature_for_oncokb,
        },
    ):
        prevalence_start = perf_counter()
        prevalence = get_msk_genie_prevalence(gene)
        timings["prevalence"] = _elapsed_ms(prevalence_start)
        gene_identity = _format_gene_identity(resolved_gene)

        if skip_literature_for_oncokb:
            oncokb_membership = await _timed(
                "oncokb",
                timings,
                check_oncokb_membership(gene, lookup=oncokb_lookup),
            )
            if oncokb_membership is True:
                annotation = _oncokb_literature_skipped_annotation(
                    gene=gene,
                    fusions=fusions,
                    cancer_type_prevalence=prevalence,
                )
                timings["total"] = _elapsed_ms(total_start)
                annotation.timings_ms = timings
                _record_annotation_duration(annotation, gene, fusions, metric_tags)
                return annotation
            records, retrieval_tier, retrieval_error = await _timed(
                "literature_retrieval",
                timings,
                _retrieve_literature_or_error(retrieve_literature(
                    gene, fusions,
                    tumor_type=tumor_type,
                    local_mode=local_mode,
                    local_backend=local_backend,
                )),
            )
        else:
            # Run DB lookup and literature retrieval concurrently for the normal low-latency path.
            oncokb_membership, (records, retrieval_tier, retrieval_error) = await asyncio.gather(
                _timed("oncokb", timings, check_oncokb_membership(gene, lookup=oncokb_lookup)),
                _timed(
                    "literature_retrieval",
                    timings,
                    _retrieve_literature_or_error(retrieve_literature(
                        gene, fusions,
                        tumor_type=tumor_type,
                        local_mode=local_mode,
                        local_backend=local_backend,
                    )),
                ),
            )
        if retrieval_error is not None:
            # A failed PubMed search is not "no evidence": return an error
            # annotation (never persisted, see run_pipeline) instead of
            # synthesizing a confident insufficient_evidence result from it.
            logger.error("Literature retrieval failed for gene %s: %s", gene, retrieval_error)
            annotation = GeneAnnotation(
                gene=gene,
                fusions=list(dict.fromkeys(fusions)),
                in_oncokb=oncokb_membership,
                retrieval_count=0,
                insufficient_evidence=True,
                evidence_support_score=0.0,
                evidence_support_explanation=(
                    "Evidence support score 0.00: PubMed retrieval failed, so no "
                    "literature-grounded annotation was generated."
                ),
                cache_status="bypassed",
                cache_reason="literature_retrieval_failed",
                error=f"Literature retrieval failed: {retrieval_error}; please retry.",
            )
            timings["total"] = _elapsed_ms(total_start)
            annotation.timings_ms = timings
            _record_annotation_duration(annotation, gene, fusions, metric_tags)
            return annotation

        extra_pmids_added: Optional[List[str]] = None
        if extra_records:
            retrieved = {record.pmid for record in records}
            extra_pmids_added = [r.pmid for r in extra_records if r.pmid not in retrieved]
            records = merge_extra_records(records, extra_records)

        # Composite pre-ranking: sort the deduplicated retrieval pool so the
        # citation selection pass sees the strongest candidates first, and so
        # its algorithmic fallback (on LLM failure) is top-N by this heuristic
        # rather than recency alone.
        ranked_records, retrieval_scores = rank_literature_for_synthesis(
            records, gene, fusions, settings.max_papers_for_synthesis,
        )

        # Citation selection pass: filter broad retrieval corpus down to the
        # most directly relevant papers before synthesis to improve precision
        # without shrinking the recall pool. OpenEvidence is deliberately NOT
        # part of this critical path — it runs as an independent, non-blocking
        # sidecar (see GET /v1/genes/{gene}/openevidence in main.py) so core
        # gene annotation never waits on its 130-185s call latency.
        selected_records = await _timed(
            "paper_selection",
            timings,
            select_papers_for_synthesis(
                gene,
                ranked_records,
                settings.max_papers_for_synthesis,
                gene_identity=gene_identity,
                local_mode=local_mode,
                local_backend=local_backend,
            ),
        )

        pmid_evidence = await _fetch_pmid_evidence(
            run_store, [record.pmid for record in selected_records]
        )

        # Populate the pmid_evidence cache for next time — fired here (not
        # awaited) so distillation runs concurrently with synthesis below and
        # never adds latency to this annotation. Only for papers this call
        # didn't already find cached; a distillation is a one-time cost per
        # PMID that every future gene/fusion retrieving it then skips.
        # Skipped in local_mode (dev/benchmark runs) to avoid spamming the
        # shared cache with dev-only LLM output.
        if run_store is not None and not local_mode and settings.pmid_distillation_enabled:
            uncached_records = [
                record for record in selected_records if record.pmid not in pmid_evidence
            ]
            if uncached_records:
                _track_pmid_distillation_task(
                    distill_and_save_pmid_evidence(run_store, uncached_records)
                )

        try:
            synthesis = await _timed(
                "synthesis",
                timings,
                synthesize_gene_annotation(
                    gene=gene,
                    fusions=fusions,
                    in_oncokb=oncokb_membership,
                    cancer_type_prevalence=prevalence,
                    records=selected_records,
                    retrieval_tier=retrieval_tier,
                    gene_identity=gene_identity,
                    local_mode=local_mode,
                    local_backend=local_backend,
                    mode=mode,
                    pmid_evidence=pmid_evidence,
                ),
            )
        except Exception as e:
            logger.error("Synthesis failed for gene %s: %s", gene, e)
            annotation = GeneAnnotation(
                gene=gene,
                fusions=list(dict.fromkeys(fusions)),
                in_oncokb=oncokb_membership,
                retrieval_count=len(records),
                insufficient_evidence=True,
                evidence_support_score=0.0,
                evidence_support_explanation=(
                    "Evidence support score 0.00: synthesis failed, so no "
                    "literature-grounded annotation was generated."
                ),
                cache_status="bypassed",
                cache_reason="synthesis_error",
                error=f"Synthesis error: {e}",
            )
            annotation.extra_pmids_added = extra_pmids_added
            timings["total"] = _elapsed_ms(total_start)
            annotation.timings_ms = timings
            _record_annotation_duration(annotation, gene, fusions, metric_tags)
            return annotation

        annotation = build_gene_annotation(
            gene=gene,
            fusions=fusions,
            in_oncokb=oncokb_membership,
            cancer_type_prevalence=prevalence,
            records=records,       # full count for retrieval_count field
            synthesis_result=synthesis,
            retrieval_tier=retrieval_tier,
            mode=mode,
            retrieval_ranking=retrieval_scores,
            tumor_type=tumor_type,
        )
        annotation.extra_pmids_added = extra_pmids_added
        timings["total"] = _elapsed_ms(total_start)
        annotation.timings_ms = timings
        _record_annotation_duration(annotation, gene, fusions, metric_tags)
        return annotation


def merge_extra_records(
    records: List[LiteratureRecord], extra: List[LiteratureRecord]
) -> List[LiteratureRecord]:
    """``records`` plus the ``extra`` papers it lacks; a paper in both keeps its
    retrieved copy, also tagged with the extra papers' query tier."""
    extra_by_pmid = {record.pmid: record for record in extra}
    merged = []
    for record in records:
        added = extra_by_pmid.pop(record.pmid, None)
        if added is not None:
            tiers = list(dict.fromkeys([*record.matched_query_tiers, *added.matched_query_tiers]))
            record = record.model_copy(update={"matched_query_tiers": tiers})
        merged.append(record)
    return merged + list(extra_by_pmid.values())


async def _oncotagger_evidence_records(
    assessment: "GeneAssessment",
) -> Tuple[List[LiteratureRecord], "ExternalEvidence"]:
    """(papers, record) for an EVIDENCE-tier record: its decision-supporting PMIDs
    fetched like assessment mode does (fail_closed efetch; retracted / unknown / abstract-less PMIDs dropped),
    up to ASSESSMENT_MODE_MAX_PAPERS. A fetch failure is reported in the record, not
    raised: the gene then gets the plain normal pipeline. The record's
    papers_in_pool is set by the caller, once the gene is annotated."""
    from src.models.external_assessment import ExternalEvidence
    from src.pipeline import assessment_mode
    from src.pipeline.oncotagger_policy import EVIDENCE_QUERY_TIER

    evidence = ExternalEvidence(producer=assessment.provenance.producer)
    pmids = assessment.supporting_pmids()
    if not pmids:
        return [], evidence
    max_papers = settings.assessment_mode_max_papers
    try:
        fetched, evidence.tried_pmids, evidence.dropped_pmids, _unused = (
            await assessment_mode.fetch_assessment_records(pmids, max_papers)
        )
    except Exception as exc:  # NCBI outage / malformed response
        logger.warning(
            "OncoTagger evidence for %s could not be fetched: %s", assessment.gene.symbol, exc
        )
        evidence.tried_pmids = pmids[: assessment_mode.fetch_window(max_papers)]
        evidence.error = type(exc).__name__
        return [], evidence
    evidence.papers = assessment_mode.external_papers(fetched)
    return [
        record.model_copy(update={"matched_query_tiers": [EVIDENCE_QUERY_TIER]})
        for record in fetched
    ], evidence


def _oncotagger_evidence_flag(
    assessment: "GeneAssessment", fetched: List[LiteratureRecord], error: Optional[str],
    citations: List[str], added: Optional[List[str]],
) -> QualityFlag:
    """``added``: GeneAnnotation.extra_pmids_added of the annotation the flag is for."""
    from src.pipeline import oncotagger_policy as policy

    return QualityFlag(
        code=policy.EVIDENCE_FLAG_CODE,
        label="OncoTagger evidence context",
        severity="info",
        detail=policy.evidence_detail(
            policy.evidence_source(assessment.provenance.run_id),
            listed=len(assessment.supporting_pmids()),
            fetched=len(fetched),
            added=None if added is None else len(added),
            cited=len(set(added or ()) & set(citations)),
            error=error,
        ),
    )


async def _annotate_gene_from_assessment(
    gene: str,
    fusions: List[str],
    resolved_gene: ResolvedGene,
    assessment: "GeneAssessment",
    tumor_type: Optional[str] = None,
    local_mode: bool = False,
    local_backend: Optional[str] = None,
    mode: AnnotationMode = "full",
    oncokb_lookup: Optional[OncoKBGeneLookup] = None,
) -> GeneAnnotation:
    """Assessment mode for one gene: the external verdict plus an ACGC-written rationale."""
    from src.pipeline import assessment_mode

    total_start = perf_counter()
    metric_tags = [
        f"mode:{mode}",
        f"local_backend:{local_backend or 'sdk'}",
        f"tumor_type_present:{bool(tumor_type)}",
        "assessment_mode:True",
    ]
    with trace(
        "acgc.gene.annotate_from_assessment",
        resource="annotate_gene_from_assessment",
        tags={"acgc.gene": gene, "acgc.assessment_id": assessment.assessment_id},
    ):
        timings: Dict[str, float] = {}
        prevalence = get_msk_genie_prevalence(gene)
        in_oncokb = await _timed("oncokb", timings, check_oncokb_membership(gene, lookup=oncokb_lookup))
        annotation = await assessment_mode.annotate_gene_from_assessment(
            gene=gene,
            fusions=fusions,
            assessment=assessment,
            in_oncokb=in_oncokb,
            cancer_type_prevalence=prevalence,
            gene_identity=_format_gene_identity(resolved_gene),
            tumor_type=tumor_type,
            local_mode=local_mode,
            local_backend=local_backend,
            mode=mode,
        )
        annotation.timings_ms = {**timings, **annotation.timings_ms, "total": _elapsed_ms(total_start)}
        _record_annotation_duration(annotation, gene, fusions, metric_tags)
        return annotation


def _is_evidence_tier(index: Optional["AssessmentIndex"], assessment: "GeneAssessment") -> bool:
    from src.pipeline.oncotagger_policy import EVIDENCE

    return index is not None and index.tier(assessment) == EVIDENCE


def _lookup_assessment(
    index: Optional["AssessmentIndex"], resolved_gene: ResolvedGene
) -> Optional["GeneAssessment"]:
    """Assessment for this gene, or None. Used in both annotation modes."""
    if index is None:
        return None
    return index.lookup(resolved_gene)


def _normalize_fusion_inputs(
    fusions: Union[List[str], List[FusionInput]],
) -> tuple[List[str], List[tuple[str, str]]]:
    """
    Accept either plain strings or FusionInput objects.
    Returns (input_strings, ordered input/tumor-type pairs).
    """
    return split_input_tumor_types(fusions)


async def run_pipeline(
    fusions: Union[List[str], List[FusionInput]],
    local_mode: bool = False,
    local_backend: Optional[str] = None,
    run_store: Any = None,
    force_refresh: bool = False,
    skip_literature_for_oncokb: bool = False,
    mode: AnnotationMode = "full",
    on_annotation: Optional[AnnotationProgressCallback] = None,
    on_total_known: Optional[AnnotationTotalCallback] = None,
    strict_gene_lookup: bool = False,
) -> AnnotationResult:
    """
    Main entry point: accepts a list of gene/fusion strings (or FusionInput objects) and returns
    a structured AnnotationResult with one GeneAnnotation per gene.
    """
    run_id = str(uuid.uuid4())
    started_at = datetime.now(timezone.utc)
    timestamp = started_at.isoformat()
    total_start = perf_counter()
    timings: Dict[str, float] = {}
    local_backend = resolve_local_backend(local_mode=local_mode, local_backend=local_backend)
    local_mode = local_backend is not None

    input_strings, tumor_contexts = _normalize_fusion_inputs(fusions)
    metric_tags = [
        f"mode:{mode}",
        f"local_backend:{local_backend or 'sdk'}",
        f"skip_literature_for_oncokb:{skip_literature_for_oncokb}",
    ]
    increment("pipeline.runs", tags=metric_tags)
    increment("inputs.submitted", value=len(input_strings), tags=metric_tags)
    logger.info("Pipeline run %s started — %d inputs", run_id, len(input_strings))

    normalization_start = perf_counter()
    with trace(
        "acgc.pipeline.normalize",
        resource="normalize_fusions",
        tags={
            "acgc.run_id": run_id,
            "acgc.inputs.count": len(input_strings),
            "acgc.mode": mode,
            "acgc.local_backend": local_backend or "sdk",
            "acgc.force_refresh": force_refresh,
            "acgc.skip_literature_for_oncokb": skip_literature_for_oncokb,
        },
    ) as span:
        if strict_gene_lookup:
            gene_map = await normalize_fusions(input_strings, strict_gene_lookup=True)
        else:
            gene_map = await normalize_fusions(input_strings)
        span.set_tag("acgc.genes.count", len(gene_map))
    timings["normalization"] = _elapsed_ms(normalization_start)
    increment("genes.queried", value=len(gene_map), tags=metric_tags)
    logger.info("Resolved %d unique genes from %d inputs", len(gene_map), len(input_strings))
    await _maybe_call_total(on_total_known, len(gene_map))

    # gene_map lists canonical input strings (Ensembl IDs replaced by symbols);
    # tumor contexts are matched against the inputs as submitted.
    input_readings = getattr(gene_map, "inputs", {})
    resolved_inputs_by_canonical: Dict[str, List[ResolvedInput]] = {}
    for reading in input_readings.values():
        if reading.canonical != reading.submitted or reading.warnings:
            resolved_inputs_by_canonical.setdefault(reading.canonical, []).append(
                ResolvedInput(
                    input=reading.submitted,
                    resolved=reading.canonical,
                    five_transcript=reading.five_transcript,
                    three_transcript=reading.three_transcript,
                    warnings=reading.warnings,
                )
            )

    # Preserve normalized input precedence, keeping the first non-null context
    # for repeated input strings, and disclose conflicting contexts.
    gene_tumor_type, warnings = gene_tumor_types(gene_map, tumor_contexts)
    # Shared with the tumor-type notes above: append, never replace.
    warnings.extend(await unparsed_fusion_warnings(input_strings, gene_map))
    for reading in input_readings.values():
        warnings.extend(reading.warnings)
        warnings.extend(reading.errors)
    # Assessment mode (default off): nothing is imported or read unless enabled.
    assessment_index = None
    if settings.assessment_mode_enabled:
        from src.pipeline.assessments import load_assessment_index_for_run_async

        assessment_index, assessment_warning = await load_assessment_index_for_run_async(
            [resolved_gene for resolved_gene, _inputs in gene_map.values()]
        )
        if assessment_warning:
            warnings.append(assessment_warning)

    # Annotate genes with bounded fan-out. PubMed, Redis, and LLM paths still
    # enforce their own lower-level limits/caches.
    annotations: List[GeneAnnotation] = []
    annotation_start = perf_counter()
    gene_semaphore = asyncio.Semaphore(max(1, settings.annotation_gene_concurrency))
    oncokb_lookup = OncoKBGeneLookup()
    oncokb_precheck_lock = asyncio.Lock()
    oncokb_precheck_failed = False

    async def oncokb_precheck(gene: str) -> Optional[bool]:
        """OncoKB membership before an evidence-cache lookup; None if it is unknown.

        Never raises. After one failure the run's other genes are unknown too, instead of
        each waiting for the same timeout; _annotate_gene still does its own lookup.
        """
        nonlocal oncokb_precheck_failed
        async with oncokb_precheck_lock:
            if oncokb_precheck_failed:
                return None
            try:
                return await check_oncokb_membership(gene, lookup=oncokb_lookup)
            except Exception as exc:
                oncokb_precheck_failed = True
                # The type only: a transport error's text can quote the request's headers.
                logger.warning(
                    "OncoKB membership check failed before the evidence cache lookup of %s (%s); "
                    "membership is unknown",
                    gene, type(exc).__name__,
                )
                return None

    async def annotate_one(
        canonical: str,
        resolved_gene: ResolvedGene,
        gene_inputs: List[str],
    ) -> GeneAnnotation:
        gene_start = perf_counter()
        associated_fusions = [value for value in gene_inputs if is_fusion_input(value)]
        tumor_type = gene_tumor_type.get(canonical)
        annotation = None
        assessment = _lookup_assessment(assessment_index, resolved_gene)
        evidence_assessment = None
        oncokb_changed = False
        if assessment is not None and _is_evidence_tier(assessment_index, assessment):
            # OncoTagger EVIDENCE tier: the normal pipeline decides; the record
            # only contributes papers. Cached apart from the normal gene cache
            # (that cache must not depend on assessment mode).
            evidence_assessment, assessment = assessment, None
        if evidence_assessment is not None:
            use_cache = not (
                force_refresh or local_mode or run_store is None or not settings.gene_cache_enabled
            )
            in_oncokb = await oncokb_precheck(canonical) if use_cache and skip_literature_for_oncokb else None
            # True: the request wants the OncoKB shortcut for this gene, not a full annotation.
            if use_cache and in_oncokb is not True:
                from src.pipeline import oncotagger_evidence_cache

                annotation = await oncotagger_evidence_cache.reuse_annotation(
                    gene=canonical,
                    fusions=associated_fusions,
                    gene_identity=_format_gene_identity(resolved_gene),
                    assessment=evidence_assessment,
                    tumor_type=tumor_type,
                    now=started_at,
                    run_store=run_store,
                    mode=mode,
                    reuse_if_fresh=_reuse_if_fresh,
                )
                if annotation is not None and in_oncokb is False and annotation.in_oncokb is True:
                    annotation, oncokb_changed = None, True
        elif assessment is not None:
            if not (force_refresh or local_mode or run_store is None or not settings.gene_cache_enabled):
                from src.pipeline import assessment_mode

                annotation = await assessment_mode.reuse_cached_assessment_annotation(
                    gene=canonical,
                    fusions=associated_fusions,
                    assessment=assessment,
                    tumor_type=tumor_type,
                    now=started_at,
                    run_store=run_store,
                    find_retracted=find_retracted_annotation_pmids,
                    mode=mode,
                )
        elif not (strict_gene_lookup and resolved_gene.unresolvable):
            annotation = await _maybe_reuse_cached_annotation(
                gene=canonical,
                fusions=associated_fusions,
                tumor_type=tumor_type,
                now=started_at,
                run_store=run_store,
                force_refresh=force_refresh,
                local_mode=local_mode,
            )
        # Time spent waiting for a gene_semaphore slot (i.e. for other genes in
        # this batch) is reported separately as gene.queue_wait_ms and excluded
        # from gene.total_duration_ms, so the latter measures only this gene's
        # own work: cache lookup + annotation + persistence.
        queue_wait_ms: Optional[float] = None
        if annotation is None:
            wait_start = perf_counter()
            async with gene_semaphore:
                queue_wait_ms = _elapsed_ms(wait_start)
                if assessment is not None:
                    annotation = await _annotate_gene_from_assessment(
                        gene=canonical,
                        fusions=associated_fusions,
                        resolved_gene=resolved_gene,
                        assessment=assessment,
                        tumor_type=tumor_type,
                        local_mode=local_mode,
                        local_backend=local_backend,
                        mode=mode,
                        oncokb_lookup=oncokb_lookup,
                    )
                else:
                    extra_records, evidence = None, None
                    if evidence_assessment is not None:
                        extra_records, evidence = await _oncotagger_evidence_records(
                            evidence_assessment
                        )
                    annotation = await _annotate_gene(
                        gene=canonical,
                        fusions=associated_fusions,
                        resolved_gene=resolved_gene,
                        unresolvable=resolved_gene.unresolvable,
                        tumor_type=tumor_type,
                        local_mode=local_mode,
                        local_backend=local_backend,
                        mode=mode,
                        oncokb_lookup=oncokb_lookup,
                        skip_literature_for_oncokb=skip_literature_for_oncokb,
                        run_store=run_store,
                        **({"extra_records": extra_records} if extra_records else {}),
                    )
                    if evidence_assessment is not None:
                        from src.pipeline import oncotagger_evidence_cache

                        evidence.papers_in_pool = annotation.extra_pmids_added is not None
                        annotation.external_evidence = evidence.model_dump()
                        annotation.quality_flags = [
                            *annotation.quality_flags,
                            _oncotagger_evidence_flag(
                                evidence_assessment, extra_records or [], evidence.error,
                                annotation.citations, annotation.extra_pmids_added,
                            ),
                        ]
                        if annotation.cache_status != "bypassed":
                            blocker = oncotagger_evidence_cache.incomplete_reason(annotation)
                            if blocker is not None:
                                annotation.cache_status, annotation.cache_reason = "bypassed", blocker
            if force_refresh and annotation.cache_status == "refreshed":
                annotation.cache_reason = "force_refresh"
            elif oncokb_changed and annotation.cache_status == "refreshed":
                annotation.cache_reason = "oncokb_membership_changed"
            elif annotation.cache_status == "refreshed":
                annotation.cache_reason = annotation.cache_reason or "cache_miss_or_stale"

            if (
                run_store is not None
                and settings.gene_cache_enabled
                and not local_mode
                and annotation.error is None
                and annotation.cache_status != "bypassed"
            ):
                annotation.cached_at = timestamp
                if assessment is not None:
                    from src.pipeline import assessment_mode

                    # Separate table/key: never collides with normal-mode rows.
                    await assessment_mode.save_assessment_annotation(
                        run_store, annotation, assessment, tumor_type, started_at, mode=mode
                    )
                elif evidence_assessment is not None:
                    from src.pipeline import oncotagger_evidence_cache

                    annotation.last_pubmed_checked_at = timestamp
                    await oncotagger_evidence_cache.save_annotation(
                        run_store,
                        annotation,
                        fusions=associated_fusions,
                        gene_identity=_format_gene_identity(resolved_gene),
                        assessment=evidence_assessment,
                        tumor_type=tumor_type,
                        updated_at=started_at,
                        mode=mode,
                    )
                else:
                    annotation.last_pubmed_checked_at = timestamp
                    try:
                        await run_store.save_gene_annotation(
                            annotation,
                            started_at,
                            tumor_type=tumor_type,
                        )
                    except Exception:
                        logger.exception("Failed to persist cached gene annotation for %s", canonical)

        gene_tags = metric_tags + [
            f"cache_status:{annotation.cache_status or 'unknown'}",
            f"is_fusion:{bool(associated_fusions)}",
            gene_latency_tag(canonical),
        ]
        distribution(
            "gene.total_duration_ms",
            _elapsed_ms(gene_start) - (queue_wait_ms or 0.0),
            tags=gene_tags,
        )
        if queue_wait_ms is not None:
            distribution("gene.queue_wait_ms", queue_wait_ms, tags=gene_tags)
        annotation.analysis_tumor_type = tumor_type
        annotation.symbol_lookup_failed = resolved_gene.lookup_failed
        # Per run, never from a cached annotation: which submitted inputs became this gene.
        annotation.resolved_inputs = [
            resolution
            for value in dict.fromkeys(gene_inputs)
            for resolution in resolved_inputs_by_canonical.get(value, [])
        ]
        return annotation

    tasks = [
        asyncio.create_task(annotate_one(canonical, resolved_gene, gene_inputs))
        for canonical, (resolved_gene, gene_inputs) in gene_map.items()
    ]
    for task in asyncio.as_completed(tasks):
        annotation = await task
        annotations.append(annotation)
        await _maybe_call_progress(on_annotation, annotation)
        gene_tags = metric_tags + [
            f"cache_status:{annotation.cache_status or 'unknown'}",
            f"is_fusion:{bool(annotation.fusions)}",
        ]
        increment("genes.annotated", tags=gene_tags)
        if annotation.error:
            increment("genes.errors", tags=gene_tags)
        logger.info(
            "Annotated %s — cancer_associated=%s, citations=%d, evidence_support_score=%.2f, total_ms=%.2f",
            annotation.gene,
            annotation.cancer_associated,
            len(annotation.citations),
            annotation.evidence_support_score,
            annotation.timings_ms.get("total", 0.0),
        )
    timings["annotation"] = _elapsed_ms(annotation_start)

    annotations.sort(key=lambda a: a.gene)
    # Progress callbacks and gene_annotations only ever see pipeline output;
    # curator overrides are overlaid once here, in one batched lookup (callers
    # that store results keep the pipeline originals, see curation.py).
    annotation_tumor_types = {a.gene: a.analysis_tumor_type for a in annotations}
    annotations = await apply_current_gene_overrides(annotations, run_store)
    timings["total"] = _elapsed_ms(total_start)
    distribution("pipeline.duration_ms", timings["total"], tags=metric_tags)

    return AnnotationResult(
        run_id=run_id,
        timestamp=timestamp,
        fusions_processed=len(input_strings),
        genes_annotated=len(annotations),
        annotations=annotations,
        warnings=warnings,
        timings_ms=timings,
        annotation_tumor_types=annotation_tumor_types,
        curation_unavailable=has_curation_unavailable(annotations),
    )


# Public helpers shared by draft re-evaluation; private names remain compatible.
format_gene_identity = _format_gene_identity
