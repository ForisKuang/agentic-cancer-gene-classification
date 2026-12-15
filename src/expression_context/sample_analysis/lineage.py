"""Lineage / subtype call from expression markers: an UNCALIBRATED heuristic.

A group's score is the mean over its measured markers of the capped robust z,
negated for markers expected to be low. The z is relative to the declared
cohort, so a subtype that makes up most of that cohort scores near zero: the
call finds what sets a sample apart from its cohort.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Literal, Optional, Set, Tuple

from src.expression_context.adc_knowledge import (
    ADCTargetPanel,
    CancerType,
    LineageGroup,
    Provenance,
    lineage_panel,
    load_knowledge,
)
from src.expression_context.sample_analysis.config import AnalysisConfig
from src.expression_context.sample_analysis.models import (
    GeneExpression,
    LineageCall,
    LineageGroupScore,
    MarkerContribution,
    SkippedMarker,
)


def _skipped(cancer: CancerType, group: LineageGroup) -> List[SkippedMarker]:
    found = [
        (marker, subtype.provenance)
        for subtype in cancer.subtypes if subtype.name in group.subtypes
        for marker in subtype.markers
    ] + [
        (marker, shared.provenance)
        for shared in load_knowledge().cross_cancer_classes if shared.name == group.name
        for marker in shared.defining_genes
    ]
    return [SkippedMarker(marker=marker, provenance=provenance)
            for marker, provenance in found if marker.kind != "gene"]


def score_group(cancer: CancerType, group: LineageGroup,
                expression: Callable[[str], GeneExpression],
                config: AnalysisConfig) -> LineageGroupScore:
    # The same gene can come from the subtype, its class and the supplement.
    sources: Dict[Tuple[str, str], List[Provenance]] = {}
    for entry in group.markers:
        found = sources.setdefault((entry.marker.symbol, entry.marker.direction), [])
        if entry.provenance not in found:
            found.append(entry.provenance)
    genes = {key: expression(key[0]) for key in sources}
    n_measured = sum(gene.z is not None for gene in genes.values())
    cap = config.marker_z_cap
    markers = []
    for (symbol, direction), provenance in sources.items():
        gene = genes[symbol, direction]
        contribution = None
        if gene.z is not None:
            capped = max(-cap, min(cap, gene.z))
            contribution = (capped if direction == "high" else -capped) / n_measured
        markers.append(MarkerContribution(
            symbol=symbol, direction=direction, status=gene.status, z=gene.z,
            contribution=contribution, provenance=provenance,
        ))
    return LineageGroupScore(
        name=group.name,
        subtypes=list(group.subtypes),
        score=sum(m.contribution or 0.0 for m in markers) if n_measured else None,
        n_markers=len(markers),
        n_measured=n_measured,
        callable=(n_measured >= config.lineage_min_markers
                  and n_measured >= config.lineage_min_marker_fraction * len(markers)),
        markers=markers,
        skipped_markers=_skipped(cancer, group),
    )


def call_lineage(cancer: Optional[CancerType], expression: Callable[[str], GeneExpression],
                 z_reference: Literal["declared", "all_cohorts"],
                 config: AnalysisConfig) -> LineageCall:
    groups = [
        score_group(cancer, group, expression, config) for group in lineage_panel(cancer.id)
    ] if cancer is not None else []
    groups.sort(key=lambda g: (g.score is None, -(g.score or 0.0), g.name))
    ranked = [group for group in groups if group.callable]
    if not ranked:
        return LineageCall(status="indeterminate", z_reference=z_reference, groups=groups,
                           reason="too_few_markers" if groups else "no_groups")
    top = ranked[0]
    second = ranked[1] if len(ranked) > 1 else None
    margin = top.score - second.score if second else None
    if top.score < config.lineage_min_score:
        reason = "weak_evidence"
    elif margin is not None and margin < config.lineage_min_margin:
        reason = "narrow_margin"
    else:
        reason = "clear_lead"
    called = reason == "clear_lead"
    return LineageCall(
        status="called" if called else "indeterminate",
        reason=reason,
        call=top.name if called else None,
        call_subtypes=top.subtypes if called else [],
        top_group=top.name,
        runner_up=second.name if second and second.score > 0 else None,
        margin=margin,
        z_reference=z_reference,
        groups=groups,
    )


def linked_genes(cancer: CancerType, panel: ADCTargetPanel, group_name: str) -> Set[str]:
    """Genes that count as evidence-linked to a group: its markers expected to
    be high, its subtypes' own ADC targets and its shared class's targets."""
    group = next(g for g in lineage_panel(cancer.id) if g.name == group_name)
    genes = {m.marker.symbol for m in group.markers if m.marker.direction == "high"}
    for subtype in cancer.subtypes:
        if subtype.name in group.subtypes:
            genes.update(subtype.adc_targets)
    genes.update(t.symbol for t in panel.class_linked_targets if group_name in t.classes)
    return genes
