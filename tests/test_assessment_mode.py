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

from src.models.gene_assessment import GeneAssessment
from src.models.schema import GeneAnnotation, LiteratureRecord, ResolvedGene
from src.pipeline import assessment_mode, assessments, literature, orchestrator, synthesis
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

    async def fake_efetch(pmids, client, *, filter_retracted=True, use_cache=True):
        calls.append({"pmids": list(pmids), "filter_retracted": filter_retracted,
                      "use_cache": use_cache})
        return [known[p] for p in pmids if p in known]

    monkeypatch.setattr(literature, "_efetch", fake_efetch)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    return calls


@pytest.fixture
def llm(monkeypatch):
    """Fake rationale LLM; tests set .response and read .calls."""

    class FakeLLM:
        response: dict = {}
        calls: list = []

    fake = FakeLLM()
    fake.calls = []

    async def fake_complete_with_tool(**kwargs):
        fake.calls.append(kwargs)
        return dict(fake.response)

    monkeypatch.setattr(assessment_mode, "complete_with_tool", fake_complete_with_tool)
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
        "cancer_association_rationale": "Clinical evidence in lung cancer.",
        "gene_summary": "SYNTHGENE2 ... (PMID 90000011) (PMID 90000012).",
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
    assert efetch_calls[0]["use_cache"] is True
    # External PMIDs that were fetched pass the checker; the unknown one is
    # dropped even though the assessment lists it (no trusted bypass).
    assert annotation.citations == ["90000011", "90000012"]
    assert _UNKNOWN_PMID not in annotation.retrieved_pmids
    assert all(q.pmid != _UNKNOWN_PMID for q in annotation.supporting_quotes)
    ext = annotation.external_assessment
    assert ext.fetched_pmids == ["90000011", "90000012"]
    assert [(d.pmid, d.reason) for d in ext.dropped_pmids] == [(_UNKNOWN_PMID, "not_found_or_no_abstract")]
    assert "assessment_pmids_dropped" in {f.code for f in annotation.quality_flags}
    # The rationale model only saw fetched records.
    assert _UNKNOWN_PMID not in llm.calls[0]["user"].split("Supplied abstracts")[1]
    assert llm.calls[0]["model"] == assessment_mode.rationale_model()
    assert ext.disagreement is False


async def test_retracted_external_pmid_is_dropped(monkeypatch, llm):
    retracted = _record("90000001", publication_types=["Retracted Publication"])

    async def fake_efetch(pmids, client, *, filter_retracted=True, use_cache=True):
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
    assert ("90000001", "retracted") in {(d.pmid, d.reason) for d in annotation.external_assessment.dropped_pmids}


async def test_paper_cap_keeps_strongest_decision_pmids(efetch_calls, llm, monkeypatch):
    monkeypatch.setattr(assessment_mode.settings, "assessment_mode_max_papers", 1)
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s", "citations": ["90000011"]}
    annotation = await assessment_mode.annotate_gene_from_assessment(
        gene="SYNTHGENE2", fusions=[], assessment=_assessment("SYNTHGENE2"), in_oncokb=False,
        cancer_type_prevalence=None, gene_identity=None,
    )
    ext = annotation.external_assessment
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
    assert annotation.error and annotation.cache_status == "bypassed"
    assert annotation.cancer_associated is None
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
    ext = annotation.external_assessment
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
    ext = annotation.external_assessment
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
    assert annotation.external_assessment.disagreement_reasons == ["acgc_reading_finds_cancer_association"]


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
    assert annotation.external_assessment.disagreement_reasons == ["no_supplied_pmid_could_be_fetched"]
    assert annotation.external_assessment.rationale_model is None


def test_flagged_background_knowledge_calls_are_never_consumed():
    assessment = _assessment("SYNTHGENE3")
    assert assessment.flagged_calls and assessment.flagged_calls[0].name == "tag:oncogene"
    prompt = assessment_mode.build_assessment_user_prompt("SYNTHGENE3", assessment, [], None, None)
    assert "oncogene" not in prompt.lower()
    assert "flagged" not in json.dumps(assessment_mode.ASSESSMENT_TOOL)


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
    assert annotation.external_assessment.assessment_id == "synthetic:SYNTHGENE1:0001"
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


async def test_assessment_cache_is_keyed_by_assessment_model_and_prompt(
    assessment_settings, pipeline_fakes, efetch_calls, llm, monkeypatch
):
    llm.response = {"abstracts_support_cancer_association": True, "insufficient_evidence": False,
                    "cancer_association_rationale": "r", "gene_summary": "s", "citations": ["90000001"]}
    store = FakeStore()
    await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    assert store.assessment_saved[0][1] == {
        "assessment_id": "synthetic:SYNTHGENE1:0001",
        "rationale_model": orchestrator.settings.assessment_mode_rationale_model,
        "prompt_version": assessment_mode.ASSESSMENT_PROMPT_VERSION,
    }

    second = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    reused = _annotation(second, "SYNTHGENE1")
    assert reused.cache_status == "reused"
    assert reused.cache_reason == "cached_external_assessment_annotation"
    assert len(llm.calls) == 1

    # A different rationale model is a different cache entry.
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_rationale_model", "claude-opus-4-7")
    third = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    assert _annotation(third, "SYNTHGENE1").cache_status == "refreshed"
    assert len(llm.calls) == 2
    assert llm.calls[1]["model"] == "claude-opus-4-7"
    assert llm.calls[1]["model_purpose"] == "synthesis"

    # force_refresh bypasses the assessment cache too.
    await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store, force_refresh=True)
    assert len(llm.calls) == 3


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
           "prompt_version": assessment_mode.ASSESSMENT_PROMPT_VERSION}
    await mysql_store.save_assessment_annotation(annotation, updated_at, **key)

    stored = await mysql_store.get_assessment_annotation("SYNTHGENE1", **key)
    assert stored["annotation"]["citations"] == ["90000001"]
    assert stored["updated_at"] == updated_at
    assert await mysql_store.get_assessment_annotation("SYNTHGENE1", **{**key, "rationale_model": "x"}) is None
    assert await mysql_store.get_gene_annotation("SYNTHGENE1") is None
