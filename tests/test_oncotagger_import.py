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
from tests.oncotagger_fixture import TAG_MARKER, build_tarball, gene_record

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
    assert records["SYNTHOT2"].decisions.bucket.rule.startswith("SYNTHETIC: >=2 relevant")


def test_headline_is_stored_exactly_and_never_mixed_with_record_subtypes(tarball):
    records = _convert(tarball)
    # Every record carries exactly its triage.tsv headline as the only subtype.
    assert {g: r.decisions.bucket.subtypes for g, r in records.items()} == {
        "SYNTHOT1": ["Ib"],
        "SYNTHOT2": ["IIIa"],
        "SYNTHOT3": ["IV"],
        "SYNTHOT4": ["IIa"],
    }


def test_same_parent_subtype_disagreement_keeps_only_the_headline(tarball):
    stats = oi.ConversionStats()
    four = _convert(tarball, stats)["SYNTHOT4"]  # record II / IIb, triage.tsv headline IIa
    assert four.decisions.bucket.value == "II"
    assert four.decisions.bucket.subtypes == ["IIa"]
    assert "IIb" not in four.decisions.bucket.subtypes
    assert "superseded" in four.decisions.bucket.rule and "(IIb)" in four.decisions.bucket.rule
    assert stats.class_disagreements == 2  # SYNTHOT1 (II vs Ib) and SYNTHOT4 (IIb vs IIa)


@pytest.mark.parametrize(
    "record_class, subtypes, iii_subtype, headline, agrees",
    [
        # marker names only: the bucket decides
        ("I", ["synthetic_marker_a", "synthetic_marker_b"], None, "Ib", True),
        ("III", [], "synthetic_marker_c", "IIIa", True),
        # true bucket difference, with and without marker names
        ("II", ["synthetic_marker_a"], None, "Ib", False),
        ("III", [], None, "Ib", False),
        # true class-name difference inside one bucket
        ("I", ["Ia"], None, "Ib", False),
        ("III", [], "IIIb", "IIIa", False),
        # markers mixed with class names: only the class names are compared
        ("I", ["synthetic_marker_a", "Ib"], None, "Ib", True),
        ("I", ["synthetic_marker_a", "Ia"], None, "Ib", False),
    ],
)
def test_only_class_name_subtypes_count_for_class_agreement(
    record_class, subtypes, iii_subtype, headline, agrees
):
    record = gene_record("SYNTHOT1")
    record["four_class"].update(
        {"class": record_class, "class_i_ii_subtypes": subtypes, "class_iii_subtype": iii_subtype}
    )
    export = oi.ExportInfo("oncotagger_outputs_20261101", "20261101", "synthetic.tar.gz", "0" * 64)
    stats = oi.ConversionStats()
    bucket = oi.convert_record(record, {"headline": headline}, None, export, stats).decisions.bucket

    assert stats.class_disagreements == (0 if agrees else 1)
    assert ("superseded" in bucket.rule) is not agrees
    assert bucket.rule.startswith(record["four_class"]["rule"]) is agrees
    # The decision itself never depends on the record's own class or subtypes.
    assert bucket.value == oi.HEADLINE_TO_BUCKET[headline]
    assert bucket.subtypes == [headline]
    baseline = oi.convert_record(
        gene_record("SYNTHOT1"), {"headline": headline}, None, export
    ).decisions.bucket
    assert bucket.supporting_ids == baseline.supporting_ids and bucket.supporting_ids


def test_retracted_abstract_is_dropped_everywhere(tarball):
    stats = oi.ConversionStats()
    records = _convert(tarball, stats)
    one = records["SYNTHOT1"]
    dumped = "".join(r.model_dump_json() for r in records.values())
    assert "91000009" not in dumped
    assert "91000009" not in one.provenance.pmids_considered
    assert stats.retracted_pmids_dropped == 1
    # The retracted basis_detail entry and its review leave no trace; the
    # surviving entry at the same level is still rendered.
    for marker in (
        "RETRACTED_DETAIL_RULE_MARKER",
        "RETRACTED_DETAIL_ALTERATION_MARKER",
        "synthdrug9",
        "RETRACTED_REVIEW_MARKER",
    ):
        assert marker not in dumped
    (lung_3a,) = [
        lv for lv in one.decisions.levels if lv.cancer_type == "LUNG" and lv.level == "3A"
    ]
    assert "source=PMID:91000001" in lung_3a.rule and "phase 2 response" in lung_3a.rule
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
        {"pmid": "1", "title": " [RETRACTED]Something"},
        {"pmid": "1", "title": "[Retracted: something]"},
        {"pmid": "1", "title": "[Retracted. Something]"},
        {"pmid": "1", "title": "[Retracted \u2013 something]"},
        {"pmid": "1", "title": "[Retracted Publication] something"},
        {"pmid": "1", "title": "[Retracted paper] something"},
        {"pmid": "1", "title": "[Retracted article: something]"},
        {"pmid": "1", "title": "[Retracted] Articles on something"},
        {"pmid": "1", "title": "Retracted Article: something"},
        {"pmid": "1", "title": "RETRACTED ARTICLE: something"},
        {"pmid": "1", "title": "Retracted Note: something"},
        {"pmid": "1", "title": " [RETRACTED ARTICLE] something"},
        {"pmid": "1", "title": "(Retracted  article) something"},
        {"pmid": "1", "title": "Retracted note. Something"},
        {"pmid": "1", "title": "Retracted Article \u2013 something"},
        {"pmid": "1", "title": "Retracted Article"},
    ],
)
def test_retraction_detector_markers(item):
    assert oi.is_retracted_item(item)


@pytest.mark.parametrize(
    "item",
    [
        {"pmid": "1", "title": "Study of retracted-protein binding"},
        {"pmid": "1", "title": "Retracted articles in oncology: a survey"},
        {"pmid": "1", "title": "[Retracted articles in oncology: a review]"},
        {"pmid": "1", "title": "[Retracted publications: a survey]"},
        {"pmid": "1", "title": "[Retracted papers]"},
        {"pmid": "1", "title": "[Retracted paper citations persist for years]"},
        {"pmid": "1", "title": "[Retracted-protein binding in SYNTHETIC cells]"},
        {"pmid": "1", "title": "[Retraction] something"},  # the notice, not the paper
        {"pmid": "1", "title": "Retracted article citations persist for years"},
        {"pmid": "1", "title": "Retracted article-level metrics"},
        {"pmid": "1", "title": "Retracted notes and their readers"},
        {"pmid": "1", "title": "Why cite a retracted article: a survey"},
        {"pmid": "1", "title": "SYNTHETIC study of the retracted state"},
        {"pmid": "1", "title": "Retraction Note: something"},  # the notice, not the paper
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
    (skin,) = [lv for lv in records["SYNTHOT4"].decisions.levels if lv.cancer_type]
    assert (skin.cancer_type, skin.category, skin.level) == ("SKIN", "sensitivity", "1")
    assert "source=fda_label" in skin.rule and "label-defined amplification" in skin.rule
    assert {e.type for e in skin.supporting_ids} == {"fda", "cdx"}


def test_gene_wide_levels_are_kept_with_ids(tarball):
    records = _convert(tarball)
    two = {(lv.cancer_type, lv.category): lv for lv in records["SYNTHOT2"].decisions.levels}
    # Px3 is gene-wide only: there is no per-cancer-type prognostic entry.
    assert not any(ct for ct, cat in two if cat == "prognostic")
    px3 = two[(None, "prognostic")]
    assert px3.level == "Px3"
    assert [(e.type, e.id) for e in px3.supporting_ids] == [("pmid", "91000012")]
    assert "highest_prognostic_level=Px3" in px3.rule and "gate_pass=true" in px3.rule
    functional = two[(None, "functional")]
    assert functional.level == "F3"
    assert '"tumor_suppressive": 1' in functional.rule  # functional_direction kept
    one = {(lv.cancer_type, lv.category): lv.level for lv in records["SYNTHOT1"].decisions.levels}
    assert {k: v for k, v in one.items() if k[0] is None} == {
        (None, "sensitivity"): "3A",
        (None, "resistance"): "R2",
        (None, "prognostic"): "Px2",
        (None, "functional"): "F2",
    }
    assert records["SYNTHOT3"].decisions.levels == []  # IV: no levels at all


def test_gene_wide_levels_survive_without_per_cancer_type_block(tmp_path):
    def strip_per_type(relative, data):
        if relative.endswith("SYNTHOT2.json"):
            record = json.loads(data)
            del record["per_cancer_type_level1"]
            return json.dumps(record).encode()
        return data

    two = _convert(build_tarball(tmp_path, mutate=strip_per_type))["SYNTHOT2"]
    assert {(lv.cancer_type, lv.level) for lv in two.decisions.levels} == {
        (None, "F3"),
        (None, "Px3"),
    }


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
    # Its only alias-noise review cites the retracted PMID, so it is gone too.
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


@pytest.mark.parametrize("note", [
    "SYNTHETIC: SOT1 names something else here; the alias match is wrong.",
    "SYNTHETIC: SOT1 is an alias of SYNTHOT1, so the match is right.",
])  # fmt: skip
def test_alias_note_is_only_an_annotation(tmp_path, note):
    """The real export's shape: free text in review.note, no structured marker. Noting an alias on
    a paper that supports the class and levels changes nothing but flagged_calls."""
    def review(text):
        def change(record):
            record["reviewed"] = [{
                "source": "abstract", "id": "PMID:91000001", "title": "SYNTHETIC", "weight": 1.0,
                "quality": "high",
                "review": {"directness": "incidental", "design_fit": "insufficient",
                           "independence": "independent", "overstatement": "none", "note": text},
            }]
        return _mutate_record("SYNTHOT1", change)

    plain = _convert(build_tarball(tmp_path / "plain", mutate=review("No remarks.")))["SYNTHOT1"]
    noted = _convert(build_tarball(tmp_path / "noted", mutate=review(note)))["SYNTHOT1"]
    (call,) = [c for c in noted.flagged_calls if c.name == "review:alias_noise"]
    assert call.value == [{"source": "abstract", "id": "PMID:91000001", "note": note}]
    assert not [c for c in plain.flagged_calls if c.name == "review:alias_noise"]
    assert "91000001" in noted.supporting_pmids()
    assert noted.model_dump(exclude={"flagged_calls"}) == plain.model_dump(exclude={"flagged_calls"})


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
    assert records["SYNTHOT3"].provenance.run_id == "oncotagger_outputs_20261101:synthetic_run_b"
    four = records["SYNTHOT4"]  # no HGNC ID
    assert four.gene.hgnc_id is None
    assert four.assessment_id == "oncotagger:20261101:SYNTHOT4"


def _mutate_record(gene: str, change):
    def mutate(relative, data):
        if relative.endswith(f"/{gene}.json"):
            record = json.loads(data)
            change(record)
            return json.dumps(record).encode()
        return data

    return mutate


def _drop_triage_row(gene: str):
    def mutate(relative, data):
        if relative.endswith("triage.tsv"):
            return b"\n".join(x for x in data.split(b"\n") if not x.startswith(gene.encode()))
        return data

    return mutate


def _set_headline(gene: str, headline: str):
    def mutate(relative, data):
        if relative.endswith("triage.tsv"):
            lines = []
            for line in data.decode().split("\n"):
                cells = line.split("\t")
                if cells[0] == gene:
                    cells[4] = headline
                lines.append("\t".join(cells))
            return "\n".join(lines).encode()
        return data

    return mutate


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (_drop_triage_row("SYNTHOT3"), "not_in_triage_tsv"),
        (_set_headline("SYNTHOT3", ""), "unknown_headline"),
        (_set_headline("SYNTHOT3", "V"), "unknown_headline"),
        (_mutate_record("SYNTHOT3", lambda r: r.update(hgnc_id="HGNC-1")), "malformed_hgnc_id"),
        (_mutate_record("SYNTHOT3", lambda r: r.update(gene="")), "no_gene_symbol"),
        (
            lambda rel, data: b"{not json" if rel.endswith("/SYNTHOT3.json") else data,
            "unparseable_json",
        ),
        (lambda rel, data: b"[1]" if rel.endswith("/SYNTHOT3.json") else data, "not_a_json_object"),
        (
            lambda rel, data: None if rel.endswith("/SYNTHOT3.json") else data,
            "no_gene_record",
        ),
        (
            # cancer_type_vocabulary longer than the model's 64 characters
            _mutate_record("SYNTHOT3", lambda r: r.update(vocabulary="v" * 65)),
            "invalid_record",
        ),
    ],
)
def test_any_unreconcilable_gene_fails_the_whole_export(tmp_path, mutate, reason):
    path = build_tarball(tmp_path, mutate=mutate)
    with pytest.raises(oi.GeneReconcileError) as excinfo:
        _convert(path)
    assert excinfo.value.reason == reason


def test_exact_duplicate_record_is_tolerated(tmp_path):
    dup = (
        Path(__file__).parent / "fixtures/oncotagger_export/triage/gene_records/"
        "protein_coding/genes/SYNTHOT1.json"
    ).read_bytes()
    path = build_tarball(tmp_path, extra={"triage/gene_records/ncrna/genes/SYNTHOT1.json": dup})
    stats = oi.ConversionStats()
    assert len(_convert(path, stats)) == 4
    assert stats.skipped == {"exact_duplicate": 1}


def test_conflicting_duplicate_record_fails(tmp_path):
    record = gene_record("SYNTHOT1")
    record["bucket"] = "III"
    path = build_tarball(
        tmp_path,
        extra={"triage/gene_records/ncrna/genes/SYNTHOT1.json": json.dumps(record).encode()},
    )
    with pytest.raises(oi.GeneReconcileError, match="conflicting_duplicate_records"):
        _convert(path)


def test_same_hgnc_id_on_two_symbols_fails(tmp_path):
    path = build_tarball(
        tmp_path, mutate=_mutate_record("SYNTHOT2", lambda r: r.update(hgnc_id="HGNC:999101"))
    )
    with pytest.raises(oi.GeneReconcileError, match="conflicting_duplicate_records"):
        _convert(path)


def test_cli_leaves_no_jsonl_when_one_gene_is_bad(tmp_path, capsys):
    path = build_tarball(tmp_path, mutate=_set_headline("SYNTHOT4", "IIc"))
    out = tmp_path / "records.jsonl"
    assert oi.main(["--tarball", str(path), "--out", str(out)]) == 2
    assert "unknown_headline" in capsys.readouterr().err
    assert not out.exists()
    assert list(tmp_path.glob("records.jsonl*")) == []  # no .partial either


def test_record_run_id_is_stripped_and_blank_falls_back_to_manifest(tmp_path):
    def change(record):
        record["run_id"] = "   "
        del record["model_id"]

    records = _convert(build_tarball(tmp_path, mutate=_mutate_record("SYNTHOT2", change)))
    assert records["SYNTHOT2"].provenance.run_id == "oncotagger_outputs_20261101:synthetic_run_a"
    assert records["SYNTHOT2"].provenance.model == "unknown"

    def padded(relative, data):
        if relative.endswith("manifest.tsv"):
            return data.replace(b"\tsynthetic_run_b\t", b"\t  synthetic_run_b \t")
        return data

    path = build_tarball(
        tmp_path / "padded",
        mutate=lambda rel, data: padded(
            rel, _mutate_record("SYNTHOT3", lambda r: r.update(run_id=None))(rel, data)
        ),
    )
    assert _convert(path)["SYNTHOT3"].provenance.run_id == (
        "oncotagger_outputs_20261101:synthetic_run_b"
    )


def test_tar_walk_does_not_keep_member_headers(tmp_path, monkeypatch):
    """Emulate Python < 3.13, where next() caches every header even in stream mode."""
    real_next = oi.tarfile.TarFile.next

    def caching_next(self):
        member = real_next(self)
        if member is not None:
            self.members.append(member)
        return member

    monkeypatch.setattr(oi.tarfile.TarFile, "next", caching_next)
    extra = {f"triage/scores/synthetic_{i:04d}.txt": b"x" for i in range(3000)}
    path = build_tarball(tmp_path, extra=extra)
    held = []
    for _relative, archive, _member in oi._iter_members(path):
        held.append(len(archive.members))
    assert len(held) > 3000
    assert max(held) == 0
    assert len(_convert(path)) == 4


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


def test_assessment_mode_renders_gene_wide_levels(tarball):
    from src.pipeline import assessment_mode

    two = _convert(tarball)["SYNTHOT2"]
    block = "\n".join(assessment_mode._verdict_block(two))
    assert "prognostic Px3 gene-wide (no specific cancer type)" in block
    assert "any cancer type" not in block
    external = assessment_mode._external_assessment(two, status="complete")
    assert any(lv["cancer_type"] is None for lv in external["levels"])


# --- round 2: duplicates (raw bytes, TSV rows, TSV members) ---------------------


def _record_bytes(gene: str) -> bytes:
    (path,) = (Path(__file__).parent / "fixtures/oncotagger_export").rglob(f"genes/{gene}.json")
    return path.read_bytes()


def test_duplicate_differing_only_in_whitespace_is_rejected(tmp_path):
    original = _record_bytes("SYNTHOT1")
    # Same JSON value, different bytes: no longer an "exact" duplicate.
    reformatted = json.dumps(json.loads(original), separators=(",", ":")).encode()
    assert json.loads(reformatted) == json.loads(original) and reformatted != original
    path = build_tarball(
        tmp_path, extra={"triage/gene_records/ncrna/genes/SYNTHOT1.json": reformatted}
    )
    with pytest.raises(oi.GeneReconcileError) as excinfo:
        _convert(path)
    assert excinfo.value.reason == "conflicting_duplicate_records"


def _append_triage_row(gene: str, headline: str):
    def mutate(relative, data):
        if relative.endswith("triage.tsv"):
            for line in data.decode().split("\n"):
                cells = line.split("\t")
                if cells[0] == gene:
                    cells[4] = headline
                    return data.rstrip(b"\n") + b"\n" + "\t".join(cells).encode() + b"\n"
        return data

    return mutate


def test_conflicting_headlines_for_one_gene_reject_the_export(tmp_path):
    path = build_tarball(tmp_path, mutate=_append_triage_row("SYNTHOT3", "IIIb"))
    with pytest.raises(oi.OncoTaggerExportError, match="conflicting duplicate rows.*SYNTHOT3"):
        _convert(path)


def test_conflicting_manifest_rows_reject_the_export(tmp_path):
    def mutate(relative, data):
        if relative.endswith("manifest.tsv"):
            lines = data.decode().rstrip("\n").split("\n")
            row = next(line for line in lines if line.startswith("SYNTHOT2\t"))
            cells = row.split("\t")
            cells[2] = "synthetic_other_run"
            return ("\n".join(lines + ["\t".join(cells)]) + "\n").encode()
        return data

    with pytest.raises(oi.OncoTaggerExportError, match="manifest.tsv: conflicting"):
        _convert(build_tarball(tmp_path, mutate=mutate))


def test_identical_repeated_triage_row_is_tolerated(tmp_path):
    path = build_tarball(tmp_path, mutate=_append_triage_row("SYNTHOT3", "IV"))
    records = _convert(path)
    assert records["SYNTHOT3"].decisions.bucket.subtypes == ["IV"]


def test_repeated_tsv_member_only_if_byte_identical(tmp_path):
    triage = Path(__file__).parent / "fixtures/oncotagger_export/triage/classes/triage.tsv"
    same = build_tarball(tmp_path / "same", extra={oi.TRIAGE_TSV: triage.read_bytes()})
    assert len(_convert(same)) == 4
    changed = triage.read_bytes().replace(b"\tIV\t", b"\tIIIc\t", 1)
    assert changed != triage.read_bytes()
    different = build_tarball(tmp_path / "diff", extra={oi.TRIAGE_TSV: changed})
    with pytest.raises(oi.OncoTaggerExportError, match="appears twice with different content"):
        _convert(different)


# --- round 2: retraction is export-wide and reference forms are normalised -----


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "91000009"},
        {"id": 91000009},
        {"id": "PMID:91000009"},
        {"id": "pmid: 91000009"},
        {"pmid": 91000009},
        {"pmids": ["91000001", "91000009"]},
        {"source": "PMID 91000009"},
        {"evidence": {"pmid": "91000009"}},
        {"evidence": [{"source": "synthetic", "ids": ["PMID:91000009"]}]},
        {"references": [{"citation": {"id": 91000009}}]},
    ],
)
def test_referenced_pmids_accepts_every_reference_form(entry):
    assert "91000009" in oi._referenced_pmids(entry)


def test_referenced_pmids_ignores_numbers_that_are_not_pmid_references():
    assert oi._referenced_pmids({"weight": 91000009, "rule": "PMID:91000009 in prose"}) == set()
    assert oi._referenced_pmids({"source": "91000009"}) == set()  # bare number, not an id key
    assert oi._referenced_pmids({"id": True}) == set()


def _cite_retracted_pmid_without_marker(record):
    """SYNTHOT2 cites PMID 91000009, which only SYNTHOT1 marks as retracted."""
    record["items"]["abstracts"].append(
        {"pmid": "91000009", "title": "SYNTHETIC copy WITHOUT the retraction marker"}
    )
    record["basis"]["F3"].append("PMID:91000009")
    record["four_class"]["basis"]["functional"].append("PMID:91000009")
    record["basis_detail"] = {
        "F3": [
            {
                "source": "synthetic",
                "rule": "SYNTHETIC GLOBAL_RETRACTED_DETAIL_MARKER",
                "evidence": {"pmid": 91000009},
            },
            {"source": "PMID:91000011", "rule": "SYNTHETIC surviving detail"},
        ]
    }
    record["reviewed"] += [
        {
            "id": "91000009",  # bare numeric review id
            "source": "abstract",
            "review": {"note": "SYNTHETIC alias GLOBAL_RETRACTED_REVIEW_MARKER"},
        },
        {
            "id": 91000009,
            "source": "abstract",
            "review": {"note": "SYNTHETIC alias GLOBAL_RETRACTED_REVIEW_MARKER_2"},
        },
    ]


def test_pmid_retracted_in_one_gene_is_dropped_from_every_gene(tmp_path):
    path = build_tarball(
        tmp_path, mutate=_mutate_record("SYNTHOT2", _cite_retracted_pmid_without_marker)
    )
    stats = oi.ConversionStats()
    records = _convert(path, stats)
    two = records["SYNTHOT2"]
    dumped = two.model_dump_json()
    assert "91000009" not in dumped
    for marker in ("GLOBAL_RETRACTED_DETAIL_MARKER", "GLOBAL_RETRACTED_REVIEW_MARKER"):
        assert marker not in dumped
    assert "SYNTHETIC surviving detail" in dumped
    assert "91000011" in two.provenance.pmids_considered
    # The original alias-noise review (PMID 91000013) is still flagged.
    (noise,) = [c for c in two.flagged_calls if c.name == "review:alias_noise"]
    assert [entry["id"] for entry in noise.value] == ["PMID:91000013"]
    # Counted once per gene whose own abstracts cite it: SYNTHOT1 and SYNTHOT2.
    assert stats.retracted_pmids_dropped == 2


@pytest.mark.parametrize("title", ["RETRACTED ARTICLE: SYNTHETIC x", "Retracted Note: SYNTHETIC x"])
def test_retracted_article_title_drops_the_pmid_from_every_gene(tmp_path, title):
    """The title is the only marker the real export has; here SYNTHOT1 carries it."""
    def retitle(record):
        for item in record["items"]["abstracts"]:
            if item["pmid"] == "91000009":
                for key in ("retracted", "is_retracted", "publication_types", "pub_types"):
                    item.pop(key, None)
                item["title"] = title

    marked = _mutate_record("SYNTHOT1", retitle)
    citing = _mutate_record("SYNTHOT2", _cite_retracted_pmid_without_marker)
    path = build_tarball(tmp_path, mutate=lambda rel, data: citing(rel, marked(rel, data)))
    assert all("91000009" not in r.model_dump_json() for r in _convert(path).values())


def test_retraction_marker_after_the_citing_gene_still_applies(tmp_path):
    """Order-independent: pass 1 sees every record before pass 2 converts any."""
    path = build_tarball(
        tmp_path, mutate=_mutate_record("SYNTHOT2", _cite_retracted_pmid_without_marker)
    )
    with tarfile.open(path, "r:gz") as archive:
        names = [n for n in archive.getnames() if n.endswith(".json")]
    assert names.index(next(n for n in names if "SYNTHOT2" in n)) > names.index(
        next(n for n in names if "SYNTHOT1" in n)
    )
    # Move SYNTHOT1 (the marker) after SYNTHOT2 by re-adding it last as an exact copy.
    reordered = build_tarball(
        tmp_path / "reordered",
        mutate=lambda rel, data: (
            None
            if rel == "triage/gene_records/protein_coding/genes/SYNTHOT1.json"
            else _mutate_record("SYNTHOT2", _cite_retracted_pmid_without_marker)(rel, data)
        ),
        # The marker record now comes last (another subfolder, same bytes).
        extra={"triage/gene_records/ncrna/genes/SYNTHOT1.json": _record_bytes("SYNTHOT1")},
    )
    assert "91000009" not in _convert(reordered)["SYNTHOT2"].model_dump_json()


# --- round 2: the JSONL is promoted only after MySQL publishes -----------------


class _FakeLoadStore:
    """Stands in for AssessmentStore in _load_mysql; no database."""

    mode = "loaded"

    @classmethod
    async def create(cls):
        return cls()

    async def ensure_schema(self):
        pass

    async def close(self):
        pass

    async def load_export(self, info, records, *, accept_large_change=None):
        from src.pipeline.assessment_store import LoadResult

        consumed = list(records)  # the JSONL temp file is now fully written
        if self.mode == "publish_fails":
            raise RuntimeError("synthetic failure in the final RENAME TABLE")
        return LoadResult(info.export_id, "loaded", len(consumed))


@pytest.mark.parametrize("mode", ["loaded", "publish_fails"])
def test_cli_out_is_renamed_only_after_publication(tarball, tmp_path, monkeypatch, mode):
    from src.pipeline import assessment_store

    monkeypatch.setattr(_FakeLoadStore, "mode", mode)
    monkeypatch.setattr(assessment_store, "AssessmentStore", _FakeLoadStore)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = out_dir / "records.jsonl"
    out.write_text("PREVIOUS\n")
    argv = ["--tarball", str(tarball), "--load-mysql", "--out", str(out)]
    if mode == "loaded":
        assert oi.main(argv) == 0
        assert len(out.read_text().splitlines()) == 4
    else:
        with pytest.raises(RuntimeError, match="synthetic failure"):
            oi.main(argv)
        assert out.read_text() == "PREVIOUS\n"
    assert sorted(p.name for p in out_dir.iterdir()) == ["records.jsonl"]  # no temp left


def test_write_jsonl_uses_a_unique_temp_and_keeps_out_on_failure(tarball, tmp_path):
    out = tmp_path / "records.jsonl"
    out.write_text("PREVIOUS\n")
    # A stale "<out>.partial" from some other writer is neither used nor removed.
    other = tmp_path / "records.jsonl.partial"
    other.write_text("SOMEONE ELSE'S FILE\n")
    info = oi.export_info(tarball, oi.sha256_file(tarball))

    def failing():
        yield from list(oi.iter_assessments(tarball, info))[:2]
        raise RuntimeError("synthetic conversion failure")

    with pytest.raises(RuntimeError):
        oi.write_jsonl(failing(), out)
    assert out.read_text() == "PREVIOUS\n"
    assert other.read_text() == "SOMEONE ELSE'S FILE\n"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".")) == []
    assert oi.write_jsonl(oi.iter_assessments(tarball, info), out) == 4
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "export",
        "records.jsonl",
        "records.jsonl.partial",
    ]


# --- scores.tsv (database columns only) ------------------------------------------

SCORES_TSV_FILE = Path(__file__).parent / "fixtures/oncotagger_export/triage/scores/scores.tsv"
OLDER_HEADER = {
    "stream1_score": "s1_score",
    "stream2_score": "s2_score",
    "central_score": "central",
}
V10_HEADER = {column: f"{column}_v10" for column in OLDER_HEADER}


def _scores_mutation(change):
    def mutate(relative, data):
        return change(data) if relative == oi.SCORES_TSV else data

    return mutate


def _older_header(data: bytes) -> bytes:
    header, rest = data.split(b"\n", 1)
    cells = [OLDER_HEADER.get(c, c) for c in header.decode().split("\t")]
    # The older runs also had s1_strength / s2_strength columns.
    return ("\t".join(cells + ["s1_strength"]) + "\n").encode() + b"".join(
        line + b"\tsynthetic\n" for line in rest.rstrip(b"\n").split(b"\n")
    )


def _v10_header(data: bytes) -> bytes:
    header, rest = data.split(b"\n", 1)
    cells = [V10_HEADER.get(c, c) for c in header.decode().split("\t")]
    return "\t".join(cells).encode() + b"\n" + rest


def _scored(path: Path, stats=None) -> dict:
    info = oi.export_info(path, oi.sha256_file(path))
    return {a.gene.symbol: s for a, s in oi.iter_scored_assessments(path, info, stats)}


def test_fixture_puts_scores_tsv_after_the_gene_records(tarball):
    with tarfile.open(tarball, "r:gz") as archive:
        names = archive.getnames()
    last_record = max(i for i, n in enumerate(names) if n.endswith(".json"))
    assert names.index(f"oncotagger_outputs_20261101/{oi.SCORES_TSV}") > last_record


@pytest.mark.parametrize(
    ("change", "header"),
    [
        (None, b"gene\tstream1_score\tstream2_score\tcentral_score\t"),
        (_older_header, b"gene\ts1_score\ts2_score\tcentral\t"),
        (_v10_header, b"gene\tstream1_score_v10\tstream2_score_v10\tcentral_score_v10\t"),
    ],
    ids=["dec3", "older", "dec10_v10"],
)
def test_scores_are_read_for_the_right_gene_in_every_header_variant(tmp_path, change, header):
    mutate = _scores_mutation(change) if change else None
    built = build_tarball(tmp_path, mutate=mutate)
    with tarfile.open(built, "r:gz") as archive:
        member = archive.extractfile(f"oncotagger_outputs_20261101/{oi.SCORES_TSV}")
        assert member.read().startswith(header)
    path = build_tarball(tmp_path, mutate=mutate)
    stats = oi.ConversionStats()
    scores = _scored(path, stats)
    assert scores["SYNTHOT1"] == oi.GeneScores(0.9123, 0.8876, 0.93456789)
    assert scores["SYNTHOT2"] == oi.GeneScores(0.51, None, 0.4721)  # NA -> NULL
    assert scores["SYNTHOT3"] == oi.GeneScores(0.02, None, 0.0312)  # blank -> NULL
    assert scores["SYNTHOT4"] == oi.NO_SCORES  # no row
    assert "SYNTHOTX9" not in scores  # not in triage.tsv: ignored ...
    assert stats.score_rows_not_in_triage == 1  # ... and counted
    assert stats.genes_without_scores == 1
    assert stats.as_dict()["genes_without_scores"] == 1


def test_missing_scores_tsv_gives_nulls_and_succeeds(tmp_path):
    path = build_tarball(tmp_path, mutate=_scores_mutation(lambda data: None))
    stats = oi.ConversionStats()
    scores = _scored(path, stats)
    assert sorted(scores) == ["SYNTHOT1", "SYNTHOT2", "SYNTHOT3", "SYNTHOT4"]
    assert set(scores.values()) == {oi.NO_SCORES}
    assert stats.genes_without_scores == 4 and stats.score_rows_not_in_triage == 0


@pytest.mark.parametrize("value", ["nan", "NaN", "na", "NA", " ", ""])
def test_null_score_spellings(value):
    assert oi.gene_scores("G", {"c": value}, {"central_score": "c"}) == oi.NO_SCORES


@pytest.mark.parametrize(
    "header",
    [
        "gene\tscore1\tscore2\tcentral_score",  # neither variant complete
        "gene\ts1_score\tstream2_score\tcentral",  # a mix is neither
        "gene\tstream1_score\tstream2_score\tcentral_score\ts1_score\ts2_score\tcentral",  # both
        "gene\tstream1_score_v10\tstream2_score_v10\tcentral_score",  # v10 mixed with Dec-3
        "gene\tstream1_score_v10\tstream2_score_v10",  # v10 incomplete
        "gene\tstream1_score\tstream2_score\tcentral_score\tcentral_score_v10",  # extra v10 column
        "gene\tstream1_score_v11\tstream2_score_v11\tcentral_score_v11",  # no wildcard suffixes
        "gene\tstream1_score_V10\tstream2_score_V10\tcentral_score_V10",  # exact spelling only
    ],
)
def test_unknown_score_headers_fail_naming_the_headers(tmp_path, header):
    def change(data):
        rows = data.decode().rstrip("\n").split("\n")[1:]
        width = len(header.split("\t"))
        padded = ["\t".join((r.split("\t") + [""] * width)[:width]) for r in rows]
        return ("\n".join([header, *padded]) + "\n").encode()

    path = build_tarball(tmp_path, mutate=_scores_mutation(change))
    with pytest.raises(oi.OncoTaggerExportError) as excinfo:
        _convert(path)
    message = str(excinfo.value)
    assert "scores.tsv" in message and "headers found: " + header.replace("\t", ", ") in message


@pytest.mark.parametrize("value", ["1.5", "-0.1", "1.0001", "inf", "high", "0,5"])
def test_out_of_range_or_non_numeric_score_fails(tmp_path, value):
    path = build_tarball(
        tmp_path,
        mutate=_scores_mutation(lambda data: data.replace(b"0.4721", value.encode())),
    )
    with pytest.raises(oi.GeneReconcileError) as excinfo:
        _convert(path)
    assert excinfo.value.gene == "SYNTHOT2" and excinfo.value.reason == "invalid_score"


def test_score_bounds_are_inclusive(tmp_path):
    def change(data):
        return data.replace(b"0.93456789", b"1").replace(b"0.0312", b"0.0")

    scores = _scored(build_tarball(tmp_path, mutate=_scores_mutation(change)))
    assert scores["SYNTHOT1"].central_score == 1.0 and scores["SYNTHOT3"].central_score == 0.0


def test_conflicting_duplicate_score_rows_fail(tmp_path):
    def change(data):
        return data + b"SYNTHOT2\t0.5100\tNA\t0.4999\tsynthetic\tSYNTHETIC\n"

    path = build_tarball(tmp_path, mutate=_scores_mutation(change))
    with pytest.raises(oi.OncoTaggerExportError, match="scores.tsv: conflicting.*SYNTHOT2"):
        _convert(path)


def test_identical_duplicate_score_row_is_tolerated(tmp_path):
    def change(data):
        return data + b"SYNTHOT2\t0.5100\tNA\t0.4721\tsynthetic\tSYNTHETIC\n"

    scores = _scored(build_tarball(tmp_path, mutate=_scores_mutation(change)))
    assert scores["SYNTHOT2"] == oi.GeneScores(0.51, None, 0.4721)


def test_repeated_scores_member_must_be_byte_identical(tmp_path):
    same = build_tarball(tmp_path / "same", extra={oi.SCORES_TSV: SCORES_TSV_FILE.read_bytes()})
    assert len(_scored(same)) == 4
    changed = SCORES_TSV_FILE.read_bytes().replace(b"0.4721", b"0.4722")
    different = build_tarball(tmp_path / "diff", extra={oi.SCORES_TSV: changed})
    with pytest.raises(oi.OncoTaggerExportError, match="appears twice with different content"):
        _convert(different)


def test_jsonl_is_byte_identical_with_and_without_scores_tsv(tmp_path):
    with_scores = build_tarball(tmp_path / "with")
    without = build_tarball(tmp_path / "without", mutate=_scores_mutation(lambda data: None))
    outputs = []
    for path in (with_scores, without):
        out = path.parent / "records.jsonl"
        assert oi.main(["--tarball", str(path), "--out", str(out)]) == 0
        outputs.append(out.read_bytes())
    assert outputs[0] == outputs[1]
    assert b"score" not in outputs[0].lower().replace(b"source_scores", b"")
    # iter_assessments still yields bare gene-assessment/1 records.
    info = oi.export_info(with_scores, oi.sha256_file(with_scores))
    assert all(isinstance(r, GeneAssessment) for r in oi.iter_assessments(with_scores, info))


# --- round 3: ambiguous headers, exact score range, row width, durable JSONL -----


def _replace_header(data: bytes, header: str) -> bytes:
    """New header; rows padded/trimmed to its width (blank cells)."""
    width = len(header.split("\t"))
    rows = data.decode().rstrip("\n").split("\n")[1:]
    rows = ["\t".join((r.split("\t") + [""] * width)[:width]) for r in rows]
    return ("\n".join([header, *rows]) + "\n").encode()


@pytest.mark.parametrize(
    "header",
    [
        # a repeated central_score: DictReader would silently keep the last one
        "gene\tstream1_score\tstream2_score\tcentral_score\tcentral_score",
        # a full modern family plus one old alias
        "gene\tstream1_score\tstream2_score\tcentral_score\tcentral",
        # a full old family plus one modern name
        "gene\ts1_score\ts2_score\tcentral\tstream1_score",
    ],
)
def test_ambiguous_score_headers_are_rejected(tmp_path, header):
    change = _scores_mutation(lambda data: _replace_header(data, header))
    with pytest.raises(oi.OncoTaggerExportError, match="scores.tsv: (repeated|has columns)"):
        _convert(build_tarball(tmp_path, mutate=change))


def test_unrelated_extra_score_columns_are_accepted(tmp_path):
    header = "gene\ts1_score\ts2_score\tcentral\ts1_strength\ts2_strength\tlevel\tlabel"
    change = _scores_mutation(lambda data: _replace_header(data, header))
    scores = _scored(build_tarball(tmp_path, mutate=change))
    assert scores["SYNTHOT1"] == oi.GeneScores(0.9123, 0.8876, 0.93456789)


V10_COLUMNS = "gene\tstream1_score_v10\tstream2_score_v10\tcentral_score_v10"


@pytest.mark.parametrize(
    "extra",
    [
        "central_score_v11", "stream1_score_v9", "s2_score_v10", "central_score_V10",
        "Central_Score", "central_score_new", "central_score.2", "central_scorev11", "central_v11",
        # every stem, with any separator (or none) and any version
        *(
            f"{stem}{suffix}"
            for stem in ("stream1_score", "stream2_score", "central_score", "s1_score", "s2_score", "central")
            for suffix in ("-v11", ".2", "VNext", "_vnext", " v11", "11", "__V11", "-2026")
        ),
        "Central", "S1_Score", "central-score-v11",
        "central_", "central2", "central_V_11", "central_version_11", "central_ver.2", "central_v",
    ],
)
def test_a_score_column_of_another_version_is_rejected(tmp_path, extra):
    """A complete known set does not make a second scoring version an unrelated column."""
    change = _scores_mutation(lambda data: _replace_header(data, f"{V10_COLUMNS}\t{extra}"))
    with pytest.raises(oi.OncoTaggerExportError) as excinfo:
        _convert(build_tarball(tmp_path, mutate=change))
    assert f"unsupported score columns ({extra})" in str(excinfo.value)


@pytest.mark.parametrize(
    "extra",
    [
        "central_variant_count", "central_validation_status", "central_vein", "central_verified",
        "central_versioned", "central_nervous_system", "central_scorer",
    ],
)
def test_a_word_after_central_is_not_a_version(tmp_path, extra):
    change = _scores_mutation(lambda data: _replace_header(data, f"{V10_COLUMNS}\t{extra}"))
    scores = _scored(build_tarball(tmp_path, mutate=change))
    assert scores["SYNTHOT1"] == oi.GeneScores(0.9123, 0.8876, 0.93456789)


def test_unrelated_columns_beside_the_v10_scores_are_accepted(tmp_path):
    unrelated = "stream1\tstream2\ts1_fda\ts2_n_marker_labels\tcentral_nervous_system\tcentral_scorer"
    unrelated += "\ts1_strength\ts2_strength\tlevel\tlabel\tcentral_label\tcentrality\ts1_scored"
    change = _scores_mutation(lambda data: _replace_header(data, f"{V10_COLUMNS}\t{unrelated}"))
    scores = _scored(build_tarball(tmp_path, mutate=change))
    assert scores["SYNTHOT1"] == oi.GeneScores(0.9123, 0.8876, 0.93456789)


def test_repeated_column_name_in_triage_tsv_is_rejected(tmp_path):
    def change(relative, data):
        if relative.endswith("triage.tsv"):
            lines = data.decode().rstrip("\n").split("\n")
            lines[0] = lines[0].replace("\tdriver\t", "\theadline\t")
            return ("\n".join(lines) + "\n").encode()
        return data

    with pytest.raises(oi.OncoTaggerExportError, match="triage.tsv: repeated column.*headline"):
        _convert(build_tarball(tmp_path, mutate=change))


@pytest.mark.parametrize("literal", ["1.00000000000000001", "-1e-400"])
def test_score_range_is_checked_on_the_exact_decimal(tmp_path, literal):
    assert 0.0 <= float(literal) <= 1.0  # float alone would accept it
    change = _scores_mutation(lambda data: data.replace(b"0.4721", literal.encode()))
    with pytest.raises(oi.GeneReconcileError) as excinfo:
        _convert(build_tarball(tmp_path, mutate=change))
    assert excinfo.value.reason == "invalid_score" and "outside [0, 1]" in str(excinfo.value)


@pytest.mark.parametrize("literal", ["inf", "Infinity", "-inf", "1_0", "0x1", "sNaN", "1e"])
def test_non_decimal_score_literals_are_rejected(literal):
    with pytest.raises(oi.GeneReconcileError, match="invalid_score"):
        oi.gene_scores("G", {"c": literal}, {"central_score": "c"})


@pytest.mark.parametrize(
    ("literal", "value"),
    [("0", 0.0), ("-0", 0.0), ("1", 1.0), ("1.000", 1.0), (".5", 0.5), ("5e-1", 0.5)],
)
def test_valid_score_literals(literal, value):
    scores = oi.gene_scores("G", {"c": literal}, {"central_score": "c"})
    assert scores.central_score == value and str(scores.central_score) == str(value)


def _widen_or_trim(file_suffix: str, gene: str, change):
    def mutate(relative, data):
        if relative.endswith(file_suffix):
            lines = data.decode().rstrip("\n").split("\n")
            lines = [change(line) if line.split("\t")[0] == gene else line for line in lines]
            return ("\n".join(lines) + "\n").encode()
        return data

    return mutate


@pytest.mark.parametrize("file_suffix", ["triage.tsv", "manifest.tsv", "scores.tsv"])
@pytest.mark.parametrize("kind", ["extra_cell", "missing_cell"])
def test_tsv_row_width_must_match_the_header(tmp_path, file_suffix, kind):
    def change(line):
        return line + "\tEXTRA" if kind == "extra_cell" else line.rsplit("\t", 1)[0]

    path = build_tarball(tmp_path, mutate=_widen_or_trim(file_suffix, "SYNTHOT2", change))
    with pytest.raises(oi.GeneReconcileError) as excinfo:
        _convert(path)
    error = excinfo.value
    assert error.reason == "tsv_row_width" and error.gene == "SYNTHOT2"
    assert file_suffix in str(error) and "line 3" in str(error)


def test_explicit_blank_cells_stay_valid(tmp_path):
    # SYNTHOT3's triage row and scores row already end in explicit blanks; make
    # the last manifest cell explicitly blank too.
    path = build_tarball(
        tmp_path,
        mutate=_widen_or_trim(
            "manifest.tsv", "SYNTHOT3", lambda line: line.rsplit("\t", 1)[0] + "\t"
        ),
    )
    assert len(_convert(path)) == 4


class _PublishingFakeStore(_FakeLoadStore):
    published: list = []

    async def load_export(self, info, records, *, accept_large_change=None):
        from src.pipeline.assessment_store import LoadResult

        consumed = list(records)  # a staging failure would raise here
        _PublishingFakeStore.published.append(info.export_id)  # the swap
        return LoadResult(info.export_id, "loaded", len(consumed))


def test_jsonl_fsync_failure_stops_publication(tarball, tmp_path, monkeypatch):
    import errno

    from src.pipeline import assessment_store

    monkeypatch.setattr(_PublishingFakeStore, "published", [])
    monkeypatch.setattr(assessment_store, "AssessmentStore", _PublishingFakeStore)

    def disk_full(fd):
        raise OSError(errno.ENOSPC, "synthetic: no space left on device")

    monkeypatch.setattr(oi.os, "fsync", disk_full)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = out_dir / "records.jsonl"
    out.write_text("PREVIOUS\n")
    with pytest.raises(OSError, match="no space left"):
        oi.main(["--tarball", str(tarball), "--load-mysql", "--out", str(out)])
    assert _PublishingFakeStore.published == []
    assert out.read_text() == "PREVIOUS\n"
    assert [p.name for p in out_dir.iterdir()] == ["records.jsonl"]


def test_store_is_closed_and_temp_removed_even_if_closing_the_file_fails(
    tarball, tmp_path, monkeypatch
):
    from src.pipeline import assessment_store

    closed = []

    class FailingStore(_FakeLoadStore):
        mode = "publish_fails"

        async def close(self):
            closed.append(True)

    real_temp = oi._temp_beside

    def temp_with_bad_close(out):
        handle, tmp = real_temp(out)
        real_close = handle.close

        def bad_close():
            real_close()
            raise OSError("synthetic close failure")

        handle.close = bad_close
        return handle, tmp

    monkeypatch.setattr(assessment_store, "AssessmentStore", FailingStore)
    monkeypatch.setattr(oi, "_temp_beside", temp_with_bad_close)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    with pytest.raises(OSError, match="synthetic close failure"):
        oi.main(["--tarball", str(tarball), "--load-mysql", "--out", str(out_dir / "r.jsonl")])
    assert closed == [True] and list(out_dir.iterdir()) == []


def test_staging_failure_then_close_failure_still_cleans_up(tarball, tmp_path, monkeypatch):
    """Staging fails while the temp file is still open; the cleanup close then
    fails too. The staging error wins, the temp file is removed and the store
    is closed."""
    from src.pipeline import assessment_store

    closed, handles = [], []

    class StagingFails(_FakeLoadStore):
        async def load_export(self, info, records, *, accept_large_change=None):
            next(iter(records))  # one record staged, the file still open
            raise RuntimeError("synthetic staging failure")

        async def close(self):
            closed.append(True)

    real_temp = oi._temp_beside

    def temp_with_bad_close(out):
        handle, tmp = real_temp(out)
        real_close = handle.close

        def bad_close():
            real_close()
            raise OSError("synthetic close failure")

        handle.close = bad_close
        handles.append(handle)
        return handle, tmp

    monkeypatch.setattr(assessment_store, "AssessmentStore", StagingFails)
    monkeypatch.setattr(oi, "_temp_beside", temp_with_bad_close)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    with pytest.raises(RuntimeError, match="synthetic staging failure"):
        oi.main(["--tarball", str(tarball), "--load-mysql", "--out", str(out_dir / "r.jsonl")])
    assert handles and handles[0].closed  # the finally block tried (and failed) to close it
    assert closed == [True] and list(out_dir.iterdir()) == []


def test_extreme_exponent_is_an_invalid_score_not_a_crash():
    with pytest.raises(oi.GeneReconcileError) as excinfo:
        oi.gene_scores("SYNTHOT2", {"c": "1e999999999999999999999"}, {"central_score": "c"})
    error = excinfo.value
    assert error.reason == "invalid_score" and error.gene == "SYNTHOT2" and "c=" in str(error)
