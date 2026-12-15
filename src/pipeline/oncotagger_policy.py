"""Class policy for OncoTagger records in assessment mode (README "OncoTagger import").

Applies to producer "oncotagger" records, whether read from gene_assessments
(ASSESSMENT_MODE_SOURCE=mysql) or from an assessment file; both go through
assessments.apply_oncotagger_policy. Other producers are untouched.
Each record's tier comes from its exact final class, the triage.tsv headline:
``gene_assessments.final_class`` in MySQL, ``decisions.bucket.subtypes`` (exactly
``[headline]``, see :func:`headline`) in a file:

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

central_score is not part of the gene-assessment/1 record. In MySQL it is a
column; for a file it comes from an optional sidecar, ``<file>.scores.tsv``
(:func:`scores_path`), written by ``oncotagger_import --write-scores``. It is read
only when ONCOTAGGER_EVIDENCE_MIN_SCORE is set. A score the sidecar does not supply is
a NULL score: only that record is ignored, whichever the source.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

from src.config import ONCOTAGGER_CLASS_ORDER
from src.models.gene_assessment import GeneAssessment

PRODUCER = "oncotagger"
REUSE = "reuse"
EVIDENCE = "evidence"
IGNORE = "ignore"
# matched_query_tiers value for papers added by the EVIDENCE tier.
EVIDENCE_QUERY_TIER = "oncotagger_evidence"
# Quality flag on every EVIDENCE gene; its detail is written by evidence_detail.
EVIDENCE_FLAG_CODE = "oncotagger_evidence_context"
# evidence_outcome values. Only PAPERS_ADDED means OncoTagger influenced the gene:
# after the others it ran the plain normal pipeline.
PAPERS_ADDED = "papers_added"
NO_PAPERS_LISTED = "no_papers_listed"  # the record has no supporting PMID
NO_USABLE_PAPERS = "no_usable_papers"  # each one was retracted, unknown or without an abstract
FETCH_FAILED = "fetch_failed"
# Fetched, but ACGC finished the gene before adding them (OncoKB shortcut, failed retrieval).
PAPERS_NOT_USED = "papers_not_used"
# Header of the scores sidecar; one row per record, blank central_score = none.
SCORES_HEADER = ("assessment_id", "central_score")


_NOT_ADDED_TEXT = {
    NO_PAPERS_LISTED: "its record lists no supporting paper",
    NO_USABLE_PAPERS: (
        "none of its supporting papers could be used (not in PubMed, retracted or without an abstract)"
    ),
    FETCH_FAILED: "its papers could not be fetched",
    PAPERS_NOT_USED: "its papers were fetched but not used, because ACGC finished this gene without them",
}
_ADDED_RE = re.compile(r"(: )([1-9][0-9]*)( supporting papers fetched, )([0-9]+)(?= cited )")


def evidence_detail(
    source: str, *, listed: int, added: int, cited: int, error: Optional[str], pooled: bool = True
) -> str:
    """The evidence flag's detail text; :func:`evidence_outcome` reads it back.

    ``pooled``: False when the ``added`` papers were fetched but never joined
    ACGC's candidate papers.
    """
    if error is None and added and pooled:
        return (
            f"{source}: {added} supporting papers fetched, {cited} cited in the final annotation. "
            "ACGC ranked, selected and classified on its own; OncoTagger's class was not adopted."
        )
    if error is not None:
        outcome = FETCH_FAILED
    elif added:
        outcome = PAPERS_NOT_USED
    else:
        outcome = NO_USABLE_PAPERS if listed else NO_PAPERS_LISTED
    suffix = f" ({error})" if error is not None else ""
    return f"{source}: {_NOT_ADDED_TEXT[outcome]}{suffix}; normal pipeline only."


def evidence_outcome(detail: str) -> Tuple[str, int, int]:
    """(outcome, papers added, papers cited) from :func:`evidence_detail`'s text."""
    match = _ADDED_RE.search(detail)
    if match:
        return PAPERS_ADDED, int(match.group(2)), int(match.group(4))
    for outcome, text in _NOT_ADDED_TEXT.items():
        if text in detail:
            return outcome, 0, 0
    raise ValueError(f"not an OncoTagger evidence detail: {detail!r}")


def with_cited(detail: str, cited: int) -> str:
    """``detail`` with its cited count replaced, for an annotation whose citations changed."""
    return _ADDED_RE.sub(rf"\g<1>\g<2>\g<3>{cited}", detail)


def scores_path(assessment_file: str | Path) -> Path:
    """The central_score sidecar of an assessment file: ``<file>.scores.tsv``."""
    return Path(f"{assessment_file}.scores.tsv")


def read_scores(path: Path) -> Dict[str, Optional[float]]:
    """assessment_id -> central_score (None: no score). ValueError if malformed."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or tuple(lines[0].split("\t")) != SCORES_HEADER:
        raise ValueError(f"the header must be {', '.join(SCORES_HEADER)}")
    scores: Dict[str, Optional[float]] = {}
    for number, line in enumerate(lines[1:], start=2):
        cells = line.split("\t")
        if len(cells) != 2 or not cells[0]:
            raise ValueError(f"line {number} is not assessment_id<TAB>central_score")
        if cells[0] in scores:
            raise ValueError(f"line {number} repeats {cells[0]}")
        score = None
        if cells[1]:
            try:
                score = float(cells[1])
            except ValueError:
                score = math.nan
            if not 0 <= score <= 1:  # also false for nan
                raise ValueError(f"line {number}: {cells[1]!r} is not a score in [0, 1]")
        scores[cells[0]] = score
    return scores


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
