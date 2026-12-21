# ruff: noqa: F811 - pytest fixtures imported from the base curation suite
"""No automated write may change, or stand in for, a curator's version of a gene.

Curator overrides live apart from pipeline output and only the curation routes
write them (PUT/DELETE with expected_version). The server is the authority for
every automated path: a re-check of a gene a curator owns is refused when it is
asked for and again when its result is merged; whether a gene may be re-checked
is served per gene (recheck_allowed); and enrichment never takes the curation
the page sends, so a stale curated view sent back is ignored.
"""

from __future__ import annotations

import copy

from src import main
from src.models.schema import AnnotationResult, GeneAnnotation
from tests.test_curation import (  # noqa: F401 - pytest fixtures
    NOW,
    _override,
    _pipeline_annotation,
    _poll,
    client,
    fake_enrichment,
    store,
)

RUN_ID = "run-protect"


def _save_run(store, annotations, tumor_types):
    store.runs[RUN_ID] = {
        "run_id": RUN_ID,
        "timestamp": NOW,
        "fusions_processed": len(annotations),
        "genes_annotated": len(annotations),
        "annotations": copy.deepcopy(annotations),
        "annotation_tumor_types": tumor_types,
        "warnings": [],
        "fusion_evidence": [],
    }
    store.requests[RUN_ID] = {
        "fusions": [{"fusion": gene, "tumor_type": tt} for gene, tt in tumor_types.items()]
    }
    store.owners[RUN_ID] = {"owner_email": "local@internal", "source": "session"}


NO_RESULT_ALK = {"gene": "ALK", "insufficient_evidence": True, "citations": []}
NO_RESULT_BRAF = {"gene": "BRAF", "insufficient_evidence": True, "citations": []}


def _grounded_pipeline(monkeypatch, during=None):
    """A re-check that grounds every gene it is given; `during` runs mid-job."""

    async def fake_run_pipeline(fusions, on_annotation=None, **_kwargs):
        if during is not None:
            during()
        annotations = []
        for item in fusions:
            annotation = GeneAnnotation(
                gene=item.fusion, cancer_associated=True, citations=["111"],
                insufficient_evidence=False, gene_summary="Re-checked by the pipeline.",
            )
            if on_annotation:
                await on_annotation(annotation)
            annotations.append(annotation)
        return AnnotationResult(
            run_id="pipeline-run", timestamp=NOW, fusions_processed=len(fusions),
            genes_annotated=len(annotations), annotations=annotations,
            annotation_tumor_types={item.fusion: item.tumor_type for item in fusions},
        )

    monkeypatch.setattr(main, "run_pipeline", fake_run_pipeline)


def _recheck(client, *genes):
    return client.post(
        f"/v1/runs/{RUN_ID}/retry",
        json={"kind": "no_result", "inputs": [{"fusion": gene, "tumor_type": "LUAD"} for gene in genes]},
    )


# ---------------------------------------------------------------------------
# Re-check eligibility: the server decides
# ---------------------------------------------------------------------------


def test_served_run_says_a_curated_gene_with_no_citations_is_not_recheckable(client, store):
    # The curator cleared ALK's citations: it is a no-result as served, but a curator's.
    _save_run(store, [NO_RESULT_ALK, NO_RESULT_BRAF], {"ALK": "LUAD", "BRAF": "LUAD"})
    store.overrides[("gene", "ALK", "luad")] = _override({"citations": []}, version=3)

    served = {a["gene"]: a for a in client.get(f"/v1/annotate/{RUN_ID}").json()["annotations"]}

    assert served["ALK"]["curated"] is True and served["ALK"]["citations"] == []
    assert served["ALK"]["insufficient_evidence"] is True
    assert served["ALK"]["recheck_allowed"] is False
    # An uncurated gene is served as before: the field is omitted.
    assert "recheck_allowed" not in served["BRAF"]
    # It is never written into the stored run.
    assert all("recheck_allowed" not in row for row in store.runs[RUN_ID]["annotations"])


def test_recheck_of_a_curated_gene_is_refused_even_if_the_page_sends_it(client, store, monkeypatch):
    _grounded_pipeline(monkeypatch)
    _save_run(store, [NO_RESULT_ALK, NO_RESULT_BRAF], {"ALK": "LUAD", "BRAF": "LUAD"})
    store.overrides[("gene", "ALK", "luad")] = _override({"citations": []}, version=3)
    before = copy.deepcopy(store.runs[RUN_ID])

    response = _recheck(client, "ALK", "BRAF")

    assert response.status_code == 422
    assert "'ALK' has a curator's version, which is never re-checked automatically" in response.json()["detail"]
    assert store.runs[RUN_ID] == before
    # An uncurated no-result gene still can be.
    assert _recheck(client, "BRAF").status_code == 200


def test_recheck_is_refused_while_curator_edits_cannot_be_checked(client, store, monkeypatch):
    _grounded_pipeline(monkeypatch)
    _save_run(store, [NO_RESULT_ALK], {"ALK": "LUAD"})
    store.fail_curation = True

    response = _recheck(client, "ALK")

    assert response.status_code == 503
    assert "Curator edits could not be checked" in response.json()["detail"]
    assert store.runs[RUN_ID]["annotations"] == [NO_RESULT_ALK]


def test_recheck_never_writes_a_gene_a_curator_saved_while_it_ran(client, store, monkeypatch):
    """Compare-and-set: the job was accepted with ALK uncurated; a curator's save
    since then wins, and the job's result for ALK is not written."""
    _save_run(store, [NO_RESULT_ALK, NO_RESULT_BRAF], {"ALK": "LUAD", "BRAF": "LUAD"})

    def curator_saves():
        store.overrides[("gene", "ALK", "luad")] = _override({"citations": []}, version=1)

    _grounded_pipeline(monkeypatch, during=curator_saves)

    response = _recheck(client, "ALK", "BRAF")
    assert response.status_code == 200
    body = _poll(client, response.json()["status_url"])

    assert body["status"] == "complete"
    rows = {row["gene"]: row for row in store.runs[RUN_ID]["annotations"]}
    assert rows["ALK"] == NO_RESULT_ALK, "the curated gene's row was left as it was"
    assert rows["BRAF"]["gene_summary"] == "Re-checked by the pipeline."
    assert [outcome["message"] for outcome in body["retry_outcomes"]] == [
        "ALK was curated during the re-check; the curator's version was kept",
    ]
    # What is served for ALK is the curator's version, and not re-checkable.
    alk = next(a for a in body["result"]["annotations"] if a["gene"] == "ALK")
    assert alk["curated"] is True and alk["citations"] == [] and alk["recheck_allowed"] is False


# ---------------------------------------------------------------------------
# Enrichment (section expansion): what the page sends about curation is ignored
# ---------------------------------------------------------------------------


def test_enrichment_ignores_a_stale_curated_view_sent_by_the_page(client, store, fake_enrichment):
    # The page still shows v1 (citations 999); another browser has since saved v2.
    store.overrides[("gene", "ALK", "luad")] = _override(
        {"citations": ["222"], "cancer_association_rationale": "Curator v2."}, version=2
    )
    stale = _pipeline_annotation(
        in_oncokb=True, citations=["999"], cancer_association_rationale="Curator v1.", curated=True,
        curated_by="curator@mskcc.org", curation_version=1, curated_fields=["citations"],
        recheck_allowed=True,
    ).model_dump()

    url = client.post(
        "/v1/annotate/enrichment/jobs", json={"annotations": [stale], "tumor_types": {"ALK": "LUAD"}}
    ).json()["status_url"]
    enriched = _poll(client, url)["annotations"][0]

    assert enriched["curation_version"] == 2
    assert enriched["citations"] == ["222"] and enriched["cancer_association_rationale"] == "Curator v2."
    assert enriched["recheck_allowed"] is False
    assert enriched["gene_summary"] == "Enriched summary."

    # The page's own recheck_allowed is never taken: only the server sets it.
    del store.overrides[("gene", "ALK", "luad")]
    url = client.post(
        "/v1/annotate/enrichment/jobs", json={"annotations": [stale], "tumor_types": {"ALK": "LUAD"}}
    ).json()["status_url"]
    enriched = _poll(client, url)["annotations"][0]
    assert enriched["curated"] is False and "recheck_allowed" not in enriched
    assert enriched["citations"] == ["111"]
