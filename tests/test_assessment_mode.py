"""Assessment mode (src/pipeline/assessment_mode.py, src/pipeline/assessments.py).

Fixtures are SYNTHETIC (tests/fixtures/assessment_mode/synthetic_assessments.jsonl):
invented genes SYNTHGENE1-5, HGNC:999001-5 and PMIDs 900000xx. Not OncoTagger
results. NCBI and the LLM are faked throughout.
"""

from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from src.models.external_assessment import ExternalAssessment
from src.models.gene_assessment import GeneAssessment
from src.models.schema import FusionInput, GeneAnnotation, LiteratureRecord, ResolvedGene
from src.pipeline import assessment_mode, assessments, literature, llm_client, orchestrator, synthesis
from src.pipeline.assessments import AssessmentFileError, build_index, read_assessments

FIXTURE = Path(__file__).parent / "fixtures" / "assessment_mode" / "synthetic_assessments.jsonl"

_KNOWN_PMIDS = ["90000001", "90000002", "90000003", "90000011", "90000012", "90000021",
                "90000031", "90000032", "90000041"]
# 90000019 (listed by SYNTHGENE2's bucket decision) is deliberately unknown to "PubMed".
_UNKNOWN_PMID = "90000019"


def _record(pmid: str, **extra) -> LiteratureRecord:
    values = {
        "pmid": pmid,
        "title": f"Synthetic study {pmid} of SYNTHGENE tumors",
        "abstract": f"Synthetic abstract {pmid}: SYNTHGENE alteration observed in cancer patients.",
        "journal": "Synthetic J",
        "publication_types": ["Journal Article"],
    }
    return LiteratureRecord(**{**values, **extra})


def _ext(annotation: GeneAnnotation) -> ExternalAssessment:
    return ExternalAssessment.model_validate(annotation.external_assessment)


_GOOD = {
    "abstracts_support_cancer_association": True,
    "insufficient_evidence": False,
    "cancer_association_rationale": "r",
    "gene_summary": "s",
}


def _records_by_id(pmids):
    return {p: _record(p) for p in pmids}


def _assessment(symbol: str) -> GeneAssessment:
    for line in FIXTURE.read_text().splitlines():
        record = GeneAssessment.model_validate_json(line)
        if record.gene.symbol == symbol:
            return record
    raise KeyError(symbol)


def _resolved(symbol: str, hgnc_id: str | None) -> ResolvedGene:
    return ResolvedGene(
        input_symbol=symbol, canonical_symbol=symbol, hgnc_id=hgnc_id, resolved=True
    )


class _GeneMap(dict):
    inputs: dict = {}


class FakeStore:
    def __init__(self):
        self.normal_saved = []
        self.normal_reads = []
        self.assessment_saved = []
        self.assessment_rows = {}

    async def get_gene_annotation(self, gene, tumor_type=None):
        self.normal_reads.append(gene)
        return None

    async def save_gene_annotation(self, annotation, updated_at, tumor_type=None):
        self.normal_saved.append(annotation.gene)

    async def mark_gene_pubmed_checked(self, *args, **kwargs):
        return None

    async def get_current_gene_curations(self, *args, **kwargs):
        return {}

    async def save_assessment_annotation(self, annotation, updated_at, **key):
        self.assessment_saved.append((annotation.gene, key))
        self.assessment_rows[(annotation.gene, tuple(sorted(key.items())))] = {
            "annotation": annotation.model_dump(), "updated_at": updated_at,
        }

    async def get_assessment_annotation(self, gene, **key):
        return self.assessment_rows.get((gene, tuple(sorted(key.items()))))


@pytest.fixture
def efetch_calls(monkeypatch):
    """Fake NCBI efetch: knows _KNOWN_PMIDS, never _UNKNOWN_PMID."""
    calls = []
    known = _records_by_id(_KNOWN_PMIDS)

    async def fake_efetch(pmids, client, *, filter_retracted=True, use_cache=True, fail_closed=False):
        calls.append({"pmids": list(pmids), "filter_retracted": filter_retracted,
                      "use_cache": use_cache, "fail_closed": fail_closed})
        return [known[p] for p in pmids if p in known]

    monkeypatch.setattr(literature, "_efetch", fake_efetch)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    return calls


@pytest.fixture
def llm(monkeypatch):
    """Fake rationale LLM; tests set .response and read .calls."""

    class FakeLLM:
        response: dict = {}
        responses: list = []  # if set, consumed in order before .response
        calls: list = []

    fake = FakeLLM()
    fake.calls = []
    fake.responses = []

    async def fake_complete_with_tool(**kwargs):
        fake.calls.append(kwargs)
        return dict(fake.responses.pop(0) if fake.responses else fake.response)

    monkeypatch.setattr(llm_client, "complete_with_tool", fake_complete_with_tool)
    # Direct Anthropic transport: the requested model is the effective model.
    monkeypatch.setattr(llm_client.settings, "anthropic_sdk_provider", "anthropic")
    return fake


@pytest.fixture
def assessment_settings(monkeypatch):
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_enabled", True)
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_file", str(FIXTURE))
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_allow_synthetic", True)
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_require_full_blinding", True)
    monkeypatch.setattr(orchestrator.settings, "gene_cache_enabled", True)
    assessments._INDEX_CACHE.clear()
    yield
    assessments._INDEX_CACHE.clear()


@pytest.fixture
def pipeline_fakes(monkeypatch):
    """Normal-pipeline boundaries: retrieval etc. must not run for assessed genes."""
    state = {"retrieved": [], "synthesized": []}
    genes = {
        "SYNTHGENE1": _resolved("SYNTHGENE1", "HGNC:999001"),
        "SYNTHGENE2": _resolved("SYNTHGENE2", "HGNC:999002"),
        "SYNTHGENE3": _resolved("SYNTHGENE3", "HGNC:999003"),
        "SYNTHGENE5": _resolved("SYNTHGENE5", "HGNC:999005"),
        "OTHERGENE": _resolved("OTHERGENE", "HGNC:999100"),
    }

    async def fake_normalize_fusions(inputs, **_kwargs):
        gene_map = _GeneMap()
        for value in inputs:
            gene_map[value] = (genes[value], [value])
        return gene_map

    async def fake_retrieve_literature(gene, fusions, **_kwargs):
        state["retrieved"].append(gene)
        return [_record("90000003")], 1

    async def fake_synthesis_llm(**kwargs):
        state["synthesized"].append(kwargs["user"].splitlines()[0])
        return {"cancer_associated": True, "insufficient_evidence": False,
                "cancer_association_rationale": "Normal mode.", "gene_summary": "Normal (PMID 90000003).",
                "citations": ["90000003"]}

    async def fake_oncokb(gene, lookup=None):
        return False

    async def no_retracted(_annotation):
        return set()

    monkeypatch.setattr(orchestrator, "normalize_fusions", fake_normalize_fusions)
    monkeypatch.setattr(orchestrator, "retrieve_literature", fake_retrieve_literature)
    monkeypatch.setattr(orchestrator, "check_oncokb_membership", fake_oncokb)
    monkeypatch.setattr(orchestrator, "get_msk_genie_prevalence", lambda gene: None)
    monkeypatch.setattr(orchestrator, "find_retracted_annotation_pmids", no_retracted)
    monkeypatch.setattr(synthesis, "complete_with_tool", fake_synthesis_llm)
    monkeypatch.setattr(orchestrator.settings, "synthesis_model_escalation", False)
    monkeypatch.setattr(orchestrator.settings, "pmid_distillation_enabled", False)
    return state


def _annotation(result, gene) -> GeneAnnotation:
    return next(a for a in result.annotations if a.gene == gene)


# --- loading -----------------------------------------------------------------


def test_synthetic_records_are_ignored_unless_explicitly_allowed():
    records = read_assessments(FIXTURE)
    index = build_index(records)
    assert len(index) == 0
    assert index.ignored == {"synthetic": 5}


def test_records_not_fully_blinded_are_ignored_by_default():
    records = read_assessments(FIXTURE)
    index = build_index(records, allow_synthetic=True)
    assert sorted(index.by_symbol) == ["SYNTHGENE1", "SYNTHGENE2", "SYNTHGENE3", "SYNTHGENE4"]
    assert index.ignored == {"blinding_mode:oncokb_blinded": 1}
    relaxed = build_index(records, allow_synthetic=True, require_full_blinding=False)
    assert "SYNTHGENE5" in relaxed.by_symbol


def test_lookup_prefers_hgnc_and_refuses_symbol_with_other_hgnc():
    index = build_index(read_assessments(FIXTURE), allow_synthetic=True)
    # Renamed symbol, same HGNC ID: still found.
    assert index.lookup(_resolved("NEWNAME1", "HGNC:999001")).assessment_id == "synthetic:SYNTHGENE1:0001"
    # Same symbol, different HGNC ID: refused.
    assert index.lookup(_resolved("SYNTHGENE1", "HGNC:123")) is None
    assert index.lookup(_resolved("SYNTHGENE1", None)).gene.symbol == "SYNTHGENE1"
    unresolved = ResolvedGene(input_symbol="SYNTHGENE1", canonical_symbol="SYNTHGENE1", resolved=False)
    assert index.lookup(unresolved) is None


def test_gzip_jsonl_is_read(tmp_path):
    path = tmp_path / "assessments.jsonl.gz"
    with gzip.open(path, "wt") as handle:
        handle.write(FIXTURE.read_text())
    assert len(read_assessments(path)) == 5


def test_invalid_record_rejects_whole_file(tmp_path):
    lines = FIXTURE.read_text().splitlines()
    broken = json.loads(lines[1])
    broken["decisions"]["cancer_relevant"] = False  # bucket I
    path = tmp_path / "a.jsonl"
    path.write_text("\n".join([lines[0], json.dumps(broken)]) + "\n")
    with pytest.raises(AssessmentFileError, match="record 2"):
        read_assessments(path)


def test_two_records_for_one_gene_reject_whole_file(tmp_path):
    lines = FIXTURE.read_text().splitlines()
    duplicate = json.loads(lines[0])
    duplicate["assessment_id"] = "synthetic:SYNTHGENE1:0002"
    path = tmp_path / "a.jsonl"
    path.write_text("\n".join([lines[0], json.dumps(duplicate)]) + "\n")
    with pytest.raises(AssessmentFileError, match="more than one assessment"):
        build_index(read_assessments(path), allow_synthetic=True)


def test_parquet_needs_pyarrow_or_reads_record_json(tmp_path):
    path = tmp_path / "a.parquet"
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        path.write_bytes(b"PAR1")
        with pytest.raises(AssessmentFileError, match="pyarrow"):
            read_assessments(path)
        return
    pq.write_table(pa.table({"record_json": FIXTURE.read_text().splitlines()}), path)
    assert len(read_assessments(path)) == 5


def test_flag_off_never_reads_the_file(monkeypatch):
    monkeypatch.setattr(assessments.settings, "assessment_mode_enabled", False)
    monkeypatch.setattr(assessments.settings, "assessment_mode_file", "/does/not/exist.jsonl")

    def boom(_path):
        raise AssertionError("assessment file read while assessment mode is off")

    monkeypatch.setattr(assessments, "get_assessment_index", boom)
    assert assessments.load_assessment_index_for_run() == (None, None)


def test_unusable_file_degrades_to_normal_pipeline_with_warning(monkeypatch, tmp_path):
    monkeypatch.setattr(assessments.settings, "assessment_mode_enabled", True)
    monkeypatch.setattr(assessments.settings, "assessment_mode_file", str(tmp_path / "missing.jsonl"))
    index, warning = assessments.load_assessment_index_for_run()
    assert index is None and "normal pipeline" in warning


# --- PMID fetch + citation checker ---------------------------------------------


async def test_external_pmids_pass_citation_checker_and_unknown_pmid_is_dropped(efetch_calls, llm):
    assessment = _assessment("SYNTHGENE2")  # bucket I; supporting PMIDs 90000011, 90000019, 90000012
    llm.response = {
        "abstracts_support_cancer_association": True,
        "insufficient_evidence": False,
        # The unfetchable assessment PMID and an invented one also appear in prose,
        # in several citation syntaxes; a bare number equal to it is plain prose.
        "cancer_association_rationale": (
            f"Clinical evidence in lung cancer (PMID #{_UNKNOWN_PMID}; PMID 90000011) "
            f"in a cohort of {_UNKNOWN_PMID} patients."
        ),
        "gene_summary": (
            f"SYNTHGENE2 is a target (PMIDs 90000011, {_UNKNOWN_PMID} and 12345678) "
            f"with resistance (PMID 90000012), see https://pubmed.ncbi.nlm.nih.gov/{_UNKNOWN_PMID}/ "
            f"and [PMID: 12345678]."
        ),
        # The model also emits the unfetchable assessment PMID and an invented one.
        "citations": ["90000011", _UNKNOWN_PMID, "90000012", "12345678"],
        "supporting_quotes": [{"pmid": _UNKNOWN_PMID, "quote": "not traceable"}],
    }

    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE2", fusions=[], assessment=assessment, in_oncokb=False,
        cancer_type_prevalence=None, gene_identity="HGNC ID: HGNC:999002",
    )

    # Fetched through the normal (cached) efetch, never with a cache bypass.
    assert efetch_calls[0]["pmids"][:3] == ["90000011", _UNKNOWN_PMID, "90000012"]
    assert efetch_calls[0]["use_cache"] is True and efetch_calls[0]["fail_closed"] is True
    # External PMIDs that were fetched pass the checker; the unknown one is
    # dropped even though the assessment lists it (no trusted bypass).
    assert annotation.citations == ["90000011", "90000012"]
    assert _UNKNOWN_PMID not in annotation.retrieved_pmids
    assert all(q.pmid != _UNKNOWN_PMID for q in annotation.supporting_quotes)
    ext = _ext(annotation)
    assert ext.fetched_pmids == ["90000011", "90000012"]
    assert [(d.pmid, d.reason) for d in ext.dropped_pmids] == [(_UNKNOWN_PMID, "not_found_or_no_abstract")]
    assert "assessment_pmids_dropped" in {f.code for f in annotation.quality_flags}
    # The rationale model only saw fetched records.
    assert _UNKNOWN_PMID not in llm.calls[0]["user"].split("Supplied abstracts")[1]
    assert llm.calls[0]["model"] == assessment_mode.rationale_model()
    assert ext.disagreement is False
    # Unverified PMID citations are removed from the prose too, verified ones
    # stay, and the bare cohort size (same digits as the rejected PMID) stays.
    assert annotation.cancer_association_rationale == (
        f"Clinical evidence in lung cancer (PMID 90000011) in a cohort of {_UNKNOWN_PMID} patients."
    )
    assert annotation.gene_summary == (
        "SYNTHGENE2 is a target (PMID 90000011) with resistance (PMID 90000012), see and."
    )
    assert "12345678" not in annotation.gene_summary
    assert ext.removed_inline_pmids == [_UNKNOWN_PMID, "12345678"]
    assert "unverified_inline_pmids_removed" in {f.code for f in annotation.quality_flags}


async def test_retracted_external_pmid_is_dropped(monkeypatch, llm):
    retracted = _record("90000001", publication_types=["Retracted Publication"])

    async def fake_efetch(pmids, client, *, filter_retracted=True, use_cache=True, fail_closed=False):
        return [retracted if p == "90000001" else _record(p) for p in pmids]

    monkeypatch.setattr(literature, "_efetch", fake_efetch)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s",
                    "citations": ["90000001", "90000002"]}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=_assessment("SYNTHGENE1"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    assert annotation.citations == ["90000002"]
    assert ("90000001", "retracted") in {(d.pmid, d.reason) for d in _ext(annotation).dropped_pmids}


async def test_paper_cap_keeps_strongest_decision_pmids(efetch_calls, llm, monkeypatch):
    monkeypatch.setattr(assessment_mode.settings, "assessment_mode_max_papers", 1)
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s", "citations": ["90000011"]}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE2", fusions=[], assessment=_assessment("SYNTHGENE2"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    ext = _ext(annotation)
    assert ext.fetched_pmids == ["90000011"]
    assert ext.unused_pmids == [_UNKNOWN_PMID, "90000012"]


async def test_ncbi_failure_is_an_error_annotation_not_a_verdict(monkeypatch, llm):
    async def failing_efetch(*args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(literature, "_efetch", failing_efetch)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=_assessment("SYNTHGENE1"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    # Incomplete and uncached, but the external verdict and provenance survive.
    assert annotation.error and annotation.cache_status == "bypassed"
    assert annotation.cancer_associated is True
    assert _ext(annotation).rationale_status == "pmid_fetch_failed"
    assert _ext(annotation).bucket == "II" and _ext(annotation).run_id == "SYNTHETIC-RUN-0001"
    assert "assessment_rationale_incomplete" in {f.code for f in annotation.quality_flags}
    assert llm.calls == []


# --- verdict mapping and disagreement -----------------------------------------


async def test_cancer_relevant_maps_to_cancer_associated_and_levels_stay_separate(efetch_calls, llm):
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s",
                    "citations": ["90000001", "90000002"]}
    assessment = _assessment("SYNTHGENE1")
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=assessment, in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    assert annotation.cancer_associated is True
    ext = _ext(annotation)
    assert ext.source == "external_assessment" and ext.producer == "synthetic-fixture"
    assert (ext.bucket, ext.cancer_relevant, ext.actionable) == ("II", True, None)
    assert [(lv.cancer_type, lv.category, lv.level) for lv in ext.levels] == [
        ("LUNG", "prognostic", "Px2"), ("BREAST", "functional", "F2")]
    assert ext.run_id == assessment.provenance.run_id
    assert ext.code_version and ext.config_version and ext.literature_cutoff_date == "2026-10-31"
    # Rule-based verdict is given to the model as provenance; ACGC's own
    # actionability is not replaced by the external one.
    assert "Bucket II" in llm.calls[0]["user"]
    assert annotation.clinical_actionability is None


async def test_disagreement_flagged_not_overridden(efetch_calls, llm):
    llm.response = {"abstracts_support_cancer_association": False, "insufficient_evidence": True,
                    "cancer_association_rationale": "The abstracts do not show a cancer link.",
                    "gene_summary": "No support.", "citations": []}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=_assessment("SYNTHGENE1"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    assert annotation.cancer_associated is True  # external verdict kept
    ext = _ext(annotation)
    assert ext.disagreement is True
    assert ext.acgc_cancer_associated is False
    assert ext.disagreement_reasons == [
        "no_supplied_pmid_passed_citation_check", "acgc_reading_finds_no_cancer_association"]
    assert "assessment_disagreement" in {f.code for f in annotation.quality_flags}


async def test_bucket_iv_with_acgc_finding_cancer_link_is_a_disagreement(efetch_calls, llm):
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s", "citations": ["90000021"]}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE3", fusions=[], assessment=_assessment("SYNTHGENE3"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    assert annotation.cancer_associated is False
    assert _ext(annotation).disagreement_reasons == ["acgc_reading_finds_cancer_association"]


@pytest.mark.parametrize(
    ("gene", "acgc_reading", "citations", "reasons", "unverified"),
    [
        # external bucket IV (not cancer relevant)
        ("SYNTHGENE3", True, ["90000021"], ["acgc_reading_finds_cancer_association"], False),
        # every emitted citation rejected: still a disagreement, recorded as unverified
        ("SYNTHGENE3", True, [_UNKNOWN_PMID], ["acgc_reading_finds_cancer_association"], True),
        ("SYNTHGENE3", True, [], ["acgc_reading_finds_cancer_association"], True),
        ("SYNTHGENE3", False, [], [], False),
        # external bucket I (cancer relevant)
        ("SYNTHGENE1", True, ["90000001"], [], False),
        ("SYNTHGENE1", True, [_UNKNOWN_PMID], ["no_supplied_pmid_passed_citation_check"], True),
        ("SYNTHGENE1", False, ["90000001"], ["acgc_reading_finds_no_cancer_association"], False),
    ],
)
async def test_disagreement_follows_acgc_reading_and_unverified_is_separate(
    efetch_calls, llm, gene, acgc_reading, citations, reasons, unverified
):
    llm.response = {**_GOOD, "abstracts_support_cancer_association": acgc_reading,
                    "citations": citations}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene=gene, fusions=[], assessment=_assessment(gene), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    ext = _ext(annotation)
    assert annotation.cancer_associated is _assessment(gene).decisions.cancer_relevant  # never overridden
    assert ext.disagreement_reasons == reasons and ext.disagreement is bool(reasons)
    assert ext.acgc_association_unverified is unverified
    codes = {f.code for f in annotation.quality_flags}
    assert ("assessment_disagreement" in codes) is bool(reasons)
    assert ("acgc_association_unverified" in codes) is unverified


async def test_no_fetchable_pmid_skips_llm_and_flags_disagreement(monkeypatch, llm):
    async def empty_efetch(pmids, client, **kwargs):
        return []

    monkeypatch.setattr(literature, "_efetch", empty_efetch)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=_assessment("SYNTHGENE1"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    assert llm.calls == []
    assert annotation.cancer_associated is True and annotation.citations == []
    assert _ext(annotation).disagreement_reasons == ["no_supplied_pmid_could_be_fetched"]
    assert _ext(annotation).rationale_model is None


def test_flagged_background_knowledge_calls_are_never_consumed():
    assessment = _assessment("SYNTHGENE3")
    assert assessment.flagged_calls and assessment.flagged_calls[0].name == "tag:oncogene"
    prompt = assessment_mode.build_assessment_user_prompt("SYNTHGENE3", assessment, [], None, None)
    assert "oncogene" not in prompt.lower()
    assert "flagged" not in json.dumps(assessment_mode.assessment_tool())


# --- orchestrator ---------------------------------------------------------------


async def test_assessed_gene_skips_retrieval_selection_verdict_and_escalation(
    assessment_settings, pipeline_fakes, efetch_calls, llm, monkeypatch
):
    def forbidden(*args, **kwargs):
        raise AssertionError("normal-mode step ran for an assessed gene")

    monkeypatch.setattr(orchestrator, "rank_literature_for_synthesis", forbidden)
    monkeypatch.setattr(orchestrator, "select_papers_for_synthesis", forbidden)
    monkeypatch.setattr(orchestrator, "synthesize_gene_annotation", forbidden)
    monkeypatch.setattr(orchestrator.settings, "synthesis_model_escalation", True)
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s", "citations": ["90000001"]}

    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=FakeStore())

    annotation = _annotation(result, "SYNTHGENE1")
    assert pipeline_fakes["retrieved"] == []
    assert len(llm.calls) == 1  # one rationale call, no escalation
    assert annotation.cancer_associated is True
    assert _ext(annotation).assessment_id == "synthetic:SYNTHGENE1:0001"
    assert "deep_model_escalated" not in {f.code for f in annotation.quality_flags}
    assert result.warnings == []


async def test_gene_without_assessment_runs_normal_pipeline(
    assessment_settings, pipeline_fakes, efetch_calls, llm
):
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s", "citations": ["90000001"]}
    store = FakeStore()
    result = await orchestrator.run_pipeline(["SYNTHGENE1", "OTHERGENE", "SYNTHGENE5"], run_store=store)

    assert sorted(pipeline_fakes["retrieved"]) == ["OTHERGENE", "SYNTHGENE5"]  # GENE5: not fully blinded
    other = _annotation(result, "OTHERGENE")
    assert other.citations == ["90000003"]
    assert "external_assessment" not in other.model_dump()
    assert sorted(store.normal_saved) == ["OTHERGENE", "SYNTHGENE5"]
    assert [gene for gene, _ in store.assessment_saved] == ["SYNTHGENE1"]
    # The assessed gene never consulted the normal-mode cache.
    assert "SYNTHGENE1" not in store.normal_reads


async def test_assessment_cache_key_holds_every_result_input(
    assessment_settings, pipeline_fakes, efetch_calls, llm, monkeypatch
):
    llm.response = {**_GOOD, "citations": ["90000001"]}
    store = FakeStore()

    async def run(value="SYNTHGENE1", **kwargs):
        result = await orchestrator.run_pipeline([value], run_store=store, **kwargs)
        return _annotation(result, "SYNTHGENE1")

    await run()
    assert store.assessment_saved[0][1] == {
        "assessment_id": "synthetic:SYNTHGENE1:0001",
        "rationale_model": orchestrator.settings.assessment_mode_rationale_model,
        "prompt_version": assessment_mode.prompt_identity("full"),
        "tumor_type": "",
        "max_papers": orchestrator.settings.assessment_mode_max_papers,
    }
    reused = await run()
    assert (reused.cache_status, reused.cache_reason) == ("reused", "cached_external_assessment_annotation")
    assert len(llm.calls) == 1

    # Tumor type: different -> miss; same after normalization -> hit.
    luad = await run(FusionInput(fusion="SYNTHGENE1", tumor_type="LUAD"))
    assert luad.cache_status == "refreshed" and len(llm.calls) == 2
    assert "external_assessment_pan_cancer" in {f.code for f in luad.quality_flags}
    again = await run(FusionInput(fusion="SYNTHGENE1", tumor_type="  luad "))
    assert again.cache_status == "reused" and len(llm.calls) == 2

    # Paper cap -> miss.
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_max_papers", 1)
    assert (await run()).cache_status == "refreshed" and len(llm.calls) == 3
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_max_papers", 15)

    # Requested model -> miss, and the Opus call routes as "synthesis".
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_rationale_model", "claude-opus-4-7")
    assert (await run()).cache_status == "refreshed" and len(llm.calls) == 4
    assert (llm.calls[-1]["model"], llm.calls[-1]["model_purpose"]) == ("claude-opus-4-7", "synthesis")

    # force_refresh bypasses the assessment cache too.
    await run(force_refresh=True)
    assert len(llm.calls) == 5

    # Annotation mode -> miss (core has its own prompt version and cap); core then hits.
    core = await run(mode="core")
    assert core.cache_status == "refreshed" and len(llm.calls) == 6
    assert store.assessment_saved[-1][1]["prompt_version"] == assessment_mode.prompt_identity("core")
    assert store.assessment_saved[-1][1]["prompt_version"].startswith(
        assessment_mode.ASSESSMENT_CORE_PROMPT_VERSION + "+"
    )
    assert (await run(mode="core")).cache_status == "reused" and len(llm.calls) == 6

    # Core abstract truncation and token budget are part of the identity -> miss.
    monkeypatch.setattr(orchestrator.settings, "core_synthesis_abstract_chars", 123)
    assert (await run(mode="core")).cache_status == "refreshed" and len(llm.calls) == 7
    monkeypatch.setattr(orchestrator.settings, "core_synthesis_max_tokens", 321)
    assert (await run(mode="core")).cache_status == "refreshed" and len(llm.calls) == 8
    assert (await run(mode="core")).cache_status == "reused" and len(llm.calls) == 8
    # ...and do not touch the full-mode identity.
    assert (await run()).cache_status == "reused" and len(llm.calls) == 8


async def test_assessment_cache_keys_on_the_effective_not_the_requested_model(
    assessment_settings, pipeline_fakes, efetch_calls, llm, monkeypatch
):
    """Bedrock purpose mappings can serve a different model than the one requested."""
    served = {"value": "bedrock-haiku-A"}
    monkeypatch.setattr(llm_client, "resolve_sdk_model", lambda model, purpose="": served["value"])
    llm.response = {**_GOOD, "citations": ["90000001"]}
    store = FakeStore()

    first = _annotation(await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store), "SYNTHGENE1")
    assert store.assessment_saved[0][1]["rationale_model"] == "bedrock-haiku-A"
    assert _ext(first).rationale_model == "bedrock-haiku-A"

    # Requested name changes, served model does not -> same result, reused.
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_rationale_model", "another-alias")
    second = _annotation(await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store), "SYNTHGENE1")
    assert second.cache_status == "reused" and len(llm.calls) == 1

    # Same requested name, mapping now serves another model -> miss.
    served["value"] = "bedrock-haiku-B"
    third = _annotation(await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store), "SYNTHGENE1")
    assert third.cache_status == "refreshed" and len(llm.calls) == 2


def test_cache_key_keeps_assessment_id_case():
    lower = _assessment("SYNTHGENE1")
    upper = lower.model_copy(update={"assessment_id": "SYNTHETIC:SYNTHGENE1:0001"})
    assert (assessment_mode.assessment_cache_key(lower, None)["assessment_id"]
            != assessment_mode.assessment_cache_key(upper, None)["assessment_id"])


async def test_stale_assessment_cache_row_is_recomputed(
    assessment_settings, pipeline_fakes, efetch_calls, llm
):
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s", "citations": ["90000001"]}
    store = FakeStore()
    await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    for row in store.assessment_rows.values():
        row["updated_at"] = datetime.now(timezone.utc) - timedelta(days=10_000)
    await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    assert len(llm.calls) == 2


async def test_failed_assessment_fetch_is_not_cached(
    assessment_settings, pipeline_fakes, llm, monkeypatch
):
    async def failing_efetch(*args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(literature, "_efetch", failing_efetch)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    store = FakeStore()
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    assert _annotation(result, "SYNTHGENE1").error
    assert store.assessment_saved == [] and store.normal_saved == []


# --- rationale failures keep the verdict, are incomplete and uncached ----------


@pytest.mark.parametrize(
    ("response", "status"),
    [
        ({}, "rationale_invalid"),
        ({**_GOOD, "citations": None}, "rationale_invalid"),
        ({**_GOOD, "citations": ["90000001", 90000002]}, "rationale_invalid"),
        ({**_GOOD, "citations": ["90000001"], "abstracts_support_cancer_association": "yes"},
         "rationale_invalid"),
        ({**_GOOD, "citations": ["90000001"], "gene_summary": "   "}, "rationale_invalid"),
        ({**_GOOD, "citations": ["90000001"], "supporting_quotes": "x"}, "rationale_invalid"),
        ({**_GOOD, "citations": ["90000001"], "gene_class": 7}, "rationale_invalid"),
        (RuntimeError("model down"), "rationale_failed"),
    ],
)
async def test_rationale_failure_keeps_verdict_and_is_never_cached(
    assessment_settings, pipeline_fakes, efetch_calls, llm, monkeypatch, response, status
):
    if isinstance(response, Exception):
        async def raising(**kwargs):
            raise response

        monkeypatch.setattr(llm_client, "complete_with_tool", raising)
    else:
        llm.response = response
    store = FakeStore()
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)

    annotation = _annotation(result, "SYNTHGENE1")
    ext = _ext(annotation)
    assert annotation.cancer_associated is True  # external verdict preserved
    assert annotation.error and annotation.cache_status == "bypassed"
    assert annotation.citations == []
    assert ext.rationale_status == status and ext.bucket == "II"
    assert ext.fetched_pmids == ["90000001", "90000002", "90000003"]
    assert "assessment_rationale_incomplete" in {f.code for f in annotation.quality_flags}
    assert store.assessment_saved == [] and store.normal_saved == []
    assert pipeline_fakes["retrieved"] == []  # no silent fallback to a normal-mode verdict


async def test_incomplete_result_is_not_saved_even_if_flagged_cacheable(llm):
    """save_assessment_annotation refuses anything but complete / no_fetchable_pmids."""
    store = FakeStore()
    annotation = GeneAnnotation(gene="SYNTHGENE1", external_assessment={"rationale_status": "rationale_failed"})
    await assessment_mode.save_assessment_annotation(
        store, annotation, _assessment("SYNTHGENE1"), None, datetime.now(timezone.utc)
    )
    assert store.assessment_saved == []


# --- strict PubMed fetch -----------------------------------------------------


def _pubmed(monkeypatch, body: str):
    posts = []

    async def fake_post(url, params, client, timeout):
        posts.append(params)
        return httpx.Response(200, text=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(literature, "_ncbi_post", fake_post)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    return posts


async def test_malformed_pubmed_response_is_a_fetch_failure_not_missing_pmids(
    assessment_settings, pipeline_fakes, llm, monkeypatch
):
    _pubmed(monkeypatch, "<PubmedArticleSet><PubmedArticle><MedlineCitation>")  # truncated XML
    store = FakeStore()
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    annotation = _annotation(result, "SYNTHGENE1")
    assert _ext(annotation).rationale_status == "pmid_fetch_failed"
    assert annotation.error and annotation.cancer_associated is True
    assert store.assessment_saved == [] and llm.calls == []


async def test_wellformed_pubmed_response_without_the_pmids_drops_them(
    assessment_settings, pipeline_fakes, llm, monkeypatch
):
    _pubmed(monkeypatch, "<?xml version='1.0'?><PubmedArticleSet></PubmedArticleSet>")
    store = FakeStore()
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    annotation = _annotation(result, "SYNTHGENE1")
    ext = _ext(annotation)
    assert annotation.error is None
    assert ext.rationale_status == "no_fetchable_pmids"
    assert {d.reason for d in ext.dropped_pmids} == {"not_found_or_no_abstract"}
    assert ext.disagreement_reasons == ["no_supplied_pmid_could_be_fetched"]
    assert [gene for gene, _ in store.assessment_saved] == ["SYNTHGENE1"]  # a real answer: cacheable
    assert llm.calls == []


def _fake_cache(monkeypatch, initial=None):
    """Dict-backed stand-in for cache.cached_call (honours force_refresh)."""
    store = dict(initial or {})

    async def fake_cached_call(key, compute, ttl_seconds=None, force_refresh=False):
        if not force_refresh and key in store:
            return store[key]
        value = await compute()
        store[key] = value
        return value

    monkeypatch.setattr(literature, "cached_call", fake_cached_call)
    return store


_EMPTY_SET = "<?xml version='1.0'?><PubmedArticleSet></PubmedArticleSet>"
_ARTICLE_SET = (
    "<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>90000001</PMID><Article>"
    "<ArticleTitle>t</ArticleTitle><Abstract><AbstractText>a</AbstractText></Abstract>"
    "</Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"
)


@pytest.mark.parametrize(
    "body",
    [
        "<html><body>Service unavailable</body></html>",  # HTTP 200 error page
        "<eFetchResult><ERROR>Empty ID list; Nothing to do</ERROR></eFetchResult>",
        "<PubmedArticleSet><ERROR>backend down</ERROR></PubmedArticleSet>",
    ],
)
async def test_strict_fetch_rejects_wellformed_documents_that_are_not_article_sets(monkeypatch, body):
    store = _fake_cache(monkeypatch)
    _pubmed(monkeypatch, body)
    with pytest.raises(literature.NCBIResponseError):
        await literature._efetch(["90000001"], None, fail_closed=True)
    assert store == {}  # never cached
    # Lenient default path unchanged: still "no articles".
    assert await literature._efetch(["90000001"], None, use_cache=False) == []


async def test_strict_fetch_accepts_a_valid_empty_article_set(monkeypatch):
    store = _fake_cache(monkeypatch)
    _pubmed(monkeypatch, _EMPTY_SET)
    assert await literature._efetch(["90000001"], None, fail_closed=True) == []
    assert store == {"pubmed:efetch:v2:90000001": []}


async def test_wrong_root_pubmed_response_is_a_fetch_failure_not_no_fetchable_pmids(
    assessment_settings, pipeline_fakes, llm, monkeypatch
):
    _fake_cache(monkeypatch)
    _pubmed(monkeypatch, "<html><body>Service unavailable</body></html>")
    store = FakeStore()
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    annotation = _annotation(result, "SYNTHGENE1")
    assert _ext(annotation).rationale_status == "pmid_fetch_failed"
    assert annotation.error and annotation.cancer_associated is True
    assert store.assessment_saved == [] and llm.calls == []


async def test_strict_fetch_does_not_trust_a_cached_empty_chunk(monkeypatch):
    """A lenient caller may have cached [] for a malformed response under the shared key."""
    key = "pubmed:efetch:v2:90000001"
    store = _fake_cache(monkeypatch, {key: []})
    posts = _pubmed(monkeypatch, "<PubmedArticleSet><PubmedArticle>")
    with pytest.raises(literature.NCBIResponseError):
        await literature._efetch(["90000001"], None, fail_closed=True)
    assert len(posts) == 1  # re-verified live
    assert store[key] == []  # the failed recheck wrote nothing
    # The lenient default path is unchanged: cached [] is returned as-is.
    assert await literature._efetch(["90000001"], None) == []
    assert len(posts) == 1


async def test_strict_recheck_of_an_empty_cache_hit_replaces_it_with_the_verified_result(monkeypatch):
    key = "pubmed:efetch:v2:90000001"
    store = _fake_cache(monkeypatch, {key: []})
    posts = _pubmed(monkeypatch, _ARTICLE_SET)
    records = await literature._efetch(["90000001"], None, fail_closed=True)
    assert [r.pmid for r in records] == ["90000001"] and len(posts) == 1
    assert [r["pmid"] for r in store[key]] == ["90000001"]


async def test_strict_fetch_does_not_recheck_a_fresh_empty_response(monkeypatch):
    _fake_cache(monkeypatch)
    posts = _pubmed(monkeypatch, _EMPTY_SET)
    assert await literature._efetch(["90000001"], None, fail_closed=True) == []
    assert len(posts) == 1  # cache miss -> one live call, no second "recheck"


async def test_strict_fetch_uses_the_shared_cache_for_wellformed_hits(monkeypatch):
    cached = [{"pmid": "90000001", "title": "t", "abstract": "a"}]

    async def warm_cache(key, compute, **kwargs):
        assert key == "pubmed:efetch:v2:90000001"  # same key as normal mode
        return cached

    monkeypatch.setattr(literature, "cached_call", warm_cache)
    posts = _pubmed(monkeypatch, "unused")
    records = await literature._efetch(["90000001"], None, fail_closed=True)
    assert [r.pmid for r in records] == ["90000001"] and posts == []


# --- malformed export files --------------------------------------------------


def test_truncated_gzip_is_an_assessment_file_error(tmp_path):
    full = gzip.compress(FIXTURE.read_bytes())
    path = tmp_path / "a.jsonl.gz"
    path.write_bytes(full[: len(full) // 2])
    with pytest.raises(AssessmentFileError, match="EOFError|Could not read"):
        read_assessments(path)


def test_not_gzip_is_an_assessment_file_error(tmp_path):
    path = tmp_path / "a.jsonl.gz"
    path.write_bytes(b"definitely not gzip")
    with pytest.raises(AssessmentFileError):
        read_assessments(path)


def test_non_utf8_jsonl_is_an_assessment_file_error(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_bytes(b"\xff\xfe\x00garbage\n")
    with pytest.raises(AssessmentFileError):
        read_assessments(path)


def _fake_pyarrow(monkeypatch, read_table):
    import sys
    import types

    pyarrow = types.ModuleType("pyarrow")
    parquet = types.ModuleType("pyarrow.parquet")
    parquet.read_table = read_table
    pyarrow.parquet = parquet
    monkeypatch.setitem(sys.modules, "pyarrow", pyarrow)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", parquet)


@pytest.mark.parametrize("error", [KeyError("record_json"), ValueError("ArrowInvalid: bad magic")])
def test_parquet_read_errors_are_assessment_file_errors(monkeypatch, tmp_path, error):
    def read_table(path, columns=None):
        raise error

    _fake_pyarrow(monkeypatch, read_table)
    path = tmp_path / "a.parquet"
    path.write_bytes(b"PAR1")
    with pytest.raises(AssessmentFileError, match="record_json column"):
        read_assessments(path)


def test_parquet_null_record_json_is_an_assessment_file_error(monkeypatch, tmp_path):
    class Table:
        def column(self, name):
            return types_ns(to_pylist=lambda: [None])

    import types as _types

    def types_ns(**kw):
        return _types.SimpleNamespace(**kw)

    _fake_pyarrow(monkeypatch, lambda path, columns=None: Table())
    path = tmp_path / "a.parquet"
    path.write_bytes(b"PAR1")
    with pytest.raises(AssessmentFileError, match="row 1"):
        read_assessments(path)


async def test_corrupt_file_falls_back_to_normal_pipeline(assessment_settings, pipeline_fakes, monkeypatch, tmp_path):
    full = gzip.compress(FIXTURE.read_bytes())
    path = tmp_path / "a.jsonl.gz"
    path.write_bytes(full[:20])
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_file", str(path))
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=FakeStore())
    assert pipeline_fakes["retrieved"] == ["SYNTHGENE1"]
    assert any("normal pipeline" in w for w in result.warnings)


# --- core mode, gene ambiguity, inline PMIDs -----------------------------------


async def test_core_mode_request_uses_the_assessment_with_the_core_prompt_and_shape(
    assessment_settings, pipeline_fakes, efetch_calls, llm, monkeypatch
):
    monkeypatch.setattr(orchestrator.settings, "core_synthesis_max_papers", 2)
    monkeypatch.setattr(orchestrator.settings, "core_synthesis_abstract_chars", 20)
    llm.response = {**_GOOD, "citations": ["90000001"], "gene_summary": "Core (PMID 90000001)."}
    store = FakeStore()
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store, mode="core")
    annotation = _annotation(result, "SYNTHGENE1")

    # The external verdict, not the normal pipeline.
    assert pipeline_fakes["retrieved"] == [] and pipeline_fakes["synthesized"] == []
    assert annotation.cancer_associated is True and annotation.citations == ["90000001"]
    ext = _ext(annotation)
    assert ext.annotation_mode == "core" and ext.rationale_status == "complete"
    assert ext.rationale_prompt_version == assessment_mode.ASSESSMENT_CORE_PROMPT_VERSION
    # Core prompt, tool, token budget, paper cap and abstract truncation.
    call = llm.calls[0]
    assert call["system"] == assessment_mode.ASSESSMENT_CORE_SYSTEM_PROMPT
    assert call["max_tokens"] == orchestrator.settings.core_synthesis_max_tokens
    properties = call["tool"]["input_schema"]["properties"]
    assert "abstracts_support_cancer_association" in properties and "cancer_associated" not in properties
    assert not {"supporting_quotes", "signaling_pathways", "gene_class"} & set(properties)
    assert len(ext.fetched_pmids) == 2
    abstract = _record("90000001").abstract
    assert f"Abstract: {abstract[:20]}\n" in call["user"] + "\n" and abstract not in call["user"]
    # Core output shape: no evidence cards.
    assert annotation.evidence_cards == []
    assert store.assessment_saved[0][1]["max_papers"] == 2


_FULL_ONLY = {
    "supporting_quotes": [{"pmid": "90000001", "quote": "SYNTHGENE alteration observed"}],
    "signaling_pathways": "Synthetic pathway",
    "gene_class": "Synthetic kinase",
    "cancer_type_prevalence": "Synthetic prevalence",
}


@pytest.mark.parametrize("mode", ["core", "full"])
async def test_output_fields_outside_the_mode_tool_are_dropped(efetch_calls, llm, mode):
    """Core: full-mode fields are dropped (recorded), not invalid. Full: they are kept."""
    llm.response = {**_GOOD, "citations": ["90000001"], **_FULL_ONLY, "made_up_field": "x"}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=_assessment("SYNTHGENE1"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None, mode=mode,
    )
    ext = _ext(annotation)
    assert ext.rationale_status == "complete" and annotation.citations == ["90000001"]
    if mode == "core":
        assert ext.dropped_output_fields == sorted([*_FULL_ONLY, "made_up_field"])
        assert annotation.supporting_quotes == [] and annotation.evidence_cards == []
        assert annotation.signaling_pathways is None and annotation.gene_class is None
        assert annotation.cancer_type_prevalence is None
    else:
        assert ext.dropped_output_fields == ["made_up_field"]
        assert [q.pmid for q in annotation.supporting_quotes] == ["90000001"]
        assert annotation.signaling_pathways == "Synthetic pathway"
        assert annotation.gene_class == "Synthetic kinase"


async def test_full_mode_request_uses_the_full_prompt_and_shape(
    assessment_settings, pipeline_fakes, efetch_calls, llm
):
    llm.response = {**_GOOD, "citations": ["90000001"]}
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=FakeStore(), mode="full")
    annotation = _annotation(result, "SYNTHGENE1")
    call = llm.calls[0]
    assert call["system"] == assessment_mode.ASSESSMENT_SYSTEM_PROMPT and call["max_tokens"] == 2048
    assert "supporting_quotes" in call["tool"]["input_schema"]["properties"]
    assert _ext(annotation).annotation_mode == "full"
    assert annotation.evidence_cards  # full shape


async def test_fetched_pmid_rejected_for_gene_ambiguity_is_not_cited(monkeypatch, llm):
    """The full checker still runs on fetched external PMIDs (guards a pinned bypass)."""
    ambiguous = _record(
        "90000012",
        title="Long noncoding RNA SYNTHGENE2 sponges a microRNA in lung cancer",
        abstract="lncRNA SYNTHGENE2 promotes proliferation of lung cancer cells.",
    )

    async def fake_efetch(pmids, client, **kwargs):
        return [ambiguous if p == "90000012" else _record(p) for p in pmids if p != _UNKNOWN_PMID]

    monkeypatch.setattr(literature, "_efetch", fake_efetch)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    llm.response = {**_GOOD, "citations": ["90000011", "90000012"],
                    "gene_summary": "Target (PMID 90000011) and lncRNA biology (PMID 90000012)."}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE2", fusions=[], assessment=_assessment("SYNTHGENE2"), in_oncokb=False,
        cancer_type_prevalence=None,
        gene_identity="HGNC ID: HGNC:999002; Locus type: gene with protein product",
    )
    assert "90000012" in _ext(annotation).fetched_pmids
    assert annotation.citations == ["90000011"]
    assert "90000012" not in annotation.gene_summary
    assert _ext(annotation).removed_inline_pmids == ["90000012"]


@pytest.mark.parametrize(
    ("text", "expected", "removed"),
    [
        # labelled mentions, every common separator
        ("A (PMID 1111111).", "A.", ["1111111"]),
        ("A (PMID:1111111).", "A.", ["1111111"]),
        ("A (PMID: 1111111).", "A.", ["1111111"]),
        ("A (PMID #90009999).", "A.", ["90009999"]),
        ("A (PMID#90009999).", "A.", ["90009999"]),
        ("A (pmid=1111111).", "A.", ["1111111"]),
        ("A (PMID-1111111).", "A.", ["1111111"]),
        ("A (PMID no. 1111111).", "A.", ["1111111"]),
        ("A [PMID 1111111].", "A.", ["1111111"]),
        ("A [PMID 1111111, PMID 2222222].", "A [PMID 2222222].", ["1111111"]),
        ("A (PMIDs 1111111, 2222222 and 3333333).", "A (PMID 2222222).", ["1111111", "3333333"]),
        ("A (PMIDs 1111111 & 3333333).", "A.", ["1111111", "3333333"]),
        ("A (PMID 1111111; PMID 2222222).", "A (PMID 2222222).", ["1111111"]),
        ("A (PMID 1111111/3333333).", "A.", ["1111111", "3333333"]),
        # PubMed links, current and old form; a markdown link keeps its text
        ("See https://pubmed.ncbi.nlm.nih.gov/1111111/ here.", "See here.", ["1111111"]),
        ("See pubmed.ncbi.nlm.nih.gov/1111111 here.", "See here.", ["1111111"]),
        ("See http://www.ncbi.nlm.nih.gov/pubmed/1111111 here.", "See here.", ["1111111"]),
        ("See https://ncbi.nlm.nih.gov/pubmed/1111111/ here.", "See here.", ["1111111"]),
        ("See [the trial](https://pubmed.ncbi.nlm.nih.gov/1111111/).", "See the trial.", ["1111111"]),
        # verified citations are left exactly as written
        ("A (PMID: 2222222).", "A (PMID: 2222222).", []),
        ("A https://pubmed.ncbi.nlm.nih.gov/2222222/ x", "A https://pubmed.ncbi.nlm.nih.gov/2222222/ x", []),
        # bare numbers are never removed, even with a rejected PMID's digits
        ("Cohort of 1111111 patients", "Cohort of 1111111 patients", []),
        ("Cohort of 90009999 patients (PMID 2222222).", "Cohort of 90009999 patients (PMID 2222222).", []),
        ("Hazard ratio 0.1111111", "Hazard ratio 0.1111111", []),
        ("PMC1111111 is a PMCID, not a PMID.", "PMC1111111 is a PMCID, not a PMID.", []),
        # free prose: only a number with its own label counts (review round 3 regressions)
        ("Seen in PMID 1111111 and 30 patients.", "Seen in and 30 patients.", ["1111111"]),
        ("Data from PMID 1234567 and 1000000 records.", "Data from and 1000000 records.", ["1234567"]),
        ("In 2019, PMID 1111111 showed it.", "In 2019, showed it.", ["1111111"]),
        ("Shown by PMID 1111111 in 30 patients in 2019.", "Shown by in 30 patients in 2019.", ["1111111"]),
        # a free-prose PLURAL list is never edited (review round 5): its end is ambiguous;
        # citation_format_violations() decides whether to retry the model instead
        ("Across PMIDs 2222222 and 4444444, 30 patients responded.",
         "Across PMIDs 2222222 and 4444444, 30 patients responded.", []),
        ("PMIDs 1111111, 3333333 and 2222222 agree.", "PMIDs 1111111, 3333333 and 2222222 agree.", []),
        ("PMIDs 1111111, 3333333, and 2222222 agree.", "PMIDs 1111111, 3333333, and 2222222 agree.", []),
        ("PMIDs 1111111, 3333333, or 2222222 agree.", "PMIDs 1111111, 3333333, or 2222222 agree.", []),
        ("PMIDs 2222222 and 12345 in 30 patients.", "PMIDs 2222222 and 12345 in 30 patients.", []),
        ("PMIDs 2222222 & 4444444; PMID 1111111.", "PMIDs 2222222 & 4444444; PMID 1111111.", []),
        ("PMIDs 2222222 and 4444444 agree; PMID 1111111 does not.",
         "PMIDs 2222222 and 4444444 agree; does not.", ["1111111"]),
        ("Data from PMID 2222222 and 1000000 records.", "Data from PMID 2222222 and 1000000 records.", []),
        # a citation group: every number is a PMID, whatever its length
        ("Evidence (PMIDs 1234567, 12345).", "Evidence.", ["1234567", "12345"]),
        ("Evidence (PMIDs 2222222, 12345, and 12346).", "Evidence (PMID 2222222).", ["12345", "12346"]),
        ("Evidence (PMIDs 1234567, 12345, and 12346).", "Evidence.", ["1234567", "12345", "12346"]),
        # the prompt's format: a rebuilt group keeps the [PMID:n] style
        ("See [PMID:1111111, PMID:2222222].", "See [PMID:2222222].", ["1111111"]),
        ("See [PMID:1111111].", "See.", ["1111111"]),
        ("See [PMID:2222222, PMID:4444444].", "See [PMID:2222222].", ["4444444"]),
        ("Evidence (PMID 2222222; 12345, 7).", "Evidence (PMID 2222222).", ["12345", "7"]),
        ("Evidence [PMIDs 1111111, 2222222 or 30].", "Evidence [PMID 2222222].", ["1111111", "30"]),
        # not a group (other text inside): only labelled numbers count
        ("A (PMID 1111111, n = 30 patients).", "A (n = 30 patients).", ["1111111"]),
    ],
)
def test_scrub_inline_pmids(text, expected, removed):
    out, gone = assessment_mode.scrub_inline_pmids(text, {"2222222"})
    assert (out, gone) == (expected, removed)


@pytest.mark.parametrize(
    ("text", "problem"),
    [("", "empty"), ("  ", "empty"), (".", "no prose left"), ("(PMID 2222222).", "no prose left"),
     ("12; 3.", "no prose left"), ("Synthetic gene.", None)],
)
def test_prose_problem(text, problem):
    assert assessment_mode.prose_problem(text) == problem


@pytest.mark.parametrize("field", ["cancer_association_rationale", "gene_summary"])
async def test_required_prose_that_was_only_unverified_citations_is_a_rationale_failure(
    efetch_calls, llm, field
):
    llm.response = {**_GOOD, "citations": ["90000001"], field: f"(PMID {_UNKNOWN_PMID})."}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=_assessment("SYNTHGENE1"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    ext = _ext(annotation)
    assert ext.rationale_status == "rationale_invalid"
    assert ext.removed_inline_pmids == [_UNKNOWN_PMID]
    assert annotation.cancer_associated is True and annotation.error  # verdict kept, not cached
    assert annotation.cache_status == "bypassed"
    assert "assessment_rationale_incomplete" in {f.code for f in annotation.quality_flags}


async def test_optional_prose_that_was_only_unverified_citations_is_dropped(efetch_calls, llm):
    llm.response = {**_GOOD, "citations": ["90000001"], "signaling_pathways": f"PMID {_UNKNOWN_PMID}"}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=_assessment("SYNTHGENE1"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    assert _ext(annotation).rationale_status == "complete"
    assert annotation.signaling_pathways is None


# --- MySQL store (runs in CI; skips without a disposable test database) --------


@pytest.fixture
async def mysql_store(monkeypatch):
    from src.pipeline.run_store import RunStore

    monkeypatch.setattr(orchestrator.settings, "assessment_mode_enabled", True)
    try:
        store = await RunStore.create()
    except Exception as exc:
        pytest.skip(f"MySQL not reachable: {exc}")
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("DELETE FROM assessment_gene_annotations")
    yield store
    await store.close()


async def test_mysql_assessment_cache_round_trip_is_isolated_from_gene_cache(mysql_store):
    annotation = GeneAnnotation(gene="SYNTHGENE1", cancer_associated=True, citations=["90000001"])
    updated_at = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
    key = {"assessment_id": "synthetic:SYNTHGENE1:0001", "rationale_model": "m",
           "prompt_version": assessment_mode.prompt_identity("full"), "tumor_type": "luad",
           "max_papers": 15}
    await mysql_store.save_assessment_annotation(annotation, updated_at, **key)

    stored = await mysql_store.get_assessment_annotation("SYNTHGENE1", **key)
    assert stored["annotation"]["citations"] == ["90000001"]
    assert stored["updated_at"] == updated_at
    assert (await mysql_store.get_assessment_annotation("SYNTHGENE1", **{**key, "tumor_type": " LUAD "}))
    for field, other in [("rationale_model", "x"), ("tumor_type", "brca"), ("max_papers", 3),
                         ("prompt_version", "v0"),
                         ("assessment_id", "SYNTHETIC:SYNTHGENE1:0001")]:  # case-distinct ID
        assert await mysql_store.get_assessment_annotation("SYNTHGENE1", **{**key, field: other}) is None
    # Case-distinct IDs are separate rows, not an upsert of one.
    await mysql_store.save_assessment_annotation(
        GeneAnnotation(gene="SYNTHGENE1", citations=["90000002"]), updated_at,
        **{**key, "assessment_id": "SYNTHETIC:SYNTHGENE1:0001"},
    )
    stored = await mysql_store.get_assessment_annotation("SYNTHGENE1", **key)
    assert stored["annotation"]["citations"] == ["90000001"]
    assert await mysql_store.get_gene_annotation("SYNTHGENE1") is None


@pytest.mark.parametrize("mode", ["full", "core"])
def test_prompt_and_tool_require_the_bracketed_pmid_citation_format(mode):
    assert assessment_mode.INLINE_CITATION_RULE in assessment_mode.system_prompt(mode)
    summary = assessment_mode.assessment_tool(mode)["input_schema"]["properties"]["gene_summary"]
    assert "[PMID:n]" in summary["description"] and "(PMID XXXXXXXX)" not in summary["description"]


async def test_prompt_fingerprint_is_in_provenance_and_tracks_the_config(efetch_calls, llm, monkeypatch):
    llm.response = {**_GOOD, "citations": ["90000001"]}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=_assessment("SYNTHGENE1"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None, mode="core",
    )
    ext = _ext(annotation)
    fingerprint = assessment_mode.prompt_fingerprint("core")
    assert ext.rationale_prompt_fingerprint == fingerprint and len(fingerprint) == 12
    assert assessment_mode.prompt_identity("core") == f"{ext.rationale_prompt_version}+{fingerprint}"
    monkeypatch.setattr(assessment_mode.settings, "core_synthesis_abstract_chars", 7)
    assert assessment_mode.prompt_fingerprint("core") != fingerprint


# --- free-prose PMIDs lists: never edited; known-unverified ones trigger a retry ---


@pytest.mark.parametrize(
    ("text", "violations"),
    [
        ("Across PMIDs 2222222 and 4444444, 30 patients responded.", []),  # verified + unknown
        ("Across PMIDs 2222222 and 1111111, 30 patients responded.", ["1111111"]),
        ("PMIDs 1111111, 3333333, and 2222222 agree.", ["1111111", "3333333"]),  # Oxford comma
        ("PMIDs 2222222 & 4444444; PMID 1111111.", ["1111111"]),
        ("Evidence (PMIDs 2222222, 12345).", []),  # a bracketed group is scrubbed, not a violation
        ("PMID 1111111 and 3333333 patients.", []),  # singular: scrubbed, not a list
    ],
)
def test_citation_format_violations(text, violations):
    known_unverified = {"1111111", "3333333", "12345"}
    scrubbed, _ = assessment_mode.scrub_inline_pmids(text, {"2222222"})
    assert assessment_mode.citation_format_violations(scrubbed, {"2222222"}, known_unverified) == violations


_ACROSS = "Across PMIDs 90000011 and 90000012, 30 patients responded."


async def _annotate_synthgene2(**kwargs):
    return await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE2", fusions=[], assessment=_assessment("SYNTHGENE2"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None, **kwargs,
    )


async def test_free_prose_pmids_list_of_verified_ids_is_left_byte_identical(efetch_calls, llm):
    llm.response = {**_GOOD, "citations": ["90000011", "90000012"], "cancer_association_rationale": _ACROSS}
    annotation = await _annotate_synthgene2()
    assert annotation.cancer_association_rationale == _ACROSS
    ext = _ext(annotation)
    assert (ext.rationale_status, ext.rationale_attempts, ext.removed_inline_pmids) == ("complete", 1, [])
    assert len(llm.calls) == 1


async def test_free_prose_pmids_list_with_only_unknown_numbers_is_not_retried(efetch_calls, llm):
    text = "Across PMIDs 90000011 and 55555555, 30 patients responded."  # 55555555: never supplied or cited
    llm.response = {**_GOOD, "citations": ["90000011"], "cancer_association_rationale": text}
    annotation = await _annotate_synthgene2()
    assert annotation.cancer_association_rationale == text and len(llm.calls) == 1


@pytest.mark.parametrize(
    "text",
    [
        f"Across PMIDs 90000011 and {_UNKNOWN_PMID}, 30 patients responded.",  # supplied, dropped
        f"PMIDs 90000011, {_UNKNOWN_PMID}, and 90000012 agree.",  # Oxford comma, unbracketed
    ],
)
async def test_free_prose_list_with_unverified_pmid_retries_once_then_is_incomplete(
    efetch_calls, llm, text
):
    llm.response = {**_GOOD, "citations": ["90000011", "90000012"], "cancer_association_rationale": text}
    store = FakeStore()
    annotation = await _annotate_synthgene2()
    ext = _ext(annotation)
    assert ext.rationale_status == "citation_format_violation" and ext.rationale_attempts == 2
    assert len(llm.calls) == 2
    assert "### Correction" not in llm.calls[0]["user"]
    assert "### Correction" in llm.calls[1]["user"] and _UNKNOWN_PMID in llm.calls[1]["user"]
    assert "[PMID:n]" in llm.calls[1]["user"]
    # verdict + provenance kept, explicitly incomplete, never cached
    assert annotation.cancer_associated is True and annotation.error
    assert annotation.cache_status == "bypassed"
    assert "assessment_rationale_incomplete" in {f.code for f in annotation.quality_flags}
    await assessment_mode.save_assessment_annotation(store, annotation, _assessment("SYNTHGENE2"), None,
                                                     datetime.now(timezone.utc))
    assert store.assessment_saved == []


async def test_bracketed_oxford_comma_list_is_scrubbed_without_a_retry(efetch_calls, llm):
    text = f"Shown before (PMIDs 90000011, {_UNKNOWN_PMID}, and 90000012)."
    llm.response = {**_GOOD, "citations": ["90000011", "90000012"], "cancer_association_rationale": text}
    annotation = await _annotate_synthgene2()
    assert annotation.cancer_association_rationale == "Shown before (PMIDs 90000011, 90000012)."
    assert _ext(annotation).removed_inline_pmids == [_UNKNOWN_PMID] and len(llm.calls) == 1


async def test_citation_format_retry_that_succeeds_is_complete(efetch_calls, llm):
    llm.responses = [
        {**_GOOD, "citations": ["90000011", _UNKNOWN_PMID],
         "cancer_association_rationale": f"Across PMIDs 90000011 and {_UNKNOWN_PMID}, it recurs."},
    ]
    llm.response = {**_GOOD, "citations": ["90000011"],
                    "cancer_association_rationale": "It recurs [PMID:90000011]."}
    annotation = await _annotate_synthgene2()
    ext = _ext(annotation)
    assert (ext.rationale_status, ext.rationale_attempts) == ("complete", 2)
    assert annotation.cancer_association_rationale == "It recurs [PMID:90000011]."
    assert annotation.error is None and annotation.citations == ["90000011"]
    assert len(llm.calls) == 2


# --- the retry remembers PMIDs earlier attempts had rejected (review round 6) ---

_INVENTED = "77777777"  # never supplied, so never fetched: the checker rejects it


async def test_retry_that_only_drops_a_rejected_pmid_from_citations_is_still_a_violation(efetch_calls, llm):
    prose = f"Across PMIDs 90000011 and {_INVENTED}, 30 patients responded."
    llm.responses = [
        {**_GOOD, "citations": ["90000011", _INVENTED], "cancer_association_rationale": prose},
    ]
    # The retry stops citing it in structured citations but keeps it in the prose list.
    llm.response = {**_GOOD, "citations": ["90000011"], "cancer_association_rationale": prose}
    store = FakeStore()
    annotation = await _annotate_synthgene2()
    ext = _ext(annotation)
    assert (ext.rationale_status, ext.rationale_attempts) == ("citation_format_violation", 2)
    assert _INVENTED in annotation.error or _INVENTED in annotation.cancer_association_rationale
    assert annotation.cache_status == "bypassed" and annotation.error
    await assessment_mode.save_assessment_annotation(
        store, annotation, _assessment("SYNTHGENE2"), None, datetime.now(timezone.utc)
    )
    assert store.assessment_saved == []  # no cache write


async def test_final_attempt_scrubs_groups_and_singular_mentions_of_earlier_rejections(efetch_calls, llm):
    llm.responses = [
        {**_GOOD, "citations": ["90000011", _INVENTED],
         "cancer_association_rationale": f"Across PMIDs 90000011 and {_INVENTED}, it recurs."},
    ]
    llm.response = {**_GOOD, "citations": ["90000011"],
                    "cancer_association_rationale": f"It recurs [PMID:90000011, PMID:{_INVENTED}] "
                                                    f"and again (see PMID {_INVENTED})."}
    annotation = await _annotate_synthgene2()
    ext = _ext(annotation)
    assert (ext.rationale_status, ext.rationale_attempts) == ("complete", 2)
    assert annotation.cancer_association_rationale == "It recurs [PMID:90000011] and again (see)."
    assert ext.removed_inline_pmids == [_INVENTED] and _INVENTED not in annotation.citations


async def test_pmid_rejected_earlier_but_verified_by_the_current_attempt_is_allowed(
    efetch_calls, llm, monkeypatch
):
    """Accumulated rejections never override what the current checker run verifies."""
    real_check = assessment_mode._postprocess_synthesis_output
    runs = []

    def flaky_check(**kwargs):
        runs.append(1)
        out = real_check(**kwargs)
        if len(runs) == 1:  # the first run rejects 90000012
            out["citations"] = [c for c in out["citations"] if c != "90000012"]
        return out

    monkeypatch.setattr(assessment_mode, "_postprocess_synthesis_output", flaky_check)
    prose = "Across PMIDs 90000011 and 90000012, 30 patients responded."
    llm.response = {**_GOOD, "citations": ["90000011", "90000012"], "cancer_association_rationale": prose}
    annotation = await _annotate_synthgene2()
    ext = _ext(annotation)
    assert (ext.rationale_status, ext.rationale_attempts) == ("complete", 2)
    assert annotation.citations == ["90000011", "90000012"]
    assert annotation.cancer_association_rationale == prose


async def test_failed_second_call_still_counts_both_calls_llm_time(efetch_calls, monkeypatch):
    import asyncio

    calls = []

    async def first_violates_then_raises(**kwargs):
        calls.append(kwargs)
        await asyncio.sleep(0.03)
        if len(calls) == 1:
            return {**_GOOD, "citations": ["90000011", _INVENTED],
                    "cancer_association_rationale": f"Across PMIDs 90000011 and {_INVENTED}, it recurs."}
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(llm_client, "complete_with_tool", first_violates_then_raises)
    monkeypatch.setattr(llm_client.settings, "anthropic_sdk_provider", "anthropic")
    annotation = await _annotate_synthgene2()
    ext = _ext(annotation)
    assert (ext.rationale_status, ext.rationale_attempts) == ("rationale_failed", 2)
    assert annotation.timings_ms["assessment_rationale"] >= 55  # both ~30 ms calls, incl. the failed one


# --- what the UI shows: the exact class and the papers ------------------------


def _with_subtypes(assessment: GeneAssessment, *subtypes: str) -> GeneAssessment:
    bucket = assessment.decisions.bucket.model_copy(update={"subtypes": list(subtypes)})
    return assessment.model_copy(
        update={"decisions": assessment.decisions.model_copy(update={"bucket": bucket})}
    )


async def _reused(assessment, llm, **kwargs) -> GeneAnnotation:
    llm.response = {**_GOOD, "citations": ["90000001"]}
    return await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE1", fusions=[], assessment=assessment, in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None, **kwargs,
    )


@pytest.mark.parametrize(
    ("subtypes", "expected"),
    [(("Ib",), "Ib"), ((), None), (("Ib", "IIa"), None), (("prognostic_marker",), None)],
)
async def test_headline_class_is_the_exact_class_or_null(efetch_calls, llm, subtypes, expected):
    annotation = await _reused(_with_subtypes(_assessment("SYNTHGENE1"), *subtypes), llm)
    assert _ext(annotation).headline_class == expected  # never derived from the bucket


async def test_papers_are_the_fetched_pmids_with_titles(efetch_calls, llm):
    ext = _ext(await _reused(_assessment("SYNTHGENE1"), llm))
    assert [p.pmid for p in ext.papers] == ext.fetched_pmids != []
    assert ext.papers[0].title == f"Synthetic study {ext.papers[0].pmid} of SYNTHGENE tumors"


@pytest.mark.parametrize("stored", ["missing", None, "IIa"])
async def test_cached_row_without_the_class_is_filled_in(efetch_calls, llm, stored):
    assessment = _with_subtypes(_assessment("SYNTHGENE1"), "Ib")
    row = (await _reused(assessment, llm)).model_dump()
    if stored == "missing":  # a row written before both fields existed
        del row["external_assessment"]["headline_class"], row["external_assessment"]["papers"]
    else:
        row["external_assessment"]["headline_class"] = stored

    class Store:
        async def get_assessment_annotation(self, gene, **key):
            return {"annotation": row, "updated_at": datetime.now(timezone.utc)}

    async def no_retracted(_annotation):
        return set()

    annotation = await assessment_mode.reuse_cached_assessment_annotation(
        gene="SYNTHGENE1", fusions=[], assessment=assessment, tumor_type=None,
        now=datetime.now(timezone.utc), run_store=Store(), find_retracted=no_retracted,
    )
    assert annotation.cache_status == "reused"
    assert _ext(annotation).headline_class == (stored if stored == "IIa" else "Ib")
    assert row["external_assessment"].get("headline_class") == (None if stored == "missing" else stored)
