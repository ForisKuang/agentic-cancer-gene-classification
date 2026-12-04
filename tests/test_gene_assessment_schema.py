"""The gene assessment record format (docs/gene-assessment-format.md).

Fixtures under tests/fixtures/assessment_mode/ are SYNTHETIC: invented gene
symbols (SYNTHGENE*), HGNC IDs (HGNC:999xxx) and PMIDs (900000xx). They are
not OncoTagger results.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.models.gene_assessment import (
    SCHEMA_VERSION,
    GeneAssessment,
    gene_assessment_json_schema,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "assessment_mode" / "synthetic_assessments.jsonl"
SCHEMA_FILE = ROOT / "docs" / "schemas" / "gene-assessment.schema.json"


def _records() -> list[dict]:
    return [json.loads(line) for line in FIXTURE.read_text().splitlines() if line.strip()]


def _valid() -> dict:
    return copy.deepcopy(_records()[0])


def test_committed_json_schema_matches_model():
    # Regenerate with:
    #   python -c "import json; from src.models.gene_assessment import gene_assessment_json_schema as s; \
    #   open('docs/schemas/gene-assessment.schema.json','w').write(json.dumps(s(), indent=2, sort_keys=True)+'\n')"
    assert json.loads(SCHEMA_FILE.read_text()) == gene_assessment_json_schema()


def test_all_fixture_records_are_valid_and_marked_synthetic():
    records = [GeneAssessment.model_validate(r) for r in _records()]
    assert 3 <= len(records) <= 5
    assert all(r.synthetic for r in records)
    assert all(r.schema_version == SCHEMA_VERSION for r in records)
    assert all(r.gene.symbol.startswith("SYNTHGENE") for r in records)
    assert len({r.assessment_id for r in records}) == len(records)


def test_cancer_relevant_must_follow_bucket():
    record = _valid()
    record["decisions"]["cancer_relevant"] = False  # bucket II
    with pytest.raises(ValidationError, match="cancer_relevant"):
        GeneAssessment.model_validate(record)


def test_actionable_is_an_explicit_required_key():
    record = _valid()
    del record["decisions"]["actionable"]["value"]
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)
    record["decisions"]["actionable"]["value"] = None  # explicit "not decided" is allowed
    assert GeneAssessment.model_validate(record).decisions.actionable.value is None


@pytest.mark.parametrize(
    "evidence",
    [
        {"type": "pmid", "id": "PMID:123"},
        {"type": "pmid", "id": "0123"},
        {"type": "nct", "id": "NCT123"},
        {"type": "url", "id": "ftp://example.org/x"},
        {"type": "doi", "id": "10.1000/x"},
    ],
)
def test_malformed_or_untyped_evidence_ids_are_rejected(evidence):
    record = _valid()
    record["decisions"]["bucket"]["supporting_ids"] = [evidence]
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)


def test_level_must_belong_to_its_category_ladder():
    record = _valid()
    record["decisions"]["levels"][0]["level"] = "R1"  # prognostic category
    with pytest.raises(ValidationError, match="not a prognostic level"):
        GeneAssessment.model_validate(record)


def test_only_highest_level_per_category_per_cancer_type():
    record = _valid()
    record["decisions"]["levels"].append(
        {"cancer_type": "LUNG", "category": "prognostic", "level": "Px3",
         "supporting_ids": [{"type": "pmid", "id": "90000003"}]}
    )
    with pytest.raises(ValidationError, match="twice"):
        GeneAssessment.model_validate(record)


@pytest.mark.parametrize(
    "field", ["run_id", "produced_at", "code_version", "model", "prompt_versions",
              "config_version", "blinding_mode", "literature_cutoff_date"],
)
def test_provenance_fields_are_mandatory(field):
    record = _valid()
    del record["provenance"][field]
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)


def test_produced_at_needs_timezone():
    record = _valid()
    record["provenance"]["produced_at"] = "2026-11-01T12:00:00"
    with pytest.raises(ValidationError, match="timezone"):
        GeneAssessment.model_validate(record)


def test_unknown_fields_are_rejected_so_producers_cannot_smuggle_verdicts():
    record = _valid()
    record["decisions"]["oncogene"] = True
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)


def test_flagged_calls_can_never_be_marked_consumed():
    record = _valid()
    record["flagged_calls"] = [{"name": "tag:oncogene", "value": True, "consumed": True}]
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)


def test_change_tracking_needs_previous_assessment():
    record = _valid()
    record["change"] = {"new_pmids_since_previous": ["90000003"]}
    with pytest.raises(ValidationError, match="previous_assessment_id"):
        GeneAssessment.model_validate(record)


def test_supporting_pmids_order_bucket_then_strongest_levels():
    second = GeneAssessment.model_validate(_records()[1])
    assert second.supporting_pmids() == ["90000011", "90000019", "90000012"]
    assert [ev.type for ev in second.supporting_ids()].count("fda") == 1  # deduplicated
