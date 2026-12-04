"""Class policy for OncoTagger records in assessment mode (README "OncoTagger import").

Applies only to producer "oncotagger" records read from gene_assessments
(ASSESSMENT_MODE_SOURCE=mysql); file mode and other producers are untouched.
Each record's tier comes from its exact final class (the triage.tsv headline,
``decisions.bucket.subtypes[0]``, = gene_assessments.final_class):

- REUSE: at or above ONCOTAGGER_REUSE_MIN_CLASS (default IIb). Assessment
  mode as before: ACGC adopts the verdict and writes only the rationale
  (orchestrator._annotate_gene_from_assessment).
- EVIDENCE: below the reuse floor, at or above ONCOTAGGER_EVIDENCE_MIN_CLASS
  (default IIIb) and, when ONCOTAGGER_EVIDENCE_MIN_SCORE is set, with
  central_score >= it. The record's PMIDs join ACGC's normal retrieval pool;
  ACGC ranks, selects and decides the class itself (orchestrator._annotate_gene
  with ``extra_records``).
- IGNORE: everything else (IIIc, IV, a missing/NULL score under a score
  filter, an unrecognised class). The record is dropped from the index, so the
  gene goes through the normal pipeline exactly as if no assessment existed. A
  low class is never evidence AGAINST a gene.
"""

from __future__ import annotations

from typing import Optional

from src.config import ONCOTAGGER_CLASS_ORDER
from src.models.gene_assessment import GeneAssessment

PRODUCER = "oncotagger"
REUSE = "reuse"
EVIDENCE = "evidence"
IGNORE = "ignore"
# matched_query_tiers value for papers added by the EVIDENCE tier.
EVIDENCE_QUERY_TIER = "oncotagger_evidence"


def headline(record: GeneAssessment) -> Optional[str]:
    """The exact OncoTagger class, or None if the record does not carry exactly one."""
    subtypes = record.decisions.bucket.subtypes
    if len(subtypes) == 1 and subtypes[0] in ONCOTAGGER_CLASS_ORDER:
        return subtypes[0]
    return None


def tier(
    final_class: Optional[str],
    central_score: Optional[float],
    *,
    reuse_min_class: str,
    evidence_min_class: str,
    evidence_min_score: Optional[float],
) -> str:
    """REUSE, EVIDENCE or IGNORE for one record (see the module docstring)."""
    if final_class not in ONCOTAGGER_CLASS_ORDER:
        return IGNORE
    rank = ONCOTAGGER_CLASS_ORDER.index(final_class)
    if rank <= ONCOTAGGER_CLASS_ORDER.index(reuse_min_class):
        return REUSE
    if rank > ONCOTAGGER_CLASS_ORDER.index(evidence_min_class):
        return IGNORE
    if evidence_min_score is not None and (
        central_score is None or central_score < evidence_min_score
    ):
        return IGNORE
    return EVIDENCE
