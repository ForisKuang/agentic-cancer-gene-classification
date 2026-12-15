"""Lazy enrichment for core annotations.

This module intentionally stays off the primary annotation path. It accepts
already-returned core annotations and expands them with full synthesis fields
such as supporting quotes, pathway/class context, prevalence, and a fuller
summary.

Assessment-mode annotations are handled so that opening a section never changes
whose verdict is shown:
- a reused external verdict (external_assessment) is kept as it is, with its
  rationale, summary, citations and flags. Only missing lazy fields are filled,
  from the same papers the verdict came with;
- an evidence-only gene (external_evidence) is ACGC's own call, so it is
  re-derived as usual, with the external papers back in the candidate pool and
  the record and its flag carried over.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from time import perf_counter
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from src.config import settings
from src.models.schema import GeneAnnotation, LiteratureRecord
from src.pipeline import literature
from src.pipeline.curation import (
    CURATED_RETRACTED_FLAG,
    CURATION_UNAVAILABLE_FLAG,
    CURATOR_CALL_FLAG,
    NEWER_EVIDENCE_FLAG,
)
from src.pipeline.db_lookups import check_oncokb_membership, get_msk_genie_prevalence
from src.pipeline.literature import rank_literature_for_synthesis, retrieve_literature
from src.pipeline.llm_client import resolve_local_backend
from src.pipeline.selection import select_papers_for_synthesis
from src.pipeline.synthesis import build_gene_annotation, synthesize_gene_annotation

# Fields a core annotation leaves empty for the UI to load on demand.
_LAZY_FIELDS = (
    "supporting_quotes", "evidence_cards", "cancer_type_prevalence", "gene_class", "signaling_pathways",
)
_CURATION_FLAGS = {
    CURATED_RETRACTED_FLAG, CURATION_UNAVAILABLE_FLAG, CURATOR_CALL_FLAG, NEWER_EVIDENCE_FLAG,
}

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
    if original.external_evidence:
        _carry_external_evidence(original, enriched)
    return enriched


def _carry_external_evidence(original: GeneAnnotation, enriched: GeneAnnotation) -> None:
    """Keep the evidence-only record and its flag, recounting the cited papers."""
    from src.pipeline.oncotagger_policy import EVIDENCE_FLAG_CODE, with_cited

    enriched.external_evidence = original.external_evidence
    cited = len(set(_record_pmids(original.external_evidence, "papers")) & set(enriched.citations))
    enriched.quality_flags = enriched.quality_flags + [
        flag.model_copy(update={"detail": with_cited(flag.detail, cited)})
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


async def _fetch_papers(pmids: List[str]) -> List[LiteratureRecord]:
    """The external papers again. Raises when PubMed fails: the enrichment then
    fails and the annotation on screen stays as it was."""
    if not pmids:
        return []
    return await literature._efetch(pmids, literature._get_ncbi_client(), fail_closed=True)


async def _with_external_papers(
    annotation: GeneAnnotation, records: List[LiteratureRecord]
) -> List[LiteratureRecord]:
    """``records`` plus an evidence-only gene's papers, if its verdict was based on them."""
    evidence = annotation.external_evidence
    if not evidence or evidence.get("papers_in_pool") is not True:
        return records
    from src.pipeline.oncotagger_policy import EVIDENCE_QUERY_TIER
    from src.pipeline.orchestrator import merge_extra_records

    pmids = _record_pmids(evidence, "papers")[: settings.assessment_mode_max_papers]
    return merge_extra_records(records, [
        record.model_copy(update={"matched_query_tiers": [EVIDENCE_QUERY_TIER]})
        for record in await _fetch_papers(pmids)
    ])


def _pipeline_version(annotation: GeneAnnotation, rebuilt: GeneAnnotation) -> GeneAnnotation:
    """``annotation`` without the curator override the browser may have sent with it.

    The job stores pipeline output and the live override is applied on every
    poll, so curated content must not pass for the pipeline's. The external
    record still holds the pipeline's call; other curated sections, whose
    pipeline version is not known here, come from ``rebuilt``.
    """
    result = annotation.model_copy(deep=True)
    result.quality_flags = [flag for flag in result.quality_flags if flag.code not in _CURATION_FLAGS]
    curated = set(annotation.curated_fields)
    external = annotation.external_assessment or {}
    if "cancer_associated" in curated:
        result.cancer_associated = external.get("cancer_relevant") is True
    if curated & {"cancer_associated", "citations"}:
        result.insufficient_evidence = external.get("acgc_insufficient_evidence") is not False
    for section, field in (
        ("cancer_association_rationale", "cancer_association_rationale"),
        ("citations", "citations"),
        ("evidence_cards", "evidence_cards"),
        ("supporting_quotes", "supporting_quotes"),
        ("therapeutic_precedent", "clinical_actionability"),
    ):
        if section in curated:
            setattr(result, field, getattr(rebuilt, field))
    result.curated = False
    result.curated_by = result.curated_at = result.curation_version = None
    result.curated_fields = []
    return result


async def _enrich_reused_verdict(
    annotation: GeneAnnotation, *, local_mode: bool, local_backend: Optional[str]
) -> GeneAnnotation:
    """Fill the missing lazy fields of a reused external verdict; change nothing else."""
    total_start = perf_counter()
    timings: Dict[str, float] = {}
    prevalence = annotation.cancer_type_prevalence or get_msk_genie_prevalence(annotation.gene)

    retrieval_start = perf_counter()
    fetched = _record_pmids(annotation.external_assessment, "fetched_pmids")
    cited = set(annotation.citations)
    fetched.sort(key=lambda pmid: pmid not in cited)  # stable: cited papers survive the cap
    records = await _fetch_papers(fetched[: settings.max_papers_for_synthesis])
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
    if "citations" not in annotation.curated_fields:
        # Cards and quotes must be about the papers the kept rationale cites.
        synthesis = {**synthesis, "citations": list(annotation.citations)}
    rebuilt = build_gene_annotation(
        gene=annotation.gene,
        fusions=annotation.fusions,
        in_oncokb=annotation.in_oncokb,
        cancer_type_prevalence=prevalence,
        records=records,
        synthesis_result=synthesis,
        mode="full",
    )
    enriched = _pipeline_version(annotation, rebuilt)
    for field in _LAZY_FIELDS:
        if not getattr(enriched, field):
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
    records = await _with_external_papers(annotation, records)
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
