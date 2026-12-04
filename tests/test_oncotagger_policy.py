"""OncoTagger records in assessment mode: the blinding exemption and the class policy.

All records are SYNTHETIC: converted from tests/fixtures/oncotagger_export/
(invented SYNTHOT* genes), with the headline / blinding changed per test.
"""

from __future__ import annotations

import pytest

from src.models.gene_assessment import GeneAssessment
from src.pipeline import assessments
from src.pipeline import oncotagger_import as oi
from src.pipeline.assessments import build_index
from tests.oncotagger_fixture import build_tarball


@pytest.fixture(scope="module")
def oncotagger_records(tmp_path_factory) -> list[GeneAssessment]:
    path = build_tarball(tmp_path_factory.mktemp("export"))
    info = oi.export_info(path, oi.sha256_file(path))
    return sorted(oi.iter_assessments(path, info), key=lambda r: r.gene.symbol)


def _with(record: GeneAssessment, *, producer=None, blinding=None) -> GeneAssessment:
    data = record.model_dump(mode="json")
    if producer is not None:
        data["provenance"]["producer"] = producer
    if blinding is not None:
        data["provenance"]["blinding_mode"] = blinding
    return GeneAssessment.model_validate(data)


# --- blinding exemption --------------------------------------------------------


def test_default_blinding_gate_rejects_every_oncotagger_record(oncotagger_records):
    assert all(r.provenance.blinding_mode == "unknown" for r in oncotagger_records)
    index = build_index(oncotagger_records)
    assert len(index) == 0 and index.ignored == {"blinding_mode:unknown": 4}


def test_listed_producer_passes_only_with_unknown_blinding(oncotagger_records):
    one, two, three, four = oncotagger_records
    records = [
        one,  # oncotagger, unknown -> admitted
        _with(two, blinding="unblinded"),  # explicit non-full: still rejected
        _with(three, blinding="oncokb_blinded"),  # explicit non-full: still rejected
        _with(four, producer="other-assessor"),  # unknown, but producer not listed
    ]
    index = build_index(records, allow_unknown_blinding_producers=["oncotagger"])
    assert sorted(index.by_symbol) == ["SYNTHOT1"]
    assert index.ignored == {
        "blinding_mode:unblinded": 1,
        "blinding_mode:oncokb_blinded": 1,
        "blinding_mode:unknown": 1,
    }


def test_other_producers_listed_do_not_admit_oncotagger(oncotagger_records):
    index = build_index(oncotagger_records, allow_unknown_blinding_producers=["other-assessor"])
    assert len(index) == 0


def test_fully_blinded_records_pass_regardless_of_the_list(oncotagger_records):
    blinded = [_with(r, blinding="all_curated_blinded") for r in oncotagger_records]
    assert len(build_index(blinded)) == 4


def test_exemption_setting_is_parsed_and_used(monkeypatch, oncotagger_records, tmp_path):
    s = assessments.settings
    monkeypatch.setattr(s, "assessment_mode_allow_unknown_blinding_producers", " oncotagger , x ,")
    assert s.assessment_mode_allow_unknown_blinding_producers_list == ["oncotagger", "x"]
    path = tmp_path / "records.jsonl"
    path.write_text("".join(r.model_dump_json() + "\n" for r in oncotagger_records))
    monkeypatch.setattr(s, "assessment_mode_require_full_blinding", True)
    assessments._INDEX_CACHE.clear()
    try:
        assert len(assessments.get_assessment_index(str(path))) == 4
        # The setting is part of the cache signature: turning it off takes effect.
        monkeypatch.setattr(s, "assessment_mode_allow_unknown_blinding_producers", "")
        assert len(assessments.get_assessment_index(str(path))) == 0
    finally:
        assessments._INDEX_CACHE.clear()


def test_exemption_is_empty_by_default():
    from src.config import Settings

    # The field default (not Settings(), which would read the environment).
    assert Settings.model_fields["assessment_mode_allow_unknown_blinding_producers"].default == ""
