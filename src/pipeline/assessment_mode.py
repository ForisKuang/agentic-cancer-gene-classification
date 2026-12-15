"""Assessment mode: reuse an external rule-based gene verdict, write only the rationale.

Imported lazily, only when settings.assessment_mode_enabled is on (see
orchestrator.run_pipeline); nothing here runs or is constructed on the
normal path.

For a gene with a usable assessment (src/pipeline/assessments.py) this
replaces Tier 1/Tier 2 retrieval, ranking, LLM paper selection, ACGC's own
verdict and Opus escalation with:

1. fetch the assessment's PMIDs with the shared NCBI efetch cache in fail-closed
   mode (a malformed PubMed response is an error, not "no articles");
   unknown/retracted PMIDs are dropped and reported, never trusted;
2. one rationale/summary call (Haiku by default) over the fetched records;
   its output is validated, its structured citations go through the normal
   citation checker with the fetched records as the retrieved set (no
   pinned/trusted bypass), and PMIDs written in prose that did not survive
   the checker are removed;
3. cancer_associated := assessment.cancer_relevant; the bucket, levels and
   provenance ride along unchanged in GeneAnnotation.external_assessment;
4. if ACGC's own reading of the abstracts does not back the verdict, set
   external_assessment.disagreement (+ a quality flag) instead of overriding;
5. if the fetch or rationale fails, return the verdict + provenance as an
   explicitly incomplete, uncached result.

Both annotation modes use it: a core-mode request gets the core prompt, the
core tool (no quotes/pathways/class), core paper and abstract limits and the
core output shape (no evidence cards); full mode gets the full ones. The
mode is part of the prompt version, so the two never share a cache row.

Nothing here writes back to the producer. See docs/gene-assessment-format.md.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

from src.config import settings
from src.models.external_assessment import (
    ExternalAssessment,
    ExternalAssessmentDroppedPMID,
    ExternalAssessmentEvidence,
    ExternalAssessmentLevel,
    ExternalPaper,
    RationaleStatus,
)
from src.models.gene_assessment import GeneAssessment
from src.models.schema import AnnotationMode, GeneAnnotation, LiteratureRecord, QualityFlag
from src.pipeline import literature, llm_client
from src.pipeline.oncotagger_policy import headline
from src.pipeline.synthesis import (
    ANNOTATE_TOOL,
    CORE_ANNOTATE_TOOL,
    _postprocess_synthesis_output,
    build_gene_annotation,
)

logger = logging.getLogger(__name__)

# Bump when the prompt, tool or post-processing changes: it is part of the cache key.
ASSESSMENT_PROMPT_VERSION = "assessment-rationale-v5"
ASSESSMENT_CORE_PROMPT_VERSION = "assessment-rationale-core-v5"

# The only inline citation format the rationale prompts allow (both modes). The
# scrubber below stays as a safety net for anything else the model writes.
INLINE_CITATION_RULE = (
    "Cite inline ONLY as [PMID:n] for one paper or [PMID:n, PMID:m] for several, e.g. "
    "[PMID:12345678]. Never write a PMID any other way: no \"PMID 123\", no \"PMIDs 1, 2\", "
    "no bare PMID numbers, no PubMed links."
)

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
  [PMID:n] or [PMID:n, PMID:m].
- `citations`: the strongest supporting PMIDs, ONLY from the supplied abstracts.
- `abstracts_support_cancer_association`: your OWN reading of the supplied abstracts alone, regardless
  of the external verdict — true only if they credibly link this gene to cancer biology.
- `insufficient_evidence`: true when the supplied abstracts are too weak or sparse to back a confident
  cancer annotation.

## Hard constraints — never violate these:
- Do NOT invent, guess, or recall PMIDs from memory. Cite only PMIDs in the supplied abstracts.
- {citation_rule}
- Do NOT use background knowledge or curated databases (OncoKB, COSMIC, etc.) to fill gaps. If the
  abstracts do not support the external verdict, say so plainly; never manufacture support.
- Use the HGNC identity to avoid same-symbol ambiguity; do not cite papers about a different entity
  that shares the symbol.
- Abstracts marked [PREPRINT – not peer-reviewed] are weaker support; do not rely on them alone.
- Do not assign a certainty/probability score.
End the `gene_summary` with: "(Verdict from an external rule-based assessment; ACGC wrote this summary
from the assessment's supporting abstracts.)"
""".format(citation_rule=INLINE_CITATION_RULE)

ASSESSMENT_CORE_SYSTEM_PROMPT = """\
You write the compact, latency-sensitive rationale for one row of the OncoKB MSK TARGET Gene Triaging
database.

The gene's cancer-relevance verdict was ALREADY assigned by an external, rule-based assessor (given
below as provenance). You do not re-decide it. Call the `annotate_gene` tool with:
- `cancer_association_rationale`: one concise sentence on whether the supplied abstracts support the
  external verdict, naming evidence type(s) and cancer context.
- `gene_summary`: 1-2 concise sentences grounded only in the supplied abstracts, citing PMIDs inline
  as [PMID:n] or [PMID:n, PMID:m].
- `citations`: the strongest supporting PMIDs, ONLY from the supplied abstracts.
- `abstracts_support_cancer_association`: your OWN reading of the supplied abstracts alone, regardless
  of the external verdict.
- `insufficient_evidence`: true when the supplied abstracts are too weak or sparse.

Do not produce supporting quotes, pathways, prevalence, gene class, or extended background.
Never invent PMIDs, recall them from memory, or use facts outside the supplied abstracts (no OncoKB,
COSMIC or other background knowledge). Abstracts marked [PREPRINT – not peer-reviewed] are weaker
support. Do not assign a certainty/probability score.
{citation_rule}
End the `gene_summary` with: "(Verdict from an external rule-based assessment.)"
""".format(citation_rule=INLINE_CITATION_RULE)

_REQUIRED_TEXT = ("cancer_association_rationale", "gene_summary")
_OPTIONAL_TEXT = ("cancer_type_prevalence", "gene_class", "signaling_pathways")
_PROSE_FIELDS = _REQUIRED_TEXT + _OPTIONAL_TEXT


def prompt_version(mode: AnnotationMode = "full") -> str:
    return ASSESSMENT_CORE_PROMPT_VERSION if mode == "core" else ASSESSMENT_PROMPT_VERSION


def system_prompt(mode: AnnotationMode = "full") -> str:
    return ASSESSMENT_CORE_SYSTEM_PROMPT if mode == "core" else ASSESSMENT_SYSTEM_PROMPT


def paper_cap(mode: AnnotationMode = "full") -> int:
    """Abstracts given to the rationale model: core mode also honours the core synthesis cap."""
    cap = settings.assessment_mode_max_papers
    return min(cap, settings.core_synthesis_max_papers) if mode == "core" else cap


@functools.cache
def assessment_tool(mode: AnnotationMode = "full") -> dict:
    """The rationale tool definition (built on first use, never at import)."""
    base = CORE_ANNOTATE_TOOL if mode == "core" else ANNOTATE_TOOL
    properties = dict(base["input_schema"]["properties"])
    properties.pop("cancer_associated", None)
    properties["gene_summary"] = {
        **properties["gene_summary"],
        "description": (
            ("2-5 sentence" if mode == "full" else "1-2 concise sentence")
            + " summary grounded only in the supplied abstracts. " + INLINE_CITATION_RULE
        ),
    }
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


def allowed_output_fields(mode: AnnotationMode = "full") -> frozenset:
    """Tool-input fields the selected mode's tool offers; anything else is dropped."""
    return frozenset(assessment_tool(mode)["input_schema"]["properties"])


def max_tokens(mode: AnnotationMode = "full") -> int:
    return settings.core_synthesis_max_tokens if mode == "core" else 2048


def abstract_chars(mode: AnnotationMode = "full") -> Optional[int]:
    """Abstract truncation in the rationale prompt (None: whole abstract)."""
    return settings.core_synthesis_abstract_chars if mode == "core" else None


def prompt_fingerprint(mode: AnnotationMode = "full") -> str:
    """12-hex SHA-256 of the rationale call's effective config.

    Covers the system prompt, the tool definition, the token budget and the
    abstract truncation, so it changes whenever any of them (including the
    CORE_SYNTHESIS_* settings) does.
    """
    config = {
        "system": system_prompt(mode),
        "tool": assessment_tool(mode),
        "max_tokens": max_tokens(mode),
        "abstract_chars": abstract_chars(mode),
    }
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:12]


def prompt_identity(mode: AnnotationMode = "full") -> str:
    """Cache identity of the rationale call: "<prompt version>+<prompt fingerprint>".

    Changing the prompt, tool or limits never reuses an old row. Fits the
    store's 64-character prompt_version column.
    """
    return f"{prompt_version(mode)}+{prompt_fingerprint(mode)}"


def rationale_model() -> str:
    return settings.assessment_mode_rationale_model


def _model_purpose(model: str) -> str:
    """Bedrock routing: reuse the synthesis model mappings (see llm_client.resolve_sdk_model)."""
    return "synthesis" if model == settings.synthesis_model else "synthesis_fast"


def effective_rationale_model(local_backend: Optional[str] = None) -> str:
    """The model that will actually serve the rationale call.

    SDK: the configured model after Bedrock resolution (a purpose mapping can
    replace it). Local CLI backends ignore the requested model, so the
    backend itself is what ran. Raises RuntimeError like the call would.
    """
    if local_backend:
        return f"local:{local_backend}"
    model = rationale_model()
    return llm_client.resolve_sdk_model(model, _model_purpose(model))


def normalize_tumor_type(tumor_type: Optional[str]) -> str:
    """Same normalization as the gene-annotation cache (run_store)."""
    return " ".join((tumor_type or "").strip().lower().split())


def assessment_cache_key(
    assessment: GeneAssessment, tumor_type: Optional[str], mode: AnnotationMode = "full"
) -> Optional[Dict[str, Any]]:
    """Every input that changes an assessment-mode result. None: do not cache.

    Kept in a separate table from normal-mode rows; assessment_id is compared
    exactly (binary collation) by the store. The annotation mode is carried by
    the prompt identity (each mode has its own prompt, tool, token budget and
    abstract truncation, all hashed into it) and the cap.
    """
    try:
        model = effective_rationale_model()
    except RuntimeError:
        return None
    return {
        "assessment_id": assessment.assessment_id,
        "rationale_model": model,
        "prompt_version": prompt_identity(mode),
        "tumor_type": normalize_tumor_type(tumor_type),
        "max_papers": paper_cap(mode),
    }


def candidate_pmids(assessment: GeneAssessment) -> List[str]:
    """Decision-supporting PMIDs first (strongest decision first), then any other PMID considered."""
    supporting = assessment.supporting_pmids()
    seen = set(supporting)
    return supporting + [
        pmid for pmid in assessment.provenance.pmids_considered if not (pmid in seen or seen.add(pmid))
    ]


def fetch_window(max_papers: int) -> int:
    """PMIDs requested at once, so a few dropped ones can be replaced."""
    return max_papers * 2


async def fetch_assessment_records(
    pmids: List[str], max_papers: int
) -> Tuple[List[LiteratureRecord], List[str], List[ExternalAssessmentDroppedPMID], List[str]]:
    """(records, tried, dropped, unused) for the first ``max_papers`` fetchable PMIDs.

    Over-fetches one window of 2 x max_papers in a single fail-closed, cached
    efetch so a few dropped PMIDs are replaced by the next ones in decision
    order. Raises httpx.HTTPError / literature.NCBIResponseError when NCBI
    fails or answers with a malformed response.
    """
    window = pmids[: fetch_window(max_papers)]
    fetched = await literature._efetch(
        window, literature._get_ncbi_client(), filter_retracted=False, fail_closed=True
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


def external_papers(records: List[LiteratureRecord]) -> List[ExternalPaper]:
    return [ExternalPaper(pmid=record.pmid, title=record.title) for record in records]


def _verdict_block(assessment: GeneAssessment) -> List[str]:
    decisions = assessment.decisions
    lines = [
        f"- Producer: {assessment.provenance.producer} (assessment {assessment.assessment_id})",
        f"- Bucket {decisions.bucket.value}: {decisions.bucket.rule}",
        f"- Cancer relevant (bucket != IV): {'yes' if decisions.cancer_relevant else 'no'}",
    ]
    if decisions.levels:
        levels = "; ".join(
            f"{level.category} {level.level} "
            + (f"in {level.cancer_type}" if level.cancer_type else "gene-wide (no specific cancer type)")
            for level in decisions.levels
        )
        lines.append(f"- Evidence levels ({decisions.cancer_type_vocabulary}): {levels}")
    return lines


def build_assessment_user_prompt(
    gene: str,
    assessment: GeneAssessment,
    records: List[LiteratureRecord],
    gene_identity: Optional[str],
    cancer_type_prevalence: Optional[str],
    mode: AnnotationMode = "full",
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
    if mode == "core":
        lines += [
            "",
            "Core mode: return only the one-sentence rationale, 1-2 sentence summary, citations, "
            "your own reading and the insufficient_evidence flag.",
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
            "Abstract: "
            + (record.abstract[: abstract_chars(mode)] if abstract_chars(mode) else record.abstract),
        ]
    return "\n".join(lines)


def dropped_output_fields(raw: Any, mode: AnnotationMode = "full") -> List[str]:
    """Non-empty fields in the model output that the selected mode's tool does not offer."""
    if not isinstance(raw, dict):
        return []
    allowed = allowed_output_fields(mode)
    return sorted(key for key, value in raw.items() if key not in allowed and value not in (None, "", [], {}))


def validate_tool_output(
    raw: Any, mode: AnnotationMode = "full"
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(clean tool input, None) or (None, problem). Run before the citation checker.

    Only fields the selected mode's tool offers are read: in core mode a
    stray supporting_quotes / signaling_pathways / gene_class /
    cancer_type_prevalence is dropped (see dropped_output_fields), never
    passed on. Required fields are validated the same way in both modes.
    """
    if not isinstance(raw, dict) or not raw:
        return None, "empty response"
    allowed = allowed_output_fields(mode)
    clean: Dict[str, Any] = {}
    for key in ("abstracts_support_cancer_association", "insufficient_evidence"):
        if not isinstance(raw.get(key), bool):
            return None, f"{key} is not a boolean"
        clean[key] = raw[key]
    for key in _REQUIRED_TEXT:
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            return None, f"{key} is missing or empty"
        clean[key] = value
    for key in _OPTIONAL_TEXT:
        if key not in allowed:
            continue
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            return None, f"{key} is not a string"
        if value is not None:
            clean[key] = value
    citations = raw.get("citations")
    if not isinstance(citations, list) or not all(isinstance(c, str) for c in citations):
        return None, "citations is not a list of strings"
    clean["citations"] = [c.strip() for c in citations]
    if "supporting_quotes" not in allowed:
        return clean, None
    quotes = raw.get("supporting_quotes", [])
    if quotes is None:
        quotes = []
    if not isinstance(quotes, list):
        return None, "supporting_quotes is not a list"
    clean["supporting_quotes"] = [
        q for q in quotes
        if isinstance(q, dict) and isinstance(q.get("pmid"), str) and isinstance(q.get("quote"), str)
    ]
    return clean, None


# Safety net behind the prompt's "[PMID:n]" citation format. Explicit
# citation syntax only, by deterministic rules (no length heuristics):
#
# 1. A citation GROUP is a parenthesised/bracketed span that starts with a
#    PMID label and contains nothing but PMIDs and separators, e.g.
#    "[PMID:1, PMID:2]", "(PMID 1; 2, 3)", "(PMIDs 1, 2, and 3)". Every number
#    in it is a PMID; unverified ones are removed.
# 2. A SINGULAR label in free prose ("PMID 1", "PMID:1", "PMID #1", "PMID=1",
#    "PMID-1", "PMID no. 1") covers only the next number, which is removed if
#    unverified; a further number counts only with its own label ("PMID
#    1234567 and 1000000 records" keeps 1000000).
# 3. The ID in a PubMed link; removed if unverified.
# 4. A PLURAL list in free prose ("PMIDs 1, 2, and 3 ...", every number
#    joined by separators) is NEVER edited: where a list ends is ambiguous
#    ("Across PMIDs 1 and 2, 30 patients responded"). Instead
#    citation_format_violations() reports any known-unverified PMID in it,
#    and the caller retries the model once, then gives up (incomplete).
# Separators: "," ";" "and" ", and" "or" ", or" "&" "/", optional whitespace.
# Any other number is prose ("a cohort of 90000019 patients", "in 2019").
_PMID_LABEL = r"\bPMIDs?\s*(?:[:#=\-]|no\.?|nos\.?)?\s*#?\s*"
_PMIDS_LABEL = r"\bPMIDs\s*(?:[:#=\-]|nos?\.?)?\s*#?\s*"
_PMID_SEPARATOR = r"\s*(?:,\s*(?:and|or)\b|,|;|/|&|\band\b|\bor\b)\s*"
_PMID_LIST = rf"\d{{1,10}}(?!\d)(?:{_PMID_SEPARATOR}(?:{_PMID_LABEL})?\d{{1,10}}(?!\d))*"
_PMID_GROUP = re.compile(
    rf"(?P<open>[(\[])\s*(?P<body>{_PMID_LABEL}{_PMID_LIST})\s*(?P<close>[)\]])",
    re.IGNORECASE,
)
_PMIDS_PLURAL = re.compile(rf"{_PMIDS_LABEL}{_PMID_LIST}", re.IGNORECASE)
_PMID_SINGULAR = re.compile(r"\bPMID(?!s)\s*(?:[:#=\-]|no\.?)?\s*#?\s*(\d{1,10})(?!\d)", re.IGNORECASE)
_PAIRS = {"(": ")", "[": "]"}
# PubMed links: pubmed.ncbi.nlm.nih.gov/<id> and the old www.ncbi.nlm.nih.gov/pubmed/<id>.
_PUBMED_URL = re.compile(
    r"(?:https?://)?(?:pubmed\.ncbi\.nlm\.nih\.gov/|(?:www\.)?ncbi\.nlm\.nih\.gov/pubmed/)"
    r"(\d{1,10})(?!\d)/?",
    re.IGNORECASE,
)


def scrub_inline_pmids(text: str, verified: Set[str]) -> Tuple[str, List[str]]:
    """Remove PMID citations from prose unless they survived the citation checker.

    Only explicit citation syntax is touched (see the rules above): groups
    keep their verified IDs and lose the rest; a singular labelled mention
    or PubMed link to an unverified ID is removed (a markdown link keeps its
    text). Free-prose "PMIDs ..." lists are never edited (see
    citation_format_violations). Text with nothing to remove is returned
    exactly as written.
    """
    removed: List[str] = []

    def keep_verified(ids: List[str]) -> Optional[List[str]]:
        """None: all verified (leave as written); else the verified subset."""
        keep = [i for i in ids if i in verified]
        if len(keep) == len(ids):
            return None
        removed.extend(i for i in ids if i not in verified)
        return keep

    def relabel(keep: List[str], canonical: bool = False) -> str:
        if canonical:  # keep the prompt's [PMID:n, PMID:m] style
            return ", ".join(f"PMID:{i}" for i in keep)
        return ("PMID " if len(keep) == 1 else "PMIDs ") + ", ".join(keep)

    def url(match: re.Match) -> str:
        if match.group(1) in verified:
            return match.group(0)
        removed.append(match.group(1))
        return ""

    def group(match: re.Match) -> str:
        if _PAIRS[match.group("open")] != match.group("close"):
            return match.group(0)  # "(PMID 1]" is not a group; the other rules still apply
        keep = keep_verified(re.findall(r"\d{1,10}", match.group("body")))
        if keep is None:
            return match.group(0)
        canonical = re.fullmatch(r"PMID:\d+(?:,\s*PMID:\d+)*", match.group("body").strip()) is not None
        return match.group("open") + relabel(keep, canonical) + match.group("close") if keep else ""

    def labelled(match: re.Match) -> str:
        if match.group(1) in verified:
            return match.group(0)
        removed.append(match.group(1))
        return ""

    out = _PUBMED_URL.sub(url, text)
    out = re.sub(r"\[([^\]]*)\]\(\s*\)", r"\1", out)  # [text]() left by a removed link
    out = _PMID_GROUP.sub(group, out)
    pieces, last = [], 0
    for match in _PMIDS_PLURAL.finditer(out):  # free-prose plural lists: never edited
        pieces += [_PMID_SINGULAR.sub(labelled, out[last:match.start()]), match.group(0)]
        last = match.end()
    out = "".join(pieces) + _PMID_SINGULAR.sub(labelled, out[last:])
    if removed:
        for open_, close in _PAIRS.items():
            o, c = re.escape(open_), re.escape(close)
            out = re.sub(rf"{o}\s*(?:[,;:]\s*)*{c}", "", out)
            out = re.sub(rf"{o}\s*[,;]\s*", open_, out)
            out = re.sub(rf"\s*[,;]\s*{c}", close, out)
        out = re.sub(r"[ \t]{2,}", " ", out)
        out = re.sub(r"[ \t]+([.,;:)\]])", r"\1", out).strip()
        out = re.sub(r"(^|[.!?]\s+)[,;:]\s*", r"\1", out)  # separator left at a sentence start
    return out, list(dict.fromkeys(removed))


def citation_format_violations(text: str, verified: Set[str], known_unverified: Set[str]) -> List[str]:
    """Known-unverified PMIDs inside free-prose "PMIDs ..." lists (rule 4); empty: none.

    ``known_unverified``: supplied PMIDs that were dropped, and PMIDs the model
    cited that the checker rejected. A list of only verified or unknown
    numbers is not a violation. Run on scrubbed text, where any remaining
    bracketed group holds only verified IDs.
    """
    found: List[str] = []
    for match in _PMIDS_PLURAL.finditer(text):
        found += [i for i in re.findall(r"\d{1,10}", match.group(0)) if i in known_unverified and i not in verified]
    return list(dict.fromkeys(found))


CITATION_FORMAT_CORRECTION = (
    "\n\n### Correction\nYour previous answer listed PMIDs as free text (\"PMIDs 1, 2 and 3\"), "
    "including PMIDs that could not be verified: {pmids}. Answer again. Cite inline ONLY as [PMID:n] "
    "or [PMID:n, PMID:m], and only PMIDs from the supplied abstracts."
)


def prose_problem(text: Optional[str]) -> Optional[str]:
    """Why scrubbed required prose is unusable (None: usable).

    Empty, or nothing left but punctuation, citation scaffolding or numbers.
    """
    if not isinstance(text, str) or not text.strip():
        return "empty"
    if not re.search(r"[A-Za-z]{2,}", re.sub(r"\bPMIDs?\b", "", text, flags=re.IGNORECASE)):
        return "no prose left"
    return None


def disagreement_reasons(
    assessment: GeneAssessment,
    *,
    records: List[LiteratureRecord],
    citations: List[str],
    acgc_cancer_associated: Optional[bool],
    acgc_insufficient: Optional[bool],
) -> List[str]:
    """Where ACGC's own reading does not back the external verdict (empty = agreement).

    Based on ACGC's reading alone. Whether that reading has verified citations
    behind it is recorded separately (acgc_association_unverified) and never
    hides a disagreement.
    """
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
    elif acgc_cancer_associated is True:
        reasons.append("acgc_reading_finds_cancer_association")
    return reasons


def association_unverified(acgc_cancer_associated: Optional[bool], citations: List[str]) -> bool:
    """ACGC's reading found a cancer association, but no citation of it was verified."""
    return acgc_cancer_associated is True and not citations


def _iso(value: Any) -> str:
    return value if isinstance(value, str) else value.isoformat()


def _external_assessment(
    assessment: GeneAssessment,
    *,
    status: RationaleStatus,
    tried: List[str] = (),
    records: List[LiteratureRecord] = (),
    dropped: List[ExternalAssessmentDroppedPMID] = (),
    unused: List[str] = (),
    removed_inline: List[str] = (),
    dropped_fields: List[str] = (),
    model: Optional[str] = None,
    attempts: int = 0,
    mode: AnnotationMode = "full",
    acgc_cancer_associated: Optional[bool] = None,
    acgc_insufficient: Optional[bool] = None,
    unverified: bool = False,
    reasons: List[str] = (),
) -> Dict[str, Any]:
    provenance = assessment.provenance
    decisions = assessment.decisions
    return ExternalAssessment(
        producer=provenance.producer,
        assessment_id=assessment.assessment_id,
        schema_version=assessment.schema_version,
        run_id=provenance.run_id,
        # "unknown" (an export that does not record it) passes through as is.
        produced_at=_iso(provenance.produced_at),
        code_version=provenance.code_version,
        model=provenance.model,
        config_version=provenance.config_version,
        blinding_mode=provenance.blinding_mode,
        literature_cutoff_date=_iso(provenance.literature_cutoff_date),
        bucket=decisions.bucket.value,
        bucket_rule=decisions.bucket.rule,
        headline_class=headline(assessment),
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
        supplied_pmids=list(tried),
        fetched_pmids=[record.pmid for record in records],
        papers=external_papers(records),
        dropped_pmids=list(dropped),
        unused_pmids=list(unused),
        removed_inline_pmids=list(removed_inline),
        dropped_output_fields=list(dropped_fields),
        rationale_status=status,
        rationale_model=model,
        rationale_attempts=attempts,
        rationale_prompt_version=prompt_version(mode),
        rationale_prompt_fingerprint=prompt_fingerprint(mode),
        annotation_mode=mode,
        acgc_cancer_associated=acgc_cancer_associated,
        acgc_insufficient_evidence=acgc_insufficient,
        acgc_association_unverified=unverified,
        disagreement=bool(reasons),
        disagreement_reasons=list(reasons),
    ).model_dump()


def _used_flag(assessment: GeneAssessment) -> QualityFlag:
    decisions = assessment.decisions
    return QualityFlag(
        code="external_assessment_used",
        label="External assessment verdict",
        severity="info",
        detail=(
            f"Verdict from {assessment.provenance.producer} assessment {assessment.assessment_id} "
            f"(bucket {decisions.bucket.value}: {decisions.bucket.rule}). ACGC did not run its own "
            "retrieval or verdict; it wrote the rationale from the assessment's PMIDs."
        ),
    )


def _assessment_flags(
    assessment: GeneAssessment,
    dropped: List[ExternalAssessmentDroppedPMID],
    removed_inline: List[str],
    reasons: List[str],
    tumor_type: Optional[str],
    unverified: bool = False,
) -> List[QualityFlag]:
    flags = [_used_flag(assessment)]
    if dropped:
        flags.append(QualityFlag(
            code="assessment_pmids_dropped",
            label="Assessment PMIDs dropped",
            severity="warning",
            detail="Not fetchable or retracted, so not used: "
            + ", ".join(f"{d.pmid} ({d.reason})" for d in dropped),
        ))
    if removed_inline:
        flags.append(QualityFlag(
            code="unverified_inline_pmids_removed",
            label="Unverified PMIDs removed from text",
            severity="warning",
            detail="Removed from the rationale/summary because they failed citation verification: "
            + ", ".join(removed_inline),
        ))
    if reasons:
        flags.append(QualityFlag(
            code="assessment_disagreement",
            label="Disagrees with external assessment",
            severity="warning",
            detail="ACGC's reading of the supplied abstracts does not back the external verdict: "
            + ", ".join(reasons) + ". Curator review needed.",
        ))
    if unverified:
        flags.append(QualityFlag(
            code="acgc_association_unverified",
            label="ACGC reading unverified",
            severity="warning",
            detail="ACGC's reading of the supplied abstracts found a cancer association, but none of "
            "its citations passed verification.",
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
    mode: AnnotationMode = "full",
) -> GeneAnnotation:
    """Annotate one gene from its external assessment. Never raises for NCBI/LLM failures."""
    total_start = perf_counter()
    timings: Dict[str, float] = {}
    model = rationale_model()
    backend = llm_client.resolve_local_backend(local_mode=local_mode, local_backend=local_backend)
    decisions = assessment.decisions

    def incomplete(status: RationaleStatus, message: str, **external: Any) -> GeneAnnotation:
        """Verdict + provenance kept; explicitly incomplete; never cached (error + bypassed)."""
        annotation = GeneAnnotation(
            gene=gene,
            fusions=list(dict.fromkeys(fusions)),
            in_oncokb=in_oncokb,
            cancer_associated=decisions.cancer_relevant,
            cancer_association_rationale=(
                f"External rule-based assessment: bucket {decisions.bucket.value} "
                f"({decisions.bucket.rule}). ACGC's rationale is incomplete: {message}."
            ),
            insufficient_evidence=True,
            evidence_support_score=0.0,
            evidence_support_explanation=(
                "Evidence support score 0.00: the assessment-mode rationale is incomplete "
                f"({message}), so no PMID was verified."
            ),
            quality_flags=[
                _used_flag(assessment),
                QualityFlag(
                    code="assessment_rationale_incomplete",
                    label="Rationale incomplete",
                    severity="critical",
                    detail=f"The external verdict is shown without a verified ACGC rationale: {message}.",
                ),
            ],
            cache_status="bypassed",
            cache_reason=f"assessment_{status}",
            error=f"Assessment-mode rationale incomplete ({message}); please retry.",
            external_assessment=_external_assessment(assessment, status=status, mode=mode, **external),
        )
        timings["total"] = _elapsed_ms(total_start)
        annotation.timings_ms = timings
        return annotation

    fetch_start = perf_counter()
    try:
        records, tried, dropped, unused = await fetch_assessment_records(
            candidate_pmids(assessment), paper_cap(mode)
        )
    except (httpx.HTTPError, literature.NCBIResponseError) as exc:
        logger.error("Assessment PMID fetch failed for %s: %s", gene, exc)
        return incomplete("pmid_fetch_failed", "PubMed fetch of the assessment PMIDs failed")
    timings["assessment_pmid_fetch"] = _elapsed_ms(fetch_start)
    fetch_state = {"tried": tried, "records": records, "dropped": dropped, "unused": unused}

    if not records:
        reasons = disagreement_reasons(
            assessment, records=records, citations=[], acgc_cancer_associated=None, acgc_insufficient=None
        )
        annotation = build_gene_annotation(
            gene=gene,
            fusions=fusions,
            in_oncokb=in_oncokb,
            cancer_type_prevalence=cancer_type_prevalence,
            records=[],
            synthesis_result={
                "cancer_associated": decisions.cancer_relevant,
                "insufficient_evidence": True,
                "citations": [],
                "cancer_association_rationale": (
                    f"External rule-based assessment: bucket {decisions.bucket.value} "
                    f"({decisions.bucket.rule}). PubMed returned none of the supplied PMIDs, so ACGC "
                    "could not check this verdict against literature."
                ),
            },
            retrieval_tier=0,
            mode=mode,
            tumor_type=tumor_type,
        )
        annotation.quality_flags.extend(_assessment_flags(assessment, dropped, [], reasons, tumor_type))
        annotation.external_assessment = _external_assessment(
            assessment, status="no_fetchable_pmids", mode=mode, reasons=reasons, **fetch_state
        )
        annotation.cache_reason = "computed_from_external_assessment"
        timings["total"] = _elapsed_ms(total_start)
        annotation.timings_ms = timings
        return annotation

    try:
        used_model = effective_rationale_model(backend)
    except RuntimeError as exc:
        logger.error("Assessment rationale model unavailable for %s: %s", gene, exc)
        return incomplete("rationale_failed", "the rationale model is not available", **fetch_state)

    user_prompt = build_assessment_user_prompt(
        gene, assessment, records, gene_identity, cancer_type_prevalence, mode=mode
    )
    # PMIDs known to be unverified, accumulated across attempts: supplied PMIDs
    # that were dropped, plus every PMID any attempt cited that the checker
    # rejected. A retry that merely stops listing a rejected PMID in its
    # structured citations does not make it verified.
    rejected_so_far = {d.pmid for d in dropped}
    correction = ""
    attempts = 0
    rationale_ms = 0.0
    while True:  # at most two model calls: one retry after a citation-format violation
        attempts += 1
        rationale_start = perf_counter()
        call_error: Optional[Exception] = None
        try:
            raw = await llm_client.complete_with_tool(
                model=model,
                system=system_prompt(mode),
                user=user_prompt + correction,
                tool=assessment_tool(mode),
                max_tokens=max_tokens(mode),
                local_mode=local_mode,
                local_backend=local_backend,
                model_purpose=_model_purpose(model),
            )
        except Exception as exc:
            call_error = exc
        finally:
            # Accumulated LLM time is published before any return below, so a
            # failed (possibly second) call is still counted.
            rationale_ms += _elapsed_ms(rationale_start)
            timings["assessment_rationale"] = round(rationale_ms, 2)
        if call_error is not None:
            logger.error("Assessment rationale failed for %s: %s", gene, call_error)
            return incomplete(
                "rationale_failed", "the rationale model call failed",
                model=used_model, attempts=attempts, **fetch_state,
            )

        tool_input, problem = validate_tool_output(raw, mode)
        dropped_fields = dropped_output_fields(raw, mode)
        if dropped_fields:
            logger.warning(
                "Assessment rationale for %s (%s mode) returned fields its tool does not offer; dropped: %s",
                gene, mode, ", ".join(dropped_fields),
            )
        if tool_input is None:
            logger.error("Assessment rationale for %s is unusable: %s", gene, problem)
            return incomplete(
                "rationale_invalid", f"the rationale model returned unusable output ({problem})",
                model=used_model, attempts=attempts, dropped_fields=dropped_fields, **fetch_state,
            )
        emitted = list(tool_input["citations"])
        try:
            # The normal citation checker, with the fetched records as the retrieved set.
            tool_input = _postprocess_synthesis_output(
                gene=gene, tool_input=tool_input, records=records, gene_identity=gene_identity
            )
        except Exception as exc:
            logger.error("Citation check failed for assessment rationale of %s: %s", gene, exc)
            return incomplete(
                "rationale_invalid", "citation checking failed",
                model=used_model, attempts=attempts, **fetch_state,
            )
        citations = list(tool_input["citations"])

        verified = set(citations)
        rejected_so_far |= set(emitted) - verified
        # ...but a PMID that THIS attempt's checker run verifies is allowed. Groups and
        # singular "PMID n" are scrubbed of every unverified ID (a superset of these).
        known_unverified = rejected_so_far - verified
        removed_inline: List[str] = []
        violations: List[str] = []
        for key in _PROSE_FIELDS:
            if not isinstance(tool_input.get(key), str):
                continue
            tool_input[key], removed = scrub_inline_pmids(tool_input[key], verified)
            removed_inline.extend(removed)
            if removed and key in _REQUIRED_TEXT and prose_problem(tool_input[key]):
                logger.error("Assessment rationale for %s has no %s left after PMID removal", gene, key)
                return incomplete(
                    "rationale_invalid",
                    f"the rationale's {key} was only unverified PMID citations "
                    f"({prose_problem(tool_input[key])} after removing them)",
                    model=used_model, attempts=attempts,
                    removed_inline=list(dict.fromkeys(removed_inline)), **fetch_state,
                )
            if removed and not tool_input[key].strip():
                tool_input[key] = None  # an optional field that was only citations
            elif tool_input[key] is not None:
                violations += citation_format_violations(tool_input[key], verified, known_unverified)
        removed_inline = list(dict.fromkeys(removed_inline))
        violations = list(dict.fromkeys(violations))
        if not violations:
            break
        if attempts >= 2:
            logger.error(
                "Assessment rationale for %s still lists unverified PMIDs as free text after a retry: %s",
                gene, ", ".join(violations),
            )
            return incomplete(
                "citation_format_violation",
                "the rationale model listed unverified PMIDs as free text "
                f"({', '.join(violations)}) even after being asked to use [PMID:n]",
                model=used_model, attempts=attempts, removed_inline=removed_inline,
                dropped_fields=dropped_fields, **fetch_state,
            )
        logger.warning(
            "Assessment rationale for %s listed unverified PMIDs as free text (%s); retrying once",
            gene, ", ".join(violations),
        )
        correction = CITATION_FORMAT_CORRECTION.format(pmids=", ".join(violations))

    acgc_cancer_associated = tool_input["abstracts_support_cancer_association"]
    acgc_insufficient = tool_input["insufficient_evidence"]
    reasons = disagreement_reasons(
        assessment,
        records=records,
        citations=citations,
        acgc_cancer_associated=acgc_cancer_associated,
        acgc_insufficient=acgc_insufficient,
    )
    unverified = association_unverified(acgc_cancer_associated, citations)
    annotation = build_gene_annotation(
        gene=gene,
        fusions=fusions,
        in_oncokb=in_oncokb,
        cancer_type_prevalence=cancer_type_prevalence,
        records=records,
        synthesis_result={**tool_input, "cancer_associated": decisions.cancer_relevant},
        retrieval_tier=0,
        mode=mode,
        tumor_type=tumor_type,
    )
    annotation.quality_flags.extend(
        _assessment_flags(assessment, dropped, removed_inline, reasons, tumor_type, unverified)
    )
    annotation.external_assessment = _external_assessment(
        assessment,
        status="complete",
        mode=mode,
        attempts=attempts,
        dropped_fields=dropped_fields,
        removed_inline=removed_inline,
        model=used_model,
        acgc_cancer_associated=acgc_cancer_associated,
        acgc_insufficient=acgc_insufficient,
        unverified=unverified,
        reasons=reasons,
        **fetch_state,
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
    tumor_type: Optional[str],
    now: datetime,
    run_store: Any,
    find_retracted,
    mode: AnnotationMode = "full",
) -> Optional[GeneAnnotation]:
    """A cached annotation for exactly this assessment/model/prompt/tumor/cap, if usable.

    Assessments are immutable, so the only staleness checks are the final
    cache window and retraction of a referenced PMID. Fails open (None).
    """
    getter = getattr(run_store, "get_assessment_annotation", None)
    key = assessment_cache_key(assessment, tumor_type, mode)
    if getter is None or key is None:
        return None
    try:
        cached = await getter(gene, **key)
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
    external = annotation.external_assessment
    if external and not external.get("headline_class"):
        # Row cached before the field existed. The key holds the assessment_id, so
        # this is the assessment the row was computed from.
        annotation.external_assessment = {**external, "headline_class": headline(assessment)}
    annotation.cached_at = updated_at.astimezone(timezone.utc).isoformat()
    return annotation


async def save_assessment_annotation(
    run_store: Any,
    annotation: GeneAnnotation,
    assessment: GeneAssessment,
    tumor_type: Optional[str],
    updated_at: datetime,
    mode: AnnotationMode = "full",
) -> None:
    """Persist a complete assessment-mode annotation; incomplete ones are never saved."""
    saver = getattr(run_store, "save_assessment_annotation", None)
    key = assessment_cache_key(assessment, tumor_type, mode)
    external = annotation.external_assessment or {}
    if (
        saver is None
        or key is None
        or annotation.error
        or external.get("rationale_status") not in ("complete", "no_fetchable_pmids")
    ):
        return
    try:
        await saver(annotation, updated_at, **key)
    except Exception:
        logger.exception("Failed to persist assessment-mode annotation for %s", annotation.gene)
