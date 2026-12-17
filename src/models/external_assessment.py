"""Output shape of GeneAnnotation.external_assessment (assessment mode only).

Imported only by assessment-mode code, never on the normal (flag-off) path.
GeneAnnotation stores it as a plain dict excluded from OpenAPI; its schema is
published in docs/schemas/external-assessment.schema.json.
"""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

RationaleStatus = Literal[
    "complete",             # rationale written and citation-checked
    "no_fetchable_pmids",   # PubMed returned none of the supplied PMIDs; verdict only
    "pmid_fetch_failed",    # NCBI error / malformed response: incomplete, never cached
    "rationale_failed",     # LLM call raised: incomplete, never cached
    "rationale_invalid",    # LLM returned empty or malformed output: incomplete, never cached
    # LLM listed known-unverified PMIDs in a free-text "PMIDs ..." list, also after one
    # corrective retry: incomplete, never cached
    "citation_format_violation",
]


class ExternalAssessmentEvidence(BaseModel):
    type: str
    id: str


class ExternalAssessmentLevel(BaseModel):
    cancer_type: Optional[str]  # null: a gene-wide level (not tied to a cancer type)
    category: str
    level: str
    supporting_ids: List[ExternalAssessmentEvidence] = Field(default_factory=list)


class ExternalAssessmentDroppedPMID(BaseModel):
    pmid: str
    reason: Literal["not_found_or_no_abstract", "retracted"]


class ExternalAssessment(BaseModel):
    """Provenance-tagged verdict from an external rule-based assessor.

    Carried as-is, never mapped onto ACGC's own categories: only
    cancer_relevant feeds GeneAnnotation.cancer_associated. See
    docs/gene-assessment-format.md.
    """

    source: Literal["external_assessment"] = "external_assessment"
    producer: str
    assessment_id: str
    schema_version: str
    run_id: str
    produced_at: str
    code_version: str
    model: str
    config_version: str
    blinding_mode: str
    literature_cutoff_date: str
    bucket: str
    bucket_rule: str
    cancer_relevant: bool
    actionable: Optional[bool] = None
    actionable_rule: str = ""
    cancer_type_vocabulary: str = "oncotree_level1"
    levels: List[ExternalAssessmentLevel] = Field(default_factory=list)
    supplied_pmids: List[str] = Field(
        default_factory=list, description="Assessment PMIDs ACGC tried to fetch, in decision order."
    )
    fetched_pmids: List[str] = Field(
        default_factory=list,
        description="Supplied PMIDs fetched from PubMed: the citation checker's retrieved set.",
    )
    dropped_pmids: List[ExternalAssessmentDroppedPMID] = Field(default_factory=list)
    unused_pmids: List[str] = Field(
        default_factory=list, description="Assessment PMIDs beyond ASSESSMENT_MODE_MAX_PAPERS, not read."
    )
    removed_inline_pmids: List[str] = Field(
        default_factory=list,
        description="PMIDs the rationale model wrote in prose that failed verification and were removed.",
    )
    dropped_output_fields: List[str] = Field(
        default_factory=list,
        description=(
            "Fields the rationale model returned that the request mode's tool does not offer "
            "(e.g. supporting_quotes in core mode). Dropped, never used."
        ),
    )
    rationale_status: RationaleStatus
    rationale_model: Optional[str] = Field(
        default=None, description="Model that actually served the rationale call (None: no call made)."
    )
    rationale_attempts: int = Field(
        default=0,
        description="Rationale model calls made: 0 = none, 2 = retried once after a citation-format violation.",
    )
    rationale_prompt_version: str
    rationale_prompt_fingerprint: str = Field(
        description=(
            "12-hex SHA-256 of the effective rationale config (system prompt, tool, token budget, "
            "abstract truncation); with rationale_prompt_version it forms the cache identity."
        ),
    )
    annotation_mode: Literal["full", "core"] = Field(
        default="full", description="Annotation mode of the request (core: compact prompt and output)."
    )
    acgc_cancer_associated: Optional[bool] = Field(
        default=None, description="ACGC's own reading of the fetched abstracts (None: not read)."
    )
    acgc_insufficient_evidence: Optional[bool] = None
    acgc_association_unverified: bool = Field(
        default=False,
        description=(
            "ACGC's reading found a cancer association but none of its citations passed the "
            "citation checker. Recorded separately: it never suppresses `disagreement`."
        ),
    )
    disagreement: bool = Field(
        default=False,
        description="ACGC's own reading does not back the external verdict (see disagreement_reasons).",
    )
    disagreement_reasons: List[str] = Field(default_factory=list)


def external_assessment_json_schema() -> dict:
    schema = ExternalAssessment.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    return schema
