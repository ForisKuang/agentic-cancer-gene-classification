# ruff: noqa: F811 - pytest fixtures imported from the base curation suite
"""No automated write may change, or stand in for, a curator's version of a gene.

Curator overrides live apart from pipeline output and only the curation routes
write them (PUT/DELETE with expected_version). The server is the authority for
every automated path: a retry of either kind (re-check of a no-result gene,
retry of a failed one) of a gene a curator owns is refused when it is asked
for, and its rows are written in the same atomic step that reads, again, which
genes a curator owns (RunStore.merge_run_result_unless_curated; the real-MySQL
locking is tested in tests/test_curation_store.py). Whether a gene may be
retried is served per gene (recheck_allowed), and enrichment never takes the
curation the page sends.

Behaviour assertions and assertions about the new recheck_allowed field are kept
in separate tests, so a test failing on older code shows which one it lacked.
"""

from __future__ import annotations

import copy

import pytest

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
KINDS = ["no_result", "errors"]


def _row(gene, kind):
    """A row eligible for a `kind` retry."""
    if kind == "errors":
        return {"gene": gene, "insufficient_evidence": True, "citations": [], "error": "Synthesis error: timeout"}
    return {"gene": gene, "insufficient_evidence": True, "citations": []}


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


def _curate(store, gene="ALK", tumor_type="luad", version=1):
    store.overrides[("gene", gene, tumor_type)] = _override(
        {"citations": []}, key=gene, tumor_type=tumor_type, version=version,
    )


def _grounded_pipeline(monkeypatch, during=None):
    """A retry that grounds every gene it is given; `during` runs mid-job."""

    async def fake_run_pipeline(fusions, on_annotation=None, **_kwargs):
        if during is not None:
            during()
        annotations = []
        for item in fusions:
            annotation = GeneAnnotation(
                gene=item.fusion, cancer_associated=True, citations=["111"],
                insufficient_evidence=False, gene_summary="Written by the retry.",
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


def _retry(client, kind, *genes, tumor_type="LUAD"):
    return client.post(
        f"/v1/runs/{RUN_ID}/retry",
        json={"kind": kind, "inputs": [{"fusion": gene, "tumor_type": tumor_type} for gene in genes]},
    )


def _rows(store):
    return {row["gene"]: row for row in store.runs[RUN_ID]["annotations"]}


# ---------------------------------------------------------------------------
# What is served for a curated gene
# ---------------------------------------------------------------------------


def test_curated_gene_with_no_citations_is_served_as_the_curators(client, store):
    _save_run(store, [_row("ALK", "no_result")], {"ALK": "LUAD"})
    _curate(store)

    alk = client.get(f"/v1/annotate/{RUN_ID}").json()["annotations"][0]

    assert alk["curated"] is True and alk["citations"] == [] and alk["insufficient_evidence"] is True


def test_served_curated_gene_is_marked_not_recheckable(client, store):
    """New field: recheck_allowed false; omitted for an uncurated gene, never stored."""
    _save_run(store, [_row("ALK", "no_result"), _row("BRAF", "no_result")], {"ALK": "LUAD", "BRAF": "LUAD"})
    _curate(store)

    served = {a["gene"]: a for a in client.get(f"/v1/annotate/{RUN_ID}").json()["annotations"]}

    assert served["ALK"]["recheck_allowed"] is False
    assert "recheck_allowed" not in served["BRAF"]
    assert all("recheck_allowed" not in row for row in store.runs[RUN_ID]["annotations"])


def test_curation_outage_serves_pipeline_output_flagged_never_as_curated(client, store):
    """Fail closed: not re-checkable while overrides can't be read, and not a curator's."""
    _save_run(store, [_row("ALK", "no_result")], {"ALK": "LUAD"})
    _curate(store)
    store.fail_curation = True

    alk = client.get(f"/v1/annotate/{RUN_ID}").json()["annotations"][0]

    assert alk["curated"] is False and alk["curated_by"] is None
    assert [flag["code"] for flag in alk["quality_flags"]] == ["curation_unavailable"]
    assert alk["recheck_allowed"] is False


# ---------------------------------------------------------------------------
# Retries of either kind: refused when asked for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_retry_of_a_curated_gene_is_refused_even_if_the_page_sends_it(client, store, monkeypatch, kind):
    _grounded_pipeline(monkeypatch)
    _save_run(store, [_row("ALK", kind), _row("BRAF", kind)], {"ALK": "LUAD", "BRAF": "LUAD"})
    _curate(store)
    before = copy.deepcopy(store.runs[RUN_ID])

    response = _retry(client, kind, "ALK", "BRAF")

    assert response.status_code == 422
    assert "'ALK' has a curator's version, which is never re-checked automatically" in response.json()["detail"]
    assert store.runs[RUN_ID] == before
    # An uncurated gene still can be.
    assert _retry(client, kind, "BRAF").status_code == 200


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("owned_under", ["luad", "nsclc"], ids=["stored-context", "requested-context"])
def test_retry_is_refused_under_the_stored_or_the_requested_tumor_type(client, store, monkeypatch, kind, owned_under):
    """The run serves ALK under LUAD; the retry asks for NSCLC, the tumor type its
    result would be served and written under. A curator's version under either
    refuses it, before anything runs."""
    ran = []
    _grounded_pipeline(monkeypatch, during=lambda: ran.append(True))
    _save_run(store, [_row("ALK", kind)], {"ALK": "LUAD"})
    _curate(store, tumor_type=owned_under)
    before = copy.deepcopy(store.runs[RUN_ID])

    response = _retry(client, kind, "ALK", tumor_type="NSCLC")

    assert response.status_code == 422, response.text
    assert "'ALK' has a curator's version" in response.json()["detail"]
    assert store.runs[RUN_ID] == before and not ran


@pytest.mark.parametrize("kind", KINDS)
def test_retry_under_a_tumor_type_nobody_curated_still_runs(client, store, monkeypatch, kind):
    _grounded_pipeline(monkeypatch)
    _save_run(store, [_row("ALK", kind)], {"ALK": "LUAD"})
    _curate(store, tumor_type="brca")

    response = _retry(client, kind, "ALK", tumor_type="NSCLC")

    assert response.status_code == 200, response.text
    assert _poll(client, response.json()["status_url"])["status"] == "complete"
    assert _rows(store)["ALK"]["gene_summary"] == "Written by the retry."


@pytest.mark.parametrize("kind", KINDS)
def test_retry_is_refused_while_curator_edits_cannot_be_checked(client, store, monkeypatch, kind):
    _grounded_pipeline(monkeypatch)
    _save_run(store, [_row("ALK", kind)], {"ALK": "LUAD"})
    store.fail_curation = True

    response = _retry(client, kind, "ALK")

    assert response.status_code == 503
    assert "Curator edits could not be checked" in response.json()["detail"]
    assert store.runs[RUN_ID]["annotations"] == [_row("ALK", kind)]


# ---------------------------------------------------------------------------
# Retries of either kind: a curator's save after acceptance always wins
# ---------------------------------------------------------------------------


def _assert_alk_kept(store, body, kind):
    assert body["status"] == "complete"
    rows = _rows(store)
    assert rows["ALK"] == _row("ALK", kind), "the curated gene's row was written"
    assert rows["BRAF"]["gene_summary"] == "Written by the retry."
    assert [outcome["row_gene"] for outcome in body["retry_outcomes"]] == ["ALK"]


@pytest.mark.parametrize("kind", KINDS)
def test_a_save_while_the_retry_runs_is_not_overwritten(client, store, monkeypatch, kind):
    _save_run(store, [_row("ALK", kind), _row("BRAF", kind)], {"ALK": "LUAD", "BRAF": "LUAD"})
    _grounded_pipeline(monkeypatch, during=lambda: _curate(store))

    response = _retry(client, kind, "ALK", "BRAF")
    assert response.status_code == 200
    _assert_alk_kept(store, _poll(client, response.json()["status_url"]), kind)


@pytest.mark.parametrize("kind", KINDS)
def test_a_save_landing_just_before_the_write_is_not_overwritten(client, store, monkeypatch, kind):
    """Deterministic: the save is injected after every check made before the
    write (acceptance, and the job's own work) and just before the write itself."""
    _save_run(store, [_row("ALK", kind), _row("BRAF", kind)], {"ALK": "LUAD", "BRAF": "LUAD"})
    _grounded_pipeline(monkeypatch)

    async def curator_saves():
        _curate(store)

    store.before_merge = curator_saves
    response = _retry(client, kind, "ALK", "BRAF")
    assert response.status_code == 200
    _assert_alk_kept(store, _poll(client, response.json()["status_url"]), kind)
    assert store.before_merge is None, "the save was injected"


def test_the_tumor_type_the_retry_would_give_a_row_is_checked_too(client, store, monkeypatch):
    """The run serves ALK with no tumor type; the retry would serve it under LUAD,
    where a curator saves an override just before the write."""
    _save_run(store, [_row("ALK", "no_result")], {"ALK": None})
    _grounded_pipeline(monkeypatch)

    async def curator_saves():
        _curate(store, tumor_type="luad")

    store.before_merge = curator_saves
    response = _retry(client, "no_result", "ALK", tumor_type="LUAD")
    assert response.status_code == 200
    body = _poll(client, response.json()["status_url"])

    assert body["status"] == "complete"
    assert _rows(store)["ALK"] == _row("ALK", "no_result")
    assert store.runs[RUN_ID]["annotation_tumor_types"] == {"ALK": None}


# ---------------------------------------------------------------------------
# Enrichment (section expansion): what the page sends about curation is ignored
# ---------------------------------------------------------------------------


def _stale_view():
    # The page still shows v1 (citations 999); another browser has since saved v2.
    return _pipeline_annotation(
        in_oncokb=True, citations=["999"], cancer_association_rationale="Curator v1.", curated=True,
        curated_by="curator@mskcc.org", curation_version=1, curated_fields=["citations"],
        recheck_allowed=True,
    ).model_dump()


def _enrich(client, annotation):
    url = client.post(
        "/v1/annotate/enrichment/jobs", json={"annotations": [annotation], "tumor_types": {"ALK": "LUAD"}}
    ).json()["status_url"]
    return _poll(client, url)["annotations"][0]


def test_enrichment_ignores_a_stale_curated_view_sent_by_the_page(client, store, fake_enrichment):
    store.overrides[("gene", "ALK", "luad")] = _override(
        {"citations": ["222"], "cancer_association_rationale": "Curator v2."}, version=2
    )

    enriched = _enrich(client, _stale_view())

    assert enriched["curation_version"] == 2
    assert enriched["citations"] == ["222"] and enriched["cancer_association_rationale"] == "Curator v2."
    assert enriched["gene_summary"] == "Enriched summary."


def test_enrichment_never_takes_recheck_allowed_from_the_page(client, store, fake_enrichment):
    """New field: only the server sets it, when it serves a gene."""
    _curate(store)
    assert _enrich(client, _stale_view())["recheck_allowed"] is False
    del store.overrides[("gene", "ALK", "luad")]
    enriched = _enrich(client, _stale_view())
    assert enriched["curated"] is False and "recheck_allowed" not in enriched


# ---------------------------------------------------------------------------
# The page's one list of curator-ownable sections is the server's
# ---------------------------------------------------------------------------


def _page_section_lists() -> dict:
    """CURATED_SECTION_FIELDS in src/static/curation.js: {type: [section, ...]}."""
    import re
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "src" / "static" / "curation.js").read_text()
    block = source[source.index("const CURATED_SECTION_FIELDS = {"):]
    block = block[: block.index("\n};") + 3]
    lists = {}
    for match in re.finditer(r"\n  (\w+): \{(.*?)\n?  \},", block, re.S):
        lists[match.group(1)] = re.findall(r"(\w+): \[", match.group(2))
    return lists


def test_the_pages_curator_ownable_sections_are_the_servers_payload_sections():
    """A section the server accepts but the page doesn't list would be left out of
    what the page protects, adopts and previews (see CURATED_SECTION_FIELDS)."""
    from src.models.schema import FusionCurationPayload, FusionPartnerCurationPayload, GeneCurationPayload

    lists = _page_section_lists()
    assert set(lists) == {"gene", "fusion", "fusion_partner"}
    for subject_type, model in (
        ("gene", GeneCurationPayload),
        ("fusion", FusionCurationPayload),
        ("fusion_partner", FusionPartnerCurationPayload),
    ):
        assert sorted(lists[subject_type]) == sorted(model.model_fields), subject_type
