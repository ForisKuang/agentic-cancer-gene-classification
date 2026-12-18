"""Every weight, cap and threshold of the analysis, in one versioned object.

Bump ``version`` whenever a value or its meaning changes: it is stored in each
result, together with the values themselves. None of these numbers has been
calibrated against curator judgement (``rank_eval`` is the tool for that).
"""

from __future__ import annotations

import math
from typing import Dict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.expression_context.adc_knowledge import Actionability


class RankWeights(BaseModel):
    """S = e * (outlier*o + actionability*a + lineage*l); >= 0 and summing to 1."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outlier: float = Field(default=0.5, ge=0)
    actionability: float = Field(default=0.3, ge=0)
    lineage: float = Field(default=0.2, ge=0)

    @model_validator(mode="after")
    def _sum_to_one(self) -> "RankWeights":
        if not math.isclose(self.outlier + self.actionability + self.lineage, 1.0, abs_tol=1e-9):
            raise ValueError("ranking weights must sum to 1")
        return self


def _tier_weights() -> Dict[Actionability, float]:
    return {
        Actionability.APPROVED_THIS_CANCER: 1.0,
        Actionability.APPROVED_OTHER: 0.8,
        Actionability.LATE_STAGE: 0.6,
        Actionability.CLINICAL_ACTIVITY: 0.4,
        Actionability.DISCONTINUED_PRECLINICAL: 0.15,
        Actionability.NO_ADC: 0.0,
    }


class AnalysisConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str = "2"

    # --- robust z: (x - median) / max(mad_scale * MAD, z_scale_floor)
    mad_scale: float = Field(default=1.4826, gt=0)
    # log2 units. MAD is ~0 for genes silent in most samples of a cohort.
    z_scale_floor: float = Field(default=0.5, gt=0)

    # --- discordance: share of neighbours a side needs, strictly more than this
    vote_majority: float = Field(default=0.5, ge=0.5, lt=1)

    # --- lineage: deviation from the declared cohort, and expressed program
    # (both uncalibrated heuristics)
    # Magnitude cap for each signed marker z before averaging.
    marker_z_cap: float = Field(default=3.0, gt=0)
    # Below these a group's score is returned but never decides anything.
    lineage_min_markers: int = Field(default=3, ge=1)
    lineage_min_marker_fraction: float = Field(default=0.5, ge=0, le=1)
    # Minimum mean capped z for a call or runner-up credit. Groups strictly
    # within +/- this threshold are typical of their cohort.
    lineage_min_score: float = Field(default=1.0, gt=0)
    # Minimum lead the top group needs over the next group for a call.
    lineage_min_margin: float = Field(default=0.25, ge=0)
    # Flag scores this close to lineage_min_score, on either side. Display only.
    lineage_near_threshold: float = Field(default=0.1, ge=0)
    # A marker supports its group from this z in the expected direction. Counts only.
    marker_support_z: float = Field(default=1.0, gt=0)
    # Inclusive z for counting strong marker support. Counts only.
    marker_strong_support_z: float = Field(default=2.0, gt=0)
    # Lead the top group needs over the next when scored against all cohorts.
    program_min_margin: float = Field(default=0.25, ge=0)

    # --- ranking
    # Relative contributions of outlier, actionability, and lineage to the score.
    weights: RankWeights = Field(default_factory=RankWeights)
    # Actionability component for each ADC tier.
    tier_weights: Dict[Actionability, float] = Field(default_factory=_tier_weights)
    # Upper z bound before normalization of the outlier score component.
    outlier_z_cap: float = Field(default=4.0, gt=0)
    # Lineage component for a marker or target linked to the called group.
    lineage_called: float = Field(default=1.0, ge=0, le=1)
    # Lineage component for a gene linked only to the credited runner-up.
    lineage_runner_up: float = Field(default=0.5, ge=0, le=1)
    # e = sigmoid(log2(TPM+1) - log2(expression_midpoint_tpm + 1))
    expression_midpoint_tpm: float = Field(default=10.0, gt=0)
    # Maximum always-shown genes, including unmeasured and no-ADC genes.
    max_fixed: int = Field(default=6, ge=0)
    # Maximum eligible lineage genes.
    max_lineage: int = Field(default=4, ge=0)
    # Total report capacity across all three sections.
    max_ranked: int = Field(default=15, ge=0)
    # A linked gene must be strictly above this z to enter the lineage section.
    lineage_gene_min_z: float = 0.0
    # Minimum inclusive z for the actionable outlier section.
    outlier_min_z: float = 1.0
    # Low flags: normalised TPM below the midpoint above, or z at or below this.
    low_z: float = Field(default=-1.0, lt=0)

    @model_validator(mode="after")
    def _check_tiers(self) -> "AnalysisConfig":
        if set(self.tier_weights) != set(Actionability):
            raise ValueError("tier_weights must name every actionability tier")
        if any(not 0 <= w <= 1 for w in self.tier_weights.values()):
            raise ValueError("tier weights must be between 0 and 1")
        if self.tier_weights[Actionability.NO_ADC] != 0:
            raise ValueError("no_adc must have weight 0: it is what keeps it out of the ranking")
        return self


DEFAULT_CONFIG = AnalysisConfig()
