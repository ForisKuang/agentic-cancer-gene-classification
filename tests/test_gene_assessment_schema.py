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
        {
            "cancer_type": "LUNG",
            "category": "prognostic",
            "level": "Px3",
            "supporting_ids": [{"type": "pmid", "id": "90000003"}],
        }
    )
    with pytest.raises(ValidationError, match="twice"):
        GeneAssessment.model_validate(record)


@pytest.mark.parametrize(
    "field",
    [
        "run_id",
        "produced_at",
        "code_version",
        "model",
        "prompt_versions",
        "config_version",
        "blinding_mode",
        "literature_cutoff_date",
    ],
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


# --- the published JSON Schema enforces what JSON Schema can express ----------

EXTERNAL_SCHEMA_FILE = ROOT / "docs" / "schemas" / "external-assessment.schema.json"


def _validator():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA_FILE.read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def test_committed_external_assessment_schema_matches_model():
    from src.models.external_assessment import external_assessment_json_schema

    assert json.loads(EXTERNAL_SCHEMA_FILE.read_text()) == external_assessment_json_schema()


def test_committed_external_evidence_schema_matches_model():
    from src.models.external_assessment import external_evidence_json_schema

    path = EXTERNAL_SCHEMA_FILE.with_name("external-evidence.schema.json")
    schema = external_evidence_json_schema()
    assert json.loads(path.read_text()) == schema
    assert not [name for name in schema["properties"] if "class" in name or "bucket" in name]


def test_fixture_records_validate_against_published_json_schema():
    validator = _validator()
    for record in _records():
        assert not list(validator.iter_errors(record)), record["assessment_id"]


def _set(record, path, value):
    target = record
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return record


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("decisions", "bucket", "supporting_ids"), [{"type": "pmid", "id": "PMID:1"}]),
        (("decisions", "bucket", "supporting_ids"), [{"type": "nct", "id": "NCT1"}]),
        (("decisions", "bucket", "supporting_ids"), [{"type": "url", "id": "ftp://x"}]),
        (("decisions", "levels", 0, "level"), "R1"),  # not a prognostic level
        (("decisions", "cancer_relevant"), False),  # bucket II
        (("provenance", "pmids_considered"), ["PMID1"]),
        (("change",), {"new_pmids_since_previous": ["90000003"]}),  # no previous_assessment_id
    ],
)
def test_published_json_schema_rejects_what_the_model_rejects(path, value):
    validator = _validator()
    record = _set(_valid(), path, value)
    assert list(validator.iter_errors(record))
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)


def test_json_schema_bucket_iv_requires_cancer_relevant_false():
    validator = _validator()
    record = copy.deepcopy(_records()[2])  # bucket IV
    assert not list(validator.iter_errors(record))
    record["decisions"]["cancer_relevant"] = True
    assert list(validator.iter_errors(record))


def test_runtime_only_rules_are_documented():
    doc = (ROOT / "docs" / "gene-assessment-format.md").read_text()
    for rule in ("Runtime-only rules", "twice", "own ID", "timezone", "one record per gene"):
        assert rule in doc


# --- explicit "unknown" provenance (docs/gene-assessment-format.md#unknown-provenance) ---

UNKNOWABLE_PROVENANCE = (
    "produced_at",
    "code_version",
    "prompt_versions",
    "config_version",
    "blinding_mode",
    "literature_cutoff_date",
)


def test_provenance_fields_accept_explicit_unknown_in_model_and_json_schema():
    validator = _validator()
    record = _valid()
    for field in UNKNOWABLE_PROVENANCE:
        record["provenance"][field] = "unknown"
    assert not list(validator.iter_errors(record))
    provenance = GeneAssessment.model_validate(record).provenance
    assert provenance.unknown_fields() == list(UNKNOWABLE_PROVENANCE)


def test_existing_fixtures_report_no_unknown_provenance():
    for record in _records():
        assert GeneAssessment.model_validate(record).provenance.unknown_fields() == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("produced_at", "n/a"),
        ("produced_at", "Unknown"),
        ("prompt_versions", {}),
        ("prompt_versions", "none"),
        ("blinding_mode", "partial"),
        ("literature_cutoff_date", "UNKNOWN"),
        ("literature_cutoff_date", ""),
    ],
)
def test_only_the_exact_unknown_marker_is_accepted(field, value):
    record = _set(_valid(), ("provenance", field), value)
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)
    # Date strings are `format`-checked only, which JSON Schema validators treat as
    # an annotation (see Runtime-only rules); the others the schema rejects too.
    if field in ("prompt_versions", "blinding_mode"):
        assert list(_validator().iter_errors(record))


def test_unknown_still_cannot_be_omitted():
    record = _valid()
    del record["provenance"]["blinding_mode"]
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)


def test_unknown_blinding_is_ignored_by_assessment_mode_by_default():
    from src.pipeline.assessments import build_index

    record = _valid()
    record["provenance"]["blinding_mode"] = "unknown"
    index = build_index([GeneAssessment.model_validate(record)], allow_synthetic=True)
    assert len(index) == 0
    assert index.ignored == {"blinding_mode:unknown": 1}


def test_unknown_provenance_documented():
    doc = (ROOT / "docs" / "gene-assessment-format.md").read_text()
    assert "#### Unknown provenance" in doc


# --- gene-wide levels (cancer_type: null) -----------------------------------------


def _gene_wide(level="Px3", category="prognostic"):
    return {
        "cancer_type": None,
        "category": category,
        "level": level,
        "supporting_ids": [{"type": "pmid", "id": "90000003"}],
    }


def test_gene_wide_level_is_accepted_by_model_and_json_schema():
    record = _valid()
    record["decisions"]["levels"].append(_gene_wide())
    assert not list(_validator().iter_errors(record))
    levels = GeneAssessment.model_validate(record).decisions.levels
    assert levels[-1].cancer_type is None


def test_gene_wide_level_still_needs_the_key_and_one_per_category():
    record = _valid()
    level = _gene_wide()
    del level["cancer_type"]
    record["decisions"]["levels"].append(level)
    assert list(_validator().iter_errors(record))
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)
    record = _valid()
    record["decisions"]["levels"] += [_gene_wide("Px3"), _gene_wide("Px2")]
    with pytest.raises(ValidationError, match="twice"):
        GeneAssessment.model_validate(record)


def test_gene_wide_level_still_follows_the_ladder():
    record = _valid()
    record["decisions"]["levels"].append(_gene_wide("R1", "prognostic"))
    assert list(_validator().iter_errors(record))
    with pytest.raises(ValidationError):
        GeneAssessment.model_validate(record)


def test_gene_wide_levels_documented():
    doc = (ROOT / "docs" / "gene-assessment-format.md").read_text()
    assert "**gene-wide** level" in doc
