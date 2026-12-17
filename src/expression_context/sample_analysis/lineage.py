"""Marker-program evidence from expression: UNCALIBRATED heuristics, no diagnosis.

A group's score is the mean over its measured markers of the capped robust z,
negated for markers expected to be low. It is read in two separate ways:

- ``call_lineage``: z against the declared cohort. Finds what sets a sample
  apart from its cohort, so a subtype that makes up most of that cohort scores
  near zero and the sample is "typical".
- ``expressed_program``: z against all cohorts, as a contrast between groups.
  Says which program dominates, also in a typical sample. Descriptive only.
"""

from __future__ import annotations

from math import fsum
from typing import Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple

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
    ExpressedProgram,
    GeneExpression,
    GroupCoverage,
    LineageCall,
    LineageCaution,
    LineageGroupScore,
    MarkerContribution,
    SkippedMarker,
)

# Absorbs float rounding in a score (a mean of z values), so that one exactly
# ``lineage_near_threshold`` away from the cutoff is flagged.
_ROUNDING = 1e-9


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


def _declared_z(gene: GeneExpression) -> Optional[float]:
    return gene.z


def _pooled_z(gene: GeneExpression) -> Optional[float]:
    return gene.all_cohorts.z if gene.all_cohorts else None


def score_group(cancer: CancerType, group: LineageGroup,
                expression: Callable[[str], GeneExpression], config: AnalysisConfig,
                z_of: Callable[[GeneExpression], Optional[float]] = _declared_z) -> LineageGroupScore:
    # The same gene can come from the subtype, its class and the supplement.
    sources: Dict[Tuple[str, str], List[Provenance]] = {}
    for entry in group.markers:
        found = sources.setdefault((entry.marker.symbol, entry.marker.direction), [])
        if entry.provenance not in found:
            found.append(entry.provenance)
    genes = {key: expression(key[0]) for key in sources}
    # z in the direction the marker is expected to move.
    signed = {}
    for key, gene in genes.items():
        z = z_of(gene)
        if z is not None:
            signed[key] = z if key[1] == "high" else -z
    n_measured = len(signed)
    cap = config.marker_z_cap
    capped = {key: max(-cap, min(cap, z)) for key, z in signed.items()}
    markers = [
        MarkerContribution(
            symbol=key[0], direction=key[1], status=genes[key].status, z=z_of(genes[key]),
            contribution=(capped[key] / n_measured if key in capped else None),
            provenance=provenance,
        )
        for key, provenance in sources.items()
    ]
    return LineageGroupScore(
        name=group.name,
        subtypes=list(group.subtypes),
        score=fsum(capped.values()) / n_measured if n_measured else None,
        n_markers=len(markers),
        n_measured=n_measured,
        callable=(n_measured >= config.lineage_min_markers
                  and n_measured >= config.lineage_min_marker_fraction * len(markers)),
        n_supporting=sum(z >= config.marker_support_z for z in signed.values()),
        n_strongly_supporting=sum(z >= config.marker_strong_support_z for z in signed.values()),
        markers=markers,
        skipped_markers=_skipped(cancer, group),
    )


def _score_groups(cancer: Optional[CancerType], expression: Callable[[str], GeneExpression],
                  config: AnalysisConfig, z_of: Callable[[GeneExpression], Optional[float]],
                  ) -> Tuple[List[LineageGroupScore], List[LineageGroupScore], List[GroupCoverage]]:
    """(all groups, the callable ones, the others' coverage), best score first."""
    groups = [
        score_group(cancer, group, expression, config, z_of) for group in lineage_panel(cancer.id)
    ] if cancer is not None else []
    groups.sort(key=lambda g: (g.score is None, -(g.score or 0.0), g.name))
    return groups, [g for g in groups if g.callable], [
        GroupCoverage(name=g.name, n_markers=g.n_markers, n_measured=g.n_measured,
                      unmeasured_markers=[m.symbol for m in g.markers if m.contribution is None])
        for g in groups if not g.callable
    ]


def call_lineage(cancer: Optional[CancerType], expression: Callable[[str], GeneExpression],
                 z_reference: Literal["declared", "all_cohorts"], config: AnalysisConfig,
                 cautions: Sequence[LineageCaution] = ()) -> LineageCall:
    """What sets the sample apart from its declared cohort."""
    groups, ranked, not_assessable = _score_groups(cancer, expression, config, _declared_z)
    common = dict(z_reference=z_reference, groups=groups, not_assessable=not_assessable,
                  cautions=list(cautions))
    if not ranked:
        return LineageCall(status="insufficient_markers",
                           reason="too_few_markers" if groups else "no_groups", **common)
    threshold = config.lineage_min_score
    for group in ranked:
        group.near_threshold = (
            abs(group.score - threshold) <= config.lineage_near_threshold + _ROUNDING)
    top = ranked[0]
    second = ranked[1] if len(ranked) > 1 else None
    margin = top.score - second.score if second else None
    if all(abs(group.score) < threshold for group in ranked):
        status, reason = "typical", "within_cohort_range"
    elif top.score < threshold:  # at least one group is clearly low, none is high
        status, reason = "ambiguous", "low_scores_only"
    elif margin is not None and margin < config.lineage_min_margin:
        status, reason = "ambiguous", "narrow_margin"
    else:
        status, reason = "called", "clear_lead"
    called = status == "called"
    return LineageCall(
        status=status,
        reason=reason,
        call=top.name if called else None,
        call_subtypes=top.subtypes if called else [],
        top_group=top.name,
        runner_up=second.name if second else None,
        runner_up_credited=called and second is not None and second.score >= threshold,
        margin=margin,
        near_threshold=any(group.near_threshold for group in ranked),
        **common,
    )


def expressed_program(cancer: Optional[CancerType], expression: Callable[[str], GeneExpression],
                      config: AnalysisConfig,
                      cautions: Sequence[LineageCaution] = ()) -> ExpressedProgram:
    """Which of the cancer type's programs leads when compared with all cohorts."""
    groups, ranked, not_assessable = _score_groups(cancer, expression, config, _pooled_z)
    common = dict(groups=groups, not_assessable=not_assessable, cautions=list(cautions))
    if not ranked:
        return ExpressedProgram(status="unclear",
                                reason="too_few_markers" if groups else "no_groups", **common)
    top = ranked[0]
    second = ranked[1] if len(ranked) > 1 else None
    margin = top.score - second.score if second else None
    if margin is None:
        reason = "single_group"  # nothing to contrast it with
    elif top.score <= 0:
        reason = "not_elevated"
    elif margin < config.program_min_margin:
        reason = "narrow_margin"
    else:
        reason = "clear_lead"
    leads = reason == "clear_lead"
    return ExpressedProgram(
        status="leading" if leads else "unclear",
        reason=reason,
        program=top.name if leads else None,
        program_subtypes=top.subtypes if leads else [],
        top_group=top.name,
        runner_up=second.name if second else None,
        margin=margin,
        **common,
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
