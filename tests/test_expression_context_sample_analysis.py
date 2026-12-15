"""The analysis engine on a synthetic bundle: reference checks, placement and
discordance, per-gene statistics, lineage call, ranking."""

from __future__ import annotations

import json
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
from src.expression_context.sample_analysis.config import DEFAULT_CONFIG, AnalysisConfig, RankWeights
from src.expression_context.sample_analysis.engine import (
    AnalysisFailed,
    analyze_sample,
    assess_discordance,
    resolve_declared,
)
from src.expression_context.sample_analysis.lineage import call_lineage
from src.expression_context.sample_analysis.models import AnalysisResult, GeneExpression
from src.expression_context.sample_analysis.ranking import RankItem, select
from src.expression_context.sample_analysis.reference import (
    INVALID,
    NOT_CONFIGURED,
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
    assert set(sections.fixed) == {"NECTIN4", "TACSTD2"}
    genes = by_symbol(result)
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
    assert call.call == "up" and call.runner_up is None  # a negative score is no runner-up


@pytest.mark.parametrize(
    "z, reason",
    [({"A": 0.5, "B": 0.5, "C": 0.5, "D": 0, "E": 0, "F": 0}, "weak_evidence"),
     ({"A": 2, "B": 2, "C": 2, "D": 1.9, "E": 1.9, "F": 1.9}, "narrow_margin"),
     ({"A": 3, "B": 3, "D": 3}, "too_few_markers"),
     ({"A": 2, "B": 2, "C": 2, "D": 1, "E": 1, "F": 1}, "clear_lead")],
)
def test_lineage_indeterminate_reasons(monkeypatch, z, reason):
    _groups(monkeypatch, one=["A", "B", "C"], two=["D", "E", "F"])
    call = _call(z)
    assert call.reason == reason
    assert (call.call is not None) == (call.status == "called") == (reason == "clear_lead")
    assert len(call.groups) == 2
    if reason == "clear_lead":
        assert (call.call, call.runner_up, call.margin) == ("one", "two", 1)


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


def test_indeterminate_call_gives_no_lineage_credit(reference):
    result = run(sample(), "BLCA", reference)
    assert result.lineage.status == "indeterminate"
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
    items += [item(f"LIN{i}", l=1.0) for i in (5, 4, 3, 2, 1)]
    items += [item(f"OUT{i}") for i in range(7)]
    result = sections_of(items)
    assert result["fixed"] == [f"FIX{i}" for i in range(6)]
    assert result["lineage"] == ["LIN1", "LIN2", "LIN3", "LIN4"]  # equal S: by symbol
    # The fifth lineage gene still qualifies as an outlier, and ranks first there.
    assert result["actionable_outlier"] == ["LIN5", "OUT0", "OUT1", "OUT2", "OUT3"]
    assert sum(map(len, result.values())) == 15
    assert sections_of(items[::-1]) == result


def test_sections_are_never_padded():
    items = [item("NOADC", a=0, l=1.0, z=9), item("QUIET", z=0.99), item("OUT", z=1.0),
             RankItem(symbol="GONE", fixed=True, a=1.0, l=1.0), RankItem(symbol="GONE2", fixed=False,
                                                                          a=1.0, l=1.0)]
    assert sections_of(items) == {"fixed": ["GONE"], "lineage": [], "actionable_outlier": ["OUT"]}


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
