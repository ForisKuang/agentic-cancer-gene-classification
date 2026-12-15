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

    version: str = "1"

    # --- robust z: (x - median) / max(mad_scale * MAD, z_scale_floor)
    mad_scale: float = Field(default=1.4826, gt=0)
    # log2 units. MAD is ~0 for genes silent in most samples of a cohort.
    z_scale_floor: float = Field(default=0.5, gt=0)

    # --- discordance: share of neighbours a side needs, strictly more than this
    vote_majority: float = Field(default=0.5, ge=0.5, lt=1)

    # --- lineage call (uncalibrated heuristic)
    marker_z_cap: float = Field(default=3.0, gt=0)
    # A group is scored but cannot be called below these.
    lineage_min_markers: int = Field(default=3, ge=1)
    lineage_min_marker_fraction: float = Field(default=0.5, ge=0, le=1)
    # Mean capped z the top group needs (its markers are, on average, one robust
    # SD from the cohort median), and its lead over the next group.
    lineage_min_score: float = Field(default=1.0, gt=0)
    lineage_min_margin: float = Field(default=0.25, ge=0)

    # --- ranking
    weights: RankWeights = Field(default_factory=RankWeights)
    tier_weights: Dict[Actionability, float] = Field(default_factory=_tier_weights)
    outlier_z_cap: float = Field(default=4.0, gt=0)
    lineage_called: float = Field(default=1.0, ge=0, le=1)
    lineage_runner_up: float = Field(default=0.5, ge=0, le=1)
    # e = sigmoid(log2(TPM+1) - log2(expression_midpoint_tpm + 1))
    expression_midpoint_tpm: float = Field(default=10.0, gt=0)
    max_fixed: int = Field(default=6, ge=0)
    max_lineage: int = Field(default=4, ge=0)
    max_outliers: int = Field(default=5, ge=0)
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
