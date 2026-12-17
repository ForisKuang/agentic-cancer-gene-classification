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
    fixed_reason: Optional[str] = None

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
           weights: Optional[RankWeights] = None, *,
           has_declared_cohort: bool = True) -> Dict[str, Decision]:
    """One decision per gene. Sections fill in order and never share a gene."""
    weights = weights or config.weights
    scores = {item.symbol: item.score(weights) for item in items}

    def order(item: RankItem):
        score = scores[item.symbol]
        return (score is None, -(score or 0.0), -item.a, item.symbol)

    ordered = sorted(items, key=order)
    decisions: Dict[str, Decision] = {}

    def take(section: Section, eligible: List[RankItem], limit: int, reason: str) -> None:
        for item in eligible[:min(limit, config.max_ranked - len(decisions))]:
            detail = (item.fixed_reason or reason) if section == "fixed" else reason
            decisions[item.symbol] = Decision(section, len(decisions) + 1, detail)

    take("fixed", [i for i in ordered if i.fixed], config.max_fixed,
         "Standard target for the declared cancer type; always shown.")
    # A fixed target beyond the cap still competes for the other sections.
    open_items = [
        i for i in ordered
        if i.symbol not in decisions and scores[i.symbol] is not None and i.a > 0 and i.z is not None
    ]
    lineage_items = [i for i in open_items if _lineage_eligible(i, config)] if has_declared_cohort else []
    take("lineage", lineage_items, config.max_lineage,
         "Has an ADC, is linked to the called or credited runner-up lineage, and has "
         f"declared-cohort z > {config.lineage_gene_min_z:g}.")
    take("actionable_outlier",
         [i for i in open_items if i.symbol not in decisions and i.z >= config.outlier_min_z],
         config.max_ranked, f"Has an ADC and is an expression outlier (z >= {config.outlier_min_z:g}).")

    for item in items:
        if item.symbol not in decisions:
            decisions[item.symbol] = Decision(None, None, _excluded(item, config, has_declared_cohort))
    return decisions


def _lineage_eligible(item: RankItem, config: AnalysisConfig) -> bool:
    return item.l > 0 and item.z is not None and item.z > config.lineage_gene_min_z


def _excluded(item: RankItem, config: AnalysisConfig, has_declared_cohort: bool) -> str:
    fixed_limit = "Fixed target omitted due to the section or total limit. " if item.fixed else ""
    if item.a <= 0:
        return fixed_limit + "No ADC program with known status targets this gene."
    if item.z is None or item.score(config.weights) is None:
        return fixed_limit + "No measured expression value for this gene."
    if (has_declared_cohort and _lineage_eligible(item, config)) or item.z >= config.outlier_min_z:
        return fixed_limit + "Eligible, but the applicable section or total limit was reached."
    if not has_declared_cohort:
        lineage = "No declared cohort for lineage selection."
    elif item.l > 0:
        lineage = f"Linked to lineage, but z <= {config.lineage_gene_min_z:g}."
    else:
        lineage = "No link to the called or credited runner-up lineage."
    return f"{fixed_limit}{lineage} Below the outlier threshold (z < {config.outlier_min_z:g})."
