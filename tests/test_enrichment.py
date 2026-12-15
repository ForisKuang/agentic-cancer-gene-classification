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
    state = {"retrieved": [], "efetched": [], "synthesized": []}

    async def retrieve(gene, fusions, **_kwargs):
        state["retrieved"].append(gene)
        return [_paper("90000099")], 1

    async def efetch(pmids, client, **kwargs):
        assert kwargs.get("fail_closed") is True
        state["efetched"].append(list(pmids))
        return [_paper(pmid) for pmid in pmids]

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
    assert enrichment_fakes["efetched"] == [["90000001", "90000002"]]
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


async def test_enrichment_of_a_curated_reused_verdict_stores_the_pipeline_version(enrichment_fakes):
    """The browser sends the curated view; the job must not store it as pipeline output."""
    enriched = await enrichment.enrich_gene_annotation(_reused_annotation(
        cancer_associated=False, citations=["90000777"], cancer_association_rationale="Curator's.",
        curated=True, curated_by="curator@example.org", curation_version=3,
        curated_fields=["cancer_associated", "citations", "cancer_association_rationale"],
        quality_flags=[
            QualityFlag(code="external_assessment_used", label="External assessment verdict"),
            QualityFlag(code="curator_set_cancer_association", label="Curator-set"),
        ],
    ))
    assert enriched.cancer_associated is True and enriched.insufficient_evidence is False
    assert "90000777" not in enriched.citations and enriched.cancer_association_rationale != "Curator's."
    assert (enriched.curated, enriched.curated_by, enriched.curated_fields) == (False, None, [])
    assert [flag.code for flag in enriched.quality_flags] == ["external_assessment_used"]


def _evidence_only_annotation(in_pool: bool) -> GeneAnnotation:
    detail = evidence_detail("OncoTagger (x)", listed=2, added=2, cited=0, error=None, pooled=in_pool)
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
    assert evidence_outcome(flag.detail) == ("papers_added", 2, cited)
    assert "stale" not in [f.label for f in enriched.quality_flags]


async def test_enrichment_does_not_add_papers_the_verdict_never_used(enrichment_fakes):
    original = _evidence_only_annotation(in_pool=False)
    enriched = await enrichment.enrich_gene_annotation(original)
    assert enrichment_fakes["efetched"] == [] and enrichment_fakes["synthesized"] == [["90000099"]]
    assert enriched.external_evidence == original.external_evidence
