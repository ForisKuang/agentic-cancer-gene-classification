"""Cache of EVIDENCE-tier annotations: ACGC's own verdict, reached with OncoTagger's papers.

Imported lazily, only for a gene in that tier (orchestrator.run_pipeline).

Storage: rows of ``assessment_gene_annotations`` (run_store.py), never of the normal
``gene_annotations`` cache, which must not depend on assessment mode. A row's
``assessment_id`` is ``evidence/<content>/<fusions>``. No assessment can have that ID (the
format forbids "/"), so these rows and those of reused verdicts never meet.

Key: every input that changes the result (:func:`cache_key`). What OncoTagger
contributes is identified by its content, never by the export: the assessment_id,
export date and central_score (a percentile within one export) change daily for
an unchanged gene. A gene that leaves the tier, or loses its record, is never
looked up here. The run's fusions are in the key too: they reach the searches, the
ranking and the prompts, so the text of one fusion's run must not answer another's.

Freshness is the normal cache's (orchestrator._reuse_if_fresh): age windows, the
probe for new papers and the retraction check, which covers OncoTagger's papers.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from time import perf_counter
from typing import Any, Awaitable, Callable, Dict, List, Optional

from src.config import settings
from src.models.gene_assessment import GeneAssessment
from src.models.schema import AnnotationMode, GeneAnnotation
from src.pipeline import literature, llm_client, pmid_distillation, selection, synthesis
from src.pipeline.assessment_mode import normalize_tumor_type
from src.pipeline.oncotagger_policy import EVIDENCE_FLAG_CODE, evidence_source, headline

logger = logging.getLogger(__name__)

# Bump when code changes the result without changing a prompt, tool, model or setting
# hashed below (user prompt layout, ranking, citation checks, the evidence record).
EVIDENCE_CACHE_VERSION = "evidence-v1"
# Fusion part of the key for a gene submitted on its own; not a possible digest.
NO_FUSIONS = "gene-only"
# cache_reason of a result that is not stored because OncoTagger's papers were not all obtained.
PAPERS_INCOMPLETE_REASON = "oncotagger_papers_incomplete"
# ... or because the synthesis model answered without any text.
SYNTHESIS_EMPTY_REASON = "synthesis_empty"

_SETTINGS = (
    "assessment_mode_max_papers",
    "gene_cache_medium_support_threshold",  # the low_evidence_score flag
    "max_citations_per_annotation",
    "max_papers_for_synthesis",
    "min_papers_for_strong_association",
    "pmid_distillation_enabled",
    "pubmed_max_partner_queries",
    "pubmed_max_results",
    "pubmed_staged_retrieval",
    "selection_llm_threshold",
    "synthesis_model_escalation",
)
_SETTING_PREFIXES = ("citation_score_", "context_score_", "core_synthesis_", "synthesis_escalation_")


def _digest(value: Any, length: int) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:length]


def content_digest(assessment: GeneAssessment, gene_identity: Optional[str]) -> str:
    """Identity of what is said about the gene: what the record contributes, whatever
    export it came in, and the HGNC identity text ACGC's prompts give."""
    return _digest(
        {
            "producer": assessment.provenance.producer,
            "hgnc_id": assessment.gene.hgnc_id,
            "class": headline(assessment),
            # In order: it decides which papers are fetched under the cap.
            "pmids": assessment.supporting_pmids(),
            "gene_identity": gene_identity,
        },
        64,
    )


def fusion_digest(fusions: List[str]) -> str:
    """Identity of the fusion context, exactly as the pipeline gets it.

    Order and spelling count: prompts list the strings as they are, and the cap on
    partner searches keeps the first partners.
    """
    return _digest(fusions, 32) if fusions else NO_FUSIONS


def _model(model: str, purpose: str) -> str:
    try:
        return llm_client.resolve_sdk_model(model, purpose)
    except RuntimeError:  # not usable on this transport; still part of the key
        return f"unresolved:{model}"


def _models() -> Dict[str, str]:
    return {
        "synthesis": _model(settings.synthesis_model, "synthesis"),
        "synthesis_fast": _model(settings.synthesis_fast_model, "synthesis_fast"),
        "selection": _model(settings.selection_model, "selection"),
        "retrieval": _model(settings.retrieval_model, "retrieval"),
    }


def _distillation() -> Optional[list]:
    """What writes the takeaways that replace abstracts in the synthesis prompt (None: off)."""
    if not settings.pmid_distillation_enabled:
        return None
    return [
        _model(settings.pmid_distillation_model, "pmid_distillation"),
        pmid_distillation.DISTILL_SYSTEM_PROMPT,
        pmid_distillation.DISTILL_TOOL,
    ]


def pipeline_fingerprint(mode: AnnotationMode) -> str:
    """Hash of the models, prompts, tools, limits and weights of ACGC's own pipeline."""
    core = mode == "core"
    names = [*_SETTINGS, *(n for n in type(settings).model_fields if n.startswith(_SETTING_PREFIXES))]
    return _digest(
        {
            "models": _models(),
            "synthesis": [
                synthesis.CORE_SYSTEM_PROMPT if core else synthesis.SYSTEM_PROMPT,
                synthesis.CORE_ANNOTATE_TOOL if core else synthesis.ANNOTATE_TOOL,
            ],
            "selection": [selection._SELECT_SYSTEM, selection._SELECT_TOOL],
            "retrieval": [
                literature._AGENTIC_SYSTEM, literature._SEARCH_PUBMED_TOOL, literature._DONE_TOOL,
            ],
            "distillation": _distillation(),
            "settings": {n: getattr(settings, n) for n in names if core or not n.startswith("core_")},
        },
        32,
    )


def cache_key(
    assessment: GeneAssessment,
    *,
    fusions: List[str],
    gene_identity: Optional[str],
    tumor_type: Optional[str],
    mode: AnnotationMode,
) -> Dict[str, Any]:
    """Key columns of assessment_gene_annotations, besides the gene."""
    models = _models()
    return {
        "assessment_id": f"evidence/{content_digest(assessment, gene_identity)}/{fusion_digest(fusions)}",
        # For reading the table; pipeline_fingerprint has every model in full.
        "rationale_model": f"{models['synthesis_fast']}+{models['synthesis']}"[:128],
        "prompt_version": f"{EVIDENCE_CACHE_VERSION}:{mode}:{pipeline_fingerprint(mode)}",
        "tumor_type": normalize_tumor_type(tumor_type),
        "max_papers": settings.assessment_mode_max_papers,
    }


def incomplete_reason(annotation: GeneAnnotation) -> Optional[str]:
    """Why a computed annotation must not be stored (its cache_reason), or None.

    PubMed's answer does not tell a PMID left out by mistake from one it does not
    know or has no abstract for, so any OncoTagger paper that was asked for and not
    obtained counts as a partial fetch, unless it is retracted.
    """
    evidence = annotation.external_evidence or {}
    if evidence.get("error") or any(
        paper["reason"] != "retracted" for paper in evidence.get("dropped_pmids") or []
    ):
        return PAPERS_INCOMPLETE_REASON
    if not (annotation.gene_summary or annotation.cancer_association_rationale):
        return SYNTHESIS_EMPTY_REASON
    return None


async def reuse_annotation(
    *,
    gene: str,
    fusions: List[str],
    gene_identity: Optional[str],
    assessment: GeneAssessment,
    tumor_type: Optional[str],
    now: datetime,
    run_store: Any,
    mode: AnnotationMode,
    reuse_if_fresh: Callable[..., Awaitable[Optional[GeneAnnotation]]],
) -> Optional[GeneAnnotation]:
    """The stored annotation for exactly this key if it is still fresh, else None.

    ``reuse_if_fresh``: orchestrator._reuse_if_fresh. Never raises: any failure is a miss.
    """
    start = perf_counter()
    getter = getattr(run_store, "get_assessment_annotation", None)
    if getter is None:
        return None
    try:
        key = cache_key(
            assessment, fusions=fusions, gene_identity=gene_identity, tumor_type=tumor_type, mode=mode
        )
        cached = await getter(gene, **key)
        if not cached:
            return None
        stored = GeneAnnotation(**cached["annotation"])
        if not stored.external_evidence or stored.external_assessment:
            logger.error("Cached annotation of %s under %s is not an evidence one", gene, key["assessment_id"])
            return None

        async def mark_checked(_reused: GeneAnnotation) -> None:
            # Only the check time changes: this run's fusions and flags are not stored.
            stored.last_pubmed_checked_at = now.isoformat()
            try:
                await run_store.mark_assessment_pubmed_checked(stored, cached["updated_at"], **key)
            except Exception:
                logger.exception("Could not record the PubMed check of %s", gene)

        checked = stored.last_pubmed_checked_at
        annotation = await reuse_if_fresh(
            {**cached, "last_pubmed_checked_at": datetime.fromisoformat(checked) if checked else None},
            gene=gene,
            fusions=fusions,
            tumor_type=tumor_type,
            now=now,
            mark_checked=mark_checked,
        )
    except Exception:
        logger.exception("Evidence cache lookup failed for %s", gene)
        return None
    if annotation is None:
        return None
    for flag in annotation.quality_flags:
        if flag.code == EVIDENCE_FLAG_CODE:  # names the export: this run's, not the stored one
            _, _, text = (flag.detail or "").partition(": ")
            flag.detail = f"{evidence_source(assessment.provenance.run_id)}: {text}"
    annotation.timings_ms = {"total": round((perf_counter() - start) * 1000, 2)}
    return annotation


async def save_annotation(
    run_store: Any,
    annotation: GeneAnnotation,
    *,
    fusions: List[str],
    gene_identity: Optional[str],
    assessment: GeneAssessment,
    tumor_type: Optional[str],
    updated_at: datetime,
    mode: AnnotationMode,
) -> None:
    """Store a complete annotation, without the run's fusion list (a hit fills in its own).
    A failure is logged, never raised."""
    saver = getattr(run_store, "save_assessment_annotation", None)
    if saver is None:
        return
    try:
        key = cache_key(
            assessment, fusions=fusions, gene_identity=gene_identity, tumor_type=tumor_type, mode=mode
        )
        await saver(annotation.model_copy(update={"fusions": []}), updated_at, **key)
    except Exception:
        logger.exception("Failed to persist the evidence annotation of %s", annotation.gene)
