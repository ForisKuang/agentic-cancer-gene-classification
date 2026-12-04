"""Assessment mode: reuse an external rule-based gene verdict, write only the rationale.

For a gene with a usable assessment (src/pipeline/assessments.py) this
replaces Tier 1/Tier 2 retrieval, ranking, LLM paper selection, ACGC's own
verdict and Opus escalation with:

1. fetch the assessment's PMIDs with the normal NCBI batch efetch + cache;
   unknown/unfetchable/retracted PMIDs are dropped and reported, never trusted;
2. hand the fetched records to the normal citation checker as the retrieved
   set (no pinned/trusted bypass);
3. one rationale/summary call (Haiku by default) over those records;
4. cancer_associated := assessment.cancer_relevant; the bucket, levels and
   provenance ride along unchanged in GeneAnnotation.external_assessment;
5. if ACGC's own reading of the abstracts does not back the verdict, set
   external_assessment.disagreement (+ a quality flag) instead of overriding.

Nothing here writes back to the producer. See docs/gene-assessment-format.md.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any, Dict, List, Optional, Tuple

import httpx

from src.config import settings
from src.models.gene_assessment import GeneAssessment
from src.models.schema import (
    ExternalAssessment,
    ExternalAssessmentDroppedPMID,
    ExternalAssessmentEvidence,
    ExternalAssessmentLevel,
    GeneAnnotation,
    LiteratureRecord,
    QualityFlag,
)
from src.pipeline import literature
from src.pipeline.llm_client import complete_with_tool
from src.pipeline.synthesis import (
    ANNOTATE_TOOL,
    _postprocess_synthesis_output,
    build_gene_annotation,
)

logger = logging.getLogger(__name__)

# Bump when the prompt or tool changes: it is part of the cache key.
ASSESSMENT_PROMPT_VERSION = "assessment-rationale-v1"

ASSESSMENT_SYSTEM_PROMPT = """\
You write the curator-facing rationale for one row of the OncoKB MSK TARGET Gene Triaging database.

The gene's cancer-relevance verdict was ALREADY assigned by an external, rule-based assessor. Its
bucket, rule and evidence levels are given below as provenance. You do not re-decide the verdict.

You will receive the abstracts the assessor's decisions rest on (each with its PMID). Call the
`annotate_gene` tool with:
- `cancer_association_rationale`: why the supplied abstracts do or do not support the external
  verdict — evidence types (structural-variant, expression, mutation, methylation, copy-number,
  functional, clinical) and cancer types.
- `gene_summary`: 2-5 sentences grounded only in the supplied abstracts, citing PMIDs inline as
  (PMID XXXXXXXX).
- `citations`: the strongest supporting PMIDs, ONLY from the supplied abstracts.
- `abstracts_support_cancer_association`: your OWN reading of the supplied abstracts alone, regardless
  of the external verdict — true only if they credibly link this gene to cancer biology.
- `insufficient_evidence`: true when the supplied abstracts are too weak or sparse to back a confident
  cancer annotation.

## Hard constraints — never violate these:
- Do NOT invent, guess, or recall PMIDs from memory. Cite only PMIDs in the supplied abstracts.
- Do NOT use background knowledge or curated databases (OncoKB, COSMIC, etc.) to fill gaps. If the
  abstracts do not support the external verdict, say so plainly; never manufacture support.
- Use the HGNC identity to avoid same-symbol ambiguity; do not cite papers about a different entity
  that shares the symbol.
- Abstracts marked [PREPRINT – not peer-reviewed] are weaker support; do not rely on them alone.
- Do not assign a certainty/probability score.
End the `gene_summary` with: "(Verdict from an external rule-based assessment; ACGC wrote this summary
from the assessment's supporting abstracts.)"
"""


def _assessment_tool() -> dict:
    properties = dict(ANNOTATE_TOOL["input_schema"]["properties"])
    properties.pop("cancer_associated", None)
    properties["abstracts_support_cancer_association"] = {
        "type": "boolean",
        "description": (
            "Your own reading of the supplied abstracts alone: do they credibly link this gene to "
            "cancer biology? Independent of the external verdict."
        ),
    }
    return {
        "name": "annotate_gene",
        "description": (
            "Write the rationale and summary for an externally assessed gene, grounded in the supplied "
            "abstracts. Only cite PMIDs explicitly provided in the context."
        ),
        "input_schema": {
            "type": "object",
            "required": [
                "abstracts_support_cancer_association",
                "insufficient_evidence",
                "cancer_association_rationale",
                "gene_summary",
                "citations",
            ],
            "properties": properties,
        },
    }


ASSESSMENT_TOOL = _assessment_tool()


def rationale_model() -> str:
    return settings.assessment_mode_rationale_model


def _model_purpose(model: str) -> str:
    """Bedrock routing: reuse the synthesis model mappings (see llm_client.resolve_sdk_model)."""
    return "synthesis" if model == settings.synthesis_model else "synthesis_fast"


def assessment_cache_key(assessment: GeneAssessment, model: str) -> Dict[str, str]:
    """Cache identity: never shared with normal-mode rows (separate table, these columns)."""
    return {
        "assessment_id": assessment.assessment_id,
        "rationale_model": model,
        "prompt_version": ASSESSMENT_PROMPT_VERSION,
    }


def candidate_pmids(assessment: GeneAssessment) -> List[str]:
    """Decision-supporting PMIDs first (strongest decision first), then any other PMID considered."""
    supporting = assessment.supporting_pmids()
    seen = set(supporting)
    return supporting + [
        pmid for pmid in assessment.provenance.pmids_considered if not (pmid in seen or seen.add(pmid))
    ]


async def fetch_assessment_records(
    pmids: List[str], max_papers: int
) -> Tuple[List[LiteratureRecord], List[str], List[ExternalAssessmentDroppedPMID], List[str]]:
    """(records, tried, dropped, unused) for the first ``max_papers`` fetchable PMIDs.

    Over-fetches one window of 2 x max_papers in a single cached efetch so a
    few dropped PMIDs are replaced by the next ones in decision order.
    Raises httpx.HTTPError / literature.NCBIResponseError when NCBI fails.
    """
    window = pmids[: max_papers * 2]
    fetched = await literature._efetch(
        window, literature._get_ncbi_client(), filter_retracted=False
    )
    by_pmid = {record.pmid: record for record in fetched}
    records: List[LiteratureRecord] = []
    tried: List[str] = []
    dropped: List[ExternalAssessmentDroppedPMID] = []
    for pmid in window:
        if len(records) >= max_papers:
            break
        tried.append(pmid)
        record = by_pmid.get(pmid)
        if record is None:
            dropped.append(ExternalAssessmentDroppedPMID(pmid=pmid, reason="not_found_or_no_abstract"))
        elif literature._is_retracted_publication(record):
            dropped.append(ExternalAssessmentDroppedPMID(pmid=pmid, reason="retracted"))
        elif not record.abstract.strip():
            dropped.append(ExternalAssessmentDroppedPMID(pmid=pmid, reason="not_found_or_no_abstract"))
        else:
            records.append(record)
    tried_set = set(tried)
    unused = [pmid for pmid in pmids if pmid not in tried_set]
    return records, tried, dropped, unused


def _verdict_block(assessment: GeneAssessment) -> List[str]:
    decisions = assessment.decisions
    lines = [
        f"- Producer: {assessment.provenance.producer} (assessment {assessment.assessment_id})",
        f"- Bucket {decisions.bucket.value}: {decisions.bucket.rule}",
        f"- Cancer relevant (bucket != IV): {'yes' if decisions.cancer_relevant else 'no'}",
    ]
    if decisions.levels:
        levels = "; ".join(
            f"{level.category} {level.level} in {level.cancer_type}" for level in decisions.levels
        )
        lines.append(f"- Evidence levels ({decisions.cancer_type_vocabulary}): {levels}")
    return lines


def build_assessment_user_prompt(
    gene: str,
    assessment: GeneAssessment,
    records: List[LiteratureRecord],
    gene_identity: Optional[str],
    cancer_type_prevalence: Optional[str],
) -> str:
    lines = [
        f"## Gene: {gene}",
        "",
        "### Deterministic database facts (do not contradict or regenerate):",
        f"- HGNC identity: {gene_identity or 'not available'}",
        f"- Cancer-type prevalence (MSK/GENIE): {cancer_type_prevalence or 'not available'}",
        "",
        "### External rule-based verdict (provenance; do not re-decide):",
        *_verdict_block(assessment),
        "",
        f"### Supplied abstracts behind the verdict ({len(records)} papers):",
    ]
    for record in records:
        journal_tag = f" [{record.journal}]" if record.journal else ""
        impact_tag = " ★" if record.journal in literature._HIGH_IMPACT_JOURNALS else ""
        if literature.is_preprint_publication(record.publication_types):
            impact_tag += f" {literature.PREPRINT_MARKER}"
        lines += [
            "---",
            f"PMID: {record.pmid}{journal_tag}{impact_tag}",
            f"Title: {record.title}",
            f"Abstract: {record.abstract}",
        ]
    return "\n".join(lines)


def disagreement_reasons(
    assessment: GeneAssessment,
    *,
    records: List[LiteratureRecord],
    citations: List[str],
    acgc_cancer_associated: Optional[bool],
    acgc_insufficient: Optional[bool],
) -> List[str]:
    """Where ACGC's own reading does not back the external verdict (empty = agreement)."""
    reasons: List[str] = []
    if assessment.decisions.cancer_relevant:
        if not records:
            reasons.append("no_supplied_pmid_could_be_fetched")
        elif not citations:
            reasons.append("no_supplied_pmid_passed_citation_check")
        if acgc_cancer_associated is False:
            reasons.append("acgc_reading_finds_no_cancer_association")
        elif acgc_insufficient:
            reasons.append("acgc_reading_finds_evidence_insufficient")
    elif acgc_cancer_associated is True and citations:
        reasons.append("acgc_reading_finds_cancer_association")
    return reasons


def _external_assessment(
    assessment: GeneAssessment,
    *,
    tried: List[str],
    records: List[LiteratureRecord],
    dropped: List[ExternalAssessmentDroppedPMID],
    unused: List[str],
    model: Optional[str],
    acgc_cancer_associated: Optional[bool],
    acgc_insufficient: Optional[bool],
    reasons: List[str],
) -> ExternalAssessment:
    provenance = assessment.provenance
    decisions = assessment.decisions
    return ExternalAssessment(
        producer=provenance.producer,
        assessment_id=assessment.assessment_id,
        schema_version=assessment.schema_version,
        run_id=provenance.run_id,
        produced_at=provenance.produced_at.isoformat(),
        code_version=provenance.code_version,
        model=provenance.model,
        config_version=provenance.config_version,
        blinding_mode=provenance.blinding_mode,
        literature_cutoff_date=provenance.literature_cutoff_date.isoformat(),
        bucket=decisions.bucket.value,
        bucket_rule=decisions.bucket.rule,
        cancer_relevant=decisions.cancer_relevant,
        actionable=decisions.actionable.value,
        actionable_rule=decisions.actionable.rule,
        cancer_type_vocabulary=decisions.cancer_type_vocabulary,
        levels=[
            ExternalAssessmentLevel(
                cancer_type=level.cancer_type,
                category=level.category,
                level=level.level,
                supporting_ids=[
                    ExternalAssessmentEvidence(type=ev.type, id=ev.id) for ev in level.supporting_ids
                ],
            )
            for level in decisions.levels
        ],
        supplied_pmids=tried,
        fetched_pmids=[record.pmid for record in records],
        dropped_pmids=dropped,
        unused_pmids=unused,
        rationale_model=model,
        rationale_prompt_version=ASSESSMENT_PROMPT_VERSION,
        acgc_cancer_associated=acgc_cancer_associated,
        acgc_insufficient_evidence=acgc_insufficient,
        disagreement=bool(reasons),
        disagreement_reasons=reasons,
    )


def _assessment_flags(
    assessment: GeneAssessment,
    dropped: List[ExternalAssessmentDroppedPMID],
    reasons: List[str],
    tumor_type: Optional[str],
) -> List[QualityFlag]:
    decisions = assessment.decisions
    flags = [
        QualityFlag(
            code="external_assessment_used",
            label="External assessment verdict",
            severity="info",
            detail=(
                f"Verdict from {assessment.provenance.producer} assessment {assessment.assessment_id} "
                f"(bucket {decisions.bucket.value}: {decisions.bucket.rule}). ACGC did not run its own "
                "retrieval or verdict; it wrote the rationale from the assessment's PMIDs."
            ),
        )
    ]
    if dropped:
        flags.append(QualityFlag(
            code="assessment_pmids_dropped",
            label="Assessment PMIDs dropped",
            severity="warning",
            detail="Not fetchable or retracted, so not used: "
            + ", ".join(f"{d.pmid} ({d.reason})" for d in dropped),
        ))
    if reasons:
        flags.append(QualityFlag(
            code="assessment_disagreement",
            label="Disagrees with external assessment",
            severity="warning",
            detail="ACGC's reading of the supplied abstracts does not back the external verdict: "
            + ", ".join(reasons) + ". Curator review needed.",
        ))
    if tumor_type:
        flags.append(QualityFlag(
            code="external_assessment_pan_cancer",
            label="Pan-cancer assessment",
            severity="info",
            detail=f"The external assessment is gene-level and was not focused on {tumor_type}.",
        ))
    return flags


def _elapsed_ms(start: float) -> float:
    return round((perf_counter() - start) * 1000, 2)


async def annotate_gene_from_assessment(
    *,
    gene: str,
    fusions: List[str],
    assessment: GeneAssessment,
    in_oncokb: Optional[bool],
    cancer_type_prevalence: Optional[str],
    gene_identity: Optional[str],
    tumor_type: Optional[str] = None,
    local_mode: bool = False,
    local_backend: Optional[str] = None,
) -> GeneAnnotation:
    """Annotate one gene from its external assessment. Never raises for NCBI/LLM failures."""
    total_start = perf_counter()
    timings: Dict[str, float] = {}
    model = rationale_model()

    def failed(message: str, reason: str) -> GeneAnnotation:
        annotation = GeneAnnotation(
            gene=gene,
            fusions=list(dict.fromkeys(fusions)),
            in_oncokb=in_oncokb,
            insufficient_evidence=True,
            evidence_support_score=0.0,
            evidence_support_explanation=(
                f"Evidence support score 0.00: {message.lower()}, so no rationale was generated."
            ),
            cache_status="bypassed",
            cache_reason=reason,
            error=f"{message}; please retry.",
        )
        timings["total"] = _elapsed_ms(total_start)
        annotation.timings_ms = timings
        return annotation

    fetch_start = perf_counter()
    try:
        records, tried, dropped, unused = await fetch_assessment_records(
            candidate_pmids(assessment), settings.assessment_mode_max_papers
        )
    except (httpx.HTTPError, literature.NCBIResponseError) as exc:
        logger.error("Assessment PMID fetch failed for %s: %s", gene, exc)
        return failed("Assessment PMID fetch failed", "assessment_pmid_fetch_failed")
    timings["assessment_pmid_fetch"] = _elapsed_ms(fetch_start)

    tool_input: Dict[str, Any] = {}
    used_model: Optional[str] = None
    if records:
        rationale_start = perf_counter()
        try:
            tool_input = await complete_with_tool(
                model=model,
                system=ASSESSMENT_SYSTEM_PROMPT,
                user=build_assessment_user_prompt(
                    gene, assessment, records, gene_identity, cancer_type_prevalence
                ),
                tool=ASSESSMENT_TOOL,
                max_tokens=2048,
                local_mode=local_mode,
                local_backend=local_backend,
                model_purpose=_model_purpose(model),
            ) or {}
        except Exception as exc:
            logger.error("Assessment rationale failed for %s: %s", gene, exc)
            return failed("Assessment rationale generation failed", "assessment_rationale_error")
        timings["assessment_rationale"] = _elapsed_ms(rationale_start)
        used_model = model
        # The normal citation checker, with the fetched records as the retrieved set.
        tool_input = _postprocess_synthesis_output(
            gene=gene, tool_input=tool_input, records=records, gene_identity=gene_identity
        )

    citations = list(tool_input.get("citations", []) or [])
    acgc_cancer_associated = (
        tool_input.get("abstracts_support_cancer_association") if records else None
    )
    if not isinstance(acgc_cancer_associated, bool):
        acgc_cancer_associated = None
    acgc_insufficient = bool(tool_input.get("insufficient_evidence")) if records else None
    reasons = disagreement_reasons(
        assessment,
        records=records,
        citations=citations,
        acgc_cancer_associated=acgc_cancer_associated,
        acgc_insufficient=acgc_insufficient,
    )

    decisions = assessment.decisions
    synthesis_result = {
        **tool_input,
        "cancer_associated": decisions.cancer_relevant,
        "citations": citations,
        "insufficient_evidence": True if not records else bool(tool_input.get("insufficient_evidence")),
    }
    if not records:
        synthesis_result["cancer_association_rationale"] = (
            f"External rule-based assessment: bucket {decisions.bucket.value} ({decisions.bucket.rule}). "
            "No supplied PMID could be fetched, so ACGC could not check this verdict against literature."
        )
        synthesis_result["gene_summary"] = None
    annotation = build_gene_annotation(
        gene=gene,
        fusions=fusions,
        in_oncokb=in_oncokb,
        cancer_type_prevalence=cancer_type_prevalence,
        records=records,
        synthesis_result=synthesis_result,
        retrieval_tier=0,
        mode="full",
        tumor_type=tumor_type,
    )
    annotation.quality_flags.extend(_assessment_flags(assessment, dropped, reasons, tumor_type))
    annotation.external_assessment = _external_assessment(
        assessment,
        tried=tried,
        records=records,
        dropped=dropped,
        unused=unused,
        model=used_model,
        acgc_cancer_associated=acgc_cancer_associated,
        acgc_insufficient=acgc_insufficient,
        reasons=reasons,
    )
    annotation.cache_reason = "computed_from_external_assessment"
    timings["total"] = _elapsed_ms(total_start)
    annotation.timings_ms = timings
    return annotation


# --- cache -------------------------------------------------------------------


async def reuse_cached_assessment_annotation(
    *,
    gene: str,
    fusions: List[str],
    assessment: GeneAssessment,
    now: datetime,
    run_store: Any,
    find_retracted,
) -> Optional[GeneAnnotation]:
    """A cached assessment-mode annotation for exactly this assessment/model/prompt, if usable.

    Assessments are immutable, so the only staleness checks are the final
    cache window and retraction of a referenced PMID. Fails open (None).
    """
    getter = getattr(run_store, "get_assessment_annotation", None)
    if getter is None:
        return None
    try:
        cached = await getter(gene, **assessment_cache_key(assessment, rationale_model()))
    except Exception:
        logger.exception("Assessment cache lookup failed for %s", gene)
        return None
    if not cached or cached.get("updated_at") is None:
        return None
    updated_at = cached["updated_at"]
    if now - updated_at > timedelta(days=max(0, settings.gene_cache_final_annotation_days)):
        return None
    annotation = GeneAnnotation(**cached["annotation"])
    try:
        if await find_retracted(annotation):
            return None
    except Exception:
        logger.exception("Retraction check failed for cached assessment annotation %s", gene)
        return None
    annotation.fusions = list(dict.fromkeys(fusions))
    annotation.cache_status = "reused"
    annotation.cache_reason = "cached_external_assessment_annotation"
    annotation.cached_at = updated_at.astimezone(timezone.utc).isoformat()
    return annotation


async def save_assessment_annotation(
    run_store: Any, annotation: GeneAnnotation, assessment: GeneAssessment, updated_at: datetime
) -> None:
    saver = getattr(run_store, "save_assessment_annotation", None)
    if saver is None:
        return
    try:
        await saver(annotation, updated_at, **assessment_cache_key(assessment, rationale_model()))
    except Exception:
        logger.exception("Failed to persist assessment-mode annotation for %s", annotation.gene)
