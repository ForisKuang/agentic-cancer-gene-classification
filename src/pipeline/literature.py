"""
Two-tier literature retrieval.

Tier 1 (cheap): Direct NCBI E-utilities query with a structured search term.
                Sufficient for well-characterised genes with abundant literature.

Tier 2 (fallback): When Tier 1 returns fewer than MIN_PAPERS, Claude becomes
                   the retriever. It receives a search_pubmed tool and decides
                   what queries to run — trying aliases, fusion-specific terms,
                   pathway names, or any angle it judges relevant — until it
                   signals it has enough evidence.

The fallthrough boundary is settings.min_papers_for_strong_association (default 4).
PMID verification at synthesis time applies regardless of which tier produced the records.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
from bisect import bisect_left
from datetime import datetime, timezone
from functools import lru_cache
from time import monotonic
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

import anthropic
import httpx
from aiolimiter import AsyncLimiter
from tenacity import RetryError

from src.config import FUSION_GFO_STRICT_CACHE_VERSION, settings
from src.models.schema import (
    AliasMatch,
    EvidenceCard,
    FusionEvidenceCard,
    FusionEvidenceResult,
    FusionPartnerEvidenceResult,
    LiteraturePaperScore,
    LiteratureRecord,
)
from src.pipeline.normalization import (
    _retry_after_seconds,
    has_accession_identifier,
    read_gene_input,
    resolve_gene,
    is_intergenic_partner,
    split_fusion,
)
from src.pipeline.cache import cached_call
from src.pipeline.llm_client import (
    complete_with_tool,
    make_async_sdk_client,
    record_llm_usage,
    resolve_sdk_model,
)

logger = logging.getLogger(__name__)

ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

_NCBI_CONCURRENCY = 3 if not settings.ncbi_api_key else 10

_ncbi_rate_limiter: Optional[AsyncLimiter] = None


def _get_ncbi_rate_limiter() -> AsyncLimiter:
    """Lazily create a token-bucket limiter shared across all NCBI E-utilities calls.

    NCBI's documented E-utilities rate limit is 3 requests/second without an API
    key, 10/second with one. A token-bucket limiter only delays a call when the
    rate is actually about to be exceeded — unlike a flat per-call sleep, bursts
    up to the limit go through immediately, and it self-corrects for however long
    the previous requests actually took instead of taxing every call by a fixed
    amount. Lazy + reset-per-test like _get_ncbi_client below: AsyncLimiter binds
    to the event loop active at creation time.
    """
    global _ncbi_rate_limiter
    if _ncbi_rate_limiter is None:
        _ncbi_rate_limiter = AsyncLimiter(_NCBI_CONCURRENCY, 1)
    return _ncbi_rate_limiter


_ncbi_client: Optional[httpx.AsyncClient] = None


def _get_ncbi_client() -> httpx.AsyncClient:
    """Lazily create a pooled AsyncClient shared across all NCBI E-utilities calls.

    Reusing one client lets keep-alive connections amortize the TCP+TLS handshake
    across calls instead of paying it per request. This does not change request
    pacing to NCBI — that's still gated entirely by _ncbi_rate_limiter, independent
    of which client object issues the request.
    """
    global _ncbi_client
    if _ncbi_client is None:
        _ncbi_client = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=_NCBI_CONCURRENCY,
                max_keepalive_connections=_NCBI_CONCURRENCY,
            )
        )
    return _ncbi_client


MAX_AGENTIC_TOOL_CALLS = 6  # cap Claude's search budget per gene

_RETRACTION_PUBLICATION_TYPES: frozenset[str] = frozenset({
    "retracted publication",
    "retraction of publication",
})
_RETRACTION_COMMENT_REF_TYPES: frozenset[str] = frozenset({
    "retractionin",
    "retractionof",
    "retractedandrepublishedin",
    "retractedandrepublishedfrom",
})
# PubMed indexes some bioRxiv/medRxiv preprints with PublicationType "Preprint".
# They are kept (not excluded) but labeled through ranking, prompts, and evidence cards.
PREPRINT_MARKER = "[PREPRINT – not peer-reviewed]"


def is_preprint_publication(publication_types: List[str]) -> bool:
    """True when PubMed's PublicationType list includes "Preprint" (case-insensitive)."""
    return any(value.strip().lower() == "preprint" for value in publication_types)


_RETRACTION_QUERY_EXCLUSION = (
    '("Retracted Publication"[Publication Type] OR '
    '"Retraction of Publication"[Publication Type])'
)

# ---------------------------------------------------------------------------
# Tumor type alias expansion
# ---------------------------------------------------------------------------

_UTROSCT_TERMS = (
    "uterine tumor resembling ovarian sex cord tumor",
    "uterine tumor resembling ovarian sex-cord tumor",
    "UTROSCT",
)

_TUMOR_TYPE_ALIASES: dict[str, tuple[str, ...]] = {
    # NSCLC subtypes
    "luad": ("lung adenocarcinoma", "LUAD"),
    "lusc": ("lung squamous cell carcinoma", "LUSC"),
    "nsclc": ("non-small cell lung cancer", "NSCLC"),
    "non-small cell lung cancer": ("non-small cell lung cancer", "NSCLC"),
    "sclc": ("small cell lung cancer", "SCLC"),
    # Breast
    "tnbc": ("triple-negative breast cancer", "TNBC"),
    "invasive breast carcinoma": ("breast cancer", "breast carcinoma", "invasive breast carcinoma"),
    # GI
    "crc": ("colorectal cancer", "CRC", "colon cancer"),
    "coad": ("colon adenocarcinoma", "colorectal cancer", "COAD"),
    "read": ("rectal adenocarcinoma", "rectal cancer", "READ"),
    "colorectal adenocarcinoma": ("colorectal cancer", "colon cancer", "rectal cancer", "CRC"),
    "pdac": ("pancreatic ductal adenocarcinoma", "PDAC", "pancreatic cancer"),
    "pancreatic adenocarcinoma": ("pancreatic cancer", "PDAC", "pancreatic ductal adenocarcinoma"),
    "hcc": ("hepatocellular carcinoma", "HCC", "liver cancer"),
    "gc": ("gastric cancer", "stomach cancer"),
    "stad": ("stomach adenocarcinoma", "gastric cancer", "STAD"),
    "eac": ("esophageal adenocarcinoma", "EAC"),
    "escc": ("esophageal squamous cell carcinoma", "ESCC"),
    "esophagogastric cancer": (
        "esophageal cancer", "gastroesophageal cancer", "esophagogastric", "gastric cancer",
    ),
    "cca": ("cholangiocarcinoma", "bile duct cancer"),
    # Renal
    "rcc": ("renal cell carcinoma", "RCC", "kidney cancer"),
    "ccrcc": ("clear cell renal cell carcinoma", "ccRCC"),
    "kirc": ("kidney renal clear cell carcinoma", "clear cell RCC"),
    "kirp": ("kidney renal papillary cell carcinoma", "papillary RCC"),
    # Brain / CNS
    "gbm": ("glioblastoma", "GBM", "glioblastoma multiforme"),
    "lgg": ("lower grade glioma", "LGG", "glioma"),
    # Hematologic malignancies
    "aml": ("acute myeloid leukemia", "AML"),
    "cml": ("chronic myeloid leukemia", "CML"),
    "all": ("acute lymphoblastic leukemia", "ALL", "acute lymphocytic leukemia", "B-ALL", "T-ALL"),
    "cll": ("chronic lymphocytic leukemia", "CLL"),
    "mm": ("multiple myeloma", "MM"),
    "dlbcl": ("diffuse large B-cell lymphoma", "DLBCL"),
    "fl": ("follicular lymphoma", "FL"),
    "mcl": ("mantle cell lymphoma", "MCL"),
    "nhl": ("non-Hodgkin lymphoma", "NHL"),
    "hl": ("Hodgkin lymphoma", "HL", "Hodgkin disease"),
    # Gynecologic
    "ov": ("ovarian cancer", "ovarian serous carcinoma", "OV"),
    # "Ovarian" describes the resemblance in UTROSCT's name, not its primary site.
    "utrosct": _UTROSCT_TERMS,
    "uterine tumor resembling ovarian sex cord tumor": _UTROSCT_TERMS,
    "uterine tumor resembling ovarian sex-cord tumor": _UTROSCT_TERMS,
    "uterine sarcoma": ("uterine sarcoma",),
    "usarc": ("uterine sarcoma",),
    "uterine leiomyosarcoma": ("uterine leiomyosarcoma", "uterine LMS"),
    "ulms": ("uterine leiomyosarcoma", "uterine LMS"),
    "endometrial stromal sarcoma": ("endometrial stromal sarcoma", "uterine stromal sarcoma"),
    "ess": ("endometrial stromal sarcoma", "uterine stromal sarcoma"),
    "low-grade endometrial stromal sarcoma": (
        "low-grade endometrial stromal sarcoma", "low grade endometrial stromal sarcoma", "LG-ESS",
    ),
    "lgess": (
        "low-grade endometrial stromal sarcoma", "low grade endometrial stromal sarcoma", "LG-ESS",
    ),
    "high-grade endometrial stromal sarcoma": (
        "high-grade endometrial stromal sarcoma", "high grade endometrial stromal sarcoma", "HG-ESS",
    ),
    "hgess": (
        "high-grade endometrial stromal sarcoma", "high grade endometrial stromal sarcoma", "HG-ESS",
    ),
    "ucec": ("uterine corpus endometrial carcinoma", "endometrial cancer", "UCEC"),
    "cesc": ("cervical squamous cell carcinoma", "cervical cancer", "CESC"),
    # Skin
    "skcm": ("skin cutaneous melanoma", "melanoma", "SKCM"),
    "uvm": ("uveal melanoma", "UVM"),
    # Head and neck
    "hnscc": ("head and neck squamous cell carcinoma", "HNSCC"),
    # Thyroid
    "thca": ("thyroid carcinoma", "THCA", "thyroid cancer"),
    # Prostate
    "prad": ("prostate adenocarcinoma", "prostate cancer", "PRAD"),
    # Bladder
    "blca": ("bladder urothelial carcinoma", "bladder cancer", "BLCA"),
    "uc": ("urothelial carcinoma", "bladder cancer"),
    "urothelial carcinoma": ("urothelial carcinoma", "bladder cancer", "UC"),
    # Other
    "meso": ("mesothelioma", "MESO"),
    "sarc": ("sarcoma", "SARC"),
    "lcnec": ("large cell neuroendocrine carcinoma", "LCNEC"),
    "pcpg": ("pheochromocytoma", "paraganglioma", "PCPG"),
}


def _expand_tumor_type_terms(tumor_type: str) -> list[str]:
    """Return PubMed search phrases for tumor_type, expanding abbreviations/aliases."""
    # Looked up by the cache-key identity, so requests sharing a cache entry
    # (e.g. en dash vs "-") also share their query expansion.
    aliases = _TUMOR_TYPE_ALIASES.get(normalize_tumor_identity(tumor_type))
    return list(aliases) if aliases else [normalize_tumor_identity(tumor_type)]


def _tumor_type_query_fragment(tumor_type: str) -> str:
    """Build a quoted OR-clause covering tumor_type and all its known aliases."""
    terms = _expand_tumor_type_terms(tumor_type)
    if len(terms) == 1:
        return f'"{terms[0]}"'
    return "(" + " OR ".join(f'"{t}"' for t in terms) + ")"


def _tumor_type_prompt_note(tumor_type: str) -> str:
    """Human-readable tumor type hint for LLM prompts, listing known aliases."""
    expanded = _expand_tumor_type_terms(tumor_type)
    if len(expanded) > 1:
        return f"{tumor_type} (also search: {', '.join(expanded)})"
    return tumor_type


# ---------------------------------------------------------------------------
# Requested-tumor mention matching
#
# Deterministic check of whether a paper's title/abstract MENTIONS the
# requested tumor type, using the same expanded terms as the tumor-scoped
# query. A mention is not proof the fusion was observed in that tumor.
# ---------------------------------------------------------------------------

# Contexts where a requested tumor's words name a different tumor. "Ovarian"
# in UTROSCT describes a resemblance; the tumor is uterine (issue #121).
_TUMOR_MENTION_EXCLUSIONS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"uterine[\s-]+tumou?rs?[\s-]+resembling[\s-]+ovarian[\s-]+sex[\s-]*cord"
        r"(?:[\s-]+(?:stromal[\s-]+)?tumou?rs?)?",
        re.IGNORECASE,
    ),
)
_TUMOR_ABBREVIATION_TITLE_ONLY_LENGTH = 2
# A tumor type outside the alias table counts as a code (DSRCT, OS) when it is
# one alphanumeric token of at most this many characters...
_FREE_TEXT_ABBREVIATION_MAX_LENGTH = 5
# ...unless it is one of these ordinary words, which match as words.
_SHORT_TUMOR_WORDS = frozenset({
    "anal", "anus", "blood", "bone", "bones", "brain", "colon", "ear", "ewing", "eye", "eyes",
    "gland", "head", "heart", "liver", "lung", "lungs", "neck", "nerve", "nasal", "oral",
    "ovary", "penis", "renal", "skin", "spine", "tumor", "uvea", "vulva", "wilms",
})
# The one dash class: hyphen-minus, U+2010-U+2015 (hyphen, non-breaking hyphen,
# figure dash, en dash, em dash, horizontal bar), U+2043 hyphen bullet, U+2212
# minus sign, the compatibility forms U+FE58, U+FE63 and U+FF0D, and U+00AD soft
# hyphen. Text, terms and the tumor identity are folded to "-" before matching,
# so the patterns below only need "-". A second matching pass removes soft
# hyphens inside words while preserving the original guards and exclusions.
_TUMOR_TEXT_DASHES = (
    "-\u2010\u2011\u2012\u2013\u2014\u2015\u2043\u2212\ufe58\ufe63\uff0d\u00ad"
)
_TUMOR_TEXT_TRANSLATION = str.maketrans({dash: "-" for dash in _TUMOR_TEXT_DASHES})
_TUMOR_SOFT_TEXT_TRANSLATION = str.maketrans({
    dash: "-" for dash in _TUMOR_TEXT_DASHES if dash != "\u00ad"
})
# Word edges. A hyphenated neighbour also ends the match ("breast-feeding",
# "non-small"), as does a preceding "non " or "non- " ("non small cell lung
# cancer" and a line-broken "non-\nsmall cell lung cancer" are not SCLC);
# hyphens inside an alias such as "non-small cell" are part of it.
_TUMOR_TERM_START = (
    r"(?<![A-Za-z0-9])(?<![A-Za-z0-9]-)(?<!\b[Nn][Oo][Nn] )(?<!\b[Nn][Oo][Nn]- )"
)
_TUMOR_TERM_END = r"(?![A-Za-z0-9])(?!-[A-Za-z0-9])"
_TUMOR_START_GUARD = re.compile(_TUMOR_TERM_START)
_TUMOR_END_GUARD = re.compile(_TUMOR_TERM_END)


def _normalize_tumor_text(text: str) -> str:
    """Fold every dash (soft hyphens included) to "-" and collapse whitespace before matching."""
    return " ".join(text.translate(_TUMOR_TEXT_TRANSLATION).split())


def normalize_tumor_identity(tumor_type: Optional[str]) -> str:
    """Case-, dash- and whitespace-insensitive tumor identity, shared by the cache key,
    alias expansion and the matcher."""
    return _normalize_tumor_text((tumor_type or "").lower())


_UTROSCT_TERM_KEYS = frozenset(normalize_tumor_identity(term) for term in _UTROSCT_TERMS)


def _is_tumor_abbreviation(term: str) -> bool:
    """Alias-table form with an uppercase letter after the first character: ALL, MM, ccRCC, LG-ESS."""
    return not any(char.isspace() for char in term) and any(char.isupper() for char in term[1:])


def _requested_tumor_match_terms(tumor_identity: str) -> List[Tuple[str, bool]]:
    """(term, is_abbreviation) for a normalized tumor identity.

    Alias-table forms are fixed, so they are classified as written. Anything
    else is classified from the lowercased identity alone, so "os", "OS" and
    "Os" (one cache entry) are always matched the same way.
    """
    aliases = _TUMOR_TYPE_ALIASES.get(tumor_identity)
    if aliases:
        return [(term, _is_tumor_abbreviation(term)) for term in aliases]
    if (
        re.fullmatch(rf"[a-z0-9]{{1,{_FREE_TEXT_ABBREVIATION_MAX_LENGTH}}}", tumor_identity)
        and tumor_identity not in _SHORT_TUMOR_WORDS
    ):
        return [(tumor_identity.upper(), True)]
    return [(tumor_identity, False)]


@lru_cache(maxsize=256)
def _requested_tumor_matchers(tumor_identity: str) -> tuple[tuple[str, re.Pattern[str], bool], ...]:
    """(term, pattern, title_only) for each match term of a normalized tumor identity.

    Abbreviations match case-sensitively as whole tokens, so "all" and "5 mm"
    never count as ALL or MM; two-letter abbreviations are matched in titles
    only. Other terms match case-insensitively on word boundaries, tolerating
    space/hyphen variation inside the term and a simple plural.
    """
    matchers = []
    for term, is_abbreviation in _requested_tumor_match_terms(tumor_identity):
        term = _normalize_tumor_text(term)
        if not term:
            continue
        if is_abbreviation:
            body = re.escape(term) + "s?"
            flags = 0
            title_only = len(re.sub(r"[^A-Za-z0-9]", "", term)) <= _TUMOR_ABBREVIATION_TITLE_ONLY_LENGTH
        else:
            body = r"[\s-]+".join(re.escape(token) for token in re.split(r"[\s-]+", term)) + "(?:e?s)?"
            flags = re.IGNORECASE
            title_only = False
        pattern = re.compile(_TUMOR_TERM_START + body + _TUMOR_TERM_END, flags)
        matchers.append((term, pattern, title_only))
    return tuple(matchers)


def _tumor_mention_exclusion_spans(text: str, tumor_identity: str) -> list[tuple[int, int]]:
    terms = {normalize_tumor_identity(term) for term, _ in _requested_tumor_match_terms(tumor_identity)}
    if terms & _UTROSCT_TERM_KEYS:
        return []
    return [match.span() for pattern in _TUMOR_MENTION_EXCLUSIONS for match in pattern.finditer(text)]


_TumorMatchTexts = tuple[str, str, list[int], list[tuple[int, int]]]


def _tumor_match_texts(text: str, tumor_identity: str) -> _TumorMatchTexts:
    """Map both normalizations and their exclusions to the hyphenated text's offsets."""
    soft_text = " ".join(text.translate(_TUMOR_SOFT_TEXT_TRANSLATION).split())
    hyphenated = soft_text.replace("\u00ad", "-")
    positions = [i for i, char in enumerate(soft_text) if char != "\u00ad"]
    joined = "".join(soft_text[i] for i in positions)
    excluded = _tumor_mention_exclusion_spans(hyphenated, tumor_identity)
    excluded.extend(
        (positions[start], positions[end - 1] + 1)
        for start, end in _tumor_mention_exclusion_spans(joined, tumor_identity)
    )
    return hyphenated, joined, positions, excluded


def _matches_tumor_text(pattern: re.Pattern[str], texts: _TumorMatchTexts) -> bool:
    hyphenated, joined, positions, excluded = texts
    for text, is_joined in ((hyphenated, False), (joined, True)):
        for match in pattern.finditer(text):
            start, end = match.span()
            if is_joined:
                start, end = positions[start], positions[end - 1] + 1
            if any(start < excluded_end and end > excluded_start
                   for excluded_start, excluded_end in excluded):
                continue
            joined_start = bisect_left(positions, start)
            joined_end = bisect_left(positions, end)
            # A candidate from either form must pass the edges of BOTH forms.
            # This retains B-ALL/B\u00adALL while rejecting no\u00adn small cell,
            # non-\u00adsmall cell and breast\u00adfeeding in their original context.
            if (
                _TUMOR_START_GUARD.match(hyphenated, start)
                and _TUMOR_END_GUARD.match(hyphenated, end)
                and _TUMOR_START_GUARD.match(joined, joined_start)
                and _TUMOR_END_GUARD.match(joined, joined_end)
            ):
                return True
    return False


def requested_tumor_terms_in_record(record: LiteratureRecord, tumor_type: Optional[str]) -> List[str]:
    """Requested-tumor terms mentioned in the record's title or abstract, in alias-table order.

    Depends only on normalize_tumor_identity(tumor_type), so requests that
    share a cache entry always classify identically.
    """
    tumor_identity = normalize_tumor_identity(tumor_type)
    if not tumor_identity:
        return []
    title = _tumor_match_texts(record.title, tumor_identity)
    abstract = _tumor_match_texts(record.abstract, tumor_identity)
    matched: List[str] = []
    for term, pattern, title_only in _requested_tumor_matchers(tumor_identity):
        if _matches_tumor_text(pattern, title) or (
            not title_only and _matches_tumor_text(pattern, abstract)
        ):
            matched.append(term)
    return list(dict.fromkeys(matched))


def _exclude_retracted_query(query: str) -> str:
    """Add a PubMed query clause excluding retracted papers and retraction notices."""
    if _RETRACTION_QUERY_EXCLUSION in query:
        return query
    return f"({query}) NOT {_RETRACTION_QUERY_EXCLUSION}"


def _is_retracted_publication(record: LiteratureRecord) -> bool:
    publication_types = {value.strip().lower() for value in record.publication_types}
    if publication_types.intersection(_RETRACTION_PUBLICATION_TYPES):
        return True
    comment_ref_types = {
        value.strip().lower().replace(" ", "")
        for value in record.pubmed_comment_ref_types
    }
    if comment_ref_types.intersection(_RETRACTION_COMMENT_REF_TYPES):
        return True
    title = record.title.strip().lower()
    return bool(re.match(r"^\[?retract(?:ed|ion)\b", title))


def _filter_retracted_records(records: List[LiteratureRecord]) -> List[LiteratureRecord]:
    filtered = [record for record in records if not _is_retracted_publication(record)]
    dropped = len(records) - len(filtered)
    if dropped:
        logger.info("Filtered %d retracted PubMed record(s)", dropped)
    return filtered


_NOVEL_FUSION_TERMS = (
    "novel fusion",
    "novel gene fusion",
    "first report",
    "first case",
    "case report",
    "previously undescribed",
    "previously unreported",
)


def _partner_symbol_options(canonical: str, aliases: Optional[List[str]] = None) -> List[str]:
    """canonical symbol first, then any HGNC aliases/synonyms, deduped in order."""
    return list(dict.fromkeys([canonical, *(aliases or [])]))


async def _resolve_one_partner_aliases(gene: str) -> List[str]:
    """Resolve HGNC legacy-nomenclature symbols for a single gene: the union
    of HGNC's `alias_symbol` (a synonym HGNC never formally assigned as the
    gene's own symbol) and `prev_symbol` (a retired/superseded HUGO symbol)
    fields. Both kinds of name show up interchangeably in older fusion
    literature — e.g. for KAT6A, HGNC files MOZ under alias_symbol but
    MYST3/ZNF220 under prev_symbol — so only unioning both fields recovers
    every legacy name. Best-effort: a lookup failure for this gene logs the
    real exception and falls back to no aliases for just this gene, rather
    than raising."""
    try:
        async with httpx.AsyncClient() as hgnc_client:
            resolved = await resolve_gene(gene, hgnc_client)
    except Exception as exc:
        logger.warning("HGNC alias resolution failed for fusion partner %s: %s", gene, exc)
        return []
    return list(dict.fromkeys([*(resolved.alias_symbols or []), *(resolved.prev_symbols or [])]))


async def resolve_fusion_partner_aliases(
    five_prime: str, three_prime: str
) -> Tuple[List[str], List[str]]:
    """Resolve HGNC alias/synonym + previous-symbol names for both fusion
    partners.

    Legacy nomenclature (e.g. KAT6A's former names MOZ, MYST3, ZNF220) is common
    in older fusion literature but won't appear in a query/matcher built only
    from the current HGNC symbol. Each partner is resolved independently and
    best-effort, so an HGNC lookup failure for one partner falls back to no
    aliases for just that partner — it never discards the other, still-
    resolvable partner's alias coverage too — and never raises, so a down
    HGNC service degrades to prior literal-only behavior instead of failing
    fusion evidence retrieval.
    """
    five_aliases, three_aliases = await asyncio.gather(
        _resolve_one_partner_aliases(five_prime),
        _resolve_one_partner_aliases(three_prime),
    )
    return five_aliases, three_aliases


# Upper bound on how many HGNC aliases per partner feed the PubMed query's
# alias cross-product, so a gene with an unusually long HGNC alias history
# can't blow up the query string/PubMed processing cost. The in-text matcher
# (_match_fusion_evidence) is uncapped — it only runs regexes against already-
# retrieved abstracts, which is cheap regardless of alias count.
_MAX_QUERY_ALIASES_PER_PARTNER = 6
_MAX_FUSION_QUERY_PHRASES = 120
_JUNK_QUERY_ALIAS = re.compile(r"^(?:FLJ\d+|KIAA\d+|DKFZp.*|MGC\d+)$|.*-OT\d+", re.I)


def _query_aliases(aliases: Optional[List[str]]) -> List[str]:
    return [alias for alias in aliases or [] if not _JUNK_QUERY_ALIAS.fullmatch(alias)]


def _fusion_query_variants(
    fusion: str,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> List[str]:
    """PubMed phrase variants for a fusion pair, covering both partners' current
    HGNC symbol and (when supplied) their HGNC aliases, in every notation form.

    With no aliases supplied this returns exactly the prior literal-only output.
    """
    five_prime, three_prime = split_fusion(fusion)
    if not five_prime or not three_prime:
        return []
    five_options = _partner_symbol_options(five_prime, _query_aliases(five_aliases))[
        : _MAX_QUERY_ALIASES_PER_PARTNER + 1
    ]
    three_options = _partner_symbol_options(three_prime, _query_aliases(three_aliases))[
        : _MAX_QUERY_ALIASES_PER_PARTNER + 1
    ]
    variants: List[str] = []
    pairs = [(five, three) for five in five_options for three in three_options]
    # Keep all canonical/alias combinations ahead of alias/alias combinations.
    pairs.sort(key=lambda pair: pair[0] != five_options[0] and pair[1] != three_options[0])
    for five, three in pairs:
        variants.extend([
            f"{five}::{three}",
            f"{five}-{three}",
            f"{five}/{three}",
            f"{five} {three}",
        ])
    return list(dict.fromkeys(variants))[:_MAX_FUSION_QUERY_PHRASES]


def _gene_boundary_pattern(gene: str) -> str:
    return rf"(?<![A-Z0-9]){re.escape(gene.strip().upper())}(?![A-Z0-9])"


def _fusion_notation_pairs(text: str) -> List[tuple[str, str]]:
    return [
        (match.group(1), match.group(2))
        for match in re.finditer(
            r"(?<![A-Z0-9])([A-Z0-9]+)\s*(?:::+|--|[-/])\s*([A-Z0-9]+)(?![A-Z0-9])",
            text,
        )
    ]


def _fusion_direct_match(text: str, five: str, three: str) -> bool:
    left = _gene_boundary_pattern(five)
    right = _gene_boundary_pattern(three)
    separator = r"\s*(?:::+|--|[-/])\s*"
    return bool(re.search(rf"{left}{separator}{right}", text) or re.search(rf"{right}{separator}{left}", text))


def _fusion_contextual_match(text: str, five: str, three: str) -> bool:
    left = _gene_boundary_pattern(five)
    right = _gene_boundary_pattern(three)
    fusion_term = (
        r"(FUSION|FUSIONS|FUSED|CHIMERIC|REARRANGEMENT|REARRANGEMENTS|"
        r"REARRANGED|TRANSLOCATION|TRANSLOCATIONS)"
    )
    bridge = r"[^.;\n]{0,120}"
    contextual_patterns = (
        rf"{left}{bridge}{right}{bridge}{fusion_term}",
        rf"{right}{bridge}{left}{bridge}{fusion_term}",
        rf"{left}{bridge}{fusion_term}{bridge}{right}",
        rf"{right}{bridge}{fusion_term}{bridge}{left}",
        rf"{fusion_term}{bridge}{left}{bridge}{right}",
        rf"{fusion_term}{bridge}{right}{bridge}{left}",
    )
    return any(re.search(pattern, text) for pattern in contextual_patterns)


def _pair_matches_identities(
    pair: Set[str], five_identity: Set[str], three_identity: Set[str]
) -> bool:
    """True when a 2-symbol (or degenerate 1-symbol) notation pair is fully
    explained as "one symbol belonging to the five-side gene identity"
    paired with "one symbol belonging to the three-side gene identity" —
    generalizes the original literal set-equality check
    (`pair == {five_prime, three_prime}`) to identity sets that may contain
    more than one symbol (aliases) and may be equal to each other
    (five_prime == three_prime, i.e. a self-fusion query).
    """
    if len(pair) == 1:
        (only,) = pair
        # A degenerate single-symbol notation (e.g. "KAT6A-KAT6A") only
        # represents the requested pair when that one symbol belongs to
        # BOTH sides' identity — true self-fusion notation.
        return only in five_identity and only in three_identity
    a, b = tuple(pair)
    return (a in five_identity and b in three_identity) or (
        a in three_identity and b in five_identity
    )


def _notation_guard_rejects(
    text: str, five_identity: Set[str], three_identity: Set[str]
) -> bool:
    """False-positive guard: True when the text contains an explicit fusion-
    notation pair (e.g. "MYB-NFIB") that overlaps the five/three gene
    identities but isn't itself a valid pairing of them — i.e. the record
    explicitly names a different fusion involving one of these gene
    identities, so a looser contextual co-occurrence match shouldn't be
    trusted. `five_identity`/`three_identity` are each the full set of
    symbols (literal + any aliases, as applicable) that refer to that ONE
    gene, so an alias form (e.g. MOZ) is correctly recognized as the same
    identity as its canonical symbol (KAT6A) when checking for conflicts —
    a notation pairing MOZ with an unrelated third gene still flags a
    conflict for KAT6A. Symbol sets are expected to be upper-cased already.
    """
    requested = five_identity | three_identity
    for notation_pair in _fusion_notation_pairs(text):
        pair = set(notation_pair)
        if (pair & requested) and not _pair_matches_identities(pair, five_identity, three_identity):
            return True
    return False


def _match_fusion_evidence(
    record: LiteratureRecord,
    fusion: str,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> Optional[List[Tuple[str, str]]]:
    """Return alias-match detail if `record` explicitly connects both fusion
    partners, else None.

    The literal submitted/current HGNC symbols are always tried first, and
    that literal path — direct match, false-positive guard, contextual match
    — is evaluated using ONLY the literal pair as each side's identity
    (never the alias-expanded identity), exactly reproducing the original
    literal-only matcher's output and precedence regardless of whether
    aliases were supplied — including correct handling of a self-fusion
    query (five_prime == three_prime), where the guard must recognize an
    unrelated notation pair like "KAT6A-TIF2" as conflicting rather than
    treating it as satisfying "the requested pair" just because it shares
    one symbol with both (identical) sides. An alias combination mentioned
    elsewhere in the text (e.g. "MOZ-TIF2", an unrelated fusion) must never
    affect whether the literal pair matches.

    HGNC alias/synonym forms for either partner (e.g. legacy KAT6A names
    MOZ/MYST3/ZNF220) are tried only as a fallback once the literal form
    fails to match entirely. The false-positive guard for this fallback uses
    each gene's FULL alias-expanded identity (all of five_options as one
    identity, all of three_options as the other) — not just the specific
    alias combination currently being attempted — so an unrelated notation
    naming any alias of a partner (e.g. "MOZ-TIF2", where MOZ is KAT6A's
    alias) is recognized as a conflict for that gene regardless of which
    alias spelling the candidate combination under test happens to use.
    Return value: None for no match, [] for a literal match, or a non-empty
    list of (canonical_gene, alias_used) pairs for an alias match.
    """
    five_prime, three_prime = split_fusion(fusion)
    if not five_prime or not three_prime:
        return None

    five_options = _partner_symbol_options(five_prime, five_aliases)
    three_options = _partner_symbol_options(three_prime, three_aliases)

    text = f"{record.title} {record.abstract}".upper()

    # --- Literal path: identities are exactly the single literal symbol on
    # each side, never the alias-expanded identity. ---
    if _fusion_direct_match(text, five_prime, three_prime):
        return []
    literal_guard_rejects = _notation_guard_rejects(
        text, {five_prime.strip().upper()}, {three_prime.strip().upper()}
    )
    if not literal_guard_rejects and _fusion_contextual_match(text, five_prime, three_prime):
        return []

    # --- Alias fallback: only reached once the literal path has fully
    # failed to match. ---
    def _alias_pairs(five: str, three: str) -> List[Tuple[str, str]]:
        pairs: List[Tuple[str, str]] = []
        if five != five_prime:
            pairs.append((five_prime, five))
        if three != three_prime:
            pairs.append((three_prime, three))
        return pairs

    for five in five_options:
        for three in three_options:
            if five == five_prime and three == three_prime:
                continue
            if _fusion_direct_match(text, five, three):
                return _alias_pairs(five, three)

    five_identity = {s.strip().upper() for s in five_options}
    three_identity = {s.strip().upper() for s in three_options}
    alias_guard_rejects = _notation_guard_rejects(text, five_identity, three_identity)
    if not alias_guard_rejects:
        for five in five_options:
            for three in three_options:
                if five == five_prime and three == three_prime:
                    continue
                if _fusion_contextual_match(text, five, three):
                    return _alias_pairs(five, three)

    return None


def record_discusses_exact_fusion(
    record: LiteratureRecord,
    fusion: str,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> bool:
    """Require the cited record to explicitly connect both partners as one fusion,
    checking literal HGNC symbols first and HGNC aliases (when supplied) as a
    fallback."""
    return _match_fusion_evidence(record, fusion, five_aliases, three_aliases) is not None


def fusion_evidence_alias_match(
    record: LiteratureRecord,
    fusion: str,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> Optional[List[Tuple[str, str]]]:
    """Alias-match detail for a SINGLE record's own text (see
    _match_fusion_evidence): None for no match, [] for a literal match, a
    non-empty list of (gene, alias) pairs for an alias match.

    Use this — not the PMID-keyed fusion_evidence_alias_matches below —
    whenever correctness must not assume PMID uniqueness across the records
    being checked (e.g. re-verifying stored evidence cards one at a time),
    since two different records can legitimately or erroneously share a
    PMID and must each be judged on their own title/abstract text.
    """
    return _match_fusion_evidence(record, fusion, five_aliases, three_aliases)


def _filter_exact_fusion_records(
    records: List[LiteratureRecord],
    fusion: str,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> List[LiteratureRecord]:
    filtered = [
        record
        for record in records
        if record_discusses_exact_fusion(record, fusion, five_aliases, three_aliases)
    ]
    dropped = len(records) - len(filtered)
    if dropped:
        logger.info(
            "Filtered %d PubMed record(s) that did not explicitly discuss %s",
            dropped,
            fusion,
        )
    return filtered


def fusion_evidence_alias_matches(
    records: List[LiteratureRecord],
    fusion: str,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> Dict[str, List[Tuple[str, str]]]:
    """pmid -> alias-match detail (as returned by _match_fusion_evidence) for
    every record that matches, so callers can label alias-only matches
    without re-running the matcher one record at a time.

    CAUTION: keyed by PMID, so this collapses to one result per PMID — only
    safe when `records` is already known to have unique PMIDs (true for a
    fresh PubMed retrieval, which dedupes PMIDs before fetching). For
    anything that can't guarantee PMID uniqueness (e.g. re-verifying already-
    stored evidence cards, where the schema permits duplicate PMIDs across
    cards), use fusion_evidence_alias_match per record instead — a shared
    PMID must never let one record's match result leak onto another
    record's differing title/abstract text.
    """
    matches: Dict[str, List[Tuple[str, str]]] = {}
    for record in records:
        match = _match_fusion_evidence(record, fusion, five_aliases, three_aliases)
        if match is not None:
            matches[record.pmid] = match
    return matches


# Gene co-occurrence search (issue #166). PubMed's phrase index does not match
# "GENE1::GENE2" text, so a paper that writes a fusion only in "::" form is
# invisible to the quoted pair phrases above. This non-phrase [tiab] search
# finds any paper naming both partners (or their HGNC aliases) next to a fusion
# word; _match_fusion_evidence stays the precision gate for every candidate.
_COOCCURRENCE_FUSION_TERMS = (
    "(fusion*[tiab] OR rearrang*[tiab] OR translocation*[tiab] OR chimer*[tiab])"
)
# The co-occurrence query only needs both genes plus a fusion word, so for a
# well-studied pair (e.g. two genes that are each fused to many partners) its
# relevance-ranked hits contain many co-mentions that the strict pair check
# discards. 3x the phrase retmax (60 at the default 20) leaves room for true
# pair papers ranked below those, while the merged PMID set stays inside one
# 200-PMID efetch POST. (For IRF2BP2::RUNX2 it is the alias-expanded PHRASE
# query whose top 20 missed true matches; this query returns all five.)
_COOCCURRENCE_RETMAX_MULTIPLIER = 3
# Characters that cannot be safely quoted inside a PubMed [tiab] term, and a
# requirement for at least one letter/digit, so "." intergenic placeholders and
# other punctuation-only partners never become a co-occurrence clause.
_UNQUOTABLE_QUERY_TERM = re.compile(r'["()\[\]]')
_QUERY_TERM_HAS_ALNUM = re.compile(r"[A-Za-z0-9]")


def _queryable_symbol(symbol: str) -> bool:
    symbol = symbol.strip()
    return bool(_QUERY_TERM_HAS_ALNUM.search(symbol)) and not _UNQUOTABLE_QUERY_TERM.search(symbol)


def _partner_tiab_clause(gene: Optional[str], aliases: Optional[List[str]]) -> Optional[str]:
    """`("G"[tiab] OR "ALIAS"[tiab] ...)` for one partner, or None when the
    partner's own symbol is empty or punctuation-only. Aliases are capped and
    junk-filtered exactly like the phrase query; [tiab] is case-insensitive, so
    case-only alias duplicates are dropped."""
    gene = (gene or "").strip()
    if not _queryable_symbol(gene):
        return None
    options: List[str] = []
    seen: Set[str] = set()
    for option in _partner_symbol_options(gene, _query_aliases(aliases)):
        option = option.strip()
        if option.upper() in seen or not _queryable_symbol(option):
            continue
        seen.add(option.upper())
        options.append(option)
        if len(options) > _MAX_QUERY_ALIASES_PER_PARTNER:
            break
    return "(" + " OR ".join(f'"{option}"[tiab]' for option in options) + ")"


def _fusion_cooccurrence_query(
    fusion: str,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> Optional[str]:
    five_prime, three_prime = split_fusion(fusion)
    five_clause = _partner_tiab_clause(five_prime, five_aliases)
    three_clause = _partner_tiab_clause(three_prime, three_aliases)
    if not five_clause or not three_clause:
        return None
    return f"{five_clause} AND {three_clause} AND {_COOCCURRENCE_FUSION_TERMS}"


# Strict pair check for records found ONLY by the co-occurrence search (#166
# review). Its bridges are tight on purpose: "ALK fusion and MYC amplification",
# "fusion events involving ALK, RET, ROS1" and "ALK rearrangements and RET
# rearrangements" name both genes near a fusion word but not as one fusion.
_STRICT_COLON_SEPARATOR = r"\s*::+\s*"
_STRICT_PAIR_SEPARATOR = r"\s*(?:--|[-/‐-―−﹘﹣－])\s*"
_STRICT_FUSION_NOUN = r"(?:FUSION|REARRANGEMENT|TRANSLOCATION|CHIMERA)(?:\s+(?:GENE|TRANSCRIPT|PROTEIN))?"
_STRICT_SINGULAR_FUSION_NOUN = r"(?:FUSION|REARRANGEMENT|TRANSLOCATION|CHIMERA)(?![A-Z0-9\-])"
# List/alternative connectors, plus fusion-notation separators: a pair span
# glued to another gene-like token by any of these is one member of a list
# ("ROS1, ALK and RET", "ALK and RET or ROS1", "ALK/ROS1/RET") or of another
# notation ("ETV6::NTRK3 and ALK fusion"), not one named fusion.
_LIST_CONNECTOR = (
    r"(?:,|;|&|\+|::+|--|[-/‐-―−﹘﹣－]"
    r"|\bAND\s*/\s*OR\b|\bAND\b|\bOR\b|\bNOR\b|\bPLUS\b|\bVERSUS\b|\bVS\b\.?|\bAS\s+WELL\s+AS\b)"
)
_LIST_FOLLOWING = re.compile(
    rf"\s*(?:GENES?\s*)?{_LIST_CONNECTOR}\s*(?:THE\s+)?([A-Za-z0-9][A-Za-z0-9\-]*)", re.I
)
_LIST_PRECEDING = re.compile(rf"([A-Za-z0-9][A-Za-z0-9\-]*)\s*{_LIST_CONNECTOR}\s*(?:THE\s+)?$", re.I)


def _gene_like_token(token: str, known: Set[str]) -> bool:
    """Original-case token that reads as a gene symbol: a requested symbol or
    alias, or a token with an uppercase letter and either no lowercase letters
    (ROS1, MYC, NTRK1) or a digit (PEBP2aA1). Ordinary words never qualify."""
    token = token.strip("-")
    if len(token) < 2:
        return False
    if token.upper() in known:
        return True
    if not any(ch.isupper() for ch in token):
        return False
    return not any(ch.islower() for ch in token) or any(ch.isdigit() for ch in token)


def _pair_in_list_context(text: str, match: "re.Match[str]", known: Set[str]) -> bool:
    before = _LIST_PRECEDING.search(text[: match.start("g1")])
    if before and _gene_like_token(before.group(1), known):
        return True
    after = _LIST_FOLLOWING.match(text, match.end("g2"))
    return bool(after and _gene_like_token(after.group(1), known))


def _strict_pair_text_match(text: str, first: str, second: str, known: Set[str]) -> bool:
    """True when `text` (original case) names first/second as one explicit pair.

    "G1::G2" is unambiguous fusion notation and is accepted wherever it
    appears. Every other form is accepted only when the pair is not part of a
    list or alternative (see _pair_in_list_context)."""
    a = _gene_boundary_pattern(first)
    b = _gene_boundary_pattern(second)
    for left, right in ((a, b), (b, a)):
        g1, g2 = rf"(?P<g1>{left})", rf"(?P<g2>{right})"
        if re.search(rf"{g1}{_STRICT_COLON_SEPARATOR}{g2}", text, re.I):
            return True
        patterns = (
            # G1-G2, G1--G2, G1/G2, G1–G2 (t(...) G1/G2 included).
            rf"{g1}{_STRICT_PAIR_SEPARATOR}{g2}",
            # fusion of / between / involving (the) G1 (gene) and / with / to (the) G2
            rf"{_STRICT_FUSION_NOUN}\s+(?:OF|BETWEEN|INVOLVING)\s+(?:THE\s+)?{g1}"
            rf"(?:\s+GENES?)?\s+(?:AND|WITH|TO)\s+(?:THE\s+)?{g2}",
            # G1 and / with G2 (gene(s)) fusion — singular noun only.
            rf"{g1}\s+(?:AND|WITH)\s+{g2}(?:\s+GENES?)?\s+{_STRICT_SINGULAR_FUSION_NOUN}",
        )
        for pattern in patterns:
            for match in re.finditer(pattern, text, re.I):
                if not _pair_in_list_context(text, match, known):
                    return True
    return False


def strict_fusion_pair_match(
    record: LiteratureRecord,
    fusion: str,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> bool:
    """Explicit-pair check over every symbol/alias combination of the partners."""
    five_prime, three_prime = split_fusion(fusion)
    if not five_prime or not three_prime:
        return False
    five_options = [o for o in _partner_symbol_options(five_prime, five_aliases) if o.strip()]
    three_options = [o for o in _partner_symbol_options(three_prime, three_aliases) if o.strip()]
    known = {o.strip().upper() for o in [*five_options, *three_options]}
    text = f"{record.title} {record.abstract}"
    return any(
        _strict_pair_text_match(text, five, three, known)
        for five in five_options
        for three in three_options
    )


def _fusion_evidence_search_plan(
    fusion: str,
    tumor_type: Optional[str] = None,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> List[Tuple[str, bool, bool]]:
    """Ordered, deduped (query, tumor_scoped, cooccurrence) searches.

    Exact-pair phrase searches come first (tumor-scoped, then any-tumor), then
    the gene co-occurrence searches in the same order, so PMIDs merge in a
    deterministic precision-first order.
    """
    variants = _fusion_query_variants(fusion, five_aliases, three_aliases)
    if not variants:
        return []
    tumor_fragment = _tumor_type_query_fragment(tumor_type) if tumor_type else None
    variant_fragment = " OR ".join(f'"{variant}"' for variant in variants)
    plan: List[Tuple[str, bool, bool]] = []
    if tumor_fragment:
        plan.append((f"({variant_fragment}) AND {tumor_fragment}", True, False))
    plan.append((
        f"({variant_fragment}) AND (fusion OR rearrangement OR translocation) AND "
        "(cancer OR tumor OR carcinoma OR neoplasm)",
        False,
        False,
    ))
    cooccurrence = _fusion_cooccurrence_query(fusion, five_aliases, three_aliases)
    if cooccurrence:
        if tumor_fragment:
            plan.append((f"{cooccurrence} AND {tumor_fragment}", True, True))
        plan.append((cooccurrence, False, True))
    deduped: Dict[str, Tuple[str, bool, bool]] = {}
    for entry in plan:
        deduped.setdefault(entry[0], entry)
    return list(deduped.values())


def _fusion_evidence_queries(
    fusion: str,
    tumor_type: Optional[str] = None,
    five_aliases: Optional[List[str]] = None,
    three_aliases: Optional[List[str]] = None,
) -> List[str]:
    return [
        query
        for query, _scoped, _cooccurrence in _fusion_evidence_search_plan(
            fusion, tumor_type, five_aliases, three_aliases
        )
    ]


def _novelty_record_count(records: List[LiteratureRecord]) -> int:
    count = 0
    for record in records:
        text = f"{record.title} {record.abstract}".lower()
        if any(term in text for term in _NOVEL_FUSION_TERMS):
            count += 1
    return count


def _fusion_evidence_type(record: LiteratureRecord) -> str:
    combined = f"{record.title} {record.abstract}".lower()
    publication_types = {value.lower() for value in record.publication_types}
    if any("clinical trial" in value for value in publication_types):
        return "clinical"
    if any(term in combined for term in ("patient", "cohort", "survival", "response", "therapy")):
        return "clinical"
    if any(term in combined for term in ("cell line", "xenograft", "knockdown", "inhibitor")):
        return "functional"
    if any(term in combined for term in ("case report", "first report", "novel fusion")):
        return "case_report"
    return "fusion"


def _record_quote(record: LiteratureRecord) -> Optional[str]:
    text = record.abstract.strip()
    if not text:
        return None
    sentence = text.split(". ", 1)[0].strip()
    if sentence and not sentence.endswith("."):
        sentence += "."
    return sentence[:320] or None


def _build_fusion_evidence_cards(
    fusion: str,
    records: List[LiteratureRecord],
    alias_matches: Optional[Dict[str, List[Tuple[str, str]]]] = None,
    limit: int = 5,
    requested_tumor_terms: Optional[Dict[str, List[str]]] = None,
) -> List[FusionEvidenceCard]:
    alias_matches = alias_matches or {}
    requested_tumor_terms = requested_tumor_terms or {}
    cards: List[FusionEvidenceCard] = []
    for record in records[:limit]:
        evidence_type = _fusion_evidence_type(record)
        record_alias_matches = alias_matches.get(record.pmid, [])
        matched_via_alias = bool(record_alias_matches)
        selected_reason = (
            f"Explicitly discussed the exact fusion pair as {evidence_type.replace('_', ' ')} evidence."
        )
        if matched_via_alias:
            alias_note = ", ".join(f"{alias} ({gene})" for gene, alias in record_alias_matches)
            selected_reason += f" Matched via legacy/alias gene symbol: {alias_note}."
        if record.journal in _HIGH_IMPACT_JOURNALS:
            selected_reason += " High-impact journal signal."
        cards.append(
            FusionEvidenceCard(
                fusion=fusion,
                pmid=record.pmid,
                title=record.title,
                journal=record.journal,
                publication_types=list(record.publication_types),
                is_preprint=is_preprint_publication(record.publication_types),
                evidence_type=evidence_type,
                selected_reason=selected_reason,
                quote=_record_quote(record),
                abstract=record.abstract or None,
                matched_via_alias=matched_via_alias,
                alias_matches=[
                    AliasMatch(gene=gene, alias=alias) for gene, alias in record_alias_matches
                ],
                requested_tumor_terms=list(requested_tumor_terms.get(record.pmid, [])),
            )
        )
    return cards


def fusion_literature_scope(
    tumor_type: Optional[str], retained_count: int, requested_tumor_count: int,
) -> str:
    """literature_scope for a successful retrieval; see FusionEvidenceResult."""
    if not retained_count:
        return "no_literature"
    if not (tumor_type or "").strip():
        return "any_tumor"
    return "requested_tumor" if requested_tumor_count else "other_or_unspecified"


def fusion_evidence_scope_note(
    *,
    tumor_type: Optional[str],
    literature_scope: Optional[str],
    retained_count: int,
    requested_tumor_count: int,
) -> str:
    """Sentence appended to the interpretation saying whether papers mention the requested tumor."""
    if literature_scope == "requested_tumor":
        return (
            f" Papers mentioning {tumor_type} in the title or abstract: "
            f"{requested_tumor_count} of {retained_count}."
        )
    if literature_scope == "other_or_unspecified":
        return f" None of the retrieved papers mention {tumor_type}."
    return ""


def _fusion_evidence_interpretation(
    *,
    fusion: str,
    tumor_type: Optional[str],
    records: List[LiteratureRecord],
    well_supported: bool,
    literature_scope: Optional[str],
    requested_tumor_count: int,
) -> str:
    novelty_count = _novelty_record_count(records)
    scope_note = fusion_evidence_scope_note(
        tumor_type=tumor_type,
        literature_scope=literature_scope,
        retained_count=len(records),
        requested_tumor_count=requested_tumor_count,
    )
    if well_supported:
        return (
            f"{fusion} has {len(records)} non-retracted PubMed record(s) from "
            "fusion-evidence searches, suggesting this is a studied fusion event rather than a "
            f"single novelty-only report.{scope_note}"
        )
    if records:
        novelty_note = " Most retrieved records look novelty or case-report driven." if novelty_count else ""
        return (
            f"{fusion} has {len(records)} non-retracted PubMed record(s) from "
            f"fusion-evidence searches, below the well-supported threshold.{novelty_note}{scope_note}"
        )
    return f"No non-retracted PubMed records were found for {fusion} fusion-evidence searches."


def _fusion_evidence_cache_key(
    fusion: str, tumor_type: Optional[str], max_results: int, strict: bool = False,
) -> str:
    # Strict (validated) results live under their own key; lenient keys are unchanged.
    # The strict version token retires payloads cached under older strict rules.
    extra: Dict[str, Any] = {"strict": FUSION_GFO_STRICT_CACHE_VERSION} if strict else {}
    return "fusion_evidence:" + json.dumps(
        {
            **extra,
            "fusion": fusion.strip(),
            "tumor_type": normalize_tumor_identity(tumor_type),
            "max_results": max_results,
            "min_papers": settings.min_papers_for_strong_association,
            "exact_fusion_filter_version": 2,
            "retraction_filter_version": 2,
            "alias_expansion_version": 3,
            "partial_search_version": 2,
            # 1: gene co-occurrence [tiab] search alongside exact-pair phrases
            # (#166); also recomputes pre-b16374b "no records" entries.
            # 2: co-occurrence-only records must pass the strict pair check.
            # 3: strict pair check rejects pairs inside a gene list/alternative.
            "cooccurrence_search_version": 3,
            # 1: literature_scope / requested_tumor_pmids / requested_tumor_terms.
            # 2: hyphen-aware word edges; case-independent free-text abbreviations.
            # 3: Unicode dashes and "non " guarded like "-"; B-ALL/T-ALL aliases.
            # 4: compatibility dashes, soft hyphen as "-", dash-folded identity, "non- ".
            # 5: remove internal soft hyphens while retaining guards and exclusions.
            # 6: exclusions and edge guards from either soft-hyphen normalization veto a span.
            "tumor_scope_version": 6,
        },
        sort_keys=True,
    )


class _PartialFusionEvidence(Exception):
    """Carry a usable result through cached_call without writing it to Redis."""

    def __init__(self, result: FusionEvidenceResult):
        self.result = result
        super().__init__("Partial fusion evidence must not be cached")


async def retrieve_fusion_evidence(
    fusion: str,
    tumor_type: Optional[str] = None,
    max_results: Optional[int] = None,
    force_refresh: bool = False,
    strict: bool = False,
) -> FusionEvidenceResult:
    """Return deterministic fusion-level PubMed evidence for exact gene-pair queries.

    strict validates every PubMed search and fetch response: a malformed or
    errored response counts as a failed search (so the result is partial or
    failed and never cached) instead of as an empty result. Strict results are
    cached separately from lenient ones."""
    five_prime, three_prime = split_fusion(fusion)
    if any(is_intergenic_partner(partner) for partner in (five_prime, three_prime) if partner):
        return FusionEvidenceResult(
            fusion=fusion,
            tumor_type=tumor_type,
            retrieval_status="skipped",
            interpretation=(
                "Exact-pair evidence was skipped: an intergenic breakpoint has no gene partner, "
                "so no two-gene pair exists."
            ),
        )
    submitted = fusion
    if has_accession_identifier(fusion):
        # PubMed knows symbols, not Ensembl IDs or RefSeq accessions: query the resolved pair.
        reading = await read_gene_input(fusion)
        if reading.errors:
            return FusionEvidenceResult(
                fusion=fusion,
                tumor_type=tumor_type,
                interpretation="Fusion evidence was not retrieved: " + " ".join(reading.errors),
                # No search ran, so an empty result is not evidence of missing literature.
                retrieval_status="failed",
            )
        fusion = reading.canonical
    max_results = max_results or settings.fusion_evidence_max_results
    cache_key = _fusion_evidence_cache_key(fusion, tumor_type, max_results, strict=strict)

    async def _compute() -> dict:
        notes: List[str] = []
        result = await _retrieve_fusion_evidence_uncached(
            fusion,
            tumor_type=tumor_type,
            max_results=max_results,
            **({"strict": True, "notes": notes} if strict else {}),
        )
        if result.partial:
            result._pubmed_warnings = list(dict.fromkeys(notes))
            raise _PartialFusionEvidence(result)
        payload = result.model_dump()
        if strict:
            # Kept in the cached payload (only under the strict key) so cache hits
            # still report it; popped before building the result.
            payload["pubmed_incomplete"] = list(dict.fromkeys(notes))
        return payload

    try:
        payload = await cached_call(
            cache_key,
            _compute,
            ttl_seconds=settings.fusion_evidence_cache_ttl_seconds,
            force_refresh=force_refresh,
            # Lenient calls keep their original call shape.
            **({"ttl_for": incomplete_ttl} if strict else {}),
        )
        pubmed_warnings = payload.pop("pubmed_incomplete", None) or []
        result = FusionEvidenceResult(**payload)
        result._pubmed_warnings = pubmed_warnings
    except _PartialFusionEvidence as exc:
        result = exc.result
    if fusion != submitted:
        result.input = submitted
    return result


async def _retrieve_fusion_evidence_uncached(
    fusion: str,
    tumor_type: Optional[str],
    max_results: int,
    strict: bool = False,
    notes: Optional[List[str]] = None,
) -> FusionEvidenceResult:
    five_prime, three_prime = split_fusion(fusion)
    five_aliases: List[str] = []
    three_aliases: List[str] = []
    if five_prime and three_prime:
        five_aliases, three_aliases = await resolve_fusion_partner_aliases(five_prime, three_prime)

    plan = _fusion_evidence_search_plan(fusion, tumor_type, five_aliases, three_aliases)
    if not plan:
        return FusionEvidenceResult(
            fusion=fusion,
            tumor_type=tumor_type,
            interpretation="Fusion evidence is only available for two-partner fusion inputs.",
        )

    client = _get_ncbi_client()
    # Lenient calls keep their original signature (and cache keys).
    ncbi_options: Dict[str, Any] = {"strict": True, "notes": notes} if strict else {}
    cooccurrence_retmax = max_results * _COOCCURRENCE_RETMAX_MULTIPLIER
    search_results = await asyncio.gather(
        *[
            _esearch(query, cooccurrence_retmax if cooccurrence else max_results, client, **ncbi_options)
            for query, _scoped, cooccurrence in plan
        ],
        return_exceptions=True,
    )
    for result in search_results:
        if isinstance(result, BaseException) and not isinstance(result, Exception):
            raise result
    failures = [result for result in search_results if isinstance(result, Exception)]
    for failure in failures:
        logger.warning("Fusion evidence for %s: %s", fusion, pubmed_error_message(failure))
    if len(failures) == len(plan):
        raise failures[0]
    tumor_search_failed = any(
        scoped and isinstance(result, Exception)
        for (_query, scoped, _cooccurrence), result in zip(plan, search_results)
    )
    # PMIDs returned by an exact-pair phrase search keep the existing matcher;
    # co-occurrence-only PMIDs must also pass strict_fusion_pair_match.
    phrase_pmids: Set[str] = {
        pmid
        for (_query, _scoped, cooccurrence), result in zip(plan, search_results)
        if not cooccurrence and not isinstance(result, BaseException)
        for pmid in result
    }
    pmid_lists = [result for result in search_results if not isinstance(result, BaseException)]
    seen_pmids: Set[str] = set()
    pmids: List[str] = []
    for pmid_list in pmid_lists:
        for pmid in pmid_list:
            if pmid not in seen_pmids:
                seen_pmids.add(pmid)
                pmids.append(pmid)
    records = await _efetch(pmids, client, **ncbi_options)

    records = _filter_retracted_records(records)
    alias_matches = fusion_evidence_alias_matches(records, fusion, five_aliases, three_aliases)
    for record in records:
        if (
            record.pmid in alias_matches
            and record.pmid not in phrase_pmids
            and not strict_fusion_pair_match(record, fusion, five_aliases, three_aliases)
        ):
            del alias_matches[record.pmid]
    matched_records = [record for record in records if record.pmid in alias_matches]
    dropped = len(records) - len(matched_records)
    if dropped:
        logger.info(
            "Filtered %d PubMed record(s) that did not explicitly discuss %s",
            dropped,
            fusion,
        )
    alias_only_count = sum(1 for match in alias_matches.values() if match)
    if alias_only_count:
        logger.info(
            "%d of %d PubMed record(s) for %s matched only via an HGNC alias",
            alias_only_count,
            len(matched_records),
            fusion,
        )
    records = _rank_records(matched_records)
    novelty_count = _novelty_record_count(records)
    well_supported = (
        len(records) >= settings.min_papers_for_strong_association
        and novelty_count < len(records)
    )
    # Classify every retained record, not just the carded ones. Membership in
    # the tumor-scoped search is not used: PubMed can match MeSH/full-text
    # fields we never see, so only a title/abstract mention counts.
    requested_tumor_terms = {
        record.pmid: terms
        for record in records
        if (terms := requested_tumor_terms_in_record(record, tumor_type))
    }
    requested_tumor_pmids = [record.pmid for record in records if record.pmid in requested_tumor_terms]
    literature_scope = fusion_literature_scope(tumor_type, len(records), len(requested_tumor_pmids))
    if failures and (not records or tumor_search_failed):
        literature_scope = None
    failure_note = ""
    if failures:
        failure_note = (
            "One search failed" if len(failures) == 1
            else f"{len(failures)} of {len(plan)} searches failed"
        ) + f": {pubmed_error_message(failures[0])}"
    if failures and not records:
        # Never claim "no records found" when part of the lookup did not run.
        interpretation = (
            f"Fusion evidence lookup for {fusion} is incomplete. {failure_note}. "
            "The searches that completed retained no matching records, so this does "
            "not show that no literature exists; retry the lookup."
        )
    else:
        interpretation = _fusion_evidence_interpretation(
            fusion=fusion,
            tumor_type=tumor_type,
            records=records,
            well_supported=well_supported,
            literature_scope=literature_scope,
            requested_tumor_count=len(requested_tumor_pmids),
        )
        if failures:
            interpretation += f" {failure_note}; results are partial."
    return FusionEvidenceResult(
        fusion=fusion,
        tumor_type=tumor_type,
        well_supported=well_supported,
        retrieved_count=len(records),
        pmids=[record.pmid for record in records],
        interpretation=interpretation,
        partial=bool(failures),
        evidence_cards=_build_fusion_evidence_cards(
            fusion, records, alias_matches, requested_tumor_terms=requested_tumor_terms,
        ),
        literature_scope=literature_scope,
        requested_tumor_pmids=requested_tumor_pmids,
    )


# ---------------------------------------------------------------------------
# Fusion partner precedent lookup (on-demand, per gene)
#
# Different question from retrieve_fusion_evidence above: that checks an exact
# fusion pair (e.g. "EML4::ALK"). This checks whether a single partner gene has
# precedent in ANY reported oncogenic fusion — used as a curator-triggered
# follow-up when a gene comes back insufficient_evidence, to see whether a
# fusion partner has known fusion precedent even though this exact pair doesn't
# have direct literature yet.
# ---------------------------------------------------------------------------

def _fusion_partner_precedent_queries(
    gene: str, tumor_type: Optional[str], agnostic: bool
) -> List[str]:
    """Queries biased toward 'has this gene been reported in oncogenic fusions', not
    general cancer relevance.

    When a tumor_type is supplied and agnostic=False, queries are scoped to that tumor
    type only — the prioritized first pass, most relevant to the case at hand. Pass
    agnostic=True (typically as a follow-up once the scoped pass has been reviewed) to
    broaden to any tumor type.
    """
    fusion_terms = '(fusion OR "gene fusion" OR chimeric OR rearrangement OR translocation)'
    if tumor_type and not agnostic:
        tt = _tumor_type_query_fragment(tumor_type)
        return [
            f'"{gene}" AND {fusion_terms} AND {tt}',
            f'"{gene}"[Gene Name] AND {fusion_terms} AND {tt}',
        ]
    return [
        f'"{gene}"[Gene Name] AND {fusion_terms} AND cancer[MeSH Terms]',
        f'"{gene}" AND {fusion_terms} AND (cancer OR tumor OR oncogenic OR malignancy)',
    ]


def _record_has_gene_fusion_precedent(record: LiteratureRecord, gene: str) -> bool:
    """Keep broad PubMed hits only when the queried gene is actually tied to fusion language."""
    normalized_gene = re.escape(gene.strip().upper())
    if not normalized_gene:
        return False

    text = f"{record.title} {record.abstract}".upper()
    gene_pattern = re.compile(rf"(?<![A-Z0-9]){normalized_gene}(?![A-Z0-9])")
    direct_precedent_pattern = re.compile(
        rf"(?<![A-Z0-9]){normalized_gene}(?![A-Z0-9])[-\s]+"
        r"(FUSION|FUSIONS|REARRANGEMENT|REARRANGEMENTS|TRANSLOCATION|TRANSLOCATIONS|REARRANGED)"
        rf"|(FUSION|FUSIONS|REARRANGEMENT|REARRANGEMENTS|TRANSLOCATION|TRANSLOCATIONS)\s+"
        rf"(OF|INVOLVING|IN)\s+(?<![A-Z0-9]){normalized_gene}(?![A-Z0-9])"
        rf"|CHIMERIC\s+(?<![A-Z0-9]){normalized_gene}(?![A-Z0-9])"
    )
    fusion_notation_pattern = re.compile(
        rf"(?<![A-Z0-9]){normalized_gene}(?![A-Z0-9])\s*(?:::+|--|[-/])\s*[A-Z0-9]+"
        rf"|[A-Z0-9]+\s*(?:::+|--|[-/])\s*(?<![A-Z0-9]){normalized_gene}(?![A-Z0-9])"
    )

    if fusion_notation_pattern.search(text):
        return True

    return bool(gene_pattern.search(text) and direct_precedent_pattern.search(text))


def _filter_fusion_partner_precedent_records(
    records: List[LiteratureRecord], gene: str
) -> List[LiteratureRecord]:
    return [
        record
        for record in records
        if _record_has_gene_fusion_precedent(record, gene)
    ]


def _fusion_partner_evidence_cards(records: List[LiteratureRecord], limit: int = 5) -> List[EvidenceCard]:
    cards: List[EvidenceCard] = []
    for record in records[:limit]:
        evidence_type = _fusion_evidence_type(record)
        selected_reason = (
            f"Matched a fusion-precedent PubMed query as {evidence_type.replace('_', ' ')} evidence."
        )
        if record.journal in _HIGH_IMPACT_JOURNALS:
            selected_reason += " High-impact journal signal."
        cards.append(
            EvidenceCard(
                pmid=record.pmid,
                title=record.title,
                journal=record.journal,
                publication_types=list(record.publication_types),
                is_preprint=is_preprint_publication(record.publication_types),
                evidence_type=evidence_type,
                selected_reason=selected_reason,
                quote=_record_quote(record),
                abstract=record.abstract or None,
            )
        )
    return cards


def _fusion_partner_interpretation(
    gene: str, tumor_type: Optional[str], agnostic: bool, records: List[LiteratureRecord]
) -> str:
    if tumor_type and not agnostic:
        scope_note = f" in {tumor_type}"
    elif agnostic:
        scope_note = " across other tumor types"
    else:
        scope_note = ""
    if records:
        return (
            f"{gene} has {len(records)} non-retracted PubMed record(s) discussing oncogenic "
            f"fusions{scope_note}, suggesting precedent as a fusion partner."
        )
    return f"No non-retracted PubMed records were found for {gene} in oncogenic fusions{scope_note}."


async def _retrieve_fusion_partner_records(
    gene: str,
    tumor_type: Optional[str],
    agnostic: bool,
    max_results: int,
    strict: bool = False,
    notes: Optional[List[str]] = None,
) -> List[LiteratureRecord]:
    """Cached, Tier-1-only retrieval — no Tier 2 agentic fallback, since this is an
    optional curator-triggered follow-up rather than part of the core annotation.

    strict raises NCBIResponseError on a malformed PubMed response instead of
    treating it as "no precedent", so nothing is cached. Incomplete responses
    accepted after retries are recorded in the cached payload (and in `notes`),
    which is then cached with the short TTL."""
    key_fields: Dict[str, Any] = {
        "gene": gene.strip().upper(),
        "tumor_type": (
            " ".join((tumor_type or "").strip().lower().split()) if tumor_type and not agnostic else None
        ),
        "agnostic": agnostic,
        "max_results": max_results,
    }
    if strict:
        key_fields["strict"] = FUSION_GFO_STRICT_CACHE_VERSION  # retires older strict payloads
    cache_key = "fusion_partner_evidence:" + json.dumps(key_fields, sort_keys=True)

    async def _compute() -> Any:
        queries = _fusion_partner_precedent_queries(gene, tumor_type, agnostic)
        client = _get_ncbi_client()
        computed_notes: List[str] = []
        # Lenient calls keep their original signature (and cache keys).
        esearch_options: Dict[str, Any] = {"strict": True, "notes": computed_notes} if strict else {}
        pmid_lists = await asyncio.gather(*[_esearch(q, max_results, client, **esearch_options) for q in queries])
        seen_pmids: Set[str] = set()
        pmids: List[str] = []
        for pmid_list in pmid_lists:
            for pmid in pmid_list:
                if pmid not in seen_pmids:
                    seen_pmids.add(pmid)
                    pmids.append(pmid)
        records = await _efetch(pmids, client, **esearch_options)
        records = _rank_records(
            _filter_fusion_partner_precedent_records(
                _filter_retracted_records(records),
                gene,
            )
        )
        dumped = [record.model_dump() for record in records]
        if not strict:
            return dumped
        return {"records": dumped, "pubmed_incomplete": list(dict.fromkeys(computed_notes))}

    payload = await cached_call(
        cache_key, _compute, ttl_seconds=settings.fusion_partner_evidence_cache_ttl_seconds,
        **({"ttl_for": incomplete_ttl} if strict else {}),
    )
    if strict:
        if notes is not None:
            notes.extend(payload.get("pubmed_incomplete") or [])
        payload = payload["records"]
    return [LiteratureRecord(**record) for record in payload]


async def retrieve_fusion_partner_evidence(
    gene: str,
    tumor_type: Optional[str] = None,
    agnostic: bool = False,
    exclude_pmids: Optional[Set[str]] = None,
    max_results: Optional[int] = None,
    strict: bool = False,
) -> FusionPartnerEvidenceResult:
    """
    Return deterministic evidence for whether `gene` has precedent as an oncogenic
    fusion partner, independent of the exact fusion pair under review.

    exclude_pmids lets a follow-up agnostic call report only the PMIDs not already
    surfaced by an earlier tumor-type-scoped call for the same gene.
    """
    max_results = max_results or settings.fusion_partner_evidence_max_results
    exclude = exclude_pmids or set()
    notes: List[str] = []
    records = await _retrieve_fusion_partner_records(
        gene, tumor_type, agnostic, max_results, **({"strict": True, "notes": notes} if strict else {}),
    )
    records = [record for record in records if record.pmid not in exclude]

    scope = "tumor_type_scoped" if (tumor_type and not agnostic) else "all_tumor_types"
    result = FusionPartnerEvidenceResult(
        gene=gene,
        tumor_type=tumor_type,
        scope=scope,
        has_precedent=bool(records),
        retrieved_count=len(records),
        pmids=[record.pmid for record in records],
        interpretation=_fusion_partner_interpretation(gene, tumor_type, agnostic, records),
        evidence_cards=_fusion_partner_evidence_cards(records),
    )
    result._pubmed_warnings = notes
    return result


# ---------------------------------------------------------------------------
# Evidence priority ranking
# ---------------------------------------------------------------------------

_HIGH_IMPACT_JOURNALS: frozenset[str] = frozenset({
    "N Engl J Med", "Lancet", "JAMA", "BMJ", "Nat Med", "Nat Genet",
    "Nature", "Science", "Cell", "Nat Cancer", "Nat Commun",
    "Sci Transl Med", "EMBO J",
    "J Clin Oncol", "Cancer Cell", "Cancer Discov", "Cancer Res",
    "Clin Cancer Res", "Ann Oncol", "Lancet Oncol", "JAMA Oncol",
    "Mol Cancer Ther", "Mol Cancer", "Oncogene", "Cancer Lett",
    "Blood", "Leukemia", "J Hematol Oncol", "Haematologica",
    "Genome Res", "Genome Biol", "Nucleic Acids Res", "Nat Biotechnol",
})

_HUMAN_CLINICAL_TERMS: tuple[str, ...] = (
    "patient", "clinical trial", "cohort", "phase i", "phase ii", "phase iii",
    "randomized", "overall survival", "progression-free", "response rate",
    "tumor biopsy", "case report", "case series",
)
_CELL_LINE_TERMS: tuple[str, ...] = (
    "cell line", "in vitro", "xenograft", "knockdown", "knockout", "overexpression",
    "proliferation", "apoptosis", "transfection", "shRNA", "siRNA", "CRISPR",
)
_MOUSE_MODEL_TERMS: tuple[str, ...] = (
    "mouse model", "transgenic", "in vivo", "tumor formation", "tumor growth",
    "orthotopic", "syngeneic", "genetically engineered",
)


def _record_text(record: LiteratureRecord) -> str:
    return " ".join((record.title, record.abstract, " ".join(record.publication_types))).lower()


def _contains_phrase(text: str, term: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])", text) is not None


def _publication_evidence_rank(record: LiteratureRecord) -> int:
    """0=human clinical, 1=cell line, 2=mouse model, 3=other."""
    text = _record_text(record)
    if any(_contains_phrase(text, t) for t in _HUMAN_CLINICAL_TERMS):
        return 0
    if any(_contains_phrase(text, t) for t in _CELL_LINE_TERMS):
        return 1
    if any(_contains_phrase(text, t) for t in _MOUSE_MODEL_TERMS):
        return 2
    return 3


def _is_high_impact(record: LiteratureRecord) -> bool:
    return record.journal in _HIGH_IMPACT_JOURNALS


def _rank_records(records: List[LiteratureRecord]) -> List[LiteratureRecord]:
    """Sort by evidence tier, then high-impact journal, then recency (descending PMID)."""
    return sorted(
        records,
        key=lambda r: (
            _publication_evidence_rank(r),
            0 if _is_high_impact(r) else 1,
            -(int(r.pmid) if r.pmid.isdigit() else 0),
        ),
    )


def _evidence_priority_queries(subject: str) -> list[str]:
    """Queries that surface human clinical > cell line > mouse model evidence."""
    clinical = " OR ".join(f'"{t}"' for t in _HUMAN_CLINICAL_TERMS[:6])
    cell = " OR ".join(f'"{t}"' for t in _CELL_LINE_TERMS[:6])
    mouse = " OR ".join(f'"{t}"' for t in _MOUSE_MODEL_TERMS[:4])
    return [
        f'"{subject}" AND ({clinical})',
        f'"{subject}" AND ({cell})',
        f'"{subject}" AND ({mouse})',
    ]


# ---------------------------------------------------------------------------
# Shared NCBI helpers (used by both tiers)
# ---------------------------------------------------------------------------

NCBI_RETRY_DEADLINE_SECONDS = 60.0
NCBI_MAX_ATTEMPTS = 3


class NCBIEmbeddedError(httpx.HTTPError):
    """NCBI answered HTTP 200 but the body is an error (e.g. "API rate limit exceeded").

    Subclasses httpx.HTTPError so every existing PubMed failure handler treats it
    like a 429/5xx instead of reading the body as "no papers found".
    """

    def __init__(self, message: str):
        super().__init__(f"NCBI error response: {message}")
        self.message = message

    @property
    def reason(self) -> str:
        if "rate limit" in self.message.lower():
            return "NCBI rate limit"
        return "NCBI error response"


class LiteratureRetrievalError(RuntimeError):
    """PubMed retrieval did not complete, so its (empty or partial) result is not evidence."""


def _ncbi_error_text(value: object) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()[:200]
    return None


def _ncbi_embedded_error(response: httpx.Response) -> Optional[str]:
    """Return the error text NCBI embedded in a 200 response body, if any.

    JSON: a top-level "error"/"ERROR" field (rate-limit payloads, elink/esummary
    errors) or one inside a top-level result object (esearchresult.ERROR).
    "errorlist"/"warninglist" are deliberately ignored: NCBI uses them for a
    legitimate zero-hit search (phrasesnotfound). XML: an <ERROR> root or
    direct child (eSearchResult/eFetchResult ERROR elements).
    """
    text = response.text
    if not isinstance(text, str):
        return None
    text = text.lstrip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        containers = [payload, *(value for value in payload.values() if isinstance(value, dict))]
        for container in containers:
            for key in ("error", "ERROR"):
                message = _ncbi_error_text(container.get(key))
                if message:
                    return message
        return None
    if text.startswith("<") and "<ERROR" in text:
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return None
        element = root if root.tag == "ERROR" else root.find("ERROR")
        if element is not None:
            return _ncbi_error_text("".join(element.itertext())) or "empty ERROR element"
    return None


def _is_rejected_esearch_query(exc: BaseException) -> bool:
    """True only when esearch answered HTTP 400, i.e. NCBI rejected an LLM-written
    Tier 2 query. Every other search failure and every efetch failure (any status,
    transport error, embedded error) means the retrieved set is incomplete."""
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code == 400
        and exc.request.url.path == httpx.URL(ESEARCH_URL).path
    )


def pubmed_error_message(exc: Exception) -> str:
    """Describe HTTP failures without storing request URLs or API keys."""
    if isinstance(exc, RetryError):
        cause = exc.last_attempt.exception()
        if isinstance(cause, Exception):
            return pubmed_error_message(cause)
        return "PubMed search failed (retrieval error)"
    if isinstance(exc, NCBIEmbeddedError):
        return f"PubMed search failed ({exc.reason})"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"PubMed search failed (HTTP {exc.response.status_code})"
    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "PubMed search failed (timeout)"
    if isinstance(exc, httpx.RequestError):
        return "PubMed search failed (connection error)"
    return f"Fusion evidence retrieval failed: {exc}"


async def _ncbi_post(url: str, params: dict, client: httpx.AsyncClient, timeout: float) -> httpx.Response:
    """Bound requests, limiter waits and retry sleeps by one overall deadline.

    Consolidation with normalization._ncbi_get needs explicit policy handling:
    that helper returns HTTP responses under a 15s deadline and retries only
    429s; this helper raises terminal errors and retries transport/5xx failures
    under a 60s deadline. Keep those caller contracts until a shared policy is tested.
    """
    deadline = monotonic() + NCBI_RETRY_DEADLINE_SECONDS

    async def _attempt() -> httpx.Response:
        async with _get_ncbi_rate_limiter():
            response = await client.post(url, data=params, timeout=timeout)
            response.raise_for_status()
        embedded_error = _ncbi_embedded_error(response)
        if embedded_error is not None:
            raise NCBIEmbeddedError(embedded_error)
        return response

    for attempt in range(NCBI_MAX_ATTEMPTS):
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            return await asyncio.wait_for(_attempt(), timeout=remaining)
        except asyncio.TimeoutError as exc:
            raise httpx.TimeoutException("PubMed request deadline exceeded") from exc
        except (httpx.HTTPStatusError, httpx.TransportError, NCBIEmbeddedError) as exc:
            delay = min(2**attempt, 8)
            if isinstance(exc, NCBIEmbeddedError):
                logger.warning("PubMed request returned an error body (%s)", exc.reason)
            elif isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
                logger.warning("PubMed request failed (HTTP %s)", status)
                if status != 429 and not 500 <= status < 600:
                    raise
                if status == 429:
                    retry_after = _retry_after_seconds(exc.response)
                    if retry_after is not None:
                        delay = retry_after
            if attempt == NCBI_MAX_ATTEMPTS - 1 or delay >= deadline - monotonic():
                raise
            await asyncio.sleep(delay)


def _ncbi_params(extra: dict) -> dict:
    params = {"retmode": "json", **extra}
    if settings.ncbi_api_key:
        params["api_key"] = settings.ncbi_api_key
    return params


class NCBIResponseError(RuntimeError):
    """NCBI returned a response that cannot establish PMID validity."""


class NCBIIncompleteResponse(NCBIResponseError):
    """A well-formed but incomplete NCBI response: a search page short of its
    reported count, or a fetch missing requested PMIDs. Strict lookups retry
    these, then accept them (see _with_incomplete_retries)."""


# Marker stored in strict cache payloads: the number of retries after which an
# incomplete response was accepted, or None for a complete response.
INCOMPLETE_KEY = "incomplete_after_retries"
PUBMED_INCOMPLETE_PHRASE = "PubMed returned incomplete results"


def pubmed_incomplete_note(what: str, retries: int) -> str:
    return f"{PUBMED_INCOMPLETE_PHRASE} for {what} after {retries} retries; treated as no result."


def incomplete_ttl(payload: Any) -> Optional[int]:
    """cached_call ttl_for: the short TTL for a payload accepted as incomplete."""
    if isinstance(payload, dict) and (payload.get(INCOMPLETE_KEY) is not None or payload.get("pubmed_incomplete")):
        return settings.fusion_gfo_incomplete_ttl_seconds
    return None


_retry_sleep = asyncio.sleep  # indirection so tests can observe the backoff schedule


async def _with_incomplete_retries(attempt):
    """Run `attempt` (returning (value, complete)) up to 1 + N times with
    exponential backoff. Returns (value, None) on a complete response, or
    (None, N) once every attempt was incomplete: callers then accept an EMPTY
    result ("treated as no result"), never the partial content. Exceptions
    (hard failures) propagate unretried."""
    retries = max(0, settings.fusion_gfo_incomplete_retries)
    for index in range(retries + 1):
        value, complete = await attempt()
        if complete:
            return value, None
        if index < retries:
            await _retry_sleep(settings.fusion_gfo_incomplete_backoff_seconds * (2 ** index))
    logger.warning("PubMed response still incomplete after %d retries; accepting it as no result", retries)
    return None, retries


def _check_esearch_page(result: dict, max_results: int) -> None:
    """Strict ESearch: the idlist must hold every ID the reported count implies
    for the requested page. count 0 with no IDs is a real empty result; a
    positive count with fewer IDs is incomplete (NCBIIncompleteResponse); a
    missing or invalid count is a hard error."""
    try:
        count = int(result.get("count"))
        retstart = int(result.get("retstart") or 0)
    except (TypeError, ValueError) as exc:
        raise NCBIResponseError("PubMed search response has no valid count") from exc
    expected = max(0, min(count - retstart, max_results))
    if count < 0:
        raise NCBIResponseError("PubMed search response has no valid count")
    distinct = len(set(result["idlist"]))  # duplicate IDs do not fill a page
    if distinct < expected:
        raise NCBIIncompleteResponse(
            f"PubMed search reported {count} results but returned {distinct} distinct of {expected} expected IDs"
        )


def _check_efetch_coverage(root: "ET.Element", pmids: List[str]) -> None:
    """Strict EFetch: every requested PMID must come back as an article (before
    any abstract or retraction filtering); gaps raise NCBIIncompleteResponse."""
    returned = set()
    for article in [*root.findall(".//PubmedArticle"), *root.findall(".//PubmedBookArticle")]:
        pmid_el = article.find("./MedlineCitation/PMID")
        if pmid_el is None:
            pmid_el = article.find(".//PMID")
        if pmid_el is not None and pmid_el.text:
            returned.add(pmid_el.text.strip())
    missing = [pmid for pmid in pmids if pmid not in returned]
    if missing:
        raise NCBIIncompleteResponse(
            f"PubMed article response omitted {len(missing)} of {len(pmids)} requested PMIDs"
        )


async def _esearch(
    query: str,
    max_results: int,
    client: httpx.AsyncClient,
    *,
    use_cache: bool = True,
    filter_retracted: bool = True,
    strict: bool = False,
    notes: Optional[List[str]] = None,
) -> List[str]:
    """Return matching PMIDs; existence checks can bypass cache and retraction filtering.

    strict validates the response shape the way uncached existence checks do,
    raising NCBIResponseError (so nothing is cached) when NCBI answers HTTP 200
    with an error body instead of an empty idlist. A page short of its reported
    count (in distinct IDs) is retried, then accepted as EMPTY, cached with the
    short TTL and reported in `notes`. Strict results are cached under their own key so
    lenient entries are never reused.
    """
    search_query = _exclude_retracted_query(query) if filter_retracted else query

    async def _search() -> dict:
        params = _ncbi_params(
            {"db": "pubmed", "term": search_query, "retmax": max_results, "sort": "relevance"}
        )
        resp = await _ncbi_post(ESEARCH_URL, params, client, timeout=15.0)
        payload = resp.json()
        if strict or not use_cache:
            result = payload.get("esearchresult") if isinstance(payload, dict) else None
            if (
                not isinstance(result, dict)
                or "ERROR" in payload
                or "ERROR" in result
                or "errorlist" in result
                or not isinstance(result.get("idlist"), list)
                or any(not isinstance(pmid, str) for pmid in result["idlist"])
            ):
                raise NCBIResponseError("Invalid PubMed existence response")
            return result
        return payload.get("esearchresult", {})

    async def _fetch() -> List[str]:
        return (await _search()).get("idlist", [])

    if not strict:
        if not use_cache:
            return await _fetch()
        return await cached_call(f"pubmed:esearch:{search_query}:{max_results}", _fetch)

    async def _attempt() -> tuple:
        result = await _search()
        try:
            _check_esearch_page(result, max_results)
        except NCBIIncompleteResponse:
            return list(result["idlist"]), False
        return list(result["idlist"]), True

    async def _strict_fetch() -> dict:
        ids, retries = await _with_incomplete_retries(_attempt)
        return {"idlist": ids if retries is None else [], INCOMPLETE_KEY: retries}

    payload = (
        await cached_call(
            f"pubmed:esearch:strict:{FUSION_GFO_STRICT_CACHE_VERSION}:{search_query}:{max_results}",
            _strict_fetch, ttl_for=incomplete_ttl,
        )
        if use_cache else await _strict_fetch()
    )
    if payload.get(INCOMPLETE_KEY) is not None and notes is not None:
        notes.append(pubmed_incomplete_note("a PubMed search", payload[INCOMPLETE_KEY]))
    return list(payload["idlist"])


async def _esearch_since(
    query: str,
    since: datetime,
    max_results: int,
    client: httpx.AsyncClient,
) -> List[str]:
    """Return PMIDs published since a UTC timestamp for lightweight cache freshness checks."""
    since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
    search_query = _exclude_retracted_query(query)
    params = _ncbi_params(
        {
            "db": "pubmed",
            "term": search_query,
            "retmax": max_results,
            "sort": "pub date",
            "datetype": "pdat",
            "mindate": since_utc.strftime("%Y/%m/%d"),
        }
    )
    resp = await _ncbi_post(ESEARCH_URL, params, client, timeout=15.0)
    return resp.json().get("esearchresult", {}).get("idlist", [])


async def search_recent_pubmed_pmids(
    gene: str,
    fusions: Optional[List[str]],
    since: datetime,
    tumor_type: Optional[str] = None,
) -> List[str]:
    """
    Cheap PubMed freshness probe for cached gene annotations.

    This intentionally returns PMIDs only. A non-empty result means the cache may
    need full retrieval/synthesis; an empty result lets us reuse stale-but-checked
    annotations without spending LLM tokens.
    """
    queries = [f'"{gene}" AND (cancer OR tumor OR oncology OR carcinoma)']
    if tumor_type:
        queries.append(f'"{gene}" AND {_tumor_type_query_fragment(tumor_type)}')
    partner_queries, scoped_partner_queries = _fusion_partner_search_queries(gene, fusions, tumor_type)
    queries.extend(partner_queries)
    queries.extend(scoped_partner_queries)
    queries = list(dict.fromkeys(queries))

    client = _get_ncbi_client()
    pmid_lists = await asyncio.gather(
        *[
            _esearch_since(query, since, settings.gene_cache_freshness_pmids, client)
            for query in queries
        ]
    )

    seen: Set[str] = set()
    recent_pmids: List[str] = []
    for pmids in pmid_lists:
        for pmid in pmids:
            if pmid not in seen:
                seen.add(pmid)
                recent_pmids.append(pmid)
    return recent_pmids


def _parse_pub_year(pub_date_el: Optional[ET.Element]) -> Optional[int]:
    """Extract a publication year from a PubDate element. Falls back to pulling the
    first 4-digit year out of MedlineDate (e.g. "2020 Jan-Feb") when Year is absent."""
    if pub_date_el is None:
        return None
    year_el = pub_date_el.find("Year")
    if year_el is not None and year_el.text and year_el.text.strip().isdigit():
        return int(year_el.text.strip())
    medline_date_el = pub_date_el.find("MedlineDate")
    if medline_date_el is not None and medline_date_el.text:
        match = re.search(r"\b(1[89]\d{2}|20\d{2})\b", medline_date_el.text)
        if match:
            return int(match.group(1))
    return None


# Children PubMed efetch may return inside <PubmedArticleSet> (PubMed DTD).
_PUBMED_ARTICLE_SET_CHILDREN = frozenset({"PubmedArticle", "PubmedBookArticle", "DeleteCitation"})


def _check_pubmed_article_set(root: ET.Element) -> None:
    """fail_closed mode: the response must be a PubmedArticleSet of article elements.

    A well-formed but different document (an HTML error page, an eUtils
    <ERROR> body) would otherwise parse to "no articles" and be read as
    "none of these PMIDs exist".
    """
    if root.tag != "PubmedArticleSet":
        raise NCBIResponseError(f"Unexpected PubMed efetch document root <{root.tag}>")
    unexpected = sorted({child.tag for child in root} - _PUBMED_ARTICLE_SET_CHILDREN)
    if unexpected:
        raise NCBIResponseError(
            "Unexpected PubMed efetch elements: " + ", ".join(f"<{tag}>" for tag in unexpected)
        )


async def _fail_closed_cached_fetch(
    cache_key: str, fetch: Callable[[], Awaitable[List[dict]]]
) -> List[dict]:
    """Shared-cache efetch for fail_closed callers.

    A fresh response (cache miss) was already validated by ``fetch`` and is
    used as-is. An empty cache HIT may be a lenient caller's malformed
    response, so only that is re-fetched live (strictly); the verified result
    replaces the cached one.
    """
    fetched_live = False

    async def tracked() -> List[dict]:
        nonlocal fetched_live
        fetched_live = True
        return await fetch()

    records = await cached_call(cache_key, tracked)
    if not records and not fetched_live:
        records = await cached_call(cache_key, fetch, force_refresh=True)
    return records


async def _efetch(
    pmids: List[str], client: httpx.AsyncClient, *, filter_retracted: bool = True,
    use_cache: bool = True, strict: bool = False, notes: Optional[List[str]] = None,
    fail_closed: bool = False,
) -> List[LiteratureRecord]:
    """Fetch and cache chunks of at most 200 PMIDs, preserving input order.

    strict raises NCBIResponseError on a malformed or errored response instead
    of returning no records, and caches under its own key. A response missing
    requested PMIDs is retried, then accepted as EMPTY (no articles kept for
    that chunk), cached with the short TTL and reported in `notes`.

    fail_closed (assessment mode) also raises NCBIResponseError on a malformed
    response or one that is not a PubmedArticleSet (e.g. an HTML error page
    served with HTTP 200) instead of treating it as "no articles", but keeps
    the shared cache and per-PMID results (a PMID PubMed does not return is
    simply absent), and re-verifies an empty cache hit live (it may be a
    lenient caller's malformed response). The default (lenient) path is
    unchanged.

    Both flags together (no caller does this today):
    - every LIVE response runs through both validators: fail_closed's
      PubmedArticleSet/child-element check, then strict's root/<ERROR> check
      and coverage check;
    - strict decides caching and retries: the separate versioned strict cache
      key, and the incomplete-response retries that discard the whole chunk.
      A strict cache HIT is returned without any live validation;
    - fail_closed's live re-check of an empty cache hit (on the shared
      pubmed:efetch:v2 key) applies only outside strict mode.
    """
    records = []
    for start in range(0, len(pmids), 200):
        records.extend(await _efetch_chunk(
            pmids[start:start + 200], client, filter_retracted=filter_retracted, use_cache=use_cache,
            **({"strict": True, "notes": notes} if strict else {}),
            **({"fail_closed": True} if fail_closed else {}),
        ))
    by_pmid = {record.pmid: record for record in records}
    return [by_pmid[pmid] for pmid in pmids if pmid in by_pmid]


async def _efetch_chunk(
    pmids: List[str],
    client: httpx.AsyncClient,
    *,
    filter_retracted: bool = True,
    use_cache: bool = True,
    strict: bool = False,
    notes: Optional[List[str]] = None,
    fail_closed: bool = False,
) -> List[LiteratureRecord]:
    """Fetch abstracts for a list of PMIDs, including journal and publication type metadata."""
    if not pmids:
        return []
    covered = [True]  # strict: whether the last response returned every requested PMID

    async def _fetch() -> List[dict]:
        params = _ncbi_params({
            "db": "pubmed", "id": ",".join(pmids), "rettype": "abstract", "retmode": "xml",
        })
        resp = await _ncbi_post(EFETCH_URL, params, client, timeout=30.0)

        records: List[dict] = []
        try:
            root = ET.fromstring(resp.text)
            if fail_closed:
                _check_pubmed_article_set(root)
            if strict:
                if root.tag != "PubmedArticleSet" or root.find(".//ERROR") is not None:
                    raise NCBIResponseError("Invalid PubMed article response")
                try:
                    _check_efetch_coverage(root, pmids)
                    covered[0] = True
                except NCBIIncompleteResponse:
                    covered[0] = False
            for article in root.findall(".//PubmedArticle"):
                pmid_el = article.find(".//PMID")
                pmid = pmid_el.text if pmid_el is not None else None
                title_el = article.find(".//ArticleTitle")
                title = "".join(title_el.itertext()).strip() if title_el is not None else ""
                abstract_parts = article.findall(".//AbstractText")
                abstract = " ".join(
                    " ".join(el.itertext()).strip() for el in abstract_parts
                ).strip()
                journal_el = article.find(".//MedlineTA")
                journal = journal_el.text.strip() if journal_el is not None and journal_el.text else ""
                pub_types = [
                    el.text.strip()
                    for el in article.findall(".//PublicationType")
                    if el.text
                ]
                pub_date_el = article.find(".//Article/Journal/JournalIssue/PubDate")
                year = _parse_pub_year(pub_date_el)
                comments_corrections = article.findall(".//CommentsCorrections")
                comment_ref_types = [
                    ref_type.strip()
                    for ref_type in (
                        el.attrib.get("RefType", "")
                        for el in comments_corrections
                    )
                    if ref_type.strip()
                ]
                comment_pmids = [
                    pmid_el.text.strip()
                    for el in comments_corrections
                    for pmid_el in el.findall("PMID")
                    if pmid_el.text and pmid_el.text.strip()
                ]
                retraction_metadata = set(
                    value.strip().lower().replace(" ", "")
                    for value in comment_ref_types
                ).intersection(_RETRACTION_COMMENT_REF_TYPES) or set(
                    value.strip().lower() for value in pub_types
                ).intersection(_RETRACTION_PUBLICATION_TYPES)
                if pmid and (abstract or retraction_metadata):
                    records.append({
                        "pmid": pmid, "title": title, "abstract": abstract,
                        "journal": journal, "publication_types": pub_types,
                        "publication_year": year,
                        "pubmed_comment_ref_types": comment_ref_types,
                        "pubmed_comment_pmids": comment_pmids,
                    })
        except ET.ParseError as exc:
            if strict or fail_closed or not use_cache:
                raise NCBIResponseError("Invalid PubMed article response") from exc
            logger.warning("XML parse error in efetch: %s", exc)
        return records

    if strict:
        async def _attempt() -> tuple:
            fetched = await _fetch()
            return fetched, covered[0]

        async def _strict_fetch() -> dict:
            fetched, retries = await _with_incomplete_retries(_attempt)
            return {"records": fetched if retries is None else [], INCOMPLETE_KEY: retries}

        cache_key = f"pubmed:efetch:strict:{FUSION_GFO_STRICT_CACHE_VERSION}:{','.join(sorted(pmids))}"
        payload = (
            await cached_call(cache_key, _strict_fetch, ttl_for=incomplete_ttl)
            if use_cache else await _strict_fetch()
        )
        if payload.get(INCOMPLETE_KEY) is not None and notes is not None:
            notes.append(pubmed_incomplete_note("a PubMed article fetch", payload[INCOMPLETE_KEY]))
        records = payload["records"]
    else:
        cache_key = f"pubmed:efetch:v2:{','.join(sorted(pmids))}"
        if fail_closed and use_cache:
            records = await _fail_closed_cached_fetch(cache_key, _fetch)
        else:
            records = await cached_call(cache_key, _fetch) if use_cache else await _fetch()
    parsed_records = [LiteratureRecord(**r) for r in records]
    return _filter_retracted_records(parsed_records) if filter_retracted else parsed_records


async def find_retracted_pmids(pmids: List[str]) -> Set[str]:
    """Return PMIDs whose PubMed metadata marks them as retracted or retraction notices."""
    unique_pmids = list(dict.fromkeys(pmid for pmid in pmids if pmid))
    if not unique_pmids:
        return set()
    client = _get_ncbi_client()
    records = await _efetch(unique_pmids, client, filter_retracted=False)
    fetched_pmids = {record.pmid for record in records}
    retracted_pmids = {
        record.pmid for record in records if _is_retracted_publication(record)
    }
    missing_pmids = set(unique_pmids) - fetched_pmids
    if missing_pmids:
        logger.warning("PubMed retraction check could not fetch %d PMID(s)", len(missing_pmids))
    return retracted_pmids


async def _search_and_fetch(
    query: str,
    max_results: int,
    client: httpx.AsyncClient,
    already_seen: Set[str],
) -> List[LiteratureRecord]:
    """Run esearch + efetch, skipping PMIDs already in the accumulator."""
    pmids = await _esearch(query, max_results, client)
    new_pmids = [p for p in pmids if p not in already_seen]
    if not new_pmids:
        return []
    return await _efetch(new_pmids, client)


# ---------------------------------------------------------------------------
# Tier 1: parallel multi-query retrieval
# ---------------------------------------------------------------------------

def _fusion_partners(gene: str, fusions: List[str]) -> List[str]:
    """Extract partner symbols from fusion strings, excluding the gene itself."""
    partners: List[str] = []
    for fusion in fusions:
        first, second = split_fusion(fusion)
        if second is None:
            continue
        for part in (first, second):
            if part and part.casefold() != gene.casefold() and not is_intergenic_partner(part):
                partners.append(part)
    return list(dict.fromkeys(partners))


def _fusion_partner_search_queries(
    gene: str, fusions: Optional[List[str]], tumor_type: Optional[str],
) -> tuple[list[str], list[str]]:
    """Share a bounded partner-query plan between retrieval and freshness checks.

    Prioritize one unscoped query per unique partner. Any remaining budget can
    cover up to two tumor-scoped fallbacks, as in the original retrieval plan.
    """
    budget = settings.pubmed_max_partner_queries
    partners = _fusion_partners(gene, fusions or [])
    dropped = partners[budget:]
    if dropped:
        logger.info(
            "PubMed partner-query cap %d for %s: dropped partners %s",
            budget, gene, ", ".join(dropped),
        )
    partners = partners[:budget]
    queries = [f'"{gene}" AND "{partner}"' for partner in partners]
    scoped_queries = []
    if tumor_type:
        tt = _tumor_type_query_fragment(tumor_type)
        scoped_queries = [
            f'"{gene}" AND "{partner}" AND {tt}'
            for partner in partners[:min(2, budget - len(queries))]
        ]
    return queries, scoped_queries


async def _tier1_retrieve(
    gene: str,
    fusions: Optional[List[str]] = None,
    tumor_type: Optional[str] = None,
) -> List[LiteratureRecord]:
    """
    Primary retrieval: runs multiple PubMed queries in parallel to maximise
    coverage before falling through to the agentic Tier 2.

    Query families (run concurrently):
      1. Gene Name MeSH field query (high precision)
      2. Free-text broadening query
      3. Evidence-priority queries (clinical > cell line > mouse model)
      4. Tumor-type-specific query with alias expansion when tumor_type is supplied
      5. Co-query with each fusion partner

    Unscoped partner queries run in the first stage so abundant gene-only
    literature cannot trigger an early return before fusion-context retrieval.
    """
    evidence_queries = _evidence_priority_queries(gene)
    family_by_query: Dict[str, str] = {}

    def _tag(query: str, family: str) -> str:
        # First family assigned to a query string wins; collisions are rare
        # (would require two distinct query builders producing identical text).
        family_by_query.setdefault(query, family)
        return query

    stage_1 = [
        _tag(f'"{gene}"[Gene Name] AND cancer[MeSH Terms]', "mesh_gene_name"),
    ]
    if tumor_type:
        tt = _tumor_type_query_fragment(tumor_type)
        stage_1.insert(0, _tag(f'"{gene}" AND {tt}', "tumor_type"))

    stage_2 = [
        _tag(f'"{gene}" AND (cancer OR tumor OR oncology OR carcinoma)', "free_text"),
        _tag(evidence_queries[0], "evidence_priority"),
    ]
    stage_3 = [_tag(q, "evidence_priority") for q in evidence_queries[1:]]
    partner_queries, scoped_partner_queries = _fusion_partner_search_queries(gene, fusions, tumor_type)
    stage_1.extend(_tag(query, "fusion_partner") for query in partner_queries)
    stage_3.extend(_tag(query, "fusion_partner") for query in scoped_partner_queries)

    stages = [
        list(dict.fromkeys(stage))
        for stage in (stage_1, stage_2, stage_3)
        if stage
    ]
    queries = list(dict.fromkeys(query for stage in stages for query in stage))

    def _tag_matched_query_tiers(records: List[LiteratureRecord], matched: Dict[str, Set[str]]) -> None:
        for record in records:
            families = matched.get(record.pmid)
            if families:
                record.matched_query_tiers = list(set(record.matched_query_tiers) | families)

    if not settings.pubmed_staged_retrieval:
        matched: Dict[str, Set[str]] = {}
        client = _get_ncbi_client()
        pmid_lists = await asyncio.gather(
            *[_esearch(q, settings.pubmed_max_results, client) for q in queries]
        )
        seen: Set[str] = set()
        merged: List[str] = []
        for query, pmids in zip(queries, pmid_lists):
            family = family_by_query.get(query, "free_text")
            for pmid in pmids:
                matched.setdefault(pmid, set()).add(family)
                if pmid not in seen:
                    seen.add(pmid)
                    merged.append(pmid)
        fetch_cap = settings.pubmed_max_results * len(queries)
        records = await _efetch(merged[:fetch_cap], client)

        _tag_matched_query_tiers(records, matched)
        records = _rank_records(records)
        logger.info(
            "Tier 1: %d abstracts for %s (%d queries, %d unique PMIDs before cap)",
            len(records), gene, len(queries), len(merged),
        )
        return records

    stop_target = max(settings.min_papers_for_strong_association, settings.max_papers_for_synthesis)
    all_records: Dict[str, LiteratureRecord] = {}
    matched: Dict[str, Set[str]] = {}
    seen_pmids: Set[str] = set()
    searched_queries = 0

    client = _get_ncbi_client()
    for stage in stages:
        searched_queries += len(stage)
        pmid_lists = await asyncio.gather(
            *[_esearch(q, settings.pubmed_max_results, client) for q in stage]
        )
        stage_pmids: List[str] = []
        for query, pmids in zip(stage, pmid_lists):
            family = family_by_query.get(query, "free_text")
            for pmid in pmids:
                matched.setdefault(pmid, set()).add(family)
                if pmid not in seen_pmids:
                    seen_pmids.add(pmid)
                    stage_pmids.append(pmid)
        stage_records = await _efetch(stage_pmids, client)
        for record in stage_records:
            all_records[record.pmid] = record

        _tag_matched_query_tiers(list(all_records.values()), matched)
        ranked = _rank_records(list(all_records.values()))
        if len(ranked) >= stop_target:
            logger.info(
                "Tier 1 staged: %d abstracts for %s after %d/%d queries",
                len(ranked), gene, searched_queries, len(queries),
            )
            return ranked

    records = _rank_records(list(all_records.values()))
    logger.info(
        "Tier 1 staged: %d abstracts for %s after all %d queries",
        len(records), gene, searched_queries,
    )
    return records


# ---------------------------------------------------------------------------
# Tier 2: Claude agentic retrieval
# ---------------------------------------------------------------------------

_SEARCH_PUBMED_TOOL: anthropic.types.ToolParam = {
    "name": "search_pubmed",
    "description": (
        "Search PubMed for papers about a gene or topic in a cancer context. "
        "You may call this multiple times with different queries — aliases, pathway names, "
        "fusion-specific terms, disease contexts — to collect enough evidence. "
        "Call done() when you have sufficient abstracts or have exhausted useful queries."
    ),
    "input_schema": {
        "type": "object",
        "required": ["query"],
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "PubMed query string. Examples: '\"DDEFL1\" AND cancer', "
                    "'\"EML4-ALK\" fusion lung adenocarcinoma', "
                    "'\"TRARG1\" OR \"TUSC5\" tumor suppressor'"
                ),
            },
            "max_results": {
                "type": "integer",
                "description": "Max abstracts to retrieve (default 10, max 20).",
                "default": 10,
            },
        },
    },
}

_DONE_TOOL: anthropic.types.ToolParam = {
    "name": "done",
    "description": "Signal that you have retrieved sufficient literature and are ready for synthesis.",
    "input_schema": {"type": "object", "properties": {}},
}

_SUGGEST_QUERIES_TOOL: dict = {
    "name": "suggest_pubmed_queries",
    "description": (
        "Return PubMed queries that are likely to find cancer-relevant evidence for this gene."
    ),
    "input_schema": {
        "type": "object",
        "required": ["queries"],
        "properties": {
            "queries": {
                "type": "array",
                "items": {"type": "string"},
                "description": "PubMed query strings, ordered from most to least promising.",
            }
        },
    },
}

_AGENTIC_SYSTEM = """\
You are a cancer genomics literature specialist. Your job is to find PubMed papers
that establish or refute the cancer relevance of a given gene.

You have a search_pubmed tool. Use it to retrieve abstracts by trying different angles:
- The canonical HUGO symbol and known aliases
- Fusion-specific terms (e.g. "EML4-ALK fusion")
- Associated pathways or protein family terms
- Specific cancer types where this gene is suspected to be relevant

Prioritize queries likely to surface human clinical evidence first (patient cohorts,
clinical trials, survival data), then cell-line functional studies, then mouse models.

Aim for at least 4 high-quality abstracts with direct cancer relevance. If a gene has
no cancer literature after 3–4 different search attempts, call done() — "insufficient evidence"
is a valid outcome and should not be papered over with loosely-related papers.

Do not fabricate PMIDs or cite papers you did not retrieve via search_pubmed.
"""


def _format_initial_records(records: List[LiteratureRecord]) -> str:
    if not records:
        return "No papers retrieved yet."
    lines = [f"Already retrieved {len(records)} paper(s) from an initial query (insufficient):"]
    for r in records:
        lines.append(f"  PMID {r.pmid}: {r.title[:80]}")
    return "\n".join(lines)


async def _tier2_agentic_retrieve(
    gene: str,
    fusions: List[str],
    initial_records: List[LiteratureRecord],
    tumor_type: Optional[str] = None,
) -> List[LiteratureRecord]:
    """
    Fallback retrieval: Claude decides what queries to run.
    Runs an agentic tool-use loop, accumulating unique records across all searches.
    """
    accumulated: Dict[str, LiteratureRecord] = {
        r.pmid: r for r in _filter_retracted_records(initial_records)
    }

    fusion_context = f"Associated fusions: {', '.join(fusions)}" if fusions else ""
    tumor_note = f"Tumor type: {_tumor_type_prompt_note(tumor_type)}" if tumor_type else ""
    initial_summary = _format_initial_records(initial_records)

    user_message = (
        f"Gene: {gene}\n"
        f"{fusion_context}\n"
        f"{tumor_note}\n\n"
        f"{initial_summary}\n\n"
        f"Please search for additional cancer-relevant literature for {gene}. "
        f"Try different queries including aliases, fusion-specific terms, and the supplied tumor type "
        f"(and its aliases listed above) when relevant. "
        f"Prioritize queries that surface human clinical evidence first, then cell-line studies, "
        f"then mouse models. "
        f"Call done() when satisfied or after exhausting useful approaches."
    )

    messages = [{"role": "user", "content": user_message}]
    tool_calls_made = 0
    client = make_async_sdk_client()
    http_client = _get_ncbi_client()

    ncbi_failures: List[httpx.HTTPError] = []

    async def _run_search(block) -> tuple[str, str]:
        query = block.input.get("query", "")
        max_res = min(int(block.input.get("max_results", 10)), 20)
        try:
            new_records = await _search_and_fetch(
                query, max_res, http_client, set(accumulated.keys())
            )
        except httpx.HTTPError as exc:
            if not _is_rejected_esearch_query(exc):
                ncbi_failures.append(exc)
            return block.id, f"Search failed: {exc}"
        for r in new_records:
            r.matched_query_tiers = list(set(r.matched_query_tiers) | {"tier2_agentic"})
            accumulated[r.pmid] = r
        text = (
            f"Found {len(new_records)} new abstracts.\n"
            + "\n".join(
                f"PMID {r.pmid}: {r.title[:80]}\n{r.abstract[:200]}..."
                for r in new_records
            )
        ) if new_records else "No new results for this query."
        return block.id, text

    while tool_calls_made < MAX_AGENTIC_TOOL_CALLS:
        retrieval_model = resolve_sdk_model(settings.retrieval_model, "retrieval")
        response = await client.messages.create(
            model=retrieval_model,
            max_tokens=1024,
            system=[
                {
                    "type": "text",
                    "text": _AGENTIC_SYSTEM,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            tools=[_SEARCH_PUBMED_TOOL, _DONE_TOOL],
            messages=messages,
        )
        record_llm_usage(retrieval_model, "retrieval_agentic", response.usage)

        # Accumulate assistant turn
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason == "end_turn":
            logger.info("Claude ended agentic retrieval for %s without calling done()", gene)
            break

        # Run every search_pubmed call in this turn concurrently — Claude can emit
        # several in one turn, and they're independent NCBI lookups gated by the
        # shared rate-limit semaphore, not by each other.
        search_blocks = [
            block for block in response.content
            if block.type == "tool_use" and block.name == "search_pubmed"
        ]
        for block in search_blocks:
            tool_calls_made += 1
            logger.info(
                "Claude search_pubmed [%d/%d] for %s: %s",
                tool_calls_made, MAX_AGENTIC_TOOL_CALLS, gene, block.input.get("query", ""),
            )
        results_by_id = dict(await asyncio.gather(*[_run_search(block) for block in search_blocks]))
        if ncbi_failures:
            # A search/fetch failed (not a rejected LLM query): the accumulated set is
            # incomplete, so stop spending tokens and report the failure.
            logger.error("Tier 2 NCBI call failed for %s: %s", gene, ncbi_failures[0])
            raise LiteratureRetrievalError(pubmed_error_message(ncbi_failures[0])) from ncbi_failures[0]

        # Process all tool_use blocks in this turn, in original order
        tool_results = []
        called_done = False

        for block in response.content:
            if block.type != "tool_use":
                continue

            if block.name == "done":
                called_done = True
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": block.id, "content": "Acknowledged."}
                )
            elif block.name == "search_pubmed":
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": block.id, "content": results_by_id[block.id]}
                )

        # Feed all tool results back in a single user turn
        if tool_results:
            messages.append({"role": "user", "content": tool_results})

        if called_done or response.stop_reason != "tool_use":
            break

    total = len(accumulated)
    logger.info(
        "Tier 2 complete for %s: %d total abstracts (%d from agentic, %d tool calls)",
        gene, total, total - len(initial_records), tool_calls_made,
    )
    return _rank_records(_filter_retracted_records(list(accumulated.values())))


async def _tier2_local_retrieve(
    gene: str,
    fusions: List[str],
    initial_records: List[LiteratureRecord],
    local_backend: Optional[str],
    tumor_type: Optional[str] = None,
) -> List[LiteratureRecord]:
    """
    Local fallback retrieval for Claude Code mode.

    Claude Code cannot participate in Anthropic SDK tool-use loops, so ask it for
    concrete PubMed query strings, then execute those queries locally.
    """
    accumulated: Dict[str, LiteratureRecord] = {
        r.pmid: r for r in _filter_retracted_records(initial_records)
    }
    fusion_context = f"Associated fusions: {', '.join(fusions)}" if fusions else "Associated fusions: none"
    tumor_note = f"Tumor type: {_tumor_type_prompt_note(tumor_type)}" if tumor_type else ""
    initial_summary = _format_initial_records(initial_records)
    user_prompt = (
        f"Gene: {gene}\n"
        f"{fusion_context}\n"
        f"{tumor_note}\n\n"
        f"{initial_summary}\n\n"
        "Suggest up to 6 PubMed queries to find direct cancer-relevant evidence for this gene. "
        "Include aliases, fusion partner context, the supplied tumor type (and its aliases listed above), "
        "and pathway or protein-family terms when useful. "
        "Prioritize queries likely to surface human clinical evidence first, then cell-line studies, "
        "then mouse models. Return only queries that should be run against PubMed."
    )

    result = await complete_with_tool(
        model=settings.retrieval_model,
        system=_AGENTIC_SYSTEM,
        user=user_prompt,
        tool=_SUGGEST_QUERIES_TOOL,
        max_tokens=1024,
        local_mode=True,
        local_backend=local_backend,
        model_purpose="retrieval",
    )
    queries = [q for q in result.get("queries", []) if isinstance(q, str) and q.strip()]
    queries = list(dict.fromkeys(q.strip() for q in queries))[:MAX_AGENTIC_TOOL_CALLS]

    http_client = _get_ncbi_client()
    for i, query in enumerate(queries, start=1):
        logger.info(
            "Local agent suggested PubMed query [%d/%d] for %s: %s",
            i,
            len(queries),
            gene,
            query,
        )
        try:
            new_records = await _search_and_fetch(
                query, 20, http_client, set(accumulated.keys())
            )
        except httpx.HTTPError as exc:
            if not _is_rejected_esearch_query(exc):
                logger.error("Local Tier 2 NCBI call failed for %s: %s", gene, exc)
                raise LiteratureRetrievalError(pubmed_error_message(exc)) from exc
            logger.warning("Local Tier 2 PubMed query failed for %s: %s", gene, exc)
            continue
        for record in new_records:
            record.matched_query_tiers = list(set(record.matched_query_tiers) | {"tier2_agentic"})
            accumulated[record.pmid] = record

    logger.info(
        "Local Tier 2 complete for %s: %d total abstracts (%d from suggested queries)",
        gene,
        len(accumulated),
        len(accumulated) - len(initial_records),
    )
    return _rank_records(_filter_retracted_records(list(accumulated.values())))


# ---------------------------------------------------------------------------
# Composite pre-ranking heuristic
#
# Applied to the deduplicated retrieval pool between Tier 1/2 retrieval and the
# Haiku citation selection pass, so Haiku sees the strongest candidates first
# and there's a better deterministic fallback than recency alone on failure.
# Four signals, each normalized to [0, 1], combined into a weighted average
# (weights renormalized per-paper over whichever signals actually apply — e.g.
# fusion co-occurrence doesn't apply to standalone, non-fusion gene lookups).
# ---------------------------------------------------------------------------

_QUERY_TIER_PRECISION: Dict[str, float] = {
    "mesh_gene_name": 1.0,
    "tumor_type": 0.9,
    "evidence_priority": 0.75,
    "fusion_partner": 0.75,
    "tier2_agentic": 0.5,
    "free_text": 0.5,
}

_PUBTYPE_CATEGORY_PATTERNS: Dict[str, tuple[str, ...]] = {
    "trial": ("clinical trial", "randomized controlled trial"),
    "comparative": ("comparative study",),
    "meta_analysis": ("meta-analysis",),
    "review": ("review", "systematic review"),
    "case_report": ("case reports",),
    "editorial": ("letter", "comment", "editorial", "news"),
    "preprint": ("preprint",),
}


def _query_tier_score(record: LiteratureRecord) -> float:
    """Highest precision weight among the query families that surfaced this PMID.
    Untagged records (e.g. constructed outside the retrieval pipeline) get a
    neutral score rather than being penalized for missing provenance."""
    if not record.matched_query_tiers:
        return 0.5
    return max(_QUERY_TIER_PRECISION.get(family, 0.5) for family in record.matched_query_tiers)


def _fusion_cooccurrence_score(record: LiteratureRecord, partner_genes: List[str]) -> Optional[float]:
    """Fraction of the fusion's other partner gene(s) mentioned in title+abstract.
    None (not zero) for standalone, non-fusion annotations — this signal doesn't
    apply, and is excluded from the composite rather than counted as a miss."""
    if not partner_genes:
        return None
    text = f"{record.title} {record.abstract}".lower()
    mentioned = sum(
        1
        for partner in partner_genes
        if re.search(rf"(?<![a-z0-9]){re.escape(partner.lower())}(?![a-z0-9])", text)
    )
    return mentioned / len(partner_genes)


def _recency_score(record: LiteratureRecord) -> float:
    """Exponential decay by publication age; missing year gets a neutral score
    rather than being penalized as if it were maximally stale."""
    if not record.publication_year:
        return 0.5
    half_life = max(settings.citation_score_recency_half_life_years, 0.1)
    age_years = max(0, datetime.now(timezone.utc).year - record.publication_year)
    return 0.5 ** (age_years / half_life)


def _matched_pubtype_categories(record: LiteratureRecord) -> List[str]:
    types_lower = [t.lower() for t in record.publication_types]
    matched = [
        category
        for category, patterns in _PUBTYPE_CATEGORY_PATTERNS.items()
        if any(pattern in t for t in types_lower for pattern in patterns)
    ]
    return matched or ["original_research"]


def _pubtype_weight_table(profile: str) -> Dict[str, float]:
    if profile == "context":
        return {
            "trial": settings.context_score_pubtype_trial_weight,
            "comparative": settings.context_score_pubtype_comparative_weight,
            "meta_analysis": settings.context_score_pubtype_meta_analysis_weight,
            "review": settings.context_score_pubtype_review_weight,
            "case_report": settings.context_score_pubtype_case_report_weight,
            "editorial": settings.context_score_pubtype_editorial_weight,
            "original_research": settings.context_score_pubtype_original_research_weight,
            "preprint": settings.context_score_pubtype_preprint_weight,
        }
    return {
        "trial": settings.citation_score_pubtype_trial_weight,
        "comparative": settings.citation_score_pubtype_comparative_weight,
        "meta_analysis": settings.citation_score_pubtype_meta_analysis_weight,
        "review": settings.citation_score_pubtype_review_weight,
        "case_report": settings.citation_score_pubtype_case_report_weight,
        "editorial": settings.citation_score_pubtype_editorial_weight,
        "original_research": settings.citation_score_pubtype_original_research_weight,
        "preprint": settings.citation_score_pubtype_preprint_weight,
    }


def _pubtype_score(record: LiteratureRecord, profile: str) -> float:
    """profile is 'citation' (favors original research/trials) or 'context' (favors
    reviews/meta-analyses). A paper can match multiple categories; take the max.
    Preprint status is not a study design, so it caps the score instead of
    competing in the max — a preprinted trial still ranks below a published one."""
    table = _pubtype_weight_table(profile)
    categories = _matched_pubtype_categories(record)
    design_categories = [category for category in categories if category != "preprint"] or ["original_research"]
    score = max(table.get(category, table["original_research"]) for category in design_categories)
    if "preprint" in categories:
        score = min(score, table["preprint"])
    return score


def _weighted_composite(signals: Dict[str, Optional[float]], weights: Dict[str, float]) -> float:
    applicable = {name: value for name, value in signals.items() if value is not None}
    weight_total = sum(weights[name] for name in applicable)
    if weight_total <= 0:
        return 0.0
    return sum(weights[name] * value for name, value in applicable.items()) / weight_total


def score_literature_records(
    records: List[LiteratureRecord],
    gene: str,
    fusions: Optional[List[str]] = None,
) -> List[LiteraturePaperScore]:
    """Compute the composite pre-ranking score (and its component signals) for every
    record in a retrieval pool. Pure/deterministic — no network calls — so it's cheap
    to recompute wherever the breakdown is needed for auditability."""
    partner_genes = _fusion_partners(gene, fusions or [])
    weights = {
        "query_tier": settings.citation_score_query_tier_weight,
        "fusion": settings.citation_score_fusion_cooccurrence_weight,
        "recency": settings.citation_score_recency_weight,
        "pubtype": settings.citation_score_publication_type_weight,
    }

    scores: List[LiteraturePaperScore] = []
    for record in records:
        query_tier = _query_tier_score(record)
        fusion = _fusion_cooccurrence_score(record, partner_genes)
        recency = _recency_score(record)
        pubtype_citation = _pubtype_score(record, "citation")
        pubtype_context = _pubtype_score(record, "context")

        citation_composite = _weighted_composite(
            {"query_tier": query_tier, "fusion": fusion, "recency": recency, "pubtype": pubtype_citation},
            weights,
        )
        context_composite = _weighted_composite(
            {"query_tier": query_tier, "fusion": fusion, "recency": recency, "pubtype": pubtype_context},
            weights,
        )

        scores.append(
            LiteraturePaperScore(
                pmid=record.pmid,
                citation_composite_score=round(citation_composite, 4),
                context_composite_score=round(context_composite, 4),
                query_tier_score=round(query_tier, 4),
                fusion_cooccurrence_score=None if fusion is None else round(fusion, 4),
                recency_score=round(recency, 4),
                publication_type_citation_score=round(pubtype_citation, 4),
                publication_type_context_score=round(pubtype_context, 4),
                matched_query_tiers=list(record.matched_query_tiers),
                publication_year=record.publication_year,
            )
        )
    return scores


def rank_literature_for_synthesis(
    records: List[LiteratureRecord],
    gene: str,
    fusions: Optional[List[str]],
    max_papers: int,
) -> tuple[List[LiteratureRecord], List[LiteraturePaperScore]]:
    """
    Build the ranked candidate pool handed to the Haiku selection pass (and used
    as its algorithmic fallback on failure): the top `max_papers` by citation-
    weighted composite score (favors original research/trials — what synthesis
    draws verified PMID citations from), plus a small supplement of review-leaning
    papers pulled from the context-weighted ranking for summary framing only.

    Returns (candidate_pool, scores) — scores cover the FULL input pool (for
    retrieval-level auditability), with `pool` set on the subset that made the
    candidate cut.
    """
    scores = score_literature_records(records, gene, fusions)
    scores_by_pmid = {score.pmid: score for score in scores}
    records_by_pmid = {record.pmid: record for record in records}

    citation_ranked = sorted(
        records, key=lambda r: scores_by_pmid[r.pmid].citation_composite_score, reverse=True
    )
    context_ranked = sorted(
        records, key=lambda r: scores_by_pmid[r.pmid].context_composite_score, reverse=True
    )

    primary = citation_ranked[: max(max_papers, 0)]
    primary_pmids = {record.pmid for record in primary}
    supplement_count = max(settings.citation_score_review_supplement_count, 0)
    supplement = [r for r in context_ranked if r.pmid not in primary_pmids][:supplement_count]

    for record in primary:
        scores_by_pmid[record.pmid].pool = "citation"
    for record in supplement:
        scores_by_pmid[record.pmid].pool = "context_supplement"

    candidate_pool = [records_by_pmid[r.pmid] for r in primary + supplement]
    return candidate_pool, scores


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def retrieve_literature(
    gene: str,
    fusions: Optional[List[str]] = None,
    local_mode: bool = False,
    local_backend: Optional[str] = None,
    tumor_type: Optional[str] = None,
) -> tuple:
    """
    Two-tier retrieval with automatic fallthrough.

    Tier 1: direct NCBI query (always runs first, cheap).
    Tier 2: Claude agentic retrieval (only when Tier 1 is insufficient).

    The threshold is settings.min_papers_for_strong_association (default 4).
    Records are ranked by evidence tier (clinical > cell line > mouse > other),
    then high-impact journal, then recency before being passed downstream.

    Returns (records, tier) where tier is 1 or 2. Raises LiteratureRetrievalError
    when NCBI fails (after retries) so a failed search is never mistaken for a
    legitimate zero-hit one.
    """
    try:
        records = _filter_retracted_records(await _tier1_retrieve(gene, fusions, tumor_type))
    except httpx.HTTPError as exc:
        # An empty result here is not "no papers": surface the failure so the
        # caller neither synthesizes nor caches an insufficient_evidence result.
        logger.error("Tier 1 NCBI call failed for %s: %s", gene, exc)
        raise LiteratureRetrievalError(pubmed_error_message(exc)) from exc

    if len(records) >= settings.min_papers_for_strong_association:
        logger.info(
            "Tier 1 sufficient for %s (%d papers) — skipping Claude retrieval",
            gene, len(records),
        )
        return records, 1

    logger.info(
        "Tier 1 insufficient for %s (%d < %d papers) — falling through to Claude",
        gene, len(records), settings.min_papers_for_strong_association,
    )
    if local_mode:
        records = await _tier2_local_retrieve(gene, fusions or [], records, local_backend, tumor_type)
    else:
        records = await _tier2_agentic_retrieve(gene, fusions or [], records, tumor_type)
    return _filter_retracted_records(records), 2
