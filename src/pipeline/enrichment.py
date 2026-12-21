"""Lazy enrichment for core annotations.

This module intentionally stays off the primary annotation path. It accepts
already-returned core annotations and expands them with full synthesis fields
such as supporting quotes, pathway/class context, prevalence, and a fuller
summary.

Assessment-mode annotations are handled so that opening a section never changes
whose verdict is shown:
- a reused external verdict (external_assessment) only gets its missing lazy
  fields, from the same papers the verdict came with. Nothing already there is
  replaced;
- an evidence-only gene (external_evidence) is ACGC's own call, so it is
  re-derived as usual, with the external papers back in the candidate pool and
  the record and its flag carried over.
Both fetch the external papers again. A paper PubMed now marks as retracted is
removed from the result; any other missing paper fails the enrichment, so the
annotation on screen stays and the curator can retry.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from time import perf_counter
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple, Union

from src.config import settings
from src.models.schema import GeneAnnotation, LiteratureRecord
from src.pipeline import literature
from src.pipeline.db_lookups import check_oncokb_membership, get_msk_genie_prevalence
from src.pipeline.literature import rank_literature_for_synthesis, retrieve_literature
from src.pipeline.llm_client import resolve_local_backend
from src.pipeline.result_sanitizer import annotation_reference_pmids, strip_retracted_pmids_from_annotation
from src.pipeline.selection import select_papers_for_synthesis
from src.pipeline.synthesis import build_gene_annotation, synthesize_gene_annotation

logger = logging.getLogger(__name__)

# Fields a core annotation leaves empty for the UI to load on demand.
_LAZY_FIELDS = (
    "supporting_quotes", "evidence_cards", "cancer_type_prevalence", "gene_class", "signaling_pathways",
)


class ExternalPapersIncomplete(RuntimeError):
    """PubMed did not return every external paper, and not because of a retraction."""


EnrichmentProgressCallback = Callable[[GeneAnnotation], Union[Awaitable[None], None]]


def _elapsed_ms(start: float) -> float:
    return round((perf_counter() - start) * 1000, 2)


async def _maybe_call_progress(
    callback: Optional[EnrichmentProgressCallback],
    annotation: GeneAnnotation,
) -> None:
    if callback is None:
        return
    result = callback(annotation)
    if inspect.isawaitable(result):
        await result


def _merge_enriched_annotation(
    original: GeneAnnotation,
    enriched: GeneAnnotation,
) -> GeneAnnotation:
    """Preserve request/cache identity while replacing lazy fields."""
    enriched.fusions = list(dict.fromkeys(original.fusions or enriched.fusions))
    enriched.cache_status = original.cache_status
    enriched.cache_reason = original.cache_reason
    enriched.cached_at = original.cached_at
    enriched.last_pubmed_checked_at = original.last_pubmed_checked_at
    return enriched


def _carry_external_evidence(
    original: GeneAnnotation, enriched: GeneAnnotation, added: Optional[List[str]], retracted: Set[str]
) -> None:
    """Keep the evidence-only record and its flag, true for the new annotation.

    ``added``: the external papers new to ACGC's own candidates (None: none were
    offered to it), as GeneAnnotation.extra_pmids_added.
    """
    from src.pipeline.oncotagger_policy import EVIDENCE_FLAG_CODE, evidence_detail

    enriched.external_evidence = {**(original.external_evidence or {}), "papers_in_pool": added is not None}
    strip_retracted_pmids_from_annotation(enriched, retracted)
    record = enriched.external_evidence
    enriched.quality_flags = enriched.quality_flags + [
        flag.model_copy(update={"detail": evidence_detail(
            (flag.detail or "").split(": ", 1)[0],
            listed=len(_record_pmids(record, "tried_pmids")),
            fetched=len(_record_pmids(record, "papers")),
            added=None if added is None else len(added),
            cited=len(set(added or ()) & set(enriched.citations)),
            error=record.get("error"),
        )})
        for flag in original.quality_flags
        if flag.code == EVIDENCE_FLAG_CODE
    ]


def _record_pmids(record: Optional[Dict[str, Any]], key: str) -> List[str]:
    """Well-formed PMIDs under ``key`` of an external record. The record comes back
    from the browser, so nothing about its shape is assumed."""
    values = (record or {}).get(key)
    pmids = [
        value.get("pmid") if isinstance(value, dict) else value
        for value in (values if isinstance(values, list) else [])
    ]
    return list(dict.fromkeys(p for p in pmids if isinstance(p, str) and re.fullmatch(r"[0-9]{1,10}", p)))


async def _fetch_papers(pmids: List[str]) -> Tuple[List[LiteratureRecord], Set[str]]:
    """The external papers again, live: (usable papers, PMIDs now retracted).

    Raises when PubMed fails or leaves out a paper: the enrichment then fails
    and the annotation on screen stays as it was. The cache is not used, so a
    retry asks PubMed again and a new retraction is seen.
    """
    if not pmids:
        return [], set()
    records = await literature._efetch(
        pmids, literature._get_ncbi_client(), filter_retracted=False, use_cache=False, fail_closed=True
    )
    missing = set(pmids) - {record.pmid for record in records}
    if missing:
        raise ExternalPapersIncomplete(
            f"PubMed returned {len(pmids) - len(missing)} of {len(pmids)} papers. "
            "Nothing was changed; please try again."
        )
    retracted = {record.pmid for record in records if literature._is_retracted_publication(record)}
    return [record for record in records if record.pmid not in retracted], retracted


async def _other_retracted(annotation: GeneAnnotation, fetched: List[str]) -> Set[str]:
    """Retracted papers among those the annotation lists besides the external ones
    just fetched: ACGC's own, or a curator's. Only confirmed ones; a failed lookup
    finds none, and a paper PubMed leaves out is not one."""
    own = annotation.model_copy(update={"external_assessment": None, "external_evidence": None})
    pmids = [
        pmid for pmid in annotation_reference_pmids(own)
        if pmid not in fetched and re.fullmatch(r"[0-9]{1,10}", pmid)
    ]
    if not pmids:
        return set()
    try:
        return await literature.find_retracted_pmids(pmids)
    except Exception:
        logger.warning("Retraction check for %s failed", annotation.gene, exc_info=True)
        return set()


def _recorded_retractions(record: Optional[Dict[str, Any]]) -> Set[str]:
    """Papers an external record already lists as dropped because they are retracted."""
    dropped = (record or {}).get("dropped_pmids")
    retracted = [
        item for item in (dropped if isinstance(dropped, list) else [])
        if isinstance(item, dict) and item.get("reason") == "retracted"
    ]
    return set(_record_pmids({"dropped": retracted}, "dropped"))


def _evidence_candidates(
    evidence: Dict[str, Any], papers: List[LiteratureRecord]
) -> List[LiteratureRecord]:
    """The external papers to offer ACGC again: only if its verdict was based on them."""
    from src.pipeline.oncotagger_policy import EVIDENCE_QUERY_TIER

    if evidence.get("papers_in_pool") is not True:
        return []
    return [
        paper.model_copy(update={"matched_query_tiers": [EVIDENCE_QUERY_TIER]})
        for paper in papers[: settings.assessment_mode_max_papers]
    ]


def restore_pipeline_version(
    annotation: GeneAnnotation, original: Optional[GeneAnnotation]
) -> GeneAnnotation:
    """A reused verdict as the pipeline wrote it, if the browser sent a curated view.

    The enrichment job stores pipeline output and every poll overlays the live
    override, so after a revert the curated (or any regenerated) text must not
    pass for the original. ``original`` is the gene's annotation in the saved
    run. Without it, or if it is another annotation, the curated view is
    returned as it is, still marked as curated.
    """
    if not annotation.external_assessment or not annotation.curated_fields or original is None:
        return annotation

    def identity(item: GeneAnnotation) -> Tuple[Any, ...]:
        record = item.external_assessment or {}
        return (item.gene, item.date_annotated, record.get("assessment_id"), record.get("rationale_status"))

    if not original.external_assessment or identity(original) != identity(annotation):
        return annotation
    result = original.model_copy(deep=True)
    for field in _LAZY_FIELDS:  # filled by an earlier enrichment
        if not getattr(result, field) and field not in annotation.curated_fields:
            setattr(result, field, getattr(annotation, field))
    return result


async def _enrich_reused_verdict(
    annotation: GeneAnnotation, *, local_mode: bool, local_backend: Optional[str]
) -> GeneAnnotation:
    """Fill the missing lazy fields of a reused external verdict; change nothing
    else, except to remove papers retracted since."""
    total_start = perf_counter()
    timings: Dict[str, float] = {}
    enriched = annotation.model_copy(deep=True)
    prevalence = annotation.cancer_type_prevalence or get_msk_genie_prevalence(annotation.gene)

    retrieval_start = perf_counter()
    external = _record_pmids(annotation.external_assessment, "fetched_pmids")
    records, retracted = await _fetch_papers(external)
    retracted |= await _other_retracted(annotation, external)
    strip_retracted_pmids_from_annotation(enriched, retracted)
    enriched.retracted_pmids = retracted | _recorded_retractions(annotation.external_assessment)
    cited = set(enriched.citations)
    records.sort(key=lambda record: record.pmid not in cited)  # stable: cited papers survive the cap
    records = records[: settings.max_papers_for_synthesis]
    timings["literature_retrieval"] = _elapsed_ms(retrieval_start)

    synthesis: Dict[str, Any] = {}
    if records:  # without a paper there is nothing to ground the fields on
        synthesis_start = perf_counter()
        synthesis = await synthesize_gene_annotation(
            gene=annotation.gene,
            fusions=annotation.fusions,
            in_oncokb=annotation.in_oncokb,
            cancer_type_prevalence=prevalence,
            records=records,
            local_mode=local_mode,
            local_backend=local_backend,
            mode="full",
        )
        timings["synthesis"] = _elapsed_ms(synthesis_start)
    rebuilt = build_gene_annotation(
        gene=annotation.gene,
        fusions=annotation.fusions,
        in_oncokb=annotation.in_oncokb,
        cancer_type_prevalence=prevalence,
        records=records,
        # Cards and quotes must be about the papers the kept rationale cites.
        synthesis_result={**synthesis, "citations": list(enriched.citations)},
        mode="full",
    )
    for field in _LAZY_FIELDS:
        if not getattr(enriched, field) and field not in annotation.curated_fields:
            setattr(enriched, field, getattr(rebuilt, field))
    timings["total"] = _elapsed_ms(total_start)
    enriched.timings_ms = timings
    return enriched


async def enrich_gene_annotation(
    annotation: GeneAnnotation,
    *,
    local_backend: Optional[str] = None,
) -> GeneAnnotation:
    """Run full lazy enrichment for a single already-returned annotation."""
    total_start = perf_counter()
    timings: Dict[str, float] = {}
    local_backend = resolve_local_backend(local_backend=local_backend)
    local_mode = local_backend is not None
    if annotation.external_assessment:
        return await _enrich_reused_verdict(
            annotation, local_mode=local_mode, local_backend=local_backend
        )

    retrieval_start = perf_counter()
    records, retrieval_tier = await retrieve_literature(
        annotation.gene,
        annotation.fusions,
        local_mode=local_mode,
        local_backend=local_backend,
    )
    added: Optional[List[str]] = None
    retracted: Set[str] = set()
    if annotation.external_evidence:
        from src.pipeline.orchestrator import merge_extra_records

        external = _record_pmids(annotation.external_evidence, "papers")
        papers, retracted = await _fetch_papers(external)
        retracted |= await _other_retracted(annotation, external)
        candidates = _evidence_candidates(annotation.external_evidence, papers)
        if candidates:
            retrieved = {record.pmid for record in records}
            added = [paper.pmid for paper in candidates if paper.pmid not in retrieved]
        records = [record for record in merge_extra_records(records, candidates) if record.pmid not in retracted]
    timings["literature_retrieval"] = _elapsed_ms(retrieval_start)

    in_oncokb = annotation.in_oncokb
    if in_oncokb is None:
        oncokb_start = perf_counter()
        in_oncokb = await check_oncokb_membership(annotation.gene)
        timings["oncokb"] = _elapsed_ms(oncokb_start)

    prevalence_start = perf_counter()
    prevalence = get_msk_genie_prevalence(annotation.gene)
    timings["prevalence"] = _elapsed_ms(prevalence_start)

    ranked_records, retrieval_scores = rank_literature_for_synthesis(
        records, annotation.gene, annotation.fusions, settings.max_papers_for_synthesis,
    )

    selection_start = perf_counter()
    selected_records = await select_papers_for_synthesis(
        annotation.gene,
        ranked_records,
        settings.max_papers_for_synthesis,
        local_mode=local_mode,
        local_backend=local_backend,
    )
    timings["paper_selection"] = _elapsed_ms(selection_start)

    synthesis_start = perf_counter()
    synthesis = await synthesize_gene_annotation(
        gene=annotation.gene,
        fusions=annotation.fusions,
        in_oncokb=in_oncokb,
        cancer_type_prevalence=prevalence,
        records=selected_records,
        retrieval_tier=retrieval_tier,
        local_mode=local_mode,
        local_backend=local_backend,
        mode="full",
    )
    timings["synthesis"] = _elapsed_ms(synthesis_start)

    enriched = build_gene_annotation(
        gene=annotation.gene,
        fusions=annotation.fusions,
        in_oncokb=in_oncokb,
        cancer_type_prevalence=prevalence,
        records=records,
        synthesis_result=synthesis,
        retrieval_tier=retrieval_tier,
        mode="full",
        retrieval_ranking=retrieval_scores,
    )
    enriched = _merge_enriched_annotation(annotation, enriched)
    if annotation.external_evidence:
        _carry_external_evidence(annotation, enriched, added, retracted)
        enriched.retracted_pmids = retracted | _recorded_retractions(annotation.external_evidence)
    timings["total"] = _elapsed_ms(total_start)
    enriched.timings_ms = timings
    return enriched


async def enrich_gene_annotations(
    annotations: List[GeneAnnotation],
    *,
    local_backend: Optional[str] = None,
    on_annotation: Optional[EnrichmentProgressCallback] = None,
) -> List[GeneAnnotation]:
    """Enrich annotations concurrently and return them sorted by gene."""
    semaphore = asyncio.Semaphore(max(1, settings.annotation_gene_concurrency))

    async def enrich_one(annotation: GeneAnnotation) -> GeneAnnotation:
        async with semaphore:
            enriched = await enrich_gene_annotation(
                annotation,
                local_backend=local_backend,
            )
        await _maybe_call_progress(on_annotation, enriched)
        return enriched

    tasks = [asyncio.create_task(enrich_one(annotation)) for annotation in annotations]
    enriched = [await task for task in asyncio.as_completed(tasks)]
    enriched.sort(key=lambda item: item.gene)
    return enriched
