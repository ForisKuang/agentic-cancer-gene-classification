"""One sample's TPM + declared cancer type + reference bundle -> AnalysisResult.

Pure and synchronous: no I/O beyond the packaged knowledge files, no logging
(inputs are patient-derived). Raises ``AnalysisFailed`` with a message that is
safe to show and log.
"""

from __future__ import annotations

import hashlib
from functools import cache
from importlib.resources import files
from typing import Dict, List, Mapping, Optional, Tuple

import numpy as np

from src.expression_context.adc_knowledge import (
    Actionability,
    ADCTarget,
    ADCTargetPanel,
    CancerType,
    TherapeuticProgram,
    adc_targets,
    fixed_target_rationale,
    get_cancer_type,
    load_knowledge,
)
from src.expression_context.sample_analysis import placement as placing
from src.expression_context.sample_analysis.config import DEFAULT_CONFIG, AnalysisConfig
from src.expression_context.sample_analysis.lineage import (
    call_lineage,
    expressed_program,
    linked_genes,
)
from src.expression_context.sample_analysis.models import (
    AnalysisResult,
    Candidate,
    DeclaredCancer,
    Discordance,
    GeneExpression,
    LineageCall,
    LineageCaution,
    ProgramRef,
    RankedSections,
    Versions,
)
from src.expression_context.sample_analysis.ranking import (
    RankItem,
    expression_component,
    outlier_component,
    select,
)
from src.expression_context.sample_analysis.reference import Reference

LIMITATIONS = [
    "The lineage results are marker-program evidence from an uncalibrated heuristic, not a "
    "diagnosis: the thresholds were not fitted to samples with known subtypes.",
    "The lineage call scores markers against the declared cohort, so a subtype that makes up most "
    "of that cohort is reported as typical. The expressed program compares with all cohorts "
    "instead; it is descriptive and does not affect the call or the ranking.",
    "The reference has no subtype labels, so percentiles within a subtype are not available.",
    "Comparisons with several cohorts together are approximated from per-cohort quantiles, "
    "weighted by cohort size; large cohorts dominate.",
    "Ranking weights are defaults that have not been fitted to curator judgement.",
    "The t-SNE position is for display only and is not used in any decision.",
]


class AnalysisFailed(Exception):
    """``str(exc)`` and ``code`` never contain sample data."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@cache
def knowledge_sha256() -> str:
    """Digest of every knowledge file a result depends on, names included."""
    digest = hashlib.sha256()
    package = files("src.expression_context")
    data = [f for f in (package / "adc_knowledge" / "data").iterdir() if f.name.endswith(".json")]
    for file in sorted([*data, package / "dmt_adc_index.json"], key=lambda f: f.name):
        content = file.read_bytes()
        digest.update(f"{file.name}:{hashlib.sha256(content).hexdigest()}\n".encode())
    return digest.hexdigest()


def resolve_declared(value: str, reference: Reference) -> Tuple[DeclaredCancer, Optional[CancerType]]:
    """A TCGA cohort code (what uploads store) or a knowledge-base cancer type."""
    try:
        cancer = get_cancer_type(value)
    except KeyError:
        cancer = None
    code = value.strip().upper()
    if reference.has_cohort(code):
        cohorts = [code]
    elif cancer is not None:
        cohorts = [c for c in cancer.tcga_cohorts if reference.has_cohort(c)]
    else:
        raise AnalysisFailed("unknown_cancer_type",
                             "The declared cancer type is not known to the reference.")
    related = [c for c in (cancer.tcga_cohorts if cancer else ()) if reference.has_cohort(c)]
    return DeclaredCancer(
        declared=value,
        cohorts=cohorts,
        concordant_cohorts=sorted({*cohorts, *related}),
        cancer_type_id=cancer.id if cancer else None,
        cancer_type_name=cancer.name if cancer else None,
    ), cancer


def assess_discordance(declared: DeclaredCancer, placed: Dict, config: AnalysisConfig) -> Discordance:
    """Majority of the neighbour vote; the t-SNE position plays no part."""
    if placed["status"] != placing.OK:
        return Discordance(state="indeterminate", reason="insufficient_coverage", vote_fractions={})
    votes = placed["vote_fractions"]
    if not declared.concordant_cohorts:
        return Discordance(state="indeterminate", reason="no_tcga_cohort", vote_fractions=votes)
    agree = sum(votes.get(c, 0.0) for c in declared.concordant_cohorts)
    others = {c: f for c, f in votes.items() if c not in declared.concordant_cohorts}
    # `placed["cohort"]` already applies the documented tie-break.
    other = min(others, key=lambda c: (-others[c], c != placed["cohort"], c), default=None)
    if agree > config.vote_majority:
        state, reason = "concordant", "majority_declared"
    elif other is not None and others[other] > config.vote_majority:
        state, reason = "discordant", "majority_other"
    else:
        state, reason = "indeterminate", "weak_vote"
    return Discordance(
        state=state, reason=reason, declared_fraction=agree, top_other_cohort=other,
        top_other_fraction=others[other] if other else None, vote_fractions=votes,
    )


def _lineage_cautions(discordance: Discordance, config: AnalysisConfig) -> List[LineageCaution]:
    """Tissues share marker programs (brain expresses neuroendocrine ones), so in
    a sample placed elsewhere a program need not mean a subtype of the declared
    cancer. Covers every discordant sample, and one whose votes mostly go to
    other cohorts without any single one having the majority."""
    if (discordance.declared_fraction is None or discordance.top_other_cohort is None
            or 1.0 - discordance.declared_fraction <= config.vote_majority):
        return []
    return [LineageCaution(
        code="program_may_be_shared_with_other_tissue",
        top_other_cohort=discordance.top_other_cohort,
        message=("Most of the sample's nearest reference samples are not of the declared cancer "
                 f"type (most often {discordance.top_other_cohort}). Its marker program may be shared "
                 "with another tissue rather than support a subtype of the declared cancer."),
    )]


class _Expression:
    """Per-gene statistics of one sample, computed once per gene."""

    def __init__(self, values: Mapping[str, float], reference: Reference,
                 declared: DeclaredCancer, config: AnalysisConfig) -> None:
        model = reference.model
        try:
            self._x, self._present = placing.normalize_sample(
                list(values), np.fromiter(values.values(), dtype=np.float64, count=len(values)),
                model["universe_genes"],
                zero_tpm_threshold=float(model["zero_tpm_threshold"]),
                total=float(model["renormalize_total"]),
            )
        except ValueError as exc:
            raise AnalysisFailed(
                "unusable_expression",
                "The expression values could not be normalised over the reference genes.",
            ) from exc
        self._reference = reference
        self._declared = declared.cohorts
        self._neighbor: Optional[str] = None
        self._config = config
        self._genes: Dict[str, GeneExpression] = {}

    def compare_with_neighbor(self, cohort: str) -> None:
        self._neighbor = cohort
        self._genes.clear()

    def __call__(self, symbol: str) -> GeneExpression:
        if symbol not in self._genes:
            self._genes[symbol] = self._compute(symbol)
        return self._genes[symbol]

    def _compute(self, symbol: str) -> GeneExpression:
        row = self._reference.gene_index.get(symbol)
        if row is None:
            return GeneExpression(symbol=symbol, status="not_in_reference")
        if not self._present[row]:
            return GeneExpression(symbol=symbol, status="missing")
        x = float(self._x[row])

        def compare(cohorts: List[str]):
            return self._reference.compare(symbol, x, cohorts, self._config)

        declared = compare(self._declared) if self._declared else None
        pooled = compare(self._reference.cohorts)
        return GeneExpression(
            symbol=symbol, status="measured", x=x, tpm=2.0 ** x - 1.0, declared=declared,
            all_cohorts=pooled, neighbor_cohort=compare([self._neighbor]) if self._neighbor else None,
            z=(declared or pooled).z,
        )


def _targets_without_cancer_type() -> ADCTargetPanel:
    """Targets for a cohort the knowledge base has no cancer type for.

    The any-cancer list is the same for every cancer type except for approvals
    in that type. Take it from a solid tumour and keep only the approvals that
    also apply here, i.e. the tumour-agnostic ones (all such cohorts are solid)."""
    def general(target: ADCTarget) -> ADCTarget:
        if target.tier is not Actionability.APPROVED_THIS_CANCER or any(
            adc.tumor_agnostic for adc in target.adcs
        ):
            return target
        return target.model_copy(update={"tier": Actionability.APPROVED_OTHER})

    panel = adc_targets("sarcoma")
    return ADCTargetPanel(
        pan_targets=(), fixed_targets=(), subtype_targets=(), class_linked_targets=(),
        any_cancer_targets=tuple(general(t) for t in panel.any_cancer_targets),
        other_modalities=panel.other_modalities,
    )


def _programs(programs: Tuple[TherapeuticProgram, ...]) -> List[ProgramRef]:
    return [ProgramRef(name=p.name, modality=p.modality, status=p.status) for p in programs]


def _rank(cancer: Optional[CancerType], expression: _Expression, lineage: LineageCall,
          config: AnalysisConfig) -> Tuple[List[Candidate], RankedSections]:
    panel = adc_targets(cancer.id) if cancer else _targets_without_cancer_type()
    fixed = {target.symbol for target in panel.fixed_targets}
    # A gene listed several times has the same tier and programs each time.
    targets: Dict[str, List[ADCTarget]] = {}
    for target in (*panel.fixed_targets, *panel.subtype_targets, *panel.class_linked_targets,
                   *panel.any_cancer_targets, *panel.other_modalities):
        targets.setdefault(target.symbol, []).append(target)

    linked: List[Tuple[str, float, set]] = []
    if cancer is not None and lineage.call is not None:
        linked.append((lineage.call, config.lineage_called,
                       linked_genes(cancer, panel, lineage.call)))
        if lineage.runner_up_credited:
            linked.append((lineage.runner_up, config.lineage_runner_up,
                           linked_genes(cancer, panel, lineage.runner_up)))

    items = {}
    for symbol, entries in targets.items():
        gene = expression(symbol)
        measured = gene.status == "measured"
        items[symbol] = RankItem(
            symbol=symbol,
            fixed=symbol in fixed,
            fixed_reason=fixed_target_rationale(cancer.id, symbol) if cancer else None,
            a=config.tier_weights[entries[0].tier],
            l=max((weight for _, weight, genes in linked if symbol in genes), default=0.0),
            o=outlier_component(gene.z, config) if measured else None,
            e=expression_component(gene.x, config) if measured else None,
            z=gene.z,
        )
    decisions = select(list(items.values()), config,
                       has_declared_cohort=lineage.z_reference == "declared")

    candidates = []
    for symbol, item in items.items():
        entries, gene, decision = targets[symbol], expression(symbol), decisions[symbol]
        low = []
        if gene.tpm is not None and gene.tpm < config.expression_midpoint_tpm:
            low.append("low_tpm")
        if gene.z is not None and gene.z <= config.low_z:
            low.append("low_for_reference")
        candidates.append(Candidate(
            symbol=symbol,
            tier=entries[0].tier,
            adcs=_programs(entries[0].adcs),
            other_modalities=_programs(entries[0].other_modalities),
            approval_conditions=list(entries[0].approval_conditions),
            provenance=list(dict.fromkeys(p for entry in entries for p in entry.provenance)),
            fixed_target=item.fixed,
            lineage_groups=[name for name, _, genes in linked if symbol in genes],
            expression=gene,
            o=item.o, a=item.a, l=item.l, e=item.e, s=item.score(config.weights), z=item.z,
            low=bool(low), low_reasons=low,
            section=decision.section, rank=decision.rank, reason=decision.reason,
        ))
    # Selected genes in display order, then the rest by score.
    candidates.sort(key=lambda c: (c.rank is None, c.rank or 0, c.s is None, -(c.s or 0.0), c.symbol))
    return candidates, RankedSections(**{
        section: [c.symbol for c in candidates if c.section == section]
        for section in RankedSections.model_fields
    })


def _warnings(placed: Dict, declared: DeclaredCancer, discordance: Discordance) -> List[str]:
    warnings = []
    if placed["status"] != placing.OK:
        warnings.append(
            "The upload covers too few reference genes for a cohort placement. Expression is "
            "rescaled over the genes present, so z-scores and percentiles may be shifted.")
    if discordance.state == "discordant":
        warnings.append(
            f"The sample's nearest reference samples are mostly {discordance.top_other_cohort}, not "
            "the declared cancer type. Ranking still uses the declared type.")
    if not declared.cohorts:
        warnings.append("The declared cancer type has no TCGA cohort: genes are compared with all "
                        "cohorts together.")
    if declared.cancer_type_id is None:
        warnings.append("The knowledge base has no entry for this cancer type: there are no "
                        "standard targets or lineage groups, and approvals specific to it are "
                        "not recognised.")
    return warnings


def analyze_sample(
    values: Mapping[str, float],
    declared_cancer: str,
    reference: Reference,
    *,
    normalized_sha256: str,
    original_sha256: Optional[str] = None,
    config: AnalysisConfig = DEFAULT_CONFIG,
) -> AnalysisResult:
    declared, cancer = resolve_declared(declared_cancer, reference)
    expression = _Expression(values, reference, declared, config)  # also validates the values
    placed = placing.place(
        list(values), np.fromiter(values.values(), dtype=np.float64, count=len(values)),
        reference.model,
    )
    discordance = assess_discordance(declared, placed, config)
    if discordance.state == "discordant":
        expression.compare_with_neighbor(discordance.top_other_cohort)
    cautions = _lineage_cautions(discordance, config)
    lineage = call_lineage(
        cancer, expression, "declared" if declared.cohorts else "all_cohorts", config, cautions
    )
    candidates, sections = _rank(cancer, expression, lineage, config)
    knowledge = load_knowledge()
    return AnalysisResult(
        versions=Versions(
            bundle_id=reference.bundle_id,
            config_version=config.version,
            knowledge_base_version=knowledge.version,
            knowledge_base_workbook_sha256=knowledge.workbook_sha256,
            knowledge_base_sha256=knowledge_sha256(),
            input_normalized_sha256=normalized_sha256,
            input_original_sha256=original_sha256,
        ),
        config=config.model_dump(mode="json"),
        declared_cancer=declared,
        placement=placed,
        discordance=discordance,
        lineage=lineage,
        expressed_program=expressed_program(cancer, expression, config, cautions),
        sections=sections,
        candidates=candidates,
        warnings=_warnings(placed, declared, discordance),
        limitations=LIMITATIONS,
    )
