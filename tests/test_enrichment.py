import pytest

from src.models.schema import GeneAnnotation, LiteratureRecord, QualityFlag
from src.pipeline import enrichment
from src.pipeline.oncotagger_policy import EVIDENCE_FLAG_CODE, evidence_detail, evidence_outcome


async def test_enrich_gene_annotation_runs_full_synthesis_and_preserves_cache(monkeypatch):
    original = GeneAnnotation(
        gene="TP53",
        fusions=["TP53::BRAF"],
        in_oncokb=None,
        cancer_associated=True,
        cancer_association_rationale="Core rationale.",
        gene_summary="Core summary.",
        citations=["1"],
        cache_status="reused",
        cache_reason="fresh_final_annotation",
        cached_at="2026-08-03T00:00:00+00:00",
    )
    records = [
        LiteratureRecord(pmid="1", title="Paper 1", abstract="TP53 cancer"),
        LiteratureRecord(pmid="2", title="Paper 2", abstract="TP53 pathway"),
    ]

    async def fake_retrieve_literature(gene, fusions, **kwargs):
        assert gene == "TP53"
        assert fusions == ["TP53::BRAF"]
        return records, 1

    async def fake_check_oncokb_membership(gene):
        assert gene == "TP53"
        return True

    def fake_prevalence(gene):
        assert gene == "TP53"
        return "- Lung adenocarcinoma (mutation)"

    async def fake_select(gene, selected_records, max_papers, **kwargs):
        assert gene == "TP53"
        return selected_records[:1]

    async def fake_synthesize_gene_annotation(**kwargs):
        assert kwargs["mode"] == "full"
        return {
            "cancer_associated": True,
            "insufficient_evidence": False,
            "cancer_association_rationale": "Expanded rationale.",
            "cancer_type_prevalence": "- Lung adenocarcinoma (mutation)",
            "gene_class": "Tumor suppressor",
            "signaling_pathways": "p53 pathway",
            "gene_summary": "Expanded TP53 summary (PMID 1).",
            "citations": ["1"],
            "supporting_quotes": [{"pmid": "1", "quote": "TP53 cancer"}],
        }

    monkeypatch.setattr(enrichment, "retrieve_literature", fake_retrieve_literature)
    monkeypatch.setattr(enrichment, "check_oncokb_membership", fake_check_oncokb_membership)
    monkeypatch.setattr(enrichment, "get_msk_genie_prevalence", fake_prevalence)
    monkeypatch.setattr(enrichment, "select_papers_for_synthesis", fake_select)
    monkeypatch.setattr(enrichment, "synthesize_gene_annotation", fake_synthesize_gene_annotation)

    enriched = await enrichment.enrich_gene_annotation(original)

    assert enriched.gene == "TP53"
    assert enriched.fusions == ["TP53::BRAF"]
    assert enriched.in_oncokb is True
    assert enriched.cancer_association_rationale == "Expanded rationale."
    assert enriched.gene_class == "Tumor suppressor"
    assert enriched.signaling_pathways == "p53 pathway"
    assert enriched.supporting_quotes[0].quote == "TP53 cancer"
    assert enriched.evidence_cards[0].pmid == "1"
    assert enriched.evidence_cards[0].quote == "TP53 cancer"
    assert enriched.cache_status == "reused"
    assert enriched.cache_reason == "fresh_final_annotation"
    assert enriched.cached_at == "2026-08-03T00:00:00+00:00"
    assert enriched.timings_ms["total"] >= 0


async def test_enrich_gene_annotations_streams_progress(monkeypatch):
    completed = []

    async def fake_enrich_gene_annotation(annotation, **kwargs):
        return GeneAnnotation(
            gene=annotation.gene,
            fusions=annotation.fusions,
            cancer_associated=True,
            gene_class="Enriched",
        )

    async def on_annotation(annotation):
        completed.append(annotation.gene)

    monkeypatch.setattr(enrichment, "enrich_gene_annotation", fake_enrich_gene_annotation)

    result = await enrichment.enrich_gene_annotations(
        [
            GeneAnnotation(gene="BRAF", fusions=["TP53::BRAF"]),
            GeneAnnotation(gene="TP53", fusions=["TP53::BRAF"]),
        ],
        on_annotation=on_annotation,
    )

    assert sorted(completed) == ["BRAF", "TP53"]
    assert [annotation.gene for annotation in result] == ["BRAF", "TP53"]


# --- assessment mode: SYNTHETIC genes and papers -------------------------------


def _paper(pmid: str) -> LiteratureRecord:
    return LiteratureRecord(pmid=pmid, title=f"Synthetic {pmid}", abstract=f"SYNTHGENE abstract {pmid}.")


@pytest.fixture
def enrichment_fakes(monkeypatch):
    """The normal pipeline would call the gene NOT cancer associated and cite 90000099."""
    state = {"retrieved": [], "efetched": [], "synthesized": [], "retracted": set(), "missing": set(),
             "lookup_fails": False}

    async def retrieve(gene, fusions, **_kwargs):
        state["retrieved"].append(gene)
        return [_paper("90000099")], 1

    async def efetch(pmids, client, **kwargs):
        # Live and unfiltered, so a retry is not answered from the cache and a
        # retraction is told apart from a paper PubMed left out.
        assert kwargs == {"filter_retracted": False, "use_cache": False, "fail_closed": True}
        state["efetched"].append(list(pmids))
        return [
            _paper(pmid).model_copy(update={
                "publication_types": ["Retracted Publication"] if pmid in state["retracted"] else []
            })
            for pmid in pmids if pmid not in state["missing"]
        ]

    async def find_retracted(pmids):
        if state["lookup_fails"]:
            raise ConnectionError("PubMed is down")
        return state["retracted"] & set(pmids)

    async def select(gene, records, max_papers, **_kwargs):
        return records

    async def synthesize(**kwargs):
        pmids = [record.pmid for record in kwargs["records"]]
        state["synthesized"].append(pmids)
        return {
            "cancer_associated": False, "insufficient_evidence": True,
            "cancer_association_rationale": "Other rationale.", "gene_summary": "Other summary.",
            "gene_class": "Kinase", "signaling_pathways": "MAPK", "citations": pmids[-1:],
            "supporting_quotes": [{"pmid": pmid, "quote": f"Quote {pmid}"} for pmid in pmids],
        }

    monkeypatch.setattr(enrichment, "retrieve_literature", retrieve)
    monkeypatch.setattr(enrichment.literature, "_efetch", efetch)
    monkeypatch.setattr(enrichment.literature, "_get_ncbi_client", lambda: None)
    monkeypatch.setattr(enrichment.literature, "find_retracted_pmids", find_retracted)
    monkeypatch.setattr(enrichment, "select_papers_for_synthesis", select)
    monkeypatch.setattr(enrichment, "synthesize_gene_annotation", synthesize)
    monkeypatch.setattr(enrichment, "get_msk_genie_prevalence", lambda gene: "- Glioma (mutation)")
    return state


def _reused_annotation(**extra) -> GeneAnnotation:
    return GeneAnnotation(**{**dict(
        gene="SYNTHGENE1", in_oncokb=False, cancer_associated=True,
        cancer_association_rationale="Kept rationale.", gene_summary="Kept summary.",
        citations=["90000001"], retrieved_pmids=["90000001", "90000002"], retrieval_count=2,
        evidence_support_score=0.6,
        quality_flags=[QualityFlag(code="external_assessment_used", label="External assessment verdict")],
        external_assessment={
            "producer": "oncotagger", "headline_class": "Ib", "cancer_relevant": True,
            "rationale_status": "complete", "fetched_pmids": ["90000002", "90000001"],
            "acgc_insufficient_evidence": False,
        },
        cache_status="reused", cache_reason="cached_external_assessment_annotation",
    ), **extra})


async def test_enrichment_keeps_a_reused_verdict_and_fills_the_lazy_fields(enrichment_fakes):
    original = _reused_annotation()
    before = original.model_dump()
    enriched = await enrichment.enrich_gene_annotation(original)
    # Only OncoTagger's own papers are read again, cited ones first; no new search.
    assert enrichment_fakes["retrieved"] == []
    assert enrichment_fakes["efetched"] == [["90000002", "90000001"]]
    assert enrichment_fakes["synthesized"] == [["90000001", "90000002"]]
    after = enriched.model_dump()
    filled = {"supporting_quotes", "evidence_cards", "cancer_type_prevalence", "gene_class",
              "signaling_pathways", "timings_ms"}
    assert {k: v for k, v in after.items() if k not in filled} == {
        k: v for k, v in before.items() if k not in filled}
    assert [card.pmid for card in enriched.evidence_cards] == ["90000001"]  # the cited paper
    assert enriched.evidence_cards[0].quote == "Quote 90000001"
    assert [quote.pmid for quote in enriched.supporting_quotes] == ["90000001"]
    assert (enriched.gene_class, enriched.signaling_pathways) == ("Kinase", "MAPK")
    assert enriched.cancer_type_prevalence == "- Glioma (mutation)"


async def test_enrichment_of_a_reused_verdict_never_replaces_a_present_field(enrichment_fakes):
    enriched = await enrichment.enrich_gene_annotation(
        _reused_annotation(gene_class="Phosphatase", cancer_type_prevalence="- Sarcoma"))
    assert (enriched.gene_class, enriched.cancer_type_prevalence) == ("Phosphatase", "- Sarcoma")
    assert enriched.signaling_pathways == "MAPK"


@pytest.mark.parametrize("fetched", [[], None, [{"pmid": 7}, "not-a-pmid", "1 OR 2"]])
async def test_enrichment_of_a_reused_verdict_without_papers_makes_no_llm_call(enrichment_fakes, fetched):
    original = _reused_annotation(citations=[])
    original.external_assessment["fetched_pmids"] = fetched
    enriched = await enrichment.enrich_gene_annotation(original)
    assert enrichment_fakes["synthesized"] == [] and enrichment_fakes["efetched"] == []
    assert enriched.cancer_associated is True and enriched.gene_class is None


def _curated_reused_annotation() -> GeneAnnotation:
    """What the browser sends for a reused verdict a curator has edited."""
    return _reused_annotation(
        cancer_associated=False, citations=["90000777"], cancer_association_rationale="Curator's.",
        gene_class="Filled earlier", curated=True, curated_by="curator@example.org", curation_version=3,
        curated_fields=["cancer_associated", "citations", "cancer_association_rationale"],
        quality_flags=[QualityFlag(code="curator_set_cancer_association", label="Curator-set")],
    )


async def test_a_curated_reused_verdict_goes_back_to_the_saved_original(enrichment_fakes):
    """The job stores the run's own text, never curated or regenerated text."""
    original = _reused_annotation()
    restored = enrichment.restore_pipeline_version(_curated_reused_annotation(), original)
    enriched = await enrichment.enrich_gene_annotation(restored)
    kept = ("cancer_associated", "cancer_association_rationale", "citations", "insufficient_evidence",
            "quality_flags", "curated", "curated_by", "curated_fields", "external_assessment")
    assert {k: getattr(enriched, k) for k in kept} == {k: getattr(original, k) for k in kept}
    assert (enriched.gene_class, enriched.signaling_pathways) == ("Filled earlier", "MAPK")


async def test_without_the_saved_original_curated_sections_are_not_replaced(enrichment_fakes):
    shown = _curated_reused_annotation()
    other = _reused_annotation(external_assessment={"producer": "oncotagger", "assessment_id": "other"})
    for original in (None, other, GeneAnnotation(gene="SYNTHGENE1")):
        enriched = await enrichment.enrich_gene_annotation(enrichment.restore_pipeline_version(shown, original))
        assert enriched.cancer_association_rationale == "Curator's." and enriched.citations == ["90000777"]
        assert enriched.curated is True and enriched.curation_version == 3  # still says whose text it is
        assert enriched.signaling_pathways == "MAPK"


async def test_a_retraction_found_by_enrichment_leaves_the_reused_verdict(enrichment_fakes):
    enrichment_fakes["retracted"] = {"90000001"}
    original = _reused_annotation()
    original.external_assessment["papers"] = [
        {"pmid": "90000002", "title": "B"}, {"pmid": "90000001", "title": "A"}]
    enriched = await enrichment.enrich_gene_annotation(original)
    assert enrichment_fakes["synthesized"] == [["90000002"]]
    record = enriched.external_assessment
    assert record["fetched_pmids"] == ["90000002"] and record["papers"] == [{"pmid": "90000002", "title": "B"}]
    assert record["dropped_pmids"] == [{"pmid": "90000001", "reason": "retracted"}]
    assert enriched.citations == [] and enriched.retrieved_pmids == ["90000002"]
    assert {"retracted_citations_removed", "no_verified_citations"} <= {f.code for f in enriched.quality_flags}
    assert enriched.cancer_associated is True and enriched.cancer_association_rationale == "Kept rationale."


async def test_an_incomplete_refetch_fails_the_enrichment_and_can_be_retried(enrichment_fakes):
    for original in (_reused_annotation(), _evidence_only_annotation(in_pool=True)):
        before = original.model_dump()
        enrichment_fakes["missing"] = {"90000002", "90000012"}
        with pytest.raises(enrichment.ExternalPapersIncomplete, match="returned 1 of 2 papers"):
            await enrichment.enrich_gene_annotation(original)
        assert original.model_dump() == before
        enrichment_fakes["missing"] = set()
        assert (await enrichment.enrich_gene_annotation(original)).gene_class == "Kinase"


def _evidence_only_annotation(in_pool: bool) -> GeneAnnotation:
    detail = evidence_detail("OncoTagger (x)", listed=2, fetched=2, added=2 if in_pool else None, cited=0, error=None)
    return GeneAnnotation(
        gene="SYNTHGENE2", in_oncokb=False, cancer_associated=True, citations=["90000099"],
        quality_flags=[
            QualityFlag(code=EVIDENCE_FLAG_CODE, label="OncoTagger evidence context", detail=detail),
            QualityFlag(code="literature_preranked", label="stale"),
        ],
        external_evidence={
            "producer": "oncotagger", "tried_pmids": ["90000011", "90000012"],
            "papers": [{"pmid": "90000011", "title": "A"}, {"pmid": "90000012", "title": "B"}],
            "dropped_pmids": [], "error": None, "papers_in_pool": in_pool,
        },
    )


async def test_enrichment_carries_the_evidence_only_record_and_flag(enrichment_fakes):
    original = _evidence_only_annotation(in_pool=True)
    enriched = await enrichment.enrich_gene_annotation(original)
    # ACGC decides again, with OncoTagger's papers still among the candidates.
    assert enrichment_fakes["retrieved"] == ["SYNTHGENE2"]
    assert set(enrichment_fakes["synthesized"][0]) == {"90000099", "90000011", "90000012"}
    assert enriched.cancer_associated is False and enriched.external_assessment is None
    assert enriched.external_evidence == original.external_evidence
    (flag,) = [f for f in enriched.quality_flags if f.code == EVIDENCE_FLAG_CODE]
    cited = len({"90000011", "90000012"} & set(enriched.citations))
    assert evidence_outcome(flag.detail) == ("papers_added", 2, 0, cited)
    assert "stale" not in [f.label for f in enriched.quality_flags]


async def test_enrichment_counts_papers_its_own_search_found_apart(enrichment_fakes, monkeypatch):
    async def retrieve(gene, fusions, **_kwargs):
        return [_paper("90000011"), _paper("90000012")], 1

    monkeypatch.setattr(enrichment, "retrieve_literature", retrieve)
    enriched = await enrichment.enrich_gene_annotation(_evidence_only_annotation(in_pool=True))
    (flag,) = [f for f in enriched.quality_flags if f.code == EVIDENCE_FLAG_CODE]
    assert evidence_outcome(flag.detail) == ("papers_already_retrieved", 0, 2, 0)
    assert enriched.external_evidence["papers_in_pool"] is True


async def test_enrichment_does_not_add_papers_the_verdict_never_used(enrichment_fakes):
    original = _evidence_only_annotation(in_pool=False)
    enriched = await enrichment.enrich_gene_annotation(original)
    assert enrichment_fakes["synthesized"] == [["90000099"]]
    assert enriched.external_evidence == original.external_evidence


@pytest.mark.parametrize("retracted", [{"90000012"}, {"90000011", "90000012"}])
async def test_a_retraction_found_by_enrichment_leaves_the_evidence_only_record(
    enrichment_fakes, monkeypatch, retracted
):
    """ACGC's own search still serves the retracted paper, from an older cache entry."""
    async def retrieve(gene, fusions, **_kwargs):
        return [_paper("90000099"), _paper("90000012")], 1

    monkeypatch.setattr(enrichment, "retrieve_literature", retrieve)
    enrichment_fakes["retracted"] = retracted
    enriched = await enrichment.enrich_gene_annotation(_evidence_only_annotation(in_pool=True))
    left = {"90000011", "90000012"} - retracted
    assert set(enrichment_fakes["synthesized"][0]) == {"90000099"} | left
    record = enriched.external_evidence
    assert {paper["pmid"] for paper in record["papers"]} == left
    assert {item["pmid"] for item in record["dropped_pmids"]} == retracted
    assert record["papers_in_pool"] is bool(left)
    assert not retracted & {*enriched.citations, *enriched.retrieved_pmids}
    (flag,) = [f for f in enriched.quality_flags if f.code == EVIDENCE_FLAG_CODE]
    assert evidence_outcome(flag.detail)[:2] == (("papers_added", 1) if left else ("no_usable_papers", 0))


async def test_every_confirmed_retraction_is_reported_whatever_its_source(enrichment_fakes):
    """OncoTagger's papers, ACGC's own (90000099) or a curator's (90000777), and those
    the record already lists; only the confirmed ones."""
    enrichment_fakes["retracted"] = {"90000012", "90000099", "90000001", "90000777"}
    evidence = await enrichment.enrich_gene_annotation(_evidence_only_annotation(in_pool=True))
    assert evidence.retracted_pmids == {"90000012", "90000099"}
    assert not evidence.retracted_pmids & {*evidence.citations, *evidence.retrieved_pmids}

    curated = _curated_reused_annotation()  # its saved original is not available
    curated.external_assessment["dropped_pmids"] = [
        {"pmid": "90000003", "reason": "retracted"}, {"pmid": "90000004", "reason": "not_found_or_no_abstract"}]
    reused = await enrichment.enrich_gene_annotation(curated)
    assert reused.retracted_pmids == {"90000001", "90000777", "90000003"}
    assert reused.citations == [] and "retracted_pmids" not in reused.model_dump()

    assert (await enrichment.enrich_gene_annotation(GeneAnnotation(gene="SYNTHGENE3", in_oncokb=False))).retracted_pmids == set()


async def test_a_failed_retraction_lookup_removes_and_reports_nothing(enrichment_fakes):
    enrichment_fakes.update(retracted={"90000777", "90000099"}, lookup_fails=True)
    reused = await enrichment.enrich_gene_annotation(_curated_reused_annotation())
    assert reused.citations == ["90000777"] and reused.retracted_pmids == set()
    evidence = await enrichment.enrich_gene_annotation(_evidence_only_annotation(in_pool=True))
    assert "90000099" in evidence.retrieved_pmids and evidence.retracted_pmids == set()
