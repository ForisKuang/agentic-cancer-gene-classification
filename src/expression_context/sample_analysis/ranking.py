"""Score S = e * (w_o*o + w_a*a + w_l*l) and the three report sections.

Redundancy filtering (skip a gene correlated with one already chosen unless it
has its own ADC) is deliberately absent: the lineage and outlier sections only
take genes with a > 0, and a > 0 exists only for genes with their own ADC
program, so every gene it could skip would be exempt.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

from src.expression_context.sample_analysis.config import AnalysisConfig, RankWeights
from src.expression_context.sample_analysis.models import Section


@dataclass(frozen=True)
class RankItem:
    symbol: str
    fixed: bool
    a: float
    l: float  # noqa: E741
    # None for a gene without a measured value.
    o: Optional[float] = None
    e: Optional[float] = None
    z: Optional[float] = None

    def score(self, weights: RankWeights) -> Optional[float]:
        if self.o is None or self.e is None:
            return None
        return self.e * (
            weights.outlier * self.o + weights.actionability * self.a + weights.lineage * self.l
        )


@dataclass(frozen=True)
class Decision:
    section: Optional[Section]
    rank: Optional[int]  # 1-based over the whole list, in display order
    reason: str


def outlier_component(z: float, config: AnalysisConfig) -> float:
    return max(0.0, min(config.outlier_z_cap, z)) / config.outlier_z_cap


def expression_component(x: float, config: AnalysisConfig) -> float:
    return 1.0 / (1.0 + math.exp(math.log2(config.expression_midpoint_tpm + 1.0) - x))


def select(items: Sequence[RankItem], config: AnalysisConfig,
           weights: Optional[RankWeights] = None) -> Dict[str, Decision]:
    """One decision per gene. Sections fill in order and never share a gene."""
    weights = weights or config.weights
    scores = {item.symbol: item.score(weights) for item in items}

    def order(item: RankItem):
        score = scores[item.symbol]
        return (score is None, -(score or 0.0), -item.a, item.symbol)

    ordered = sorted(items, key=order)
    decisions: Dict[str, Decision] = {}

    def take(section: Section, eligible: List[RankItem], limit: int, reason: str) -> None:
        for item in eligible[:limit]:
            decisions[item.symbol] = Decision(section, len(decisions) + 1, reason)

    take("fixed", [i for i in ordered if i.fixed], config.max_fixed,
         "Standard target for the declared cancer type; always shown.")
    # A fixed target beyond the cap still competes for the other sections.
    open_items = [i for i in ordered
                  if i.symbol not in decisions and scores[i.symbol] is not None and i.a > 0]
    take("lineage", [i for i in open_items if i.l > 0], config.max_lineage,
         "Has an ADC and is a marker or target of the called or runner-up lineage.")
    take("actionable_outlier",
         [i for i in open_items if i.symbol not in decisions and i.z >= config.outlier_min_z],
         config.max_outliers, f"Has an ADC and is an expression outlier (z >= {config.outlier_min_z:g}).")

    for item in items:
        if item.symbol not in decisions:
            decisions[item.symbol] = Decision(None, None, _excluded(item, config))
    return decisions


def _excluded(item: RankItem, config: AnalysisConfig) -> str:
    if item.a <= 0:
        return "No ADC program with known status targets this gene."
    if item.z is None:
        return "No measured expression value for this gene."
    if item.l > 0 or item.z >= config.outlier_min_z:
        return "Eligible, but genes with a higher score filled the section(s)."
    return (f"Not linked to the called or runner-up lineage, and not an outlier "
            f"(z < {config.outlier_min_z:g}).")
