"""The versioned analysis result (``RESULT_SCHEMA_VERSION``) and its parts.

Units: ``x`` is log2(TPM+1) after the bundle's normalisation and ``tpm`` the
same value in linear TPM; percentiles are 0-100; vote fractions and
``placement.distance_percentile`` are 0-1 (as the bundle contract defines them).
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict

from src.expression_context.adc_knowledge import Actionability, Marker, Provenance

RESULT_SCHEMA_VERSION = "1"

# "missing": in the reference but not in the upload (never treated as zero).
GeneStatus = Literal["measured", "missing", "not_in_reference"]
Section = Literal["fixed", "lineage", "actionable_outlier"]


class Model(BaseModel):
    # NaN or infinity would not survive strict JSON.
    model_config = ConfigDict(allow_inf_nan=False)


class Comparison(Model):
    cohorts: List[str]
    n_samples: int
    median: float
    mad: float
    z: float
    z_floor_applied: bool
    percentile: float
    quantile_grid_points: int
    # Median, MAD and percentile approximate several cohorts taken together.
    pooled: bool


class GeneExpression(Model):
    symbol: str
    status: GeneStatus
    x: Optional[float] = None
    tpm: Optional[float] = None
    declared: Optional[Comparison] = None
    all_cohorts: Optional[Comparison] = None
    # Only for a discordant sample: against the cohort its neighbours voted for.
    neighbor_cohort: Optional[Comparison] = None
    # The z used for markers and ranking: declared cohort, else all cohorts.
    z: Optional[float] = None


class DeclaredCancer(Model):
    declared: str
    # The cohort(s) the sample's genes are compared with.
    cohorts: List[str]
    # A neighbour vote for any of these agrees with the declaration.
    concordant_cohorts: List[str]
    cancer_type_id: Optional[str] = None
    cancer_type_name: Optional[str] = None


class Discordance(Model):
    state: Literal["concordant", "discordant", "indeterminate"]
    reason: Literal["majority_declared", "majority_other", "weak_vote",
                    "insufficient_coverage", "no_tcga_cohort"]
    declared_fraction: Optional[float] = None
    top_other_cohort: Optional[str] = None
    top_other_fraction: Optional[float] = None
    vote_fractions: Dict[str, float]


class MarkerContribution(Model):
    symbol: str
    direction: Literal["high", "low"]
    status: GeneStatus
    z: Optional[float] = None
    # Signed capped z over the number of measured markers; these sum to the score.
    contribution: Optional[float] = None
    provenance: List[Provenance]


class SkippedMarker(Model):
    marker: Marker
    provenance: Provenance


class LineageGroupScore(Model):
    name: str
    subtypes: List[str]
    score: Optional[float] = None
    n_markers: int
    n_measured: int
    # False: too few measured markers to be called, whatever the score.
    callable: bool
    markers: List[MarkerContribution]
    # Genomic, non-gene and gene-family markers: expression can't score them.
    skipped_markers: List[SkippedMarker]


class LineageCall(Model):
    status: Literal["called", "indeterminate"]
    reason: Literal["clear_lead", "no_groups", "too_few_markers", "weak_evidence", "narrow_margin"]
    call: Optional[str] = None
    call_subtypes: List[str] = []
    # Best callable group (the call, when there is one) and the next one with a
    # positive score.
    top_group: Optional[str] = None
    runner_up: Optional[str] = None
    margin: Optional[float] = None
    z_reference: Literal["declared", "all_cohorts"]
    calibrated: Literal[False] = False
    groups: List[LineageGroupScore]


class ProgramRef(Model):
    name: str
    modality: str
    status: str


class Candidate(Model):
    symbol: str
    tier: Actionability
    adcs: List[ProgramRef]
    other_modalities: List[ProgramRef]
    approval_conditions: List[str]
    provenance: List[Provenance]
    fixed_target: bool
    # Called and runner-up groups this gene is a marker or target of.
    lineage_groups: List[str]
    expression: GeneExpression
    o: Optional[float] = None
    a: float
    l: float  # noqa: E741
    e: Optional[float] = None
    s: Optional[float] = None
    z: Optional[float] = None
    low: bool
    low_reasons: List[Literal["low_tpm", "low_for_reference"]]
    section: Optional[Section] = None
    rank: Optional[int] = None
    reason: str


class RankedSections(Model):
    """Gene symbols in display order; details are in ``candidates``."""

    fixed: List[str]
    lineage: List[str]
    actionable_outlier: List[str]


class Versions(Model):
    bundle_id: str
    config_version: str
    knowledge_base_version: int
    knowledge_base_workbook_sha256: str
    # Over every shipped knowledge file, including supplements and overrides.
    knowledge_base_sha256: str
    input_normalized_sha256: str
    input_original_sha256: Optional[str] = None


class AnalysisResult(Model):
    schema_version: Literal["1"] = RESULT_SCHEMA_VERSION
    versions: Versions
    config: Dict[str, Any]
    declared_cancer: DeclaredCancer
    placement: Dict[str, Any]
    discordance: Discordance
    lineage: LineageCall
    sections: RankedSections
    candidates: List[Candidate]
    warnings: List[str]
    limitations: List[str]
