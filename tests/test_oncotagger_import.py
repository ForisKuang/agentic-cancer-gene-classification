"""OncoTagger export -> gene-assessment/1 converter (src/pipeline/oncotagger_import.py).

All data is SYNTHETIC (tests/fixtures/oncotagger_export/, invented SYNTHOT* genes).
No network, no database.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from src.models.gene_assessment import GeneAssessment
from src.pipeline import oncotagger_import as oi
from src.pipeline.assessments import build_index, read_assessments
from tests.oncotagger_fixture import TAG_MARKER, build_tarball

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_FILE = ROOT / "docs" / "schemas" / "gene-assessment.schema.json"


class _NonSeekable(io.RawIOBase):
    """A forward-only byte stream, like an HTTP download body."""

    def __init__(self, data: bytes):
        self._inner = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def readinto(self, buffer) -> int:
        chunk = self._inner.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)


@pytest.fixture
def tarball(tmp_path) -> Path:
    return build_tarball(tmp_path / "export")


def _convert(path: Path, stats=None) -> dict[str, GeneAssessment]:
    info = oi.export_info(path, oi.sha256_file(path))
    return {a.gene.symbol: a for a in oi.iter_assessments(path, info, stats)}


def test_fixture_puts_tsvs_after_gene_records_and_has_tags(tarball):
    with tarfile.open(tarball, "r:gz") as archive:
        names = archive.getnames()
    first_record = min(i for i, n in enumerate(names) if n.endswith(".json"))
    assert names.index("oncotagger_outputs_20261101/triage/classes/triage.tsv") > first_record
    assert (
        names.index("oncotagger_outputs_20261101/triage/gene_records/manifest.tsv") > first_record
    )
    assert any("/tags/" in n for n in names) and any("/site/" in n for n in names)


def test_converts_every_gene_using_forward_only_streams(tarball, monkeypatch):
    modes = []
    real_open = tarfile.open

    def spy(*args, **kwargs):
        modes.append(kwargs.get("mode", args[1] if len(args) > 1 else "r"))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(oi.tarfile, "open", spy)
    stats = oi.ConversionStats()
    records = _convert(tarball, stats)
    assert sorted(records) == ["SYNTHOT1", "SYNTHOT2", "SYNTHOT3", "SYNTHOT4"]
    assert modes == ["r|gz", "r|gz"]  # two streaming passes, never random access
    assert stats.records == 4 and stats.skipped == {}


def test_non_seekable_stream_is_spooled_and_hashed(tarball, tmp_path):
    data = tarball.read_bytes()
    with oi.materialize(_NonSeekable(data), str(tmp_path)) as (path, digest):
        assert path.read_bytes() == data
        assert digest == oi.sha256_file(tarball)
        info = oi.export_info(path, digest, file_name=tarball.name)
        assert len(list(oi.iter_assessments(path, info))) == 4
    assert not path.exists()  # spool removed


def test_every_record_validates_against_model_and_published_json_schema(tarball):
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA_FILE.read_text()))
    for record in _convert(tarball).values():
        data = json.loads(record.model_dump_json())
        assert not list(validator.iter_errors(data)), record.assessment_id
        assert GeneAssessment.model_validate(data) == record


def test_jsonl_output_obeys_file_level_rules(tarball, tmp_path):
    out = tmp_path / "out.jsonl"
    info = oi.export_info(tarball, oi.sha256_file(tarball))
    assert oi.write_jsonl(oi.iter_assessments(tarball, info), out) == 4
    records = read_assessments(out)
    index = build_index(records, require_full_blinding=False)
    assert len(index) == 4


def test_headline_from_triage_tsv_wins_over_gene_record_bucket(tarball):
    one = _convert(tarball)["SYNTHOT1"]  # record says II, triage.tsv headline Ib
    assert one.decisions.bucket.value == "I"
    assert one.decisions.bucket.subtypes == ["Ib"]
    assert "headline Ib" in one.decisions.bucket.rule
    assert "superseded" in one.decisions.bucket.rule
    assert one.decisions.cancer_relevant is True


def test_bucket_mapping_and_bucket_iv(tarball):
    records = _convert(tarball)
    assert records["SYNTHOT2"].decisions.bucket.value == "III"
    assert records["SYNTHOT2"].decisions.bucket.subtypes == ["IIIa"]
    assert records["SYNTHOT3"].decisions.bucket.value == "IV"
    assert records["SYNTHOT3"].decisions.cancer_relevant is False
    assert records["SYNTHOT4"].decisions.bucket.value == "II"


def test_retracted_abstract_is_dropped_everywhere(tarball):
    stats = oi.ConversionStats()
    one = _convert(tarball, stats)["SYNTHOT1"]
    dumped = one.model_dump_json()
    assert "91000009" not in dumped
    assert "91000009" not in one.provenance.pmids_considered
    assert stats.retracted_pmids_dropped == 1
    # Dx3 for BREAST rested only on the retracted PMID, so it is gone.
    assert not any(level.category == "diagnostic" for level in one.decisions.levels)
    assert stats.levels_without_ids == 1


@pytest.mark.parametrize(
    "item",
    [
        {"pmid": "1", "retracted": True},
        {"pmid": "1", "is_retracted": True},
        {"pmid": "1", "publication_types": ["Journal Article", "Retracted Publication"]},
        {"pmid": "1", "pub_types": "retracted publication"},
        {"pmid": "1", "title": "Retracted: something"},
        {"pmid": "1", "title": "  RETRACTED: something"},
        {"pmid": "1", "title": "[Retracted] something"},
    ],
)
def test_retraction_detector_markers(item):
    assert oi.is_retracted_item(item)


@pytest.mark.parametrize(
    "item",
    [
        {"pmid": "1", "title": "Study of retracted-protein binding"},
        {"pmid": "1", "retracted": False},
        {
            "pmid": "1",
            "publication_types": ["Retraction of Publication"],
        },  # the notice, not the paper
        {"pmid": "1"},
    ],
)
def test_retraction_detector_is_conservative(item):
    assert not oi.is_retracted_item(item)


def test_levels_take_highest_per_category_with_ids_and_traceable_detail(tarball):
    records = _convert(tarball)
    lung = {
        level.category: level
        for level in records["SYNTHOT1"].decisions.levels
        if level.cancer_type == "LUNG"
    }
    assert {c: lv.level for c, lv in lung.items()} == {
        "sensitivity": "3A",  # 3A beats 3B; 3A_candidate is not a decision
        "resistance": "R2",
        "prognostic": "Px2",
    }
    assert [(e.type, e.id) for e in lung["sensitivity"].supporting_ids] == [
        ("pmid", "91000001"),
        ("nct", "NCT91000001"),
    ]
    # Drug-label-driven alteration keeps its basis_detail source/rule.
    (skin,) = records["SYNTHOT4"].decisions.levels
    assert (skin.cancer_type, skin.category, skin.level) == ("SKIN", "sensitivity", "1")
    assert "source=fda_label" in skin.rule and "label-defined amplification" in skin.rule
    assert {e.type for e in skin.supporting_ids} == {"fda", "cdx"}


def test_typed_id_mapping():
    stats = oi.ConversionStats()
    assert oi._typed_id("PMID:123", stats) == {"type": "pmid", "id": "123"}
    assert oi._typed_id("NCT:NCT01234567", stats) == {"type": "nct", "id": "NCT01234567"}
    assert oi._typed_id("CDX:Assay|P120001", stats) == {"type": "cdx", "id": "Assay|P120001"}
    assert oi._typed_id("FDA:drugx", stats) == {"type": "fda", "id": "drugx"}
    assert oi._typed_id("FDAPGX:drugx", stats) == {"type": "fda", "id": "pgx:drugx"}
    assert oi._typed_id("https://example.org/a", stats) == {
        "type": "url",
        "id": "https://example.org/a",
    }
    assert oi._typed_id("GL:nccn:1", stats) is None
    assert oi._typed_id("PMID:abc", stats) is None
    assert stats.unrepresentable_ids == 2


def test_tags_and_site_never_leak_and_background_calls_stay_flagged(tarball):
    records = _convert(tarball)
    for record in records.values():
        dumped = record.model_dump_json()
        assert TAG_MARKER not in dumped
        assert all(call.consumed is False for call in record.flagged_calls)
        outside = record.model_dump(exclude={"flagged_calls"})
        assert "synthetic_oncogene_like" not in json.dumps(outside)
    one = records["SYNTHOT1"]
    assert [(c.name, c.value) for c in one.flagged_calls] == [
        ("triage:driver", "synthetic_oncogene_like")
    ]


def test_tags_dir_content_is_never_read(tmp_path):
    def poison(relative, data):
        # Unparseable tags/site would raise if anything read them.
        return b"\xff\xfe not json" if relative.startswith(("tags/", "site/")) else data

    path = build_tarball(tmp_path, mutate=poison, extra={"tags/genes/SYNTHOT1.json": b"{bad"})
    assert len(_convert(path)) == 4


def test_alias_noise_is_surfaced_as_flagged_call_not_filtered(tarball):
    two = _convert(tarball)["SYNTHOT2"]
    (call,) = two.flagged_calls
    assert call.name == "review:alias_noise"
    assert call.value[0]["id"] == "PMID:91000013"
    assert "alias collision" in call.value[0]["note"]
    assert "91000013" in two.provenance.pmids_considered  # no invented filtering


def test_provenance_unknowns_are_explicit_and_ids_follow_export(tarball):
    records = _convert(tarball)
    one = records["SYNTHOT1"]
    assert one.assessment_id == "oncotagger:20261101:HGNC:999101"
    assert one.provenance.producer == "oncotagger"
    assert one.provenance.run_id == "oncotagger_outputs_20261101:synthetic_run_a"
    assert one.provenance.model == "synthetic-extractor-model"
    assert one.provenance.unknown_fields() == [
        "produced_at",
        "code_version",
        "prompt_versions",
        "config_version",
        "blinding_mode",
        "literature_cutoff_date",
    ]
    assert one.decisions.actionable.value is None
    assert one.gene.aliases_searched == ["SOT1", "SYNTH-ONE"]
    assert one.synthetic is False  # mirrors a real export; the fixture data is invented
    four = records["SYNTHOT4"]  # no HGNC ID
    assert four.gene.hgnc_id is None
    assert four.assessment_id == "oncotagger:20261101:SYNTHOT4"


def test_gene_missing_from_triage_tsv_is_skipped(tmp_path):
    def drop_three(relative, data):
        if relative.endswith("triage.tsv"):
            return b"\n".join(
                line for line in data.split(b"\n") if not line.startswith(b"SYNTHOT3")
            )
        return data

    stats = oi.ConversionStats()
    records = _convert(build_tarball(tmp_path, mutate=drop_three), stats)
    assert "SYNTHOT3" not in records and len(records) == 3
    assert stats.skipped == {"not_in_triage_tsv": 1}


def test_duplicate_gene_record_is_skipped(tmp_path):
    dup = (
        Path(__file__).parent / "fixtures/oncotagger_export/triage/gene_records/"
        "protein_coding/genes/SYNTHOT1.json"
    ).read_bytes()
    path = build_tarball(tmp_path, extra={"triage/gene_records/ncrna/genes/SYNTHOT1.json": dup})
    stats = oi.ConversionStats()
    assert len(_convert(path, stats)) == 4
    assert stats.skipped == {"duplicate_gene": 1}


def test_missing_triage_tsv_rejects_the_export(tmp_path):
    path = build_tarball(
        tmp_path, mutate=lambda rel, data: None if rel.endswith("triage.tsv") else data
    )
    with pytest.raises(oi.OncoTaggerExportError, match="triage.tsv"):
        _convert(path)


def test_truncated_tarball_is_an_export_error(tarball, tmp_path):
    cut = tmp_path / "oncotagger_outputs_20261101.tar.gz"
    cut.write_bytes(tarball.read_bytes()[:200])
    with pytest.raises(oi.OncoTaggerExportError):
        _convert(cut)


def test_export_date_parsing():
    assert oi.export_date_from_name("/x/oncotagger_outputs_20261101.tar.gz") == "20261101"
    assert oi.export_date_from_name("oncotagger_outputs_2026110.tar.gz") is None
    assert oi.export_date_from_name("README_oncotagger_outputs_20261101.txt") is None
    with pytest.raises(oi.OncoTaggerExportError, match="export date"):
        oi.export_info(Path("export.tar.gz"), "0" * 64)
    assert oi.export_info(Path("export.tar.gz"), "0" * 64, export_date="20261231").export_id == (
        "oncotagger_outputs_20261231"
    )


def test_cli_writes_jsonl(tarball, tmp_path, capsys):
    out = tmp_path / "records.jsonl"
    assert oi.main(["--tarball", str(tarball), "--out", str(out)]) == 0
    assert len(read_assessments(out)) == 4
    summary = json.loads(capsys.readouterr().out)
    assert summary["export_id"] == "oncotagger_outputs_20261101"
    assert summary["conversion"]["records"] == 4


def test_cli_requires_an_output(tarball):
    with pytest.raises(SystemExit):
        oi.main(["--tarball", str(tarball)])


def test_cli_reports_missing_tarball(tmp_path, capsys):
    assert oi.main(["--tarball", str(tmp_path / "nope.tar.gz"), "--out", str(tmp_path / "o")]) == 2
    assert "not found" in capsys.readouterr().err
