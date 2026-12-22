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
  with ``extra_records``). Cached apart from normal results
  (src/pipeline/oncotagger_evidence_cache.py).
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
PAPERS_ADDED = "papers_added"  # at least one paper ACGC's own search had not found
PAPERS_ALREADY_RETRIEVED = "papers_already_retrieved"  # ACGC's own search had found them all
# Fetched, but ACGC finished the gene before adding them (OncoKB shortcut, failed retrieval).
PAPERS_NOT_USED = "papers_not_used"
NO_PAPERS_LISTED = "no_papers_listed"  # the record has no supporting PMID
NO_USABLE_PAPERS = "no_usable_papers"  # each one was retracted, unknown or without an abstract
FETCH_FAILED = "fetch_failed"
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
_POOLED_RE = re.compile(
    r": ([0-9]+) supporting papers added, ([0-9]+) already found by ACGC's own search; "
    r"([0-9]+) of the added papers cited "
)


def evidence_source(run_id: str) -> str:
    """How the evidence flag names a record's export (provenance.run_id starts with it)."""
    return f"OncoTagger ({run_id.split(':')[0]})"


def evidence_detail(
    source: str, *, listed: int, fetched: int, added: Optional[int], cited: int, error: Optional[str]
) -> str:
    """The evidence flag's detail text; :func:`evidence_outcome` reads it back.

    ``added``: how many of the ``fetched`` papers were new to ACGC's retrieved
    papers, or None when they never joined them. ``cited`` counts added papers only.
    """
    if error is None and fetched and added is not None:
        return (
            f"{source}: {added} supporting papers added, {fetched - added} already found by ACGC's own "
            f"search; {cited} of the added papers cited in the final annotation. "
            "ACGC ranked, selected and classified on its own; OncoTagger's class was not adopted."
        )
    if error is not None:
        outcome = FETCH_FAILED
    elif fetched:
        outcome = PAPERS_NOT_USED
    else:
        outcome = NO_USABLE_PAPERS if listed else NO_PAPERS_LISTED
    suffix = f" ({error})" if error is not None else ""
    return f"{source}: {_NOT_ADDED_TEXT[outcome]}{suffix}; normal pipeline only."


def evidence_outcome(detail: str) -> Tuple[str, int, int, int]:
    """(outcome, papers added, already retrieved, added papers cited) from
    :func:`evidence_detail`'s text."""
    match = _POOLED_RE.search(detail)
    if match:
        added, already, cited = (int(value) for value in match.groups())
        return PAPERS_ADDED if added else PAPERS_ALREADY_RETRIEVED, added, already, cited
    for outcome, text in _NOT_ADDED_TEXT.items():
        if text in detail:
            return outcome, 0, 0, 0
    raise ValueError(f"not an OncoTagger evidence detail: {detail!r}")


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
