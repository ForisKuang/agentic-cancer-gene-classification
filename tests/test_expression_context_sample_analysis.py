"""The analysis engine on a synthetic bundle: reference checks, placement and
discordance, per-gene statistics, lineage call, ranking."""

from __future__ import annotations

import json
import logging
import math

import numpy as np
import pytest
from pydantic import ValidationError

from src.expression_context.adc_knowledge import (
    Actionability,
    LineageGroup,
    LineageMarker,
    Marker,
    Provenance,
    adc_targets,
    get_cancer_type,
    load_knowledge,
)
from src.expression_context.sample_analysis import lineage as lineage_module
from src.expression_context.sample_analysis import rank_eval
from src.expression_context.sample_analysis.config import DEFAULT_CONFIG, AnalysisConfig, RankWeights
from src.expression_context.sample_analysis.engine import (
    AnalysisFailed,
    analyze_sample,
    assess_discordance,
    resolve_declared,
)
from src.expression_context.sample_analysis.lineage import call_lineage, expressed_program
from src.expression_context.sample_analysis.models import AnalysisResult, Comparison, GeneExpression
from src.expression_context.sample_analysis.ranking import RankItem, select
from src.expression_context.sample_analysis.reference import (
    INVALID,
    NOT_CONFIGURED,
    BundleInvalid,
    ReferenceProvider,
    load_bundle,
    percentile_rank,
)
from tests.expression_context_analysis_helpers import (
    COHORT_SIZES,
    gene_names,
    ne_like_bladder,
    sample,
    write_bundle,
    write_manifest,
)

SHA = "0" * 64


@pytest.fixture(scope="module")
def bundle_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp("bundle") / "v1"
    write_bundle(path)
    return path


@pytest.fixture(scope="module")
def reference(bundle_dir):
    return load_bundle(bundle_dir)


def run(values, declared, reference, **kwargs) -> AnalysisResult:
    return analyze_sample(values, declared, reference, normalized_sha256=SHA, **kwargs)


def by_symbol(result):
    return {c.symbol: c for c in result.candidates}


# ------------------------------------------------------------------ golden


def test_golden_bladder_neuroendocrine_like(reference):
    result = run(ne_like_bladder(), "BLCA", reference)
    assert result.discordance.state == "concordant"
    assert (result.lineage.status, result.lineage.call) == ("called", "Neuroendocrine")
    assert result.lineage.call_subtypes == ["Neuroendocrine-like"]
    assert result.lineage.calibrated is False

    sections = result.sections
    assert {"SEZ6", "DLL3"} <= set(sections.lineage)
    assert set(sections.fixed) == {"NECTIN4", "TACSTD2", "ERBB2", "ERBB3", "EGFR", "CD274"}
    genes = by_symbol(result)
    pdl1 = genes["CD274"]
    assert pdl1.a == 0 and pdl1.tier is Actionability.NO_ADC and not pdl1.adcs
    assert pdl1.section == "fixed" and "immunotherapy context, not as an ADC target" in pdl1.reason
    assert all(genes[s].z > 0 and genes[s].a > 0 for s in sections.lineage)
    assert all(genes[s].z >= 1 and genes[s].a > 0 for s in sections.actionable_outlier)
    for symbol in ("NECTIN4", "TACSTD2"):
        assert genes[symbol].low and genes[symbol].low_reasons == ["low_tpm", "low_for_reference"]
    for symbol in ("ITGB1", "ROBO1"):
        gene = genes[symbol]
        assert gene.z > 3 and gene.tier is Actionability.NO_ADC
        assert symbol not in sections.lineage + sections.actionable_outlier
        assert gene.section is None and "No ADC" in gene.reason
    shown = sections.fixed + sections.lineage + sections.actionable_outlier
    assert len(shown) == len(set(shown)) <= 15
    assert [genes[s].rank for s in shown] == list(range(1, len(shown) + 1))

    sez6 = genes["SEZ6"]
    assert (sez6.o, sez6.a, sez6.l) == (1.0, 0.4, 1.0)
    assert sez6.adcs and sez6.provenance and "Neuroendocrine" in sez6.lineage_groups
    expected = sez6.e * (0.5 * sez6.o + 0.3 * sez6.a + 0.2 * sez6.l)
    assert sez6.s == pytest.approx(expected)
    assert sez6.e == pytest.approx(1 / (1 + math.exp(-(math.log2(sez6.expression.tpm + 1)
                                                       - math.log2(11)))))


def test_result_is_strict_json_and_versioned(reference):
    result = run(ne_like_bladder(), "BLCA", reference, original_sha256="1" * 64)
    text = result.model_dump_json()
    document = json.loads(text, parse_constant=lambda c: pytest.fail(f"non-finite {c}"))
    assert AnalysisResult.model_validate(document) == result
    assert document["schema_version"] == "1"
    versions = document["versions"]
    assert versions["bundle_id"] == reference.bundle_id
    assert versions["config_version"] == document["config"]["version"] == DEFAULT_CONFIG.version
    assert versions["knowledge_base_version"] == load_knowledge().version
    assert versions["knowledge_base_workbook_sha256"] == load_knowledge().workbook_sha256
    assert len(versions["knowledge_base_sha256"]) == 64
    assert versions["input_normalized_sha256"] == SHA
    assert any("uncalibrated" in text for text in document["limitations"])
    assert any("marker-program evidence" in text and "not a diagnosis" in text
               for text in document["limitations"])
    assert any("subtype" in text and "percentiles" in text for text in document["limitations"])
    assert text == run(ne_like_bladder(), "BLCA", reference, original_sha256="1" * 64).model_dump_json()


# -------------------------------------------------------------- statistics


def test_zero_mad_uses_the_floor_and_says_so(reference):
    genes = by_symbol(run(ne_like_bladder(), "BLCA", reference))
    sez6 = genes["SEZ6"].expression
    assert sez6.declared.mad == 0 and sez6.declared.median == 0
    assert sez6.declared.z_floor_applied
    assert sez6.declared.z == pytest.approx(sez6.x / DEFAULT_CONFIG.z_scale_floor)
    assert sez6.declared.percentile == 100
    # Silent here too: at the median of an all-zero gene, not its 100th percentile.
    silent = by_symbol(run(sample(), "BLCA", reference))["SEZ6"].expression
    assert (silent.status, silent.x, silent.declared.z) == ("measured", 0, 0)
    assert silent.declared.percentile == silent.all_cohorts.percentile == 50


def test_large_mad_does_not_use_the_floor(reference):
    config = AnalysisConfig(z_scale_floor=0.01)
    gene = by_symbol(run(sample(), "BLCA", reference, config=config))["MET"].expression.declared
    assert not gene.z_floor_applied
    x = by_symbol(run(sample(), "BLCA", reference))["MET"].expression.x
    assert gene.z == pytest.approx((x - gene.median) / (1.4826 * gene.mad))


def test_missing_gene_is_never_zero(reference):
    values = ne_like_bladder()
    for symbol in ("DLL3", "NECTIN4"):
        del values[symbol]
    result = run(values, "BLCA", reference)
    genes = by_symbol(result)
    for symbol in ("DLL3", "NECTIN4"):
        gene = genes[symbol]
        assert gene.expression.status == "missing"
        assert (gene.expression.x, gene.expression.tpm, gene.o, gene.e, gene.s, gene.z) == (None,) * 6
        assert not gene.low
    assert "NECTIN4" in result.sections.fixed  # always shown
    assert genes["DLL3"].section is None and "No measured" in genes["DLL3"].reason
    marker = next(m for g in result.lineage.groups if g.name == "Neuroendocrine"
                  for m in g.markers if m.symbol == "DLL3")
    assert (marker.status, marker.z, marker.contribution) == ("missing", None, None)
    assert genes["GD2"].expression.status == "not_in_reference"


def test_percentile_rank_midranks_ties_and_interpolates():
    levels = np.linspace(0, 1, 5)
    values = np.asarray([0.0, 0.0, 0.0, 2.0, 4.0])
    assert percentile_rank(0.0, values, levels) == 0.25
    assert percentile_rank(1.0, values, levels) == 0.625
    assert percentile_rank(2.0, values, levels) == 0.75
    assert percentile_rank(-1.0, values, levels) == 0 and percentile_rank(9.0, values, levels) == 1


def test_all_cohorts_is_a_size_weighted_mix(reference):
    x = 5.0
    parts = {c: reference.compare("MET", x, [c], DEFAULT_CONFIG) for c in COHORT_SIZES}
    pooled = reference.compare("MET", x, reference.cohorts, DEFAULT_CONFIG)
    total = sum(COHORT_SIZES.values())
    assert pooled.pooled and pooled.n_samples == total
    assert pooled.percentile == pytest.approx(
        sum(parts[c].percentile * n for c, n in COHORT_SIZES.items()) / total)


def test_pooled_median_and_mad_approximate_the_samples(reference):
    """Against the actual pooled reference values of a panel gene."""
    from tests.expression_context_analysis_helpers import FINE_PANEL, _arrays

    values = _arrays()["panel.npz"]["values"][FINE_PANEL.index("NECTIN4")]
    pooled = reference.compare("NECTIN4", 5.0, reference.cohorts, DEFAULT_CONFIG)
    median = np.median(values)
    assert pooled.quantile_grid_points == 101
    assert pooled.median == pytest.approx(median, abs=0.05)
    assert pooled.mad == pytest.approx(np.median(np.abs(values - median)), abs=0.05)


# ------------------------------------------------- placement & discordance


def test_insufficient_coverage_gives_no_call(reference):
    genes = gene_names()
    values = {g: v for i, (g, v) in enumerate(sample().items()) if i % 3 == 0}
    assert len(values) < len(genes) / 2
    result = run(values, "BLCA", reference)
    assert result.placement["status"] == "insufficient_coverage"
    assert result.placement["cohort"] is None and result.placement["tsne"] is None
    assert (result.discordance.state, result.discordance.reason) == (
        "indeterminate", "insufficient_coverage")
    assert result.discordance.vote_fractions == {}
    assert any("too few reference genes" in w for w in result.warnings)


def test_multi_cohort_cancer_type_is_concordant_with_any_of_them(reference):
    result = run(sample("LUSC"), "LUAD", reference)
    assert result.placement["cohort"] == "LUSC"
    assert result.declared_cancer.cohorts == ["LUAD"]
    assert result.declared_cancer.concordant_cohorts == ["LUAD", "LUSC"]
    assert result.discordance.state == "concordant"
    # Declared by its workbook name: compared with both cohorts pooled.
    named = run(sample("LUSC"), "Non-small cell lung cancer", reference)
    assert named.declared_cancer.cohorts == ["LUAD", "LUSC"]
    assert named.discordance.state == "concordant"
    comparison = by_symbol(named)["MET"].expression.declared
    assert comparison.pooled and comparison.n_samples == 50


def test_type_without_tcga_cohort_is_indeterminate(reference):
    values = sample("LUAD", **{s: 900.0 for s in ("ASCL1", "DLL3", "INSM1", "CHGA", "SYP", "SEZ6")})
    result = run(values, "Small cell lung cancer", reference)
    assert (result.discordance.state, result.discordance.reason) == (
        "indeterminate", "no_tcga_cohort")
    assert result.discordance.vote_fractions == {"LUAD": 1.0}
    gene = by_symbol(result)["DLL3"]
    assert gene.expression.declared is None
    assert gene.z == gene.expression.all_cohorts.z
    assert result.lineage.z_reference == "all_cohorts"
    assert any("no TCGA cohort" in w for w in result.warnings)


def test_discordant_sample_is_also_compared_with_its_neighbours(reference):
    result = run(sample("KIRC"), "BLCA", reference)
    assert (result.discordance.state, result.discordance.reason) == ("discordant", "majority_other")
    assert (result.discordance.top_other_cohort, result.discordance.top_other_fraction) == ("KIRC", 1)
    gene = by_symbol(result)["MET"]
    assert gene.expression.neighbor_cohort.cohorts == ["KIRC"]
    assert gene.z == gene.expression.declared.z  # the ranking keeps the declared cohort
    assert by_symbol(run(sample(), "BLCA", reference))["MET"].expression.neighbor_cohort is None


def test_weak_votes_and_ignored_tsne(reference):
    declared, _ = resolve_declared("BLCA", reference)

    def assess(votes, **extra):
        placed = {"status": "ok", "vote_fractions": votes, "cohort": max(votes, key=votes.get), **extra}
        return assess_discordance(declared, placed, DEFAULT_CONFIG)

    assert assess({"BLCA": 0.4, "LUSC": 0.3, "KIRC": 0.3}).reason == "weak_vote"
    assert assess({"BLCA": 0.5, "LUSC": 0.5}).reason == "weak_vote"  # needs a strict majority
    assert assess({"LUSC": 0.4, "LUAD": 0.4, "KIRC": 0.2}).state == "indeterminate"
    assert assess({"BLCA": 0.6, "LUSC": 0.4}).state == "concordant"
    assert assess({"BLCA": 0.4, "LUSC": 0.6}).state == "discordant"
    assert assess({"BLCA": 0.4, "LUSC": 0.6}, tsne=[0, 0]) == assess(
        {"BLCA": 0.4, "LUSC": 0.6}, tsne=[1e9, -1e9])


def test_cohort_outside_the_knowledge_base(reference):
    result = run(sample("THCA", MSLN=3000.0), "THCA", reference)
    assert result.discordance.state == "concordant"
    assert result.declared_cancer.cancer_type_id is None
    assert result.lineage.reason == "no_groups" and result.sections.fixed == []
    genes = by_symbol(result)
    assert "MSLN" in result.sections.actionable_outlier
    # Only tumour-agnostic approvals count as approved here.
    approved = {s for s, g in genes.items() if g.tier is Actionability.APPROVED_THIS_CANCER}
    assert approved == {"ERBB2"} and genes["ERBB2"].approval_conditions
    assert any("no entry for this cancer type" in w for w in result.warnings)


def test_unusable_inputs_fail_safely(reference):
    with pytest.raises(AnalysisFailed) as failed:
        run(sample(), "nonsense", reference)
    assert failed.value.code == "unknown_cancer_type" and "nonsense" not in str(failed.value)
    for values in ({"ZFILL0001": 0.0}, {"NOT_A_GENE": 12.5}, {"ZFILL0001": -12.5}):
        with pytest.raises(AnalysisFailed) as failed:
            run(values, "BLCA", reference)
        assert failed.value.code == "unusable_expression" and "12.5" not in str(failed.value)


# ----------------------------------------------------------------- lineage


def _expression(z):
    def lookup(symbol):
        if symbol in z:
            return GeneExpression(symbol=symbol, status="measured", x=1.0, tpm=1.0, z=z[symbol])
        return GeneExpression(symbol=symbol, status="missing")
    return lookup


def _groups(monkeypatch, **groups):
    source = Provenance(source="workbook")
    panel = tuple(
        LineageGroup(name=name, subtypes=(), markers=tuple(
            LineageMarker(provenance=source, marker=Marker(
                symbol=m.strip("-"), direction="low" if m.startswith("-") else "high", raw=m,
                kind="gene"))
            for m in markers))
        for name, markers in groups.items())
    monkeypatch.setattr(lineage_module, "lineage_panel", lambda cancer: panel)


def _call(z):
    return call_lineage(get_cancer_type("BLCA"), _expression(z), "declared", DEFAULT_CONFIG)


def test_lineage_direction_cap_and_contributions(monkeypatch):
    _groups(monkeypatch, up=["A", "B", "-C"], down=["-A", "-B", "C"])
    call = _call({"A": 50.0, "B": 1.5, "C": -1.5})
    scores = {g.name: g for g in call.groups}
    assert scores["up"].score == pytest.approx((3 + 1.5 + 1.5) / 3)  # 50 is capped at 3
    assert scores["down"].score == pytest.approx(-scores["up"].score)
    assert sum(m.contribution for m in scores["up"].markers) == pytest.approx(scores["up"].score)
    assert call.call == "up"


@pytest.mark.parametrize(
    "z, status, reason",
    [({"A": 2, "B": 2, "C": 2, "D": 1, "E": 1, "F": 1}, "called", "clear_lead"),
     ({"A": 1, "B": 1, "C": 1, "D": -5, "E": -5, "F": -5}, "called", "clear_lead"),
     ({"A": 0.5, "B": 0.5, "C": 0.5, "D": 0, "E": 0, "F": 0}, "typical", "within_cohort_range"),
     ({"A": 0.9, "B": 0.9, "C": 0.9, "D": -0.9, "E": -0.9, "F": -0.9}, "typical",
      "within_cohort_range"),
     ({"A": 0.5, "B": 0.5, "C": 0.5, "D": -1, "E": -1, "F": -1}, "ambiguous", "low_scores_only"),
     ({"A": 2, "B": 2, "C": 2, "D": 1.9, "E": 1.9, "F": 1.9}, "ambiguous", "narrow_margin"),
     ({"A": 3, "B": 3, "D": 3}, "insufficient_markers", "too_few_markers")],
)
def test_lineage_outcomes(monkeypatch, z, status, reason):
    _groups(monkeypatch, one=["A", "B", "C"], two=["D", "E", "F"])
    call = _call(z)
    assert (call.status, call.reason) == (status, reason)
    assert (call.call, call.call_subtypes) == ("one" if status == "called" else None, [])
    assert len(call.groups) == 2


def test_type_without_lineage_groups_is_insufficient_not_typical():
    for result in (call_lineage(None, _expression({}), "declared", DEFAULT_CONFIG),
                   expressed_program(None, _expression({}), DEFAULT_CONFIG)):
        assert result.status in ("insufficient_markers", "unclear") and result.reason == "no_groups"


def test_groups_that_cannot_be_assessed_come_with_their_coverage(monkeypatch):
    """A typical outcome must say what it could not look at."""
    _groups(monkeypatch, one=["A", "B", "C"], sparse=["D", "E", "F", "G"])
    call = _call({"A": 0, "B": 0, "C": 0, "D": 3, "E": 3})
    assert call.status == "typical"  # "sparse" scores 3 but with two markers
    assert [g.model_dump() for g in call.not_assessable] == [
        {"name": "sparse", "n_markers": 4, "n_measured": 2, "unmeasured_markers": ["F", "G"]}]


def test_near_miss_is_reported_but_not_called(monkeypatch):
    """Review round 1: a neuroendocrine-like score of 0.99 with four markers at
    z >= 2 stays below the cutoff. It must be visible; the cutoff must not move."""
    markers = [f"NE{i}" for i in range(10)]
    _groups(monkeypatch, ne=[*markers[:9], "-NE9"], other=["X", "Y", "Z"])
    z = dict(zip(markers, (3.5, 2.6, 2.2, 2.0, 1.2, 0.4, -0.5, -0.6, -0.8, -0.4), strict=True))
    call = _call({**z, "X": 0.1, "Y": 0.1, "Z": 0.1})
    ne, other = call.groups
    assert ne.score == pytest.approx(0.99)
    assert (ne.n_supporting, ne.n_strongly_supporting) == (5, 4)
    assert (other.n_supporting, other.n_strongly_supporting) == (0, 0)
    assert (call.status, call.call) == ("typical", None)
    assert call.near_threshold and ne.near_threshold and other.near_threshold is False
    assert DEFAULT_CONFIG.lineage_min_score == 1.0


def test_supporting_markers_follow_the_expected_direction(monkeypatch):
    _groups(monkeypatch, one=["A", "-B", "-C", "D"])
    group = _call({"A": -2.5, "B": -2.5, "C": 2.5, "D": 1.0}).groups[0]
    assert (group.n_supporting, group.n_strongly_supporting) == (2, 1)  # B and D; B


def test_near_threshold_flags_both_sides_of_the_cutoff(monkeypatch):
    _groups(monkeypatch, one=["A", "B", "C"])
    flags = [_call(dict.fromkeys("ABC", z)).near_threshold for z in (0.85, 0.95, 1.05, 1.15)]
    assert flags == [False, True, True, False]


@pytest.mark.parametrize("z, status", [(0.9, "typical"), (1.1, "called")])
def test_near_threshold_includes_its_endpoints(monkeypatch, z, status):
    """Review round 2: 1.1 - 1.0 is slightly more than 0.1 in floats, and the mean
    of three 0.9 can be slightly less than 0.9."""
    _groups(monkeypatch, one=["A", "B", "C"])
    call = _call(dict.fromkeys("ABC", z))
    assert call.near_threshold and call.groups[0].near_threshold
    assert call.status == status  # the flag moves no outcome
    outside = z + math.copysign(1e-6, z - 1)
    assert not _call(dict.fromkeys("ABC", outside)).near_threshold


def test_lineage_group_score_matches_main_exactly(monkeypatch):
    _groups(monkeypatch, one=["A", "B", "C"])
    call = _call(dict.fromkeys("ABC", 0.99))
    # Recorded on a8dfa0f, which sums the individual marker contributions.
    assert call.groups[0].score == 0.99


@pytest.mark.parametrize("second, credited", [(1.0, True), (0.99, False), (0.0, False), (-0.5, False)])
def test_runner_up_is_reported_whatever_its_score(monkeypatch, second, credited):
    _groups(monkeypatch, one=["A", "B", "C"], two=["D", "E", "F"], three=["G", "H", "I"],
            sparse=["J", "K", "L"])
    call = _call({**dict.fromkeys("ABC", 2), **dict.fromkeys("DEF", second),
                  **dict.fromkeys("GHI", -2), "J": 1.5})
    assert (call.call, call.runner_up, call.margin) == ("one", "two", 2 - second)
    assert call.runner_up_credited is credited
    if second in (1.0, 0.99):
        assert call.near_threshold
    # Without a call there is a runner-up, but no credit.
    call = _call({**dict.fromkeys("ABC", 0.9), **dict.fromkeys("DEF", 0.8),
                  **dict.fromkeys("GHI", -0.5)})
    assert (call.call, call.runner_up, call.runner_up_credited) == (None, "two", False)


@pytest.mark.parametrize("second, credit", [(1.0, 0.5), (0.99, 0.0), (-0.5, 0.0)])
def test_ranking_credit_needs_runner_up_at_cutoff_and_a_high_marker(
        monkeypatch, reference, second, credit):
    """MET belongs to the runner-up, EGFR to the call but is expected low."""
    from src.expression_context.sample_analysis import engine

    _groups(monkeypatch, one=["ASCL1", "NEUROD1", "INSM1", "-EGFR"], two=["MET", "CHGA", "SYP"])
    real = engine._Expression._compute

    def compute(self, symbol):
        gene = real(self, symbol)
        fixed = {**dict.fromkeys(("ASCL1", "NEUROD1", "INSM1"), 2.0), "EGFR": -2.0,
                 **dict.fromkeys(("MET", "CHGA", "SYP"), second)}
        return gene.model_copy(update={"z": fixed[symbol]}) if symbol in fixed else gene

    monkeypatch.setattr(engine._Expression, "_compute", compute)
    result = run(sample(), "BLCA", reference)
    assert (result.lineage.call, result.lineage.runner_up) == ("one", "two")
    genes = by_symbol(result)
    assert genes["MET"].l == credit and genes["EGFR"].l == 0
    assert ("two" in genes["MET"].lineage_groups) is (credit > 0)


def _program(pooled, z=None):
    """``pooled``: z against all cohorts; ``z``: against the declared cohort."""
    def lookup(symbol):
        if symbol not in pooled:
            return GeneExpression(symbol=symbol, status="missing")
        comparison = Comparison(
            cohorts=["X", "Y"], n_samples=2, median=0, mad=1, z=pooled[symbol], z_floor_applied=False,
            percentile=50, quantile_grid_points=21, pooled=True)
        return GeneExpression(symbol=symbol, status="measured", x=1, tpm=1, all_cohorts=comparison,
                              z=(z or {}).get(symbol, 0.0))
    return lookup


@pytest.mark.parametrize(
    "one, two, reason",
    [(1.0, 0.5, "clear_lead"), (0.3, -2.0, "clear_lead"), (1.0, 0.9, "narrow_margin"),
     (-0.1, -2.0, "not_elevated"), (1.0, None, "single_group"), (None, None, "too_few_markers")],
)
def test_expressed_program_is_a_contrast_between_groups(monkeypatch, one, two, reason):
    _groups(monkeypatch, one=["A", "B", "C"], two=["D", "E", "F"])
    pooled = {**(dict.fromkeys("ABC", one) if one is not None else {}),
              **(dict.fromkeys("DEF", two) if two is not None else {})}
    program = expressed_program(get_cancer_type("BLCA"), _program(pooled), DEFAULT_CONFIG)
    leads = reason == "clear_lead"
    assert (program.reason, program.status) == (reason, "leading" if leads else "unclear")
    assert program.program == ("one" if leads else None)
    assert program.z_reference == "all_cohorts" and program.descriptive_only
    assert all(g.near_threshold is None for g in program.groups)
    assert len(program.not_assessable) == [one, two].count(None)


def test_typical_sample_still_has_an_expressed_program(monkeypatch):
    """"A typical bladder sample, mostly luminal program": the two parts use
    different references and neither overrides the other."""
    _groups(monkeypatch, luminal=["A", "B", "C"], basal=["D", "E", "F"])
    lookup = _program({**dict.fromkeys("ABC", 2.0), **dict.fromkeys("DEF", 0.5)})
    cancer = get_cancer_type("BLCA")
    call = call_lineage(cancer, lookup, "declared", DEFAULT_CONFIG)
    program = expressed_program(cancer, lookup, DEFAULT_CONFIG)
    assert (call.status, call.call, program.program) == ("typical", None, "luminal")
    # The reverse: a deviation pooled scores would miss keeps its call.
    lookup = _program({**dict.fromkeys("ABC", 0.2), **dict.fromkeys("DEF", 0.1)},
                      z=dict.fromkeys("DEF", 2.0))
    assert call_lineage(cancer, lookup, "declared", DEFAULT_CONFIG).call == "basal"
    assert expressed_program(cancer, lookup, DEFAULT_CONFIG).status == "unclear"


def test_expressed_program_never_affects_the_ranking(monkeypatch, reference):
    from src.expression_context.sample_analysis import engine

    before = run(ne_like_bladder(), "BLCA", reference)
    assert before.expressed_program.groups and before.expressed_program.top_group
    monkeypatch.setattr(engine, "expressed_program", lambda cancer, expression, config, cautions: (
        before.expressed_program.model_copy(update={"status": "leading", "program": "Elsewhere"})))
    after = run(ne_like_bladder(), "BLCA", reference)
    assert after.expressed_program.program == "Elsewhere"
    assert (after.lineage, after.sections, after.candidates) == (
        before.lineage, before.sections, before.candidates)


def test_sample_placed_elsewhere_carries_a_caution(reference):
    """Review round 1: brain samples score neuroendocrine against bladder."""
    values = ne_like_bladder()
    elsewhere = {**sample("KIRC"), **{g: v for g, v in values.items() if not g.startswith("ZFILL")}}
    result = run(elsewhere, "BLCA", reference)
    assert result.discordance.state == "discordant" and result.lineage.call == "Neuroendocrine"
    for part in (result.lineage, result.expressed_program):
        caution, = part.cautions
        assert (caution.code, caution.top_other_cohort) == (
            "program_may_be_shared_with_other_tissue", "KIRC")
        assert "another tissue" in caution.message
    concordant = run(values, "BLCA", reference)
    assert concordant.lineage.cautions == concordant.expressed_program.cautions == []


def test_caution_also_covers_votes_split_between_other_cohorts(reference):
    from src.expression_context.sample_analysis.engine import _lineage_cautions

    declared, _ = resolve_declared("BLCA", reference)

    def cautions(votes):
        placed = {"status": "ok", "vote_fractions": votes, "cohort": max(votes, key=votes.get)}
        return _lineage_cautions(assess_discordance(declared, placed, DEFAULT_CONFIG), DEFAULT_CONFIG)

    assert cautions({"LUSC": 0.5, "KIRC": 0.5})  # indeterminate, yet nothing points to BLCA
    assert cautions({"LUSC": 0.6, "BLCA": 0.4}) and not cautions({"LUSC": 0.5, "BLCA": 0.5})
    assert not _lineage_cautions(
        assess_discordance(declared, {"status": "insufficient_coverage"}, DEFAULT_CONFIG),
        DEFAULT_CONFIG)


def test_unscorable_markers_are_reported(reference):
    for cancer in ("LUAD", "BLCA"):
        result = run(sample(cancer), cancer, reference)
        knowledge = get_cancer_type(cancer)
        for group in result.lineage.groups:
            expected = {m.raw for s in knowledge.subtypes if s.name in group.subtypes
                        for m in s.markers if m.kind != "gene"}
            assert expected <= {m.marker.raw for m in group.skipped_markers}
            assert all(m.marker.kind != "gene" for m in group.skipped_markers)
    assert any(g.skipped_markers for g in result.lineage.groups)


def test_typical_sample_gives_no_lineage_credit(reference):
    result = run(sample(), "BLCA", reference)
    assert result.lineage.status == "typical"
    assert result.sections.lineage == [] and all(c.l == 0 for c in result.candidates)


# ----------------------------------------------------------------- ranking


def item(symbol, *, fixed=False, o=0.5, a=0.5, l=0.0, e=0.5, z=2.0):  # noqa: E741
    return RankItem(symbol=symbol, fixed=fixed, o=o, a=a, l=l, e=e, z=z)


def sections_of(items, config=DEFAULT_CONFIG):
    chosen = sorted((d.rank, d.section, s) for s, d in select(items, config).items() if d.rank)
    return {name: [s for _, section, s in chosen if section == name]
            for name in ("fixed", "lineage", "actionable_outlier")}


def test_sections_caps_order_and_tie_break():
    items = [item(f"FIX{i}", fixed=True, e=0.1) for i in range(6)]
    items += [item("FIX_OVERFLOW", fixed=True, a=0, e=0.01, z=9)]
    items += [item(f"LIN{i}", l=1.0) for i in (5, 4, 3, 2, 1)]
    items += [item(f"OUT{i}") for i in range(7)]
    result = sections_of(items)
    assert result["fixed"] == [f"FIX{i}" for i in range(6)]
    assert result["lineage"] == ["LIN1", "LIN2", "LIN3", "LIN4"]  # equal S: by symbol
    # The fifth lineage gene still qualifies as an outlier, and ranks first there.
    assert result["actionable_outlier"] == ["LIN5", "OUT0", "OUT1", "OUT2", "OUT3"]
    assert sum(map(len, result.values())) == 15
    assert sections_of(items[::-1]) == result
    decisions = select(items, DEFAULT_CONFIG)
    assert "limit" in decisions["FIX_OVERFLOW"].reason
    assert "limit" in decisions["OUT4"].reason


def test_sections_are_never_padded():
    items = [item("NOADC", a=0, l=1.0, z=9), item("QUIET", z=0.99), item("OUT", z=1.0),
             item("ZERO", l=1, z=0.0), item("POSITIVE", l=1, z=0.001),
             RankItem(symbol="GONE", fixed=True, a=1.0, l=1.0), RankItem(symbol="GONE2", fixed=False,
                                                                          a=1.0, l=1.0)]
    assert sections_of(items) == {
        "fixed": ["GONE"], "lineage": ["POSITIVE"], "actionable_outlier": ["OUT"],
    }
    decisions = select(items, DEFAULT_CONFIG)
    assert "z <= 0" in decisions["ZERO"].reason
    assert "No measured expression" in decisions["GONE2"].reason
    assert "No ADC" in decisions["NOADC"].reason


def test_outliers_fill_unused_fixed_and_lineage_slots(tmp_path):
    items = [item("FIX", fixed=True, a=0), item("LIN", l=1, z=0.5)]
    items += [item(f"OUT{i:02}", z=1, e=(i + 1) / 20) for i in range(15)]
    sections = sections_of(items)
    assert sections["fixed"] == ["FIX"]
    assert sections["lineage"] == ["LIN"]
    assert sections["actionable_outlier"] == [f"OUT{i:02}" for i in range(14, 1, -1)]
    assert sum(map(len, sections.values())) == DEFAULT_CONFIG.max_ranked

    rows = [dict(symbol=i.symbol, fixed_target=i.fixed, a=i.a, l=i.l, o=i.o, e=i.e, z=i.z)
            for i in items]
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text(json.dumps({
        "config": {"version": "2"},
        "lineage": {"z_reference": "declared"},
        "candidates": rows,
    }))
    grades_path = tmp_path / "grades.json"
    grades_path.write_text(json.dumps({
        "schema_version": "1",
        "cases": [{"case_id": str(i), "grades": {"FIX": 2}, "analysis": analysis_path.name}
                  for i in range(3)],
    }))
    case = rank_eval.load_cases(grades_path)[0]
    assert rank_eval.ranked_genes(case, DEFAULT_CONFIG.weights) == [
        *sections["fixed"], *sections["lineage"], *sections["actionable_outlier"],
    ]


def test_lineage_section_requires_a_declared_cohort():
    decisions = select([item("LINKED", l=1, z=0.5), item("OUTLIER", l=1, z=1)],
                       DEFAULT_CONFIG, has_declared_cohort=False)
    assert decisions["LINKED"].section is None
    assert "No declared cohort" in decisions["LINKED"].reason
    assert decisions["OUTLIER"].section == "actionable_outlier"



def test_every_rankable_gene_has_its_own_adc():
    """Why there is no redundancy filter: the agreed exemption (a gene with its
    own ADC is never skipped) covers everything with a > 0."""
    for cancer in load_knowledge().cancer_types:
        panel = adc_targets(cancer.id)
        for target in (*panel.fixed_targets, *panel.subtype_targets, *panel.class_linked_targets,
                       *panel.any_cancer_targets, *panel.other_modalities):
            if DEFAULT_CONFIG.tier_weights[target.tier] > 0:
                assert target.adcs, (cancer.id, target.symbol)
        assert len(panel.fixed_targets) <= DEFAULT_CONFIG.max_fixed


def test_config_is_validated():
    with pytest.raises(ValidationError, match="sum to 1"):
        RankWeights(outlier=0.5, actionability=0.3, lineage=0.3)
    with pytest.raises(ValidationError):
        RankWeights(outlier=1.2, actionability=-0.2, lineage=0.0)
    tiers = dict(DEFAULT_CONFIG.tier_weights)
    with pytest.raises(ValidationError, match="no_adc"):
        AnalysisConfig(tier_weights={**tiers, Actionability.NO_ADC: 0.1})
    with pytest.raises(ValidationError, match="every actionability tier"):
        AnalysisConfig(tier_weights={Actionability.NO_ADC: 0})


# --------------------------------------------------------------- reference


async def test_provider_unset_and_missing():
    unset = ReferenceProvider(None)
    assert unset.unavailable_reason == NOT_CONFIGURED and await unset.get() is None
    missing = ReferenceProvider("/nonexistent/bundle")
    assert missing.unavailable_reason is None  # not known yet
    assert await missing.get() is None and missing.unavailable_reason == INVALID


async def test_provider_loads_once(bundle_dir, monkeypatch):
    import asyncio
    import threading

    from src.expression_context.sample_analysis import reference as module

    threads = []

    def counting(directory):
        threads.append(threading.current_thread())
        return load_bundle(directory)

    monkeypatch.setattr(module, "load_bundle", counting)
    provider = ReferenceProvider(str(bundle_dir))
    loaded = await asyncio.gather(*(provider.get() for _ in range(5)))
    assert len(threads) == 1 and threads[0] is not threading.main_thread()
    assert all(r is loaded[0] for r in loaded) and loaded[0] is not None


def _tamper_bytes(path):
    data = bytearray((path / "panel.npz").read_bytes())
    data[-10] ^= 0xFF
    (path / "panel.npz").write_bytes(bytes(data))


def _tamper_manifest(path):
    manifest = json.loads((path / "manifest.json").read_text())
    manifest["sources"] = "elsewhere"
    (path / "manifest.json").write_text(json.dumps(manifest))


def _resave(path, name, **changes):
    with np.load(path / name) as data:
        arrays = {a: data[a] for a in data.files}
    arrays.update(changes)
    np.savez_compressed(path / name, **{a: v for a, v in arrays.items() if v is not None})
    write_manifest(path)


@pytest.mark.parametrize(
    "damage",
    [_tamper_bytes, _tamper_manifest,
     lambda p: (p / "projection.npz").unlink(),
     lambda p: (p / "manifest.json").write_text("{"),
     lambda p: write_manifest(p, schema_version="2"),
     lambda p: write_manifest(p, units="log2(FPKM)"),
     lambda p: _resave(p, "genome_stats.npz", mad=None),  # consistent, but an array is missing
     lambda p: _resave(p, "panel.npz", sample_ids=np.asarray(["x", 1], dtype=object)),  # pickled
     lambda p: _resave(p, "panel.npz", cohorts=np.asarray(list("ABCDE")))],
)
async def test_invalid_bundles_are_rejected(tmp_path, damage):
    write_bundle(tmp_path / "b")
    load_bundle(tmp_path / "b")
    damage(tmp_path / "b")
    provider = ReferenceProvider(str(tmp_path / "b"))
    assert await provider.get() is None
    assert provider.unavailable_reason == INVALID and str(tmp_path) not in INVALID


def _set(name, array, where, value):
    """Damage one array; the digests stay consistent."""
    def damage(path):
        with np.load(path / name) as data:
            changed = data[array].copy()
        changed[where] = value
        _resave(path, name, **{array: changed})
    return pytest.param(damage, id=f"{array}={value}")


@pytest.mark.parametrize(
    "damage",
    [_set("genome_stats.npz", "median", ..., np.nan),
     _set("genome_stats.npz", "median", (3, 1), np.inf),
     _set("genome_stats.npz", "mad", (3, 1), np.nan),
     _set("genome_stats.npz", "mad", (3, 1), -0.5),
     _set("genome_stats.npz", "mean", (3, 1), np.nan),
     _set("genome_stats.npz", "sd", (3, 1), np.nan),  # a cohort with n >= 2
     _set("genome_stats.npz", "frac_zero", (3, 1), 1.5),
     _set("genome_stats.npz", "n", 1, -1),
     _set("genome_stats.npz", "quantiles", (3, 1, 4), np.nan),
     _set("genome_stats.npz", "quantiles", (3, 1, 4), 1e6),
     _set("genome_stats.npz", "quantile_levels", 4, 0.9),
     _set("genome_stats.npz", "quantile_levels", -1, 0.99),
     _set("panel.npz", "quantiles", (1, 1, 50), np.nan),
     _set("panel.npz", "quantiles", (slice(None), 1), np.nan),  # a cohort that has samples
     _set("panel.npz", "quantiles", (1, 1, 50), 1e6),
     _set("panel.npz", "gene_index", 0, -1),
     _set("panel.npz", "values", (1, 1), np.inf),
     _set("projection.npz", "pca_mean", 5, np.nan),
     _set("projection.npz", "pca_components", (2, 5), np.inf),
     _set("projection.npz", "pca_components", 2, 0.0),
     _set("projection.npz", "ref_pca", (5, 2), np.nan),
     _set("projection.npz", "ref_tsne", (5, 1), np.nan),
     _set("projection.npz", "ref_cohort_index", 5, 99),
     _set("projection.npz", "pca_gene_index", 5, 10**6),
     _set("projection.npz", "ref_knn_mean_distance_sorted", 5, 1e6),
     _set("projection.npz", "knn_k", ..., 0),
     _set("projection.npz", "renormalize_total", ..., 0.0),
     _set("projection.npz", "renormalize_total", ..., np.nan),
     _set("projection.npz", "zero_tpm_threshold", ..., -1.0),
     _set("projection.npz", "zero_tpm_threshold", ..., np.nan),
     _set("projection.npz", "min_gene_coverage", ..., np.nan),
     _set("projection.npz", "min_pca_gene_coverage", ..., 80.0)],
)
def test_unusable_numbers_are_rejected(tmp_path, damage):
    """Review round 1: a bundle with valid digests and an all-NaN median loaded."""
    write_bundle(tmp_path / "b")
    damage(tmp_path / "b")
    with pytest.raises(BundleInvalid):
        load_bundle(tmp_path / "b")


def test_legitimate_gaps_are_accepted(tmp_path):
    """What the producer writes for a cohort of one sample (no sd) and for an
    empty one (no statistics at all)."""
    path = tmp_path / "b"
    write_bundle(path)
    with np.load(path / "genome_stats.npz") as data:
        stats = {a: data[a].copy() for a in data.files}
    with np.load(path / "panel.npz") as data:
        fine = data["quantiles"].copy()
    stats["n"][1:3] = (1, 0)
    stats["sd"][:, 1:3] = np.nan
    for array in ("median", "mad", "mean", "frac_zero", "quantiles"):
        stats[array][:, 2] = np.nan
    fine[:, 2] = np.nan
    _resave(path, "genome_stats.npz", **stats)
    _resave(path, "panel.npz", quantiles=fine)
    loaded = load_bundle(path)
    assert not loaded.has_cohort("LUAD")
    result = run(sample(), "BLCA", loaded)  # the empty cohort stays out of the pool
    assert result.candidates and result.lineage.status == "typical"


def _misdescribe(path, name, array, **spec):
    """Declare another layout for one array; the bundle_id stays consistent."""
    files = json.loads((path / "manifest.json").read_text())["files"]
    files[name]["arrays"][array].update(spec)
    write_manifest(path, files=files)


def _extra_array(**spec):
    """Review round 2: an additional array, whose name is the bundle's own text."""
    def damage(path):
        _resave(path, "panel.npz", **{"SECRET-VALUE": np.zeros(3)})
        _misdescribe(path, "panel.npz", "SECRET-VALUE", **spec)
    return damage


def _undeclared_array(path):
    _resave(path, "panel.npz", **{"SECRET-VALUE": np.zeros(3)})
    files = json.loads((path / "manifest.json").read_text())["files"]
    del files["panel.npz"]["arrays"]["SECRET-VALUE"]
    write_manifest(path, files=files)


def test_layout_rejection_names_only_expected_arrays(tmp_path):
    write_bundle(tmp_path / "b")
    load_bundle(tmp_path / "b")
    _misdescribe(tmp_path / "b", "panel.npz", "values", shape=[1])
    with pytest.raises(BundleInvalid, match="panel.npz: shape/dtype of values differs"):
        load_bundle(tmp_path / "b")
    write_bundle(tmp_path / "c")
    _extra_array(shape=[4])(tmp_path / "c")
    with pytest.raises(BundleInvalid, match="panel.npz: shape/dtype of an additional array differs"):
        load_bundle(tmp_path / "c")


async def test_rejected_bundle_log_does_not_quote_its_contents(tmp_path, caplog):
    for n, damage in enumerate((
        lambda p: write_manifest(p, units="SECRET-VALUE"),
        lambda p: write_manifest(p, schema_version="SECRET-VALUE"),
        lambda p: (p / "manifest.json").write_text('{"SECRET-VALUE'),
        lambda p: (p / "manifest.json").rename(p / "SECRET-VALUE"),
        lambda p: write_manifest(p, files={"SECRET-VALUE": {}}),
        lambda p: _resave(p, "panel.npz", sample_ids=np.asarray(["SECRET-VALUE", 1], dtype=object)),
        _extra_array(shape=[4]),
        _extra_array(dtype="SECRET-VALUE"),
        _undeclared_array,
        lambda p: _resave(p, "panel.npz", **{"SECRET-VALUE": np.asarray(["x", 1], dtype=object)}),
        lambda p: _resave(p, "panel.npz", cohorts=np.asarray(["SECRET-VALUE"] * 5)),
        lambda p: _resave(p, "panel.npz", genes=np.asarray(["SECRET-VALUE"] * 4)),
    )):
        path = tmp_path / f"SECRET-VALUE-{n}"
        write_bundle(path)
        damage(path)
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert await ReferenceProvider(str(path)).get() is None
        assert "rejected" in caplog.text and "SECRET-VALUE" not in caplog.text
