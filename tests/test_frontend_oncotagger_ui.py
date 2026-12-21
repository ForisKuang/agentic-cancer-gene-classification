"""Runs tests/frontend/test_oncotagger_ui.js under pytest.

Uses the node + vm harness in tests/frontend/curation_harness.js to render
app.js's real Results and No result cards for every OncoTagger display state
(verdict reused, ACGC disagrees, not checked, curator override, papers only),
for genes and saved runs without the records, and for hostile text.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel

from src.models.external_assessment import ExternalAssessment, ExternalEvidence
from src.models.schema import GeneAnnotation
from src.pipeline.result_sanitizer import strip_retracted_pmids_from_annotation

_TEST_SCRIPT = Path(__file__).parent / "frontend" / "test_oncotagger_ui.js"


def test_oncotagger_ui_frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")

    result = subprocess.run([node, str(_TEST_SCRIPT)], capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, (
        f"frontend OncoTagger UI tests failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


# Every field of a gene annotation that lists papers. True: what is shown or used as
# evidence, so a retracted paper must leave it. False: an audit trail of what was
# requested, dropped or rejected, which keeps it.
_PMID_FIELDS = {
    "citations": True,
    "retrieved_pmids": True,
    "supporting_quotes.pmid": True,
    "evidence_cards.pmid": True,
    "retrieval_ranking.pmid": True,
    "clinical_actionability.pmids": True,
    "clinical_actionability.score_components.pmids": True,
    "clinical_actionability.evidence.pmid": True,
    "external_assessment.fetched_pmids": True,
    "external_assessment.unused_pmids": True,
    "external_assessment.papers.pmid": True,
    "external_assessment.levels.supporting_ids.id": True,
    "external_assessment.supplied_pmids": False,
    "external_assessment.dropped_pmids.pmid": False,
    "external_assessment.removed_inline_pmids": False,
    "external_evidence.papers.pmid": True,
    "external_evidence.tried_pmids": False,
    "external_evidence.dropped_pmids.pmid": False,
}
_KEPT, _GONE = "90000002", "90000001"


def _pmid_fields(model: type[BaseModel], prefix: str = "") -> set[str]:
    """Paths of the PMID-bearing fields declared by `model` and the models in it."""
    found: set[str] = set()
    for name, field in model.model_fields.items():
        path = f"{prefix}{name}"
        nested = {"external_assessment": ExternalAssessment, "external_evidence": ExternalEvidence}.get(name)

        def models(annotation) -> list:
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                return [annotation]
            return [found for arg in typing.get_args(annotation) for found in models(arg)]

        children = [nested] if nested else models(field.annotation)
        for child in children:
            found |= _pmid_fields(child, f"{path}.")
        if not children and (re.search(r"pmid|citations$", name) or path.endswith("supporting_ids.id")):
            found.add(path)
    return found


def _values(data, path: str) -> list:
    """The values at `path`, going through every list on the way."""
    for key in path.split("."):
        data = [item.get(key) for item in (data if isinstance(data, list) else [data]) if item]
        data = [value for item in data for value in (item if isinstance(item, list) else [item])]
    return data


def _listing_everywhere() -> dict:
    """SYNTHETIC: both papers in every field of _PMID_FIELDS."""
    both = [_GONE, _KEPT]
    items = [{"pmid": pmid} for pmid in both]
    score = dict.fromkeys((
        "citation_composite_score", "context_composite_score", "query_tier_score", "recency_score",
        "publication_type_citation_score", "publication_type_context_score"), 0.5)
    dropped = [{"pmid": pmid, "reason": "not_found_or_no_abstract"} for pmid in both]
    return {
        "gene": "SYNTHGENE1", "citations": both, "retrieved_pmids": both, "evidence_cards": items,
        "supporting_quotes": [{**item, "quote": "Q."} for item in items],
        "retrieval_ranking": [{**item, **score} for item in items],
        "clinical_actionability": {
            "confidence_score": 0.9, "summary": "S.", "confidence_explanation": "E.", "pmids": both,
            "evidence": items,
            "score_components": [
                {"code": "c", "label": "C", "delta": 0.1, "pmids": pmids} for pmids in (both, [_GONE], [_KEPT])
            ],
        },
        "external_assessment": {
            "producer": "oncotagger", "supplied_pmids": both, "fetched_pmids": both, "unused_pmids": both,
            "papers": items, "dropped_pmids": dropped, "removed_inline_pmids": both,
            "levels": [{"level": "1", "supporting_ids": [
                *({"type": "pmid", "id": pmid} for pmid in both), {"type": "nct", "id": _GONE}]}],
        },
        "external_evidence": {
            "producer": "oncotagger", "tried_pmids": both, "papers": items, "dropped_pmids": dropped,
        },
    }


@pytest.mark.parametrize("retracted", [{_GONE}, {_GONE, _KEPT}, {"90000003"}])
def test_a_retracted_paper_leaves_every_pmid_field_on_the_server_and_in_the_browser(retracted):
    """A new field that lists papers fails here until both filters and _PMID_FIELDS know it."""
    assert _pmid_fields(GeneAnnotation) == set(_PMID_FIELDS)
    annotation = GeneAnnotation(**_listing_everywhere())
    before = annotation.model_dump()
    for path in _PMID_FIELDS:
        assert {_GONE, _KEPT} <= set(_values(before, path)), f"{path} is not covered by the sample"

    strip_retracted_pmids_from_annotation(annotation, retracted)
    server = annotation.model_dump()
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")
    result = subprocess.run(
        [node, str(_TEST_SCRIPT.with_name("strip_retracted.js"))], capture_output=True, text=True, timeout=30,
        input=json.dumps({"annotation": before, "retracted": sorted(retracted)}),
    )
    assert result.returncode == 0, result.stderr
    browser = json.loads(result.stdout)

    for side, data in (("server", server), ("browser", browser)):
        for level in data["external_assessment"]["levels"]:  # not a paper, whatever its id
            assert {"type": "nct", "id": _GONE} in level["supporting_ids"]
            level["supporting_ids"] = [item for item in level["supporting_ids"] if item["type"] == "pmid"]
        for path, evidence in _PMID_FIELDS.items():
            left = {_GONE, _KEPT} & set(_values(data, path))
            assert left == ({_GONE, _KEPT} - (retracted if evidence else set())), f"{side}: {path}"
    assert browser == server
