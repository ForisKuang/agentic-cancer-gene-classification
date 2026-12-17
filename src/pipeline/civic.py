"""Pure, deterministic, offline CIViC fusion & DOID disease matcher (PR 2).

Operates strictly over the read-only ``CivicSnapshotIndex`` built from pinned
monthly CIViC TSVs and pinned Disease Ontology (DOID) JSON. Never performs
live network, GraphQL, REST, HGNC, or database-write operations.

Nothing in the application imports this module by default yet; with default
configuration (``civic_evidence_enabled=False``), runtime behavior is unchanged.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterable, Literal, Mapping, Optional, Union

from src.models.schema import ResolvedGene
from src.pipeline.civic_index import (
    CivicAssertionRow,
    CivicEvidenceRow,
    CivicMolecularProfileRow,
    CivicSnapshotIndex,
    CivicVariantRow,
    DoidTermRow,
)

MATCHER_VERSION = "civic-matcher-v1"

PartnerSide = Literal["five_prime", "three_prime"]
MatchTier = Literal[
    "exact_fusion_exon",
    "exact_fusion_pair",
    "discordant_exon",
    "partner_agnostic_fusion",
    "partner_other_fusion",
    "reverse_order_fusion",
]
CompatibilityStatus = Literal["compatible", "incompatible", "unknown"]
DiseaseMatchClass = Literal[
    "exact",
    "ancestor",
    "descendant",
    "pan_cancer",
    "other",
    "unresolved",
]

# Plan §2.2 root cancer terms where `pan_cancer` takes precedence over `ancestor`.
PAN_CANCER_DOIDS: frozenset[str] = frozenset({"162", "14566"})

_MATCH_TIER_ORDER: dict[MatchTier, int] = {
    "exact_fusion_exon": 0,
    "exact_fusion_pair": 1,
    "discordant_exon": 2,
    "partner_agnostic_fusion": 3,
    "partner_other_fusion": 4,
    "reverse_order_fusion": 5,
}
_SIDE_ORDER: dict[PartnerSide, int] = {"five_prime": 0, "three_prime": 1}

# Matches src/pipeline/normalization.py's INTERGENIC_PLACEHOLDERS.
_INTERGENIC_PLACEHOLDERS: frozenset[str] = frozenset(
    {".", "-", "NA", "N/A", "INTERGENIC", "?"}
)
_DASH_RUN_RE = re.compile(r"^-+$")

# Matches src/pipeline/literature.py:296-324 (normalize_tumor_identity).
_TUMOR_TEXT_DASHES = (
    "-\u2010\u2011\u2012\u2013\u2014\u2015\u2043\u2212\ufe58\ufe63\uff0d\u00ad"
)
_TUMOR_TEXT_TRANSLATION = str.maketrans({dash: "-" for dash in _TUMOR_TEXT_DASHES})

# Explicit DOID string, preserving leading zeros (e.g. "0080522" or "DOID:0080522").
_DOID_EXPLICIT_RE = re.compile(r"^(?:DOID\s*:\s*)?(\d+)$", re.IGNORECASE)

# Explicit exon-specific CIViC fusion variant name, e.g. "e6::e20" or "e6-10::e20+5".
_EXON_VARIANT_RE = re.compile(
    r"^e(\d+)(?:([+-])(\d+))?::e(\d+)(?:([+-])(\d+))?$",
    re.IGNORECASE,
)

# Exon input token: "6", "e6", "e.6", "exon 6".
_EXON_TOKEN_RE = re.compile(r"^(?:exon\s*|e\.?)?(\d+)$", re.IGNORECASE)

# Transcript accession with optional numeric version suffix (e.g. ENST00000318522.5, NM_004304.4).
_TRANSCRIPT_VERSION_RE = re.compile(r"^([A-Z0-9_-]+?)(?:\.\d+)?$", re.IGNORECASE)
_TRANSCRIPT_PLACEHOLDERS: frozenset[str] = frozenset({"N/A", "NA", "NONE", "UNKNOWN", "-"})

# VICC compliant exon-level fusion notation, e.g.:
#   ENST00000318522.5(EML4):e.6::ENST00000389048.3(ALK):e.20
#   ENST00000318522.5(EML4):e.6-10::ENST00000389048.3(ALK):e.20+5
_VICC_EXON_SIDE_PATTERN = (
    r"([A-Z0-9_.-]+)\([^()]+\):e\.(\d+)(?:([+-])(\d+))?"
)
_VICC_EXON_FUSION_RE = re.compile(
    rf"^{_VICC_EXON_SIDE_PATTERN}::{_VICC_EXON_SIDE_PATTERN}$",
    re.IGNORECASE,
)

_SIGNED_INT_RE = re.compile(r"^([+-])(\d+)$")
_UNSIGNED_INT_RE = re.compile(r"^(\d+)$")

_GERMLINE_ORIGINS: frozenset[str] = frozenset(
    {"rare germline", "common germline", "germline"}
)

# Unambiguous 1-to-1 primary clinical tumor abbreviations aligned with
# src/pipeline/literature.py's _TUMOR_TYPE_ALIASES. Each maps strictly to a
# single canonical disease phrase that is still resolved against pinned DOID
# terms (never bypassing ontology lookup or ambiguity checks).
_PRIMARY_TUMOR_ABBREVIATIONS: Mapping[str, str] = {
    "luad": "lung adenocarcinoma",
    "lusc": "lung squamous cell carcinoma",
    "nsclc": "non-small cell lung cancer",
    "sclc": "small cell lung cancer",
    "tnbc": "triple-negative breast cancer",
    "crc": "colorectal cancer",
    "coad": "colon adenocarcinoma",
    "read": "rectal adenocarcinoma",
    "pdac": "pancreatic ductal adenocarcinoma",
    "hcc": "hepatocellular carcinoma",
    "gc": "gastric cancer",
    "stad": "stomach adenocarcinoma",
    "eac": "esophageal adenocarcinoma",
    "escc": "esophageal squamous cell carcinoma",
    "cca": "cholangiocarcinoma",
    "rcc": "renal cell carcinoma",
    "ccrcc": "clear cell renal cell carcinoma",
    "gbm": "glioblastoma",
    "aml": "acute myeloid leukemia",
    "cml": "chronic myeloid leukemia",
    "all": "acute lymphoblastic leukemia",
    "cll": "chronic lymphocytic leukemia",
    "mm": "multiple myeloma",
    "dlbcl": "diffuse large b-cell lymphoma",
    "fl": "follicular lymphoma",
    "mcl": "mantle cell lymphoma",
    "nhl": "non-hodgkin lymphoma",
    "hl": "hodgkin lymphoma",
    "ucec": "uterine corpus endometrial carcinoma",
    "cesc": "cervical squamous cell carcinoma",
    "skcm": "skin cutaneous melanoma",
    "uvm": "uveal melanoma",
    "hnscc": "head and neck squamous cell carcinoma",
    "thca": "thyroid carcinoma",
    "prad": "prostate adenocarcinoma",
    "blca": "bladder urothelial carcinoma",
    "meso": "mesothelioma",
    "sarc": "sarcoma",
    "lcnec": "large cell neuroendocrine carcinoma",
}


# ---------------------------------------------------------------------------
# Public result & input types (PR 2 matcher-local; API models belong to PR 4+)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FusionMatchQuery:
    """Ordered 5'::3' fusion query with optional breakpoint and tumor context."""

    five_prime_partner: Union[str, ResolvedGene]
    three_prime_partner: Union[str, ResolvedGene]
    five_prime_exon: Optional[Union[int, str]] = None
    three_prime_exon: Optional[Union[int, str]] = None
    five_prime_transcript: Optional[str] = None
    three_prime_transcript: Optional[str] = None
    five_prime_exon_offset: Optional[Union[int, str]] = None
    five_prime_exon_offset_direction: Optional[str] = None
    three_prime_exon_offset: Optional[Union[int, str]] = None
    three_prime_exon_offset_direction: Optional[str] = None
    tumor_type: Optional[str] = None


@dataclass(frozen=True)
class PartnerSideMatch:
    """Records which partner gene matched and on which side in input vs CIViC."""

    gene: str
    input_side: PartnerSide
    civic_side: PartnerSide

    @property
    def same_side(self) -> bool:
        return self.input_side == self.civic_side


@dataclass(frozen=True)
class DoidResolution:
    """Outcome of resolving an input tumor string or DOID against pinned DOID."""

    doid: Optional[str]
    normalized_input: str
    matched_via: Literal[
        "explicit_doid",
        "name",
        "synonym",
        "abbreviation_name",
        "abbreviation_synonym",
        "unresolved",
    ]
    ambiguous_candidates: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class DiseaseMatchResult:
    """DOID hierarchy comparison between an input tumor type and a CIViC DOID.

    Direction convention for ``ancestor`` and ``descendant``:
    - ``exact``: input DOID == CIViC DOID (both active, non-deprecated terms).
    - ``pan_cancer``: CIViC DOID is a plan root cancer term (``"162"`` or
      ``"14566"``) and is an ancestor of input DOID (takes precedence over
      ``ancestor``).
    - ``ancestor``: CIViC DOID is a broader ontology ancestor of input DOID
      via ``is_a`` edges (CIViC ⊃ input; e.g., input ``"3910"`` LUAD vs
      CIViC ``"3908"`` NSCLC).
    - ``descendant``: CIViC DOID is a narrower ontology descendant of input
      DOID via ``is_a`` edges (CIViC ⊂ input; e.g., input ``"3908"`` NSCLC vs
      CIViC ``"3910"`` LUAD).
    - ``other``: both resolve to distinct active DOID terms with no ``is_a``
      ancestor/descendant relationship between them.
    - ``unresolved``: input tumor text is empty/unmapped/ambiguous, CIViC DOID
      is missing, either DOID is absent or deprecated in the pinned ontology,
      or the two terms form a mutual ``is_a`` cycle.
    """

    match_class: DiseaseMatchClass
    input_doid: Optional[str]
    civic_doid: Optional[str]
    reason: str


@dataclass(frozen=True)
class MatchedCivicEvidence:
    """Retained accepted CIViC Evidence Item with scoring-eligibility markers."""

    evidence_id: int
    molecular_profile_id: int
    evidence_type: Optional[str]
    evidence_direction: Optional[str]
    evidence_level: Optional[str]
    significance: Optional[str]
    variant_origin: Optional[str]
    disease: Optional[str]
    doid: Optional[str]
    source_type: str
    pmid: Optional[str]
    evidence_civic_url: str
    is_flagged: bool
    somatic_scoring_eligible: bool
    ineligibility_reasons: tuple[str, ...]
    disease_match: Optional[DiseaseMatchResult] = None


@dataclass(frozen=True)
class MatchedCivicAssertion:
    """Retained accepted CIViC Assertion with scoring-eligibility markers."""

    assertion_id: int
    molecular_profile_id: int
    assertion_type: Optional[str]
    assertion_direction: Optional[str]
    significance: Optional[str]
    clingen_codes: Optional[str]
    amp_category: Optional[str]
    acmg_codes: Optional[str]
    disease: Optional[str]
    doid: Optional[str]
    assertion_civic_url: str
    accepted_evidence_ids: tuple[int, ...]
    is_flagged: bool
    somatic_scoring_eligible: bool
    ineligibility_reasons: tuple[str, ...]
    disease_match: Optional[DiseaseMatchResult] = None


@dataclass(frozen=True)
class CivicFusionMatch:
    """One retained CIViC simple fusion Molecular Profile match.

    Note on ``exact_fusion_exon``: qualifying for ``exact_fusion_exon`` requires
    compatible exons, transcript families, and exon offsets on both sides
    (missing values evaluate as ``"unknown"``, never ``"compatible"``). Current
    ACGC inputs carry no exon offsets, so ``exact_fusion_exon`` is not reached
    by ordinary ACGC inputs today; this matcher intentionally does not loosen
    the rule or assume offset 0 (any policy change belongs to a later PR).
    """

    molecular_profile_id: int
    molecular_profile_name: str
    variant_id: int
    feature_id: Optional[int]
    feature_name: Optional[str]
    variant_name: str
    vicc_compliant_name: Optional[str]
    five_prime_partner: Optional[str]
    five_prime_partner_status: Optional[str]
    three_prime_partner: Optional[str]
    three_prime_partner_status: Optional[str]
    match_tier: MatchTier
    matched_partner_sides: tuple[PartnerSideMatch, ...]
    tier_reason: str
    is_exon_specific_variant: bool
    junction_exon_eligible: bool
    exon_compatibility: CompatibilityStatus
    transcript_compatibility: CompatibilityStatus
    offset_compatibility: CompatibilityStatus
    is_flagged: bool
    somatic_scoring_eligible: bool
    ineligibility_reasons: tuple[str, ...]
    evidence_items: tuple[MatchedCivicEvidence, ...]
    assertions: tuple[MatchedCivicAssertion, ...]

    @property
    def evidence_ids(self) -> tuple[int, ...]:
        return tuple(item.evidence_id for item in self.evidence_items)

    @property
    def assertion_ids(self) -> tuple[int, ...]:
        return tuple(item.assertion_id for item in self.assertions)


@dataclass(frozen=True)
class FusionMatchResult:
    """Complete deterministic fusion matching result for one query."""

    matcher_version: str
    query_five_prime_partner: Optional[str]
    query_three_prime_partner: Optional[str]
    matches: tuple[CivicFusionMatch, ...]


# ---------------------------------------------------------------------------
# Normalization helpers (HGNC partner, exon, transcript, offset, DOID)
# ---------------------------------------------------------------------------


def normalize_tumor_text(tumor_type: Optional[str]) -> str:
    """Case-, dash-, and whitespace-insensitive tumor text normalization.

    Matches ``src.pipeline.literature.normalize_tumor_identity``.
    """
    return " ".join((tumor_type or "").lower().translate(_TUMOR_TEXT_TRANSLATION).split())


def normalize_doid_id(raw: Optional[str]) -> Optional[str]:
    """Normalize a DOID identifier to its digit string, preserving leading zeros."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    match = _DOID_EXPLICIT_RE.fullmatch(text)
    if not match:
        return None
    return match.group(1)


def _is_intergenic_symbol(symbol: str) -> bool:
    cleaned = symbol.strip().upper()
    return not cleaned or cleaned in _INTERGENIC_PLACEHOLDERS or bool(_DASH_RUN_RE.fullmatch(cleaned))


def _build_resolved_gene_maps(
    resolved_genes: Optional[Mapping[str, Union[str, ResolvedGene]]] = None,
) -> tuple[dict[str, str], dict[str, str], frozenset[str]]:
    """Build explicit direct-symbol, unambiguous-alias, and ambiguous-symbol maps.

    Only entries explicitly supplied in ``resolved_genes`` populate these maps;
    an input ``ResolvedGene``'s ``alias_symbols`` list is never used to rewrite
    an independently approved CIViC partner symbol.
    """
    direct_candidates: dict[str, set[str]] = {}
    alias_candidates: dict[str, set[str]] = {}

    def _register_direct(token_raw: str, canonical_raw: str) -> None:
        token = token_raw.strip().upper()
        canonical = canonical_raw.strip().upper()
        if token and not _is_intergenic_symbol(canonical):
            direct_candidates.setdefault(token, set()).add(canonical)

    def _register_alias(token_raw: str, canonical_raw: str) -> None:
        token = token_raw.strip().upper()
        canonical = canonical_raw.strip().upper()
        if token and not _is_intergenic_symbol(canonical):
            alias_candidates.setdefault(token, set()).add(canonical)

    if resolved_genes:
        for key, value in resolved_genes.items():
            if isinstance(value, ResolvedGene):
                if not value.resolved or not value.canonical_symbol:
                    continue
                canonical = value.canonical_symbol.strip().upper()
                if _is_intergenic_symbol(canonical):
                    continue
                _register_direct(key, canonical)
                _register_direct(canonical, canonical)
                if value.input_symbol:
                    _register_direct(value.input_symbol, canonical)
                for raw in (*value.alias_symbols, *value.prev_symbols):
                    if raw:
                        _register_alias(raw, canonical)
            elif isinstance(value, str):
                _register_direct(key, value)

    ambiguous: set[str] = {
        sym for sym, cands in direct_candidates.items() if len(cands) > 1
    } | {
        sym for sym, cands in alias_candidates.items() if len(cands) > 1
    }
    direct_map = {
        sym: next(iter(cands))
        for sym, cands in direct_candidates.items()
        if len(cands) == 1
    }
    alias_map = {
        sym: next(iter(cands))
        for sym, cands in alias_candidates.items()
        if len(cands) == 1 and sym not in direct_map and sym not in ambiguous
    }
    return direct_map, alias_map, frozenset(ambiguous)


def _resolve_via_callback(
    symbol: str,
    gene_resolver: Optional[Callable[[str], Optional[Union[str, ResolvedGene]]]],
) -> Optional[str]:
    if gene_resolver is None:
        return None
    resolved = gene_resolver(symbol)
    if isinstance(resolved, ResolvedGene):
        if resolved.resolved and resolved.canonical_symbol:
            sym = resolved.canonical_symbol.strip().upper()
            return None if _is_intergenic_symbol(sym) else sym
        return None
    if isinstance(resolved, str):
        sym = resolved.strip().upper()
        return None if _is_intergenic_symbol(sym) else sym
    return None


def _canonicalize_query_partner(
    partner: Optional[Union[str, ResolvedGene]],
    direct_map: Mapping[str, str],
    alias_map: Mapping[str, str],
    ambiguous_symbols: frozenset[str],
    gene_resolver: Optional[Callable[[str], Optional[Union[str, ResolvedGene]]]] = None,
) -> Optional[str]:
    """Canonicalize a query partner; returns None if intergenic, ambiguous, or conflicting."""
    if partner is None:
        return None

    if isinstance(partner, ResolvedGene):
        if partner.resolved and partner.canonical_symbol:
            sym = partner.canonical_symbol.strip().upper()
            return None if _is_intergenic_symbol(sym) else sym
        raw = partner.input_symbol.strip().upper()
    else:
        raw = str(partner).strip().upper()

    if _is_intergenic_symbol(raw):
        return None

    resolver_sym = _resolve_via_callback(raw, gene_resolver)
    if raw in direct_map:
        mapped_sym: Optional[str] = direct_map[raw]
    elif raw in ambiguous_symbols:
        return None if resolver_sym is None else resolver_sym
    else:
        mapped_sym = alias_map.get(raw)

    if resolver_sym is not None and mapped_sym is not None and resolver_sym != mapped_sym:
        # Conflicting identities between resolver and resolved_genes -> unresolved.
        return None

    if resolver_sym is not None:
        return resolver_sym
    if mapped_sym is not None:
        return mapped_sym
    return raw


def _canonicalize_civic_partner(
    partner: Optional[str],
    direct_map: Mapping[str, str],
    ambiguous_symbols: frozenset[str],
    gene_resolver: Optional[Callable[[str], Optional[Union[str, ResolvedGene]]]] = None,
) -> Optional[str]:
    """Canonicalize a CIViC partner symbol without letting input aliases override it.

    An available ``gene_resolver`` takes precedence; explicit ``resolved_genes``
    direct keys are checked next (with conflicts treated as unresolved). Query-
    derived alias lists are never applied to CIViC partner symbols.
    """
    if partner is None:
        return None
    raw = str(partner).strip().upper()
    if _is_intergenic_symbol(raw):
        return None

    resolver_sym = _resolve_via_callback(raw, gene_resolver)
    direct_sym = direct_map.get(raw)

    if resolver_sym is not None and direct_sym is not None and resolver_sym != direct_sym:
        return None
    if resolver_sym is not None:
        return resolver_sym
    if direct_sym is not None:
        return direct_sym
    if raw in ambiguous_symbols:
        return None
    return raw


def _parse_exon(raw: Optional[Union[int, str]]) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    match = _EXON_TOKEN_RE.fullmatch(text)
    if not match:
        return None
    val = int(match.group(1))
    return val if val > 0 else None


def _normalize_transcript_family(raw: Optional[str]) -> Optional[str]:
    """Strip numeric version suffix to obtain transcript family (e.g. ENST00000318522)."""
    if raw is None:
        return None
    text = str(raw).strip().upper()
    if not text or text in _TRANSCRIPT_PLACEHOLDERS:
        return None
    match = _TRANSCRIPT_VERSION_RE.fullmatch(text)
    if not match:
        return None
    return match.group(1)


def _parse_direction(direction: Optional[str]) -> Optional[int]:
    if direction is None:
        return None
    token = str(direction).strip().lower()
    if not token:
        return None
    if token in {"positive", "pos", "+"}:
        return 1
    if token in {"negative", "neg", "-"}:
        return -1
    return None


def _parse_input_offset(
    offset: Optional[Union[int, str]],
    direction: Optional[str] = None,
) -> Optional[int]:
    """Parse an input exon offset to a signed int, or None if missing/ambiguous."""
    if offset is None or isinstance(offset, bool):
        return None

    has_dir_text = direction is not None and bool(str(direction).strip())
    parsed_dir = _parse_direction(direction)
    if has_dir_text and parsed_dir is None:
        return None

    if isinstance(offset, int):
        if offset == 0:
            return 0
        if offset < 0:
            if parsed_dir == 1:
                return None
            return offset
        if parsed_dir is not None:
            return parsed_dir * offset
        return offset

    text = str(offset).strip()
    if not text:
        return None

    signed_match = _SIGNED_INT_RE.fullmatch(text)
    if signed_match:
        sign = 1 if signed_match.group(1) == "+" else -1
        mag = int(signed_match.group(2))
        if mag == 0:
            return 0
        if parsed_dir is not None and parsed_dir != sign:
            return None
        return sign * mag

    unsigned_match = _UNSIGNED_INT_RE.fullmatch(text)
    if unsigned_match:
        mag = int(unsigned_match.group(1))
        if mag == 0:
            return 0
        if parsed_dir is None:
            # Unsigned non-zero string without direction is ambiguous -> unknown.
            return None
        return parsed_dir * mag

    return None


@dataclass(frozen=True)
class _ParsedViccExonInfo:
    five_transcript_family: Optional[str]
    five_exon: Optional[int]
    five_offset: Optional[int]
    three_transcript_family: Optional[str]
    three_exon: Optional[int]
    three_offset: Optional[int]


def _parse_vicc_exon_fusion(vicc_name: Optional[str]) -> Optional[_ParsedViccExonInfo]:
    if not vicc_name:
        return None
    match = _VICC_EXON_FUSION_RE.fullmatch(vicc_name.strip())
    if not match:
        return None
    tx5, ex5, s5, o5, tx3, ex3, s3, o3 = match.groups()
    off5 = 0 if o5 is None else (int(o5) if s5 == "+" else -int(o5))
    off3 = 0 if o3 is None else (int(o3) if s3 == "+" else -int(o3))
    return _ParsedViccExonInfo(
        five_transcript_family=_normalize_transcript_family(tx5),
        five_exon=int(ex5),
        five_offset=off5,
        three_transcript_family=_normalize_transcript_family(tx3),
        three_exon=int(ex3),
        three_offset=off3,
    )


def _parse_civic_offset(
    offset_raw: Optional[str],
    direction_raw: Optional[str],
    vicc_side_offset: Optional[int],
    name_side_offset: Optional[int],
) -> Optional[int]:
    """Parse CIViC's structured offset, verifying consistency with VICC/variant name.

    In CIViC TSVs, canonical exon boundaries (offset 0) leave ``*_exon_offset``
    and ``*_exon_offset_direction`` empty while ``vicc_compliant_name`` encodes
    ``:e.<N>`` with no ``±offset``. If both structured offset columns AND
    VICC/name offset cues are absent, return ``None`` (unknown).
    """
    has_offset = offset_raw is not None and bool(str(offset_raw).strip())
    has_dir = direction_raw is not None and bool(str(direction_raw).strip())

    if has_offset or has_dir:
        if not has_offset:
            return None
        parsed = _parse_input_offset(offset_raw, direction_raw)
        if parsed is None:
            return None
        if vicc_side_offset is not None and vicc_side_offset != parsed:
            return None
        if name_side_offset is not None and name_side_offset != parsed:
            return None
        return parsed

    # Neither structured offset nor direction is populated.
    if name_side_offset is not None:
        if vicc_side_offset is not None and vicc_side_offset != name_side_offset:
            return None
        return name_side_offset
    if vicc_side_offset is not None:
        return vicc_side_offset
    return None


def _compare_pair_values(
    input_five: Optional[object],
    civic_five: Optional[object],
    input_three: Optional[object],
    civic_three: Optional[object],
) -> CompatibilityStatus:
    """Compare a 5'/3' pair of breakpoint attributes conservatively.

    - If either side has both values present and they differ -> ``"incompatible"``.
    - Else if both sides have both values present and equal -> ``"compatible"``.
    - Otherwise (any value missing/unknown) -> ``"unknown"`` (never ``"compatible"``).
    """
    five_status: CompatibilityStatus
    if input_five is not None and civic_five is not None:
        five_status = "compatible" if input_five == civic_five else "incompatible"
    else:
        five_status = "unknown"

    three_status: CompatibilityStatus
    if input_three is not None and civic_three is not None:
        three_status = "compatible" if input_three == civic_three else "incompatible"
    else:
        three_status = "unknown"

    if five_status == "incompatible" or three_status == "incompatible":
        return "incompatible"
    if five_status == "compatible" and three_status == "compatible":
        return "compatible"
    return "unknown"


# ---------------------------------------------------------------------------
# DOID Ontology & Disease Matching (§2.2)
# ---------------------------------------------------------------------------


class DoidOntology:
    """Offline Disease Ontology (DOID) hierarchy matcher over pinned SQLite tables."""

    def __init__(
        self,
        terms: Iterable[DoidTermRow],
        edges: Iterable[tuple[str, str]],
    ) -> None:
        self._terms: dict[str, DoidTermRow] = {}
        self._by_name: dict[str, list[str]] = {}
        self._by_synonym: dict[str, list[str]] = {}

        for term in sorted(terms, key=lambda t: t.doid):
            doid_id = normalize_doid_id(term.doid)
            if doid_id is None:
                continue
            self._terms[doid_id] = DoidTermRow(
                doid=doid_id,
                name=term.name,
                deprecated=bool(term.deprecated),
                synonyms=tuple(term.synonyms),
            )
            if term.deprecated:
                continue
            norm_name = normalize_tumor_text(term.name)
            if norm_name:
                self._by_name.setdefault(norm_name, []).append(doid_id)
            seen_syns: set[str] = set()
            for syn in term.synonyms:
                norm_syn = normalize_tumor_text(syn)
                if norm_syn and norm_syn not in seen_syns:
                    seen_syns.add(norm_syn)
                    self._by_synonym.setdefault(norm_syn, []).append(doid_id)

        parents_map: dict[str, set[str]] = {}
        for raw_child, raw_parent in edges:
            child = normalize_doid_id(raw_child)
            parent = normalize_doid_id(raw_parent)
            if child is None or parent is None:
                continue
            parents_map.setdefault(child, set()).add(parent)

        self._parents: dict[str, tuple[str, ...]] = {
            child: tuple(sorted(parents)) for child, parents in parents_map.items()
        }
        self._ancestor_cache: dict[str, frozenset[str]] = {}

    @classmethod
    def from_index(cls, index: CivicSnapshotIndex) -> "DoidOntology":
        """Load the pinned DOID terms and ``is_a`` edges from a read-only index."""
        return cls(index.get_all_doid_terms(), index.get_all_doid_edges())

    def get_term(self, doid: str) -> Optional[DoidTermRow]:
        key = normalize_doid_id(doid)
        if key is None:
            return None
        return self._terms.get(key)

    def parents(self, doid: str) -> tuple[str, ...]:
        key = normalize_doid_id(doid)
        if key is None:
            return ()
        return self._parents.get(key, ())

    def ancestors(self, doid: str) -> frozenset[str]:
        """Return all strict ``is_a`` ancestors of ``doid`` (multi-parent & cycle-safe).

        Iterative traversal with a visited set guarantees termination even if
        the ontology graph contains cycles or diamond multi-parent paths.
        """
        key = normalize_doid_id(doid)
        if key is None or key not in self._terms:
            return frozenset()
        cached = self._ancestor_cache.get(key)
        if cached is not None:
            return cached

        visited: set[str] = set()
        queue: deque[str] = deque(self._parents.get(key, ()))
        while queue:
            current = queue.popleft()
            if current == key or current in visited:
                continue
            visited.add(current)
            for parent in self._parents.get(current, ()):
                if parent != key and parent not in visited:
                    queue.append(parent)

        result = frozenset(visited)
        self._ancestor_cache[key] = result
        return result

    def _lookup_text_unique(
        self, normalized_text: str
    ) -> tuple[Optional[str], Optional[Literal["name", "synonym"]], tuple[str, ...]]:
        name_hits = set(self._by_name.get(normalized_text) or ())
        syn_hits = set(self._by_synonym.get(normalized_text) or ())
        all_hits = sorted(name_hits | syn_hits)
        if not all_hits:
            return None, None, ()
        if len(all_hits) > 1:
            return None, None, tuple(all_hits)
        matched_doid = all_hits[0]
        kind: Literal["name", "synonym"] = "name" if matched_doid in name_hits else "synonym"
        return matched_doid, kind, ()

    def resolve_tumor_type(self, tumor_type: Optional[str]) -> DoidResolution:
        """Resolve an input tumor type (explicit DOID or text) against pinned DOID.

        Unmapped, deprecated, missing, or ambiguous inputs return ``doid=None``
        (``matched_via="unresolved"``) and are never promoted to ``exact``.
        """
        raw = (tumor_type or "").strip()
        normalized = normalize_tumor_text(raw)
        if not raw:
            return DoidResolution(
                doid=None,
                normalized_input="",
                matched_via="unresolved",
                reason="empty tumor type",
            )

        explicit = normalize_doid_id(raw)
        if explicit is not None:
            term = self._terms.get(explicit)
            if term is None:
                return DoidResolution(
                    doid=None,
                    normalized_input=normalized,
                    matched_via="unresolved",
                    reason=f"DOID:{explicit} not found in pinned ontology",
                )
            if term.deprecated:
                return DoidResolution(
                    doid=None,
                    normalized_input=normalized,
                    matched_via="unresolved",
                    reason=f"DOID:{explicit} is deprecated in pinned ontology",
                )
            return DoidResolution(
                doid=explicit,
                normalized_input=normalized,
                matched_via="explicit_doid",
                reason=f"explicit DOID:{explicit}",
            )

        doid, kind, ambiguous = self._lookup_text_unique(normalized)
        if doid is not None and kind is not None:
            return DoidResolution(
                doid=doid,
                normalized_input=normalized,
                matched_via=kind,
                reason=f"matched DOID:{doid} by {kind}",
            )
        if ambiguous:
            return DoidResolution(
                doid=None,
                normalized_input=normalized,
                matched_via="unresolved",
                ambiguous_candidates=ambiguous,
                reason=f"ambiguous tumor type text matches multiple DOIDs: {', '.join(ambiguous)}",
            )

        canonical_phrase = _PRIMARY_TUMOR_ABBREVIATIONS.get(normalized)
        if canonical_phrase:
            alias_norm = normalize_tumor_text(canonical_phrase)
            doid, kind, ambiguous = self._lookup_text_unique(alias_norm)
            if doid is not None and kind is not None:
                via: Literal["abbreviation_name", "abbreviation_synonym"] = (
                    "abbreviation_name" if kind == "name" else "abbreviation_synonym"
                )
                return DoidResolution(
                    doid=doid,
                    normalized_input=normalized,
                    matched_via=via,
                    reason=f"matched DOID:{doid} via abbreviation {normalized!r} -> {alias_norm!r}",
                )
            if ambiguous:
                return DoidResolution(
                    doid=None,
                    normalized_input=normalized,
                    matched_via="unresolved",
                    ambiguous_candidates=ambiguous,
                    reason=(
                        f"ambiguous abbreviation {normalized!r} matches multiple DOIDs: "
                        f"{', '.join(ambiguous)}"
                    ),
                )

        return DoidResolution(
            doid=None,
            normalized_input=normalized,
            matched_via="unresolved",
            reason=f"unmapped tumor type text: {raw!r}",
        )

    def classify(
        self,
        input_tumor: Optional[str],
        civic_doid: Optional[str],
    ) -> DiseaseMatchResult:
        """Classify ``input_tumor`` against a ``civic_doid`` using pinned DOID ``is_a`` edges.

        Direction semantics (CIViC relative to input):
        - ``exact``: input DOID == CIViC DOID.
        - ``pan_cancer``: CIViC DOID is a root cancer term (``"162"`` or ``"14566"``)
          and is an ancestor of input DOID (takes precedence over ``ancestor``).
        - ``ancestor``: CIViC DOID is a broader ancestor of input DOID
          (CIViC ⊃ input, e.g., input LUAD ``"3910"`` vs CIViC NSCLC ``"3908"``).
        - ``descendant``: CIViC DOID is a narrower descendant of input DOID
          (CIViC ⊂ input, e.g., input NSCLC ``"3908"`` vs CIViC LUAD ``"3910"``).
        - ``other``: both resolve to distinct active DOID terms with no
          ancestor/descendant relationship between them.
        - ``unresolved``: input is empty/unmapped/ambiguous, CIViC DOID is missing,
          either term is missing or deprecated in the pinned ontology, or both
          terms sit on a mutual ``is_a`` cycle.
        """
        resolved_input = self.resolve_tumor_type(input_tumor)
        norm_civic = normalize_doid_id(civic_doid)

        if norm_civic is None:
            return DiseaseMatchResult(
                match_class="unresolved",
                input_doid=resolved_input.doid,
                civic_doid=None,
                reason="CIViC record has no valid DOID",
            )

        civic_term = self._terms.get(norm_civic)
        if civic_term is None:
            return DiseaseMatchResult(
                match_class="unresolved",
                input_doid=resolved_input.doid,
                civic_doid=norm_civic,
                reason=f"CIViC DOID:{norm_civic} not found in pinned ontology",
            )
        if civic_term.deprecated:
            return DiseaseMatchResult(
                match_class="unresolved",
                input_doid=resolved_input.doid,
                civic_doid=norm_civic,
                reason=f"CIViC DOID:{norm_civic} is deprecated in pinned ontology",
            )

        if resolved_input.doid is None:
            return DiseaseMatchResult(
                match_class="unresolved",
                input_doid=None,
                civic_doid=norm_civic,
                reason=resolved_input.reason,
            )

        input_doid = resolved_input.doid
        if input_doid == norm_civic:
            return DiseaseMatchResult(
                match_class="exact",
                input_doid=input_doid,
                civic_doid=norm_civic,
                reason=f"exact DOID match (DOID:{input_doid})",
            )

        input_ancestors = self.ancestors(input_doid)
        civic_ancestors = self.ancestors(norm_civic)

        civic_is_ancestor = norm_civic in input_ancestors
        civic_is_descendant = input_doid in civic_ancestors

        if civic_is_ancestor and civic_is_descendant:
            return DiseaseMatchResult(
                match_class="unresolved",
                input_doid=input_doid,
                civic_doid=norm_civic,
                reason=(
                    f"cyclic DOID is_a relationship between DOID:{input_doid} "
                    f"and DOID:{norm_civic}"
                ),
            )

        if civic_is_ancestor:
            if norm_civic in PAN_CANCER_DOIDS:
                return DiseaseMatchResult(
                    match_class="pan_cancer",
                    input_doid=input_doid,
                    civic_doid=norm_civic,
                    reason=(
                        f"CIViC DOID:{norm_civic} ({civic_term.name}) is a root "
                        f"pan-cancer ancestor of DOID:{input_doid}"
                    ),
                )
            return DiseaseMatchResult(
                match_class="ancestor",
                input_doid=input_doid,
                civic_doid=norm_civic,
                reason=(
                    f"CIViC DOID:{norm_civic} ({civic_term.name}) is a broader "
                    f"ancestor of input DOID:{input_doid}"
                ),
            )

        if civic_is_descendant:
            return DiseaseMatchResult(
                match_class="descendant",
                input_doid=input_doid,
                civic_doid=norm_civic,
                reason=(
                    f"CIViC DOID:{norm_civic} ({civic_term.name}) is a narrower "
                    f"descendant of input DOID:{input_doid}"
                ),
            )

        return DiseaseMatchResult(
            match_class="other",
            input_doid=input_doid,
            civic_doid=norm_civic,
            reason=f"distinct DOID terms (input DOID:{input_doid} vs CIViC DOID:{norm_civic})",
        )


# ---------------------------------------------------------------------------
# Fusion Matching (§2.1)
# ---------------------------------------------------------------------------


def _evaluate_evidence_eligibility(
    row: CivicEvidenceRow,
    *,
    profile_flagged: bool,
) -> tuple[bool, bool, tuple[str, ...]]:
    """Return (is_flagged, somatic_scoring_eligible, ineligibility_reasons)."""
    flagged = bool(row.is_flagged or profile_flagged)
    reasons: list[str] = []
    if flagged:
        reasons.append("flagged")
    if (row.evidence_type or "").strip().lower() == "predisposing":
        reasons.append("predisposing")
    if (row.variant_origin or "").strip().lower() in _GERMLINE_ORIGINS:
        reasons.append("germline_origin")
    return flagged, len(reasons) == 0, tuple(reasons)


def _evaluate_assertion_eligibility(
    row: CivicAssertionRow,
    *,
    profile_flagged: bool,
) -> tuple[bool, bool, tuple[str, ...]]:
    """Return (is_flagged, somatic_scoring_eligible, ineligibility_reasons)."""
    flagged = bool(row.is_flagged or profile_flagged)
    reasons: list[str] = []
    if flagged:
        reasons.append("flagged")
    if (row.assertion_type or "").strip().lower() == "predisposing":
        reasons.append("predisposing")
    return flagged, len(reasons) == 0, tuple(reasons)


def _classify_fusion_variant(
    variant: CivicVariantRow,
    mp: CivicMolecularProfileRow,
    *,
    query_five: Optional[str],
    query_three: Optional[str],
    input_five_exon: Optional[int],
    input_three_exon: Optional[int],
    input_five_tx: Optional[str],
    input_three_tx: Optional[str],
    input_five_offset: Optional[int],
    input_three_offset: Optional[int],
    direct_map: Mapping[str, str],
    ambiguous_symbols: frozenset[str],
    gene_resolver: Optional[Callable[[str], Optional[Union[str, ResolvedGene]]]] = None,
) -> Optional[
    tuple[
        MatchTier,
        tuple[PartnerSideMatch, ...],
        str,
        bool,
        CompatibilityStatus,
        CompatibilityStatus,
        CompatibilityStatus,
    ]
]:
    """Classify one CIViC variant/MP row against an ordered fusion query.

    Returns ``None`` if the variant is excluded or does not share a partner.
    """
    # §2.1 hard exclusions: non-fusion profiles & simple-MP back-reference check.
    if (variant.feature_type or "").strip().lower() != "fusion":
        return None
    if variant.single_variant_molecular_profile_id != mp.molecular_profile_id:
        return None
    if variant.molecular_profile_id != mp.molecular_profile_id:
        return None
    if mp.variant_id != variant.variant_id:
        return None

    variant_name = (variant.variant or "").strip()
    is_generic_fusion = variant_name.lower() == "fusion"
    exon_name_match = _EXON_VARIANT_RE.fullmatch(variant_name)
    is_exon_specific = exon_name_match is not None

    # Exclude expression / wildtype / categorical gene-class profiles even if attached
    # to a Fusion feature row.
    if not is_generic_fusion and not is_exon_specific:
        return None

    five_status = (variant.five_prime_partner_status or "").strip().upper()
    three_status = (variant.three_prime_partner_status or "").strip().upper()

    civic_five = (
        _canonicalize_civic_partner(
            variant.five_prime_partner, direct_map, ambiguous_symbols, gene_resolver
        )
        if five_status == "KNOWN"
        else None
    )
    civic_three = (
        _canonicalize_civic_partner(
            variant.three_prime_partner, direct_map, ambiguous_symbols, gene_resolver
        )
        if three_status == "KNOWN"
        else None
    )

    # 1. Partner-agnostic CIViC profiles (partner status MULTIPLE on one side).
    #    Retained ONLY when the KNOWN partner is on the SAME side as in the input.
    if five_status == "MULTIPLE" and three_status == "KNOWN":
        if civic_three is not None and query_three is not None and civic_three == query_three:
            side_match = (
                PartnerSideMatch(
                    gene=civic_three,
                    input_side="three_prime",
                    civic_side="three_prime",
                ),
            )
            return (
                "partner_agnostic_fusion",
                side_match,
                f"partner-agnostic 5' MULTIPLE fusion matching 3' partner {civic_three}",
                is_exon_specific,
                "unknown",
                "unknown",
                "unknown",
            )
        return None

    if five_status == "KNOWN" and three_status == "MULTIPLE":
        if civic_five is not None and query_five is not None and civic_five == query_five:
            side_match = (
                PartnerSideMatch(
                    gene=civic_five,
                    input_side="five_prime",
                    civic_side="five_prime",
                ),
            )
            return (
                "partner_agnostic_fusion",
                side_match,
                f"partner-agnostic 3' MULTIPLE fusion matching 5' partner {civic_five}",
                is_exon_specific,
                "unknown",
                "unknown",
                "unknown",
            )
        return None

    # Require both partners KNOWN for exact, discordant, reverse, or alternate-partner tiers.
    if five_status != "KNOWN" or three_status != "KNOWN":
        return None
    if civic_five is None or civic_three is None:
        return None

    # 2. Exact ordered pair (5'::3' matches input 5'::3').
    if (
        query_five is not None
        and query_three is not None
        and civic_five == query_five
        and civic_three == query_three
    ):
        both_sides = (
            PartnerSideMatch(gene=civic_five, input_side="five_prime", civic_side="five_prime"),
            PartnerSideMatch(gene=civic_three, input_side="three_prime", civic_side="three_prime"),
        )
        if is_generic_fusion:
            return (
                "exact_fusion_pair",
                both_sides,
                "ordered 5'::3' pair match against generic Fusion profile (not exon-specific)",
                False,
                "unknown",
                "unknown",
                "unknown",
            )

        assert exon_name_match is not None
        n5_s, s5, o5_s, n3_s, s3, o3_s = exon_name_match.groups()
        name_five_exon = int(n5_s)
        name_three_exon = int(n3_s)
        name_five_offset = None if o5_s is None else (int(o5_s) if s5 == "+" else -int(o5_s))
        name_three_offset = None if o3_s is None else (int(o3_s) if s3 == "+" else -int(o3_s))

        vicc_info = _parse_vicc_exon_fusion(variant.vicc_compliant_name)

        # Validate internal consistency of CIViC exon & transcript coordinates.
        # If variant name / VICC name disagrees with structured columns (e.g.
        # VID4881 e4::e1 with three_prime_start_exon='2'), conservatively treat
        # that coordinate as unknown rather than guessing an interpretation.
        civic_five_exon = _parse_exon(variant.five_prime_end_exon)
        if civic_five_exon != name_five_exon or (
            vicc_info is not None and vicc_info.five_exon != civic_five_exon
        ):
            civic_five_exon = None

        civic_three_exon = _parse_exon(variant.three_prime_start_exon)
        if civic_three_exon != name_three_exon or (
            vicc_info is not None and vicc_info.three_exon != civic_three_exon
        ):
            civic_three_exon = None

        civic_five_tx = _normalize_transcript_family(variant.five_prime_transcript)
        if (
            vicc_info is not None
            and vicc_info.five_transcript_family is not None
            and civic_five_tx != vicc_info.five_transcript_family
        ):
            civic_five_tx = None

        civic_three_tx = _normalize_transcript_family(variant.three_prime_transcript)
        if (
            vicc_info is not None
            and vicc_info.three_transcript_family is not None
            and civic_three_tx != vicc_info.three_transcript_family
        ):
            civic_three_tx = None

        civic_five_offset = _parse_civic_offset(
            variant.five_prime_exon_offset,
            variant.five_prime_exon_offset_direction,
            vicc_info.five_offset if vicc_info is not None else None,
            name_five_offset,
        )
        civic_three_offset = _parse_civic_offset(
            variant.three_prime_exon_offset,
            variant.three_prime_exon_offset_direction,
            vicc_info.three_offset if vicc_info is not None else None,
            name_three_offset,
        )

        exon_compat = _compare_pair_values(
            input_five_exon, civic_five_exon, input_three_exon, civic_three_exon
        )
        tx_compat = _compare_pair_values(
            input_five_tx, civic_five_tx, input_three_tx, civic_three_tx
        )
        offset_compat = _compare_pair_values(
            input_five_offset, civic_five_offset, input_three_offset, civic_three_offset
        )

        if (
            exon_compat == "compatible"
            and tx_compat == "compatible"
            and offset_compat == "compatible"
        ):
            return (
                "exact_fusion_exon",
                both_sides,
                (
                    f"ordered 5'::3' exon-specific match ({variant_name}) with "
                    f"compatible exons, transcript families, and offsets"
                ),
                True,
                exon_compat,
                tx_compat,
                offset_compat,
            )

        if (
            exon_compat == "incompatible"
            or tx_compat == "incompatible"
            or offset_compat == "incompatible"
        ):
            conflicts = [
                label
                for label, status in (
                    ("exons", exon_compat),
                    ("transcripts", tx_compat),
                    ("offsets", offset_compat),
                )
                if status == "incompatible"
            ]
            return (
                "discordant_exon",
                both_sides,
                (
                    f"ordered 5'::3' exon-specific profile ({variant_name}) has "
                    f"conflicting {', '.join(conflicts)}; display-only, ineligible for C3"
                ),
                True,
                exon_compat,
                tx_compat,
                offset_compat,
            )

        unknowns = [
            label
            for label, status in (
                ("exons", exon_compat),
                ("transcripts", tx_compat),
                ("offsets", offset_compat),
            )
            if status == "unknown"
        ]
        return (
            "exact_fusion_pair",
            both_sides,
            (
                f"ordered 5'::3' pair match; exon-specific profile ({variant_name}) "
                f"cannot qualify for exact_fusion_exon because {', '.join(unknowns)} "
                f"compatibility is unknown (ineligible for C3)"
            ),
            True,
            exon_compat,
            tx_compat,
            offset_compat,
        )

    # 3. Reverse order (CIViC B::A for input A::B). Never an exact tier.
    if (
        query_five is not None
        and query_three is not None
        and query_five != query_three
        and civic_five == query_three
        and civic_three == query_five
    ):
        reverse_sides = (
            PartnerSideMatch(gene=query_five, input_side="five_prime", civic_side="three_prime"),
            PartnerSideMatch(gene=query_three, input_side="three_prime", civic_side="five_prime"),
        )
        return (
            "reverse_order_fusion",
            reverse_sides,
            (
                f"reverse partner orientation (CIViC {civic_five}::{civic_three} vs "
                f"input {query_five}::{query_three}); ineligible for exact-pair precedent"
            ),
            is_exon_specific,
            "unknown",
            "unknown",
            "unknown",
        )

    # 4. Alternate-partner match (one input partner with a different known partner).
    shared: list[PartnerSideMatch] = []
    if query_five is not None:
        if civic_five == query_five:
            shared.append(
                PartnerSideMatch(gene=query_five, input_side="five_prime", civic_side="five_prime")
            )
        if civic_three == query_five:
            shared.append(
                PartnerSideMatch(gene=query_five, input_side="five_prime", civic_side="three_prime")
            )
    if query_three is not None:
        if civic_five == query_three:
            shared.append(
                PartnerSideMatch(gene=query_three, input_side="three_prime", civic_side="five_prime")
            )
        if civic_three == query_three:
            shared.append(
                PartnerSideMatch(
                    gene=query_three, input_side="three_prime", civic_side="three_prime"
                )
            )

    if shared:
        deduped = tuple(
            sorted(
                dict.fromkeys(shared),
                key=lambda s: (_SIDE_ORDER[s.input_side], _SIDE_ORDER[s.civic_side], s.gene),
            )
        )
        desc = ", ".join(
            f"{m.gene} (input {m.input_side}, CIViC {m.civic_side})" for m in deduped
        )
        return (
            "partner_other_fusion",
            deduped,
            f"alternate-partner fusion ({civic_five}::{civic_three}) sharing {desc}",
            is_exon_specific,
            "unknown",
            "unknown",
            "unknown",
        )

    return None


class CivicMatcher:
    """Offline CIViC fusion and DOID disease matcher over a read-only index."""

    def __init__(self, index: CivicSnapshotIndex) -> None:
        self._index = index
        self._doid_ontology: Optional[DoidOntology] = None

    @property
    def doid_ontology(self) -> DoidOntology:
        if self._doid_ontology is None:
            self._doid_ontology = DoidOntology.from_index(self._index)
        return self._doid_ontology

    def classify_disease(
        self,
        input_tumor: Optional[str],
        civic_doid: Optional[str],
    ) -> DiseaseMatchResult:
        """Classify ``input_tumor`` against ``civic_doid`` using the pinned DOID graph."""
        return self.doid_ontology.classify(input_tumor, civic_doid)

    def match_fusion(
        self,
        query: FusionMatchQuery,
        *,
        resolved_genes: Optional[Mapping[str, Union[str, ResolvedGene]]] = None,
        gene_resolver: Optional[Callable[[str], Optional[Union[str, ResolvedGene]]]] = None,
    ) -> FusionMatchResult:
        """Match an ordered fusion query against all eligible simple fusion profiles.

        Note on ``exact_fusion_exon``: current ACGC inputs carry no exon offsets,
        so ``exact_fusion_exon`` is not reached by ordinary ACGC inputs today;
        missing offsets remain ``"unknown"`` (never assumed to be 0).
        """
        direct_map, alias_map, ambiguous_symbols = _build_resolved_gene_maps(
            resolved_genes=resolved_genes,
        )
        query_five = _canonicalize_query_partner(
            query.five_prime_partner,
            direct_map,
            alias_map,
            ambiguous_symbols,
            gene_resolver,
        )
        query_three = _canonicalize_query_partner(
            query.three_prime_partner,
            direct_map,
            alias_map,
            ambiguous_symbols,
            gene_resolver,
        )

        if query_five is None and query_three is None:
            return FusionMatchResult(
                matcher_version=MATCHER_VERSION,
                query_five_prime_partner=None,
                query_three_prime_partner=None,
                matches=(),
            )

        input_five_exon = _parse_exon(query.five_prime_exon)
        input_three_exon = _parse_exon(query.three_prime_exon)
        input_five_tx = _normalize_transcript_family(query.five_prime_transcript)
        input_three_tx = _normalize_transcript_family(query.three_prime_transcript)
        input_five_offset = _parse_input_offset(
            query.five_prime_exon_offset, query.five_prime_exon_offset_direction
        )
        input_three_offset = _parse_input_offset(
            query.three_prime_exon_offset, query.three_prime_exon_offset_direction
        )

        ontology = self.doid_ontology if query.tumor_type is not None else None
        retained: list[CivicFusionMatch] = []

        for variant in self._index.get_fusion_variants():
            mp = self._index.get_molecular_profile(variant.molecular_profile_id)
            if mp is None:
                continue

            classified = _classify_fusion_variant(
                variant,
                mp,
                query_five=query_five,
                query_three=query_three,
                input_five_exon=input_five_exon,
                input_three_exon=input_three_exon,
                input_five_tx=input_five_tx,
                input_three_tx=input_three_tx,
                input_five_offset=input_five_offset,
                input_three_offset=input_three_offset,
                direct_map=direct_map,
                ambiguous_symbols=ambiguous_symbols,
                gene_resolver=gene_resolver,
            )
            if classified is None:
                continue

            (
                match_tier,
                matched_sides,
                tier_reason,
                is_exon_specific,
                exon_compat,
                tx_compat,
                offset_compat,
            ) = classified

            profile_flagged = bool(mp.is_flagged or variant.is_flagged)

            # Enforce accepted status defensively on every EID.
            evidence_records: list[MatchedCivicEvidence] = []
            for erow in self._index.get_evidence_items_for_mp(mp.molecular_profile_id):
                if (erow.evidence_status or "").strip().lower() != "accepted":
                    continue
                ev_flagged, ev_eligible, ev_reasons = _evaluate_evidence_eligibility(
                    erow, profile_flagged=profile_flagged
                )
                dmatch = (
                    ontology.classify(query.tumor_type, erow.doid)
                    if ontology is not None
                    else None
                )
                evidence_records.append(
                    MatchedCivicEvidence(
                        evidence_id=erow.evidence_id,
                        molecular_profile_id=erow.molecular_profile_id,
                        evidence_type=erow.evidence_type,
                        evidence_direction=erow.evidence_direction,
                        evidence_level=erow.evidence_level,
                        significance=erow.significance,
                        variant_origin=erow.variant_origin,
                        disease=erow.disease,
                        doid=erow.doid,
                        source_type=erow.source_type,
                        pmid=erow.pmid,
                        evidence_civic_url=erow.evidence_civic_url,
                        is_flagged=ev_flagged,
                        somatic_scoring_eligible=ev_eligible,
                        ineligibility_reasons=ev_reasons,
                        disease_match=dmatch,
                    )
                )

            assertion_records: list[MatchedCivicAssertion] = []
            for arow in self._index.get_assertions_for_mp(mp.molecular_profile_id):
                as_flagged, as_eligible, as_reasons = _evaluate_assertion_eligibility(
                    arow, profile_flagged=profile_flagged
                )
                accepted_eids = tuple(
                    sorted(self._index.get_accepted_eids_for_assertion(arow.assertion_id))
                )
                dmatch = (
                    ontology.classify(query.tumor_type, arow.doid)
                    if ontology is not None
                    else None
                )
                assertion_records.append(
                    MatchedCivicAssertion(
                        assertion_id=arow.assertion_id,
                        molecular_profile_id=arow.molecular_profile_id,
                        assertion_type=arow.assertion_type,
                        assertion_direction=arow.assertion_direction,
                        significance=arow.significance,
                        clingen_codes=arow.clingen_codes,
                        amp_category=arow.amp_category,
                        acmg_codes=arow.acmg_codes,
                        disease=arow.disease,
                        doid=arow.doid,
                        assertion_civic_url=arow.assertion_civic_url,
                        accepted_evidence_ids=accepted_eids,
                        is_flagged=as_flagged,
                        somatic_scoring_eligible=as_eligible,
                        ineligibility_reasons=as_reasons,
                        disease_match=dmatch,
                    )
                )

            if not evidence_records and not assertion_records:
                continue

            evidence_records.sort(key=lambda e: e.evidence_id)
            assertion_records.sort(key=lambda a: a.assertion_id)

            profile_reasons: list[str] = []
            if profile_flagged:
                profile_reasons.append("flagged")
            if match_tier == "discordant_exon":
                profile_reasons.append("discordant_exon")
            if match_tier == "reverse_order_fusion":
                profile_reasons.append("reverse_order")
            has_eligible_record = any(
                e.somatic_scoring_eligible for e in evidence_records
            ) or any(a.somatic_scoring_eligible for a in assertion_records)
            if not has_eligible_record and not profile_flagged:
                profile_reasons.append("no_scoring_eligible_records")

            junction_exon_eligible = (
                match_tier == "exact_fusion_exon"
                and not profile_flagged
                and has_eligible_record
            )

            retained.append(
                CivicFusionMatch(
                    molecular_profile_id=mp.molecular_profile_id,
                    molecular_profile_name=mp.name,
                    variant_id=variant.variant_id,
                    feature_id=variant.feature_id,
                    feature_name=variant.feature_name,
                    variant_name=variant.variant,
                    vicc_compliant_name=variant.vicc_compliant_name,
                    five_prime_partner=variant.five_prime_partner,
                    five_prime_partner_status=variant.five_prime_partner_status,
                    three_prime_partner=variant.three_prime_partner,
                    three_prime_partner_status=variant.three_prime_partner_status,
                    match_tier=match_tier,
                    matched_partner_sides=matched_sides,
                    tier_reason=tier_reason,
                    is_exon_specific_variant=is_exon_specific,
                    junction_exon_eligible=junction_exon_eligible,
                    exon_compatibility=exon_compat,
                    transcript_compatibility=tx_compat,
                    offset_compatibility=offset_compat,
                    is_flagged=profile_flagged,
                    somatic_scoring_eligible=len(profile_reasons) == 0,
                    ineligibility_reasons=tuple(profile_reasons),
                    evidence_items=tuple(evidence_records),
                    assertions=tuple(assertion_records),
                )
            )

        retained.sort(
            key=lambda m: (
                _MATCH_TIER_ORDER[m.match_tier],
                m.is_exon_specific_variant if m.match_tier == "exact_fusion_pair" else False,
                m.molecular_profile_id,
                m.variant_id,
            )
        )

        return FusionMatchResult(
            matcher_version=MATCHER_VERSION,
            query_five_prime_partner=query_five,
            query_three_prime_partner=query_three,
            matches=tuple(retained),
        )


def match_fusion(
    index: CivicSnapshotIndex,
    query: FusionMatchQuery,
    *,
    resolved_genes: Optional[Mapping[str, Union[str, ResolvedGene]]] = None,
    gene_resolver: Optional[Callable[[str], Optional[Union[str, ResolvedGene]]]] = None,
) -> FusionMatchResult:
    """One-shot convenience wrapper around ``CivicMatcher(index).match_fusion(...)``."""
    return CivicMatcher(index).match_fusion(
        query,
        resolved_genes=resolved_genes,
        gene_resolver=gene_resolver,
    )


def match_disease(
    index_or_ontology: Union[CivicSnapshotIndex, DoidOntology],
    input_tumor: Optional[str],
    civic_doid: Optional[str],
) -> DiseaseMatchResult:
    """One-shot convenience wrapper for DOID disease hierarchy classification."""
    ontology = (
        index_or_ontology
        if isinstance(index_or_ontology, DoidOntology)
        else DoidOntology.from_index(index_or_ontology)
    )
    return ontology.classify(input_tumor, civic_doid)
