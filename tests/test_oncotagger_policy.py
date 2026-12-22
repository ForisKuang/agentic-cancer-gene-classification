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
from tests.assessment_fakes import fake_read_snapshot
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
        # All four pass the gate; the class policy then ignores the class IV record.
        index = assessments.get_assessment_index(str(path))
        assert len(index) == 3 and index.ignored == {"oncotagger_ignored:IV": 1}
        # The setting is part of the cache signature: turning it off takes effect.
        monkeypatch.setattr(s, "assessment_mode_allow_unknown_blinding_producers", "")
        assert len(assessments.get_assessment_index(str(path))) == 0
    finally:
        assessments._INDEX_CACHE.clear()


def test_exemption_is_empty_by_default():
    from src.config import Settings

    # The field default (not Settings(), which would read the environment).
    assert Settings.model_fields["assessment_mode_allow_unknown_blinding_producers"].default == ""


# --- class policy ----------------------------------------------------------------

import json  # noqa: E402

from src.config import ONCOTAGGER_CLASS_ORDER, Settings  # noqa: E402
from src.models.schema import LiteratureRecord, ResolvedGene  # noqa: E402
from src.pipeline import assessment_store, literature, orchestrator, synthesis  # noqa: E402
from src.pipeline import oncotagger_policy as policy  # noqa: E402

_BUCKET = {"Ia": "I", "Ib": "I", "IIa": "II", "IIb": "II", "IIIa": "III", "IIIb": "III",
           "IIIc": "III", "IV": "IV"}  # fmt: skip


def _as_class(record: GeneAssessment, final_class: str, producer: str = "oncotagger"):
    data = record.model_dump(mode="json")
    data["decisions"]["bucket"]["value"] = _BUCKET[final_class]
    data["decisions"]["bucket"]["subtypes"] = [final_class]
    data["decisions"]["cancer_relevant"] = final_class != "IV"
    data["provenance"]["producer"] = producer
    return GeneAssessment.model_validate(data)


def _tier(final_class, score=None, *, reuse="IIb", evidence="IIIb", min_score=None):
    return policy.tier(
        final_class,
        score,
        reuse_min_class=reuse,
        evidence_min_class=evidence,
        evidence_min_score=min_score,
    )


@pytest.mark.parametrize(
    ("final_class", "expected"),
    [
        ("Ia", "reuse"),
        ("Ib", "reuse"),
        ("IIa", "reuse"),
        ("IIb", "reuse"),  # the default reuse floor
        ("IIIa", "evidence"),
        ("IIIb", "evidence"),  # the default evidence floor
        ("IIIc", "ignore"),
        ("IV", "ignore"),
        (None, "ignore"),
        ("V", "ignore"),
    ],
)
def test_default_tier_boundaries(final_class, expected):
    assert _tier(final_class) == expected


def test_score_filter_off_and_on():
    assert _tier("IIIa", None) == "evidence"  # no filter: score irrelevant, even NULL
    assert _tier("IIIa", 0.01) == "evidence"
    assert _tier("IIIa", 0.50, min_score=0.5) == "evidence"  # inclusive
    assert _tier("IIIb", 0.49, min_score=0.5) == "ignore"
    assert _tier("IIIa", None, min_score=0.5) == "ignore"  # no score cannot pass a filter
    # The score never touches the other tiers.
    assert _tier("IIb", 0.0, min_score=0.9) == "reuse"
    assert _tier("IV", 1.0, min_score=0.0) == "ignore"


def test_custom_floors():
    assert _tier("IIb", reuse="IIa", evidence="IIIa") == "evidence"
    assert _tier("IIIb", reuse="IIa", evidence="IIIa") == "ignore"
    assert _tier("IIIa", reuse="IIb", evidence="IIb") == "ignore"  # empty evidence tier


def test_class_order_matches_the_store_headlines():
    assert ONCOTAGGER_CLASS_ORDER == ("Ia", "Ib", "IIa", "IIb", "IIIa", "IIIb", "IIIc", "IV")
    assert assessment_store._ONCOTAGGER_HEADLINES == ONCOTAGGER_CLASS_ORDER


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"oncotagger_reuse_min_class": "IIc"}, "ONCOTAGGER_REUSE_MIN_CLASS='IIc' is not"),
        ({"oncotagger_evidence_min_class": "iiia"}, "ONCOTAGGER_EVIDENCE_MIN_CLASS='iiia'"),
        (
            {"oncotagger_reuse_min_class": "IIIa", "oncotagger_evidence_min_class": "IIa"},
            "evidence floor must be at or below the reuse floor",
        ),
        ({"oncotagger_evidence_min_score": 1.5}, "less than or equal to 1"),
    ],
)
def test_bad_policy_config_fails_at_startup(overrides, message):
    with pytest.raises(ValueError, match=message):
        Settings(_env_file=None, **overrides)


def test_policy_config_defaults():
    fields = Settings.model_fields
    assert fields["oncotagger_reuse_min_class"].default == "IIb"
    assert fields["oncotagger_evidence_min_class"].default == "IIIb"
    assert fields["oncotagger_evidence_min_score"].default is None
    Settings(_env_file=None, oncotagger_reuse_min_class="IIb", oncotagger_evidence_min_class="IIb")


@pytest.fixture
def classed(oncotagger_records):
    """SYNTHOT1 IIb, SYNTHOT2 IIIa, SYNTHOT3 IIIc, SYNTHOT4 IV."""
    one, two, three, four = oncotagger_records
    return [_as_class(one, "IIb"), _as_class(two, "IIIa"), _as_class(three, "IIIc"),
            _as_class(four, "IV")]  # fmt: skip


@pytest.fixture
def policy_settings(monkeypatch):
    s = assessments.settings
    monkeypatch.setattr(s, "oncotagger_reuse_min_class", "IIb")
    monkeypatch.setattr(s, "oncotagger_evidence_min_class", "IIIb")
    monkeypatch.setattr(s, "oncotagger_evidence_min_score", None)
    return s


def _metadata(records, scores=None):
    return {r.assessment_id: (r.decisions.bucket.subtypes[0], "export", (scores or {}).get(r.assessment_id))
            for r in records}


def test_policy_tiers_the_index_and_drops_ignored_records(classed, policy_settings):
    index = assessments.apply_oncotagger_policy(build_index(classed, require_full_blinding=False), _metadata(classed))
    assert sorted(index.by_symbol) == ["SYNTHOT1", "SYNTHOT2"]
    assert index.tier(index.by_symbol["SYNTHOT1"]) == "reuse"
    assert index.tier(index.by_symbol["SYNTHOT2"]) == "evidence"
    assert index.ignored == {"oncotagger_ignored:IIIc": 1, "oncotagger_ignored:IV": 1}
    assert "HGNC:999103" not in index.by_hgnc  # SYNTHOT3 gone by HGNC ID too


def test_policy_uses_stored_class_and_warns_on_mismatch(classed, policy_settings, caplog):
    metadata = _metadata(classed)
    metadata[classed[0].assessment_id] = ("IV", "new-export", 0.9)
    metadata[classed[2].assessment_id] = ("IIIa", "new-export", 0.8)
    index = assessments.apply_oncotagger_policy(
        build_index(classed, require_full_blinding=False), metadata
    )
    assert "SYNTHOT1" not in index.by_symbol
    assert index.tier(index.by_symbol["SYNTHOT3"]) == "evidence"
    assert "differs from final_class" in caplog.text
    assert "new-export" in caplog.text


def test_policy_score_filter_reads_scores(classed, policy_settings, monkeypatch):
    monkeypatch.setattr(policy_settings, "oncotagger_evidence_min_score", 0.5)
    two = classed[1].assessment_id
    low = assessments.apply_oncotagger_policy(
        build_index(classed, require_full_blinding=False), _metadata(classed, {two: 0.47})
    )
    assert sorted(low.by_symbol) == ["SYNTHOT1"]
    assert low.ignored["oncotagger_ignored:IIIa:score"] == 1
    high = assessments.apply_oncotagger_policy(
        build_index(classed, require_full_blinding=False), _metadata(classed, {two: 0.5})
    )
    assert high.tier(high.by_symbol["SYNTHOT2"]) == "evidence"


def test_policy_leaves_other_producers_alone(classed, policy_settings):
    other = [
        _as_class(r, r.decisions.bucket.subtypes[0], producer="other-assessor") for r in classed
    ]
    index = build_index(other)
    tiered = assessments.apply_oncotagger_policy(index, {})
    assert tiered.by_symbol == index.by_symbol and tiered.tiers == {}
    assert all(tiered.tier(r) == "reuse" for r in tiered.by_symbol.values())


# --- reading from gene_assessments (fake store) ------------------------------------


class FakeDBStore:
    table = "gene_assessments"
    records: list = []
    scores: dict = {}
    score_reads = 0

    @classmethod
    async def create(cls, table_prefix=None):
        return cls()

    async def snapshot_signature(self, producer):
        return (len(FakeDBStore.records), "oncotagger_outputs_20261101", "2026-11-01")

    async def fetch_records(self, producer):
        return [r for r in FakeDBStore.records if r.provenance.producer == producer]

    async def fetch_oncotagger_rows(self, producer):
        FakeDBStore.score_reads += 1
        return [(r, r.decisions.bucket.subtypes[0], "export", FakeDBStore.scores.get(r.assessment_id))
                for r in FakeDBStore.records if r.provenance.producer == producer]

    def read_snapshot(self, producer):
        rows = [(r, r.decisions.bucket.subtypes[0], "export", FakeDBStore.scores.get(r.assessment_id))
                for r in FakeDBStore.records if r.provenance.producer == producer]
        return fake_read_snapshot((len(rows), "oncotagger_outputs_20261101", "2026-11-01"), rows)

    async def close(self):
        pass


@pytest.fixture
def mysql_mode(monkeypatch, policy_settings, classed):
    s = policy_settings
    monkeypatch.setattr(s, "assessment_mode_enabled", True)
    monkeypatch.setattr(s, "assessment_mode_source", "mysql")
    monkeypatch.setattr(s, "assessment_mode_db_producer", "oncotagger")
    monkeypatch.setattr(s, "assessment_mode_file", "")
    monkeypatch.setattr(s, "assessment_mode_require_full_blinding", True)
    monkeypatch.setattr(s, "assessment_mode_allow_unknown_blinding_producers", "oncotagger")
    monkeypatch.setattr(s, "gene_cache_enabled", True)
    monkeypatch.setattr(assessment_store, "AssessmentStore", FakeDBStore)
    FakeDBStore.records, FakeDBStore.scores, FakeDBStore.score_reads = list(classed), {}, 0
    assessments._DB_INDEX_CACHE.clear()
    assessments._INDEX_CACHE.clear()
    yield s
    assessments._DB_INDEX_CACHE.clear()
    assessments._INDEX_CACHE.clear()


async def test_db_index_applies_policy_and_reads_scores_in_each_snapshot(
    mysql_mode, monkeypatch
):
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert warning is None and sorted(index.by_symbol) == ["SYNTHOT1", "SYNTHOT2"]
    assert FakeDBStore.score_reads == 1
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)
    FakeDBStore.scores = {FakeDBStore.records[1].assessment_id: 0.4}
    index, _ = await assessments.load_assessment_index_for_run_async()  # new cache signature
    assert FakeDBStore.score_reads == 2 and sorted(index.by_symbol) == ["SYNTHOT1"]


# --- the same policy for an assessment file (ASSESSMENT_MODE_SOURCE=file) ----------


def _use_file(monkeypatch, tmp_path, records, scores=None):
    """Point assessment mode at a JSONL of ``records``; ``scores`` writes the sidecar."""
    path = tmp_path / "records.jsonl"
    path.write_text("".join(r.model_dump_json() + "\n" for r in records))
    if scores is not None:
        oi.write_scores(((r.assessment_id, scores.get(r.assessment_id)) for r in records), path)
    monkeypatch.setattr(assessments.settings, "assessment_mode_source", "file")
    monkeypatch.setattr(assessments.settings, "assessment_mode_file", str(path))
    return path


def _routing(index):
    return ({symbol: (r.assessment_id, index.tier(r)) for symbol, r in index.by_symbol.items()},
            set(index.by_hgnc), index.ignored)


@pytest.mark.parametrize("min_score", [None, 0.5])
@pytest.mark.parametrize("classes", [
    ("IIb", "IIIa", "IIIc", "IV"), ("Ia", "IIIb", "IIIa", "IIIb"), ("Ib", "IIa", "IIIa", "IIIc"),
])  # fmt: skip
async def test_file_and_mysql_route_the_same_records_identically(
    mysql_mode, monkeypatch, tmp_path, oncotagger_records, classes, min_score
):
    records = [_as_class(r, c) for r, c in zip(oncotagger_records, classes)]
    # SYNTHOT2 below the cutoff, SYNTHOT4 without a score.
    scores = dict(zip((r.assessment_id for r in records), (0.9, 0.49, 0.5, None)))
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", min_score)
    FakeDBStore.records, FakeDBStore.scores = records, scores
    from_mysql, _ = await assessments.load_assessment_index_for_run_async()
    _use_file(monkeypatch, tmp_path, records, scores)
    from_file, warning = await assessments.load_assessment_index_for_run_async()
    assert warning is None and from_file.path.endswith("records.jsonl")
    assert _routing(from_file) == _routing(from_mysql)


@pytest.mark.parametrize("subtypes", [[], ["IIc"], ["iiia"], ["Ia", "Ib"]])
def test_file_record_without_exactly_one_known_class_is_ignored(
    mysql_mode, monkeypatch, tmp_path, classed, subtypes
):
    data = classed[0].model_dump(mode="json")
    data["decisions"]["bucket"]["subtypes"] = subtypes  # bucket II is still there, and not used
    path = _use_file(monkeypatch, tmp_path, [GeneAssessment.model_validate(data), classed[1]])
    index = assessments.get_assessment_index(str(path))
    assert sorted(index.by_symbol) == ["SYNTHOT2"]
    assert index.ignored == {"oncotagger_ignored:unknown_class": 1}


def test_file_policy_settings_are_part_of_the_cache_key(mysql_mode, monkeypatch, tmp_path, classed):
    path = _use_file(monkeypatch, tmp_path, classed)
    index = assessments.get_assessment_index(str(path))
    assert assessments.get_assessment_index(str(path)) is index
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_class", "IV")
    assert len(assessments.get_assessment_index(str(path))) == 4


def test_file_score_filter_reads_the_sidecar_and_notices_changes(
    mysql_mode, monkeypatch, tmp_path, classed
):
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)
    two = classed[1].assessment_id
    path = _use_file(monkeypatch, tmp_path, classed, {two: 0.49})
    index = assessments.get_assessment_index(str(path))
    assert sorted(index.by_symbol) == ["SYNTHOT1"]
    assert index.ignored["oncotagger_ignored:IIIa:score"] == 1
    oi.write_scores([(two, 0.5)], path)
    assert sorted(assessments.get_assessment_index(str(path)).by_symbol) == ["SYNTHOT1", "SYNTHOT2"]


@pytest.mark.parametrize(
    ("sidecar", "message"),
    [
        ("gene\tcentral\n", "header must be"),
        ("assessment_id\tcentral_score\n{two}\t1.5\n", "not a score in"),
        ("assessment_id\tcentral_score\n{two}\tnan\n", "not a score in"),
        ("assessment_id\tcentral_score\n{two}\t0.5\n{two}\t0.6\n", "repeats"),
        ("assessment_id\tcentral_score\n{two}\n", "is not assessment_id"),
    ],
)
async def test_score_filter_with_a_malformed_sidecar_fails_loudly(
    mysql_mode, monkeypatch, tmp_path, classed, sidecar, message
):
    path = _use_file(monkeypatch, tmp_path, classed)
    policy.scores_path(path).write_text(sidecar.format(two=classed[1].assessment_id))
    # Without the filter the sidecar is never read.
    assert len(assessments.get_assessment_index(str(path))) == 2
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)
    with pytest.raises(assessments.AssessmentScoresError, match=message):
        assessments.get_assessment_index(str(path))
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert index is None and "ONCOTAGGER_EVIDENCE_MIN_SCORE" in warning


@pytest.mark.parametrize(
    "sidecar",
    [
        None,  # no sidecar at all
        "assessment_id\tcentral_score\n",  # no row for any record
        "assessment_id\tcentral_score\noncotagger:20200101:HGNC:1\t0.5\n",  # another export's
        "assessment_id\tcentral_score\n{two}\t\n",  # a row with a blank score
    ],
)
async def test_absent_scores_drop_only_the_evidence_records_as_in_mysql(
    mysql_mode, monkeypatch, tmp_path, classed, sidecar
):
    """IIb reuse and another producer's record survive; the unscored IIIa is ignored, with a warning."""
    records = [classed[0], classed[1], _as_class(classed[2], "IIIc", producer="other-assessor"), classed[3]]
    monkeypatch.setattr(
        mysql_mode, "assessment_mode_allow_unknown_blinding_producers", "oncotagger,other-assessor"
    )
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)
    FakeDBStore.records, FakeDBStore.scores = records, {}
    from_mysql, mysql_warning = await assessments.load_assessment_index_for_run_async()
    path = _use_file(monkeypatch, tmp_path, records)
    if sidecar is not None:
        policy.scores_path(path).write_text(sidecar.format(two=classed[1].assessment_id))
    from_file, file_warning = await assessments.load_assessment_index_for_run_async()
    # A MySQL run reads one producer's rows, so the other producer's record is only in the file.
    assert sorted(from_file.by_symbol) == ["SYNTHOT1", "SYNTHOT3"]
    mysql_routes, mysql_hgnc, mysql_ignored = _routing(from_mysql)
    file_routes, file_hgnc, file_ignored = _routing(from_file)
    assert file_routes.pop("SYNTHOT3") == (records[2].assessment_id, "reuse")
    assert file_hgnc - {records[2].gene.hgnc_id} == mysql_hgnc
    assert (file_routes, file_ignored) == (mysql_routes, mysql_ignored)
    assert from_file.ignored == {"oncotagger_ignored:IIIa:score": 1, "oncotagger_ignored:IV": 1}
    assert file_warning == mysql_warning and "ONCOTAGGER_EVIDENCE_MIN_SCORE is set" in file_warning
    # The warning comes with the cached index too, and reaches the run's own warnings on fallback.
    assert (await assessments.load_assessment_index_for_run_async())[1] == file_warning
    monkeypatch.setattr(mysql_mode, "assessment_mode_source", "mysql")
    FakeDBStore.records = []
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert len(index) == 2 and "file was used instead" in warning and file_warning in warning


async def test_partly_absent_scores_are_logged_but_not_a_run_warning(
    mysql_mode, monkeypatch, tmp_path, oncotagger_records, caplog
):
    records = [_as_class(r, c) for r, c in zip(oncotagger_records, ("IIb", "IIIa", "IIIb", "IV"))]
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)
    _use_file(monkeypatch, tmp_path, records, {records[1].assessment_id: 0.9})
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert warning is None and sorted(index.by_symbol) == ["SYNTHOT1", "SYNTHOT2"]
    assert "1 of 2 evidence-class OncoTagger record(s) have no central score" in caplog.text


async def test_score_filter_needs_no_sidecar_without_evidence_class_records(
    mysql_mode, monkeypatch, tmp_path, classed
):
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)
    path = _use_file(monkeypatch, tmp_path, [classed[0], classed[3]])  # IIb, IV
    assert sorted(assessments.get_assessment_index(str(path)).by_symbol) == ["SYNTHOT1"]
    assert (await assessments.load_assessment_index_for_run_async())[1] is None


def test_other_producers_in_a_file_are_reused_whatever_their_class(
    mysql_mode, monkeypatch, tmp_path, classed
):
    other = [_as_class(r, r.decisions.bucket.subtypes[0], producer="other-assessor") for r in classed]
    monkeypatch.setattr(mysql_mode, "assessment_mode_allow_unknown_blinding_producers", "other-assessor")
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)  # no sidecar needed
    path = _use_file(monkeypatch, tmp_path, other)
    index = assessments.get_assessment_index(str(path))
    assert len(index) == 4 and index.tiers == {} and index.ignored == {}


async def test_mysql_fallback_to_a_file_is_routed_too(mysql_mode, monkeypatch, tmp_path, classed):
    _use_file(monkeypatch, tmp_path, classed)
    monkeypatch.setattr(mysql_mode, "assessment_mode_source", "mysql")
    FakeDBStore.records = []  # no rows: falls back to the file
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert "file was used instead" in warning
    assert index.tiers == {classed[1].assessment_id: "evidence"} and len(index) == 2


def test_write_scores_cli_round_trips_the_export_scores(tmp_path, capsys):
    tarball = build_tarball(tmp_path / "export")
    out = tmp_path / "out" / "records.jsonl"
    assert oi.main(["--tarball", str(tarball), "--out", str(out)]) == 0
    assert [p.name for p in out.parent.iterdir()] == ["records.jsonl"]  # opt-in only
    plain = out.read_bytes()
    assert oi.main(["--tarball", str(tarball), "--out", str(out), "--write-scores"]) == 0
    assert out.read_bytes() == plain
    assert sorted(p.name for p in out.parent.iterdir()) == ["records.jsonl", "records.jsonl.scores.tsv"]
    info = oi.export_info(tarball, oi.sha256_file(tarball))
    assert policy.read_scores(policy.scores_path(out)) == {
        record.assessment_id: scores.central_score
        for record, scores in oi.iter_scored_assessments(tarball, info)
    }
    with pytest.raises(SystemExit):
        oi.main(["--tarball", str(tarball), "--load-mysql", "--write-scores"])


@pytest.mark.parametrize("status", ["loaded", "already_loaded"])
def test_write_scores_with_load_mysql(tmp_path, monkeypatch, status):
    class LoadStore:
        @classmethod
        async def create(cls):
            return cls()

        async def ensure_schema(self):
            pass

        async def load_export(self, info, records, *, accept_large_change=None):
            count = len(list(records)) if status == "loaded" else 0
            return assessment_store.LoadResult(info.export_id, status, count)

        async def close(self):
            pass

    monkeypatch.setattr(assessment_store, "AssessmentStore", LoadStore)
    tarball = build_tarball(tmp_path / "export")
    out = tmp_path / "out" / "records.jsonl"
    argv = ["--tarball", str(tarball), "--load-mysql", "--out", str(out), "--write-scores"]
    assert oi.main(argv) == 0
    scores = policy.read_scores(policy.scores_path(out))
    assert len(scores) == 4 and scores["oncotagger:20261101:HGNC:999102"] == 0.4721


# --- end to end through run_pipeline ---------------------------------------------

_RETRIEVED_PMID = "91000099"


class _GeneMap(dict):
    inputs: dict = {}


def _paper(pmid: str) -> LiteratureRecord:
    return LiteratureRecord(
        pmid=pmid,
        title=f"SYNTHETIC study {pmid}",
        abstract=f"SYNTHETIC abstract {pmid}: SYNTHOT alteration in tumours.",
        journal="Synthetic J",
        publication_types=["Journal Article"],
    )


class _RunStore:
    def __init__(self):
        self.normal_reads, self.normal_saved, self.assessment_saved = [], [], []

    async def get_gene_annotation(self, gene, tumor_type=None):
        self.normal_reads.append(gene)
        return None

    async def save_gene_annotation(self, annotation, updated_at, tumor_type=None):
        self.normal_saved.append(annotation.gene)

    async def mark_gene_pubmed_checked(self, *args, **kwargs):
        return None

    async def get_current_gene_curations(self, *args, **kwargs):
        return {}

    async def get_assessment_annotation(self, gene, **key):
        return None

    async def save_assessment_annotation(self, annotation, updated_at, **key):
        self.assessment_saved.append(annotation.gene)


@pytest.fixture
def pipeline(monkeypatch, classed):
    state = {"prompts": [], "efetched": [], "from_assessment": []}
    genes = {
        r.gene.symbol: ResolvedGene(
            input_symbol=r.gene.symbol,
            canonical_symbol=r.gene.symbol,
            hgnc_id=r.gene.hgnc_id,
            resolved=True,
        )
        for r in classed
    }

    async def normalize(inputs, **_kwargs):
        gene_map = _GeneMap()
        for value in inputs:
            gene_map[value] = (genes[value], [value])
        return gene_map

    async def retrieve(gene, fusions, **_kwargs):
        return [_paper(_RETRIEVED_PMID)], 1

    async def efetch(pmids, client, *, filter_retracted=True, use_cache=True, strict=False,
                     fail_closed=False):
        # Assessment-mode callers use fail_closed; `strict` is the GFO path's option.
        assert fail_closed and not strict
        state["efetched"].append(list(pmids))
        return [_paper(p) for p in pmids]

    async def synthesis_llm(**kwargs):
        state["prompts"].append(kwargs["user"])
        return {
            "cancer_associated": True,
            "insufficient_evidence": False,
            "cancer_association_rationale": "ACGC's own call.",
            "gene_summary": f"Normal pipeline [PMID:{_RETRIEVED_PMID}].",
            "citations": [_RETRIEVED_PMID],
        }

    async def from_assessment(**kwargs):
        state["from_assessment"].append(kwargs["assessment"].gene.symbol)
        from src.models.schema import GeneAnnotation

        return GeneAnnotation(gene=kwargs["gene"], cancer_associated=True)

    async def no_oncokb(gene, lookup=None):
        return False

    async def no_retracted(_annotation):
        return set()

    monkeypatch.setattr(orchestrator, "normalize_fusions", normalize)
    monkeypatch.setattr(orchestrator, "retrieve_literature", retrieve)
    monkeypatch.setattr(orchestrator, "check_oncokb_membership", no_oncokb)
    monkeypatch.setattr(orchestrator, "get_msk_genie_prevalence", lambda gene: None)
    monkeypatch.setattr(orchestrator, "find_retracted_annotation_pmids", no_retracted)
    monkeypatch.setattr(orchestrator, "_annotate_gene_from_assessment", from_assessment)
    monkeypatch.setattr(literature, "_efetch", efetch)
    monkeypatch.setattr(literature, "_get_ncbi_client", lambda: None)
    monkeypatch.setattr(synthesis, "complete_with_tool", synthesis_llm)
    monkeypatch.setattr(orchestrator.settings, "synthesis_model_escalation", False)
    monkeypatch.setattr(orchestrator.settings, "pmid_distillation_enabled", False)
    return state


def _one(result):
    (annotation,) = result.annotations
    return annotation


def _comparable(annotation) -> dict:
    return annotation.model_dump(exclude={"timings_ms"})


async def test_reuse_tier_adopts_the_oncotagger_verdict(mysql_mode, pipeline):
    store = _RunStore()
    result = await orchestrator.run_pipeline(["SYNTHOT1"], run_store=store)  # IIb
    assert pipeline["from_assessment"] == ["SYNTHOT1"] and pipeline["prompts"] == []
    assert store.normal_reads == [] and store.normal_saved == []  # assessment path only
    assert _one(result).cancer_associated is True


async def test_evidence_tier_adds_papers_but_acgc_decides(mysql_mode, pipeline, classed):
    store = _RunStore()
    result = await orchestrator.run_pipeline(["SYNTHOT2"], run_store=store)  # IIIa
    annotation = _one(result)
    assert pipeline["from_assessment"] == []  # OncoTagger's class is NOT adopted
    (prompt,) = pipeline["prompts"]  # ACGC's own synthesis ran
    expected = assessment_mode_candidates(classed[1])
    assert pipeline["efetched"] and pipeline["efetched"][0][: len(expected)] == expected
    for pmid in expected:
        assert f"PMID: {pmid}" in prompt or f"PMID:{pmid}" in prompt or pmid in prompt
    assert _RETRIEVED_PMID in prompt  # the normal retrieval is still there
    (flag,) = [f for f in annotation.quality_flags if f.code == "oncotagger_evidence_context"]
    assert policy.evidence_outcome(flag.detail) == (policy.PAPERS_ADDED, len(expected), 0, 0)
    assert "not adopted" in flag.detail
    assert "IIIa" not in flag.detail
    assert annotation.external_assessment is None  # its presence would mean "verdict reused"
    evidence = annotation.external_evidence
    assert evidence == {
        "producer": "oncotagger",
        "tried_pmids": expected,
        "papers": [{"pmid": pmid, "title": f"SYNTHETIC study {pmid}"} for pmid in expected],
        "dropped_pmids": [],
        "error": None,
        "papers_in_pool": True,
    }
    assert "IIIa" not in json.dumps(annotation.model_dump())  # the class is not exposed
    # The normal gene cache is neither read nor written for an EVIDENCE gene.
    assert store.normal_reads == [] and store.normal_saved == []
    # It has its own cache (tests/test_oncotagger_evidence_cache.py).
    assert store.assessment_saved == ["SYNTHOT2"]
    assert annotation.cache_status == "refreshed"
    assert annotation.cache_reason == "computed_new_annotation"


def assessment_mode_candidates(record):
    return record.supporting_pmids()


async def test_evidence_fetches_only_supporting_pmids_and_respects_cap(
    mysql_mode, pipeline, monkeypatch, classed
):
    record = classed[1]
    supporting = record.supporting_pmids()
    assert supporting
    provenance = record.provenance.model_copy(
        update={"pmids_considered": [*record.provenance.pmids_considered, "91999999"]}
    )
    record = record.model_copy(update={"provenance": provenance})
    monkeypatch.setattr(mysql_mode, "assessment_mode_max_papers", 1)
    papers, evidence = await orchestrator._oncotagger_evidence_records(record)
    assert evidence.error is None
    assert len(papers) <= 1 and [p.pmid for p in papers] == [p.pmid for p in evidence.papers]
    assert pipeline["efetched"][0] == supporting[:2]
    assert "91999999" not in pipeline["efetched"][0]


async def test_evidence_papers_obey_synthesis_limit(mysql_mode, pipeline, monkeypatch):
    monkeypatch.setattr(mysql_mode, "max_papers_for_synthesis", 1)
    selection_limits = []

    async def select_papers(gene, records, max_papers, **kwargs):
        selection_limits.append(max_papers)
        return records[:max_papers]

    monkeypatch.setattr(orchestrator, "select_papers_for_synthesis", select_papers)
    await orchestrator.run_pipeline(["SYNTHOT2"])
    assert selection_limits == [1]
    prompt = pipeline["prompts"][0]
    all_pmids = {_RETRIEVED_PMID, *assessment_mode_candidates(FakeDBStore.records[1])}
    assert sum(pmid in prompt for pmid in all_pmids) <= 1


async def test_evidence_fetch_failure_falls_back_to_the_plain_pipeline(
    mysql_mode, pipeline, monkeypatch
):
    async def ncbi_down(*args, **kwargs):
        raise literature.httpx.ConnectError("synthetic NCBI outage")

    monkeypatch.setattr(literature, "_efetch", ncbi_down)
    annotation = _one(await orchestrator.run_pipeline(["SYNTHOT2"]))
    (flag,) = [f for f in annotation.quality_flags if f.code == "oncotagger_evidence_context"]
    assert "could not be fetched" in flag.detail and annotation.error is None
    evidence = annotation.external_evidence
    assert evidence["error"] == "ConnectError" and evidence["papers"] == []
    assert evidence["tried_pmids"] == assessment_mode_candidates(FakeDBStore.records[1])
    assert evidence["papers_in_pool"] is False


@pytest.mark.parametrize("gene", ["SYNTHOT3", "SYNTHOT4"])
async def test_weak_classes_get_no_record(mysql_mode, pipeline, gene):
    dumped = _one(await orchestrator.run_pipeline([gene])).model_dump()
    assert "external_evidence" not in dumped and "external_assessment" not in dumped


@pytest.mark.parametrize("retrieved", [0, 1])
async def test_evidence_gene_without_a_usable_paper_says_so(mysql_mode, pipeline, monkeypatch, retrieved):
    """Every supporting PMID is dropped one by one (unknown to PubMed, or retracted)."""
    async def efetch(pmids, client, **_kwargs):
        papers = [_paper(pmid) for pmid in pmids[:retrieved]]
        for paper in papers:
            paper.publication_types = ["Retracted Publication"]
        return papers

    monkeypatch.setattr(literature, "_efetch", efetch)
    annotation = _one(await orchestrator.run_pipeline(["SYNTHOT2"]))
    (flag,) = [f for f in annotation.quality_flags if f.code == policy.EVIDENCE_FLAG_CODE]
    assert "none of its supporting papers could be used" in flag.detail
    assert policy.evidence_outcome(flag.detail) == (policy.NO_USABLE_PAPERS, 0, 0, 0)
    evidence = annotation.external_evidence
    assert evidence["papers"] == [] and evidence["papers_in_pool"] is False and evidence["error"] is None
    assert [d["pmid"] for d in evidence["dropped_pmids"]] == evidence["tried_pmids"]
    assert evidence["dropped_pmids"][0]["reason"] == (
        "retracted" if retrieved else "not_found_or_no_abstract"
    )


def _evidence_outcome(annotation):
    (flag,) = [f for f in annotation.quality_flags if f.code == policy.EVIDENCE_FLAG_CODE]
    return policy.evidence_outcome(flag.detail)


@pytest.mark.parametrize("all_found", [False, True])
async def test_papers_acgc_had_already_retrieved_are_not_counted_as_added(
    mysql_mode, pipeline, monkeypatch, classed, all_found
):
    """ACGC's own search also finds OncoTagger papers, and cites one of them."""
    papers = assessment_mode_candidates(classed[1])
    assert len(papers) > 1
    found = papers if all_found else papers[:1]

    async def retrieve(gene, fusions, **_kwargs):
        return [_paper(pmid) for pmid in (_RETRIEVED_PMID, *found)], 1

    async def synthesis_llm(**_kwargs):
        return {
            "cancer_associated": True, "insufficient_evidence": False,
            "cancer_association_rationale": "ACGC's own call.",
            "gene_summary": f"Synthetic [PMID:{papers[0]}] [PMID:{papers[-1]}].",
            "citations": [papers[0], papers[-1]],
        }

    monkeypatch.setattr(orchestrator, "retrieve_literature", retrieve)
    monkeypatch.setattr(synthesis, "complete_with_tool", synthesis_llm)
    annotation = _one(await orchestrator.run_pipeline(["SYNTHOT2"]))
    assert set(annotation.citations) == {papers[0], papers[-1]}
    assert annotation.retrieval_count == 1 + len(papers)
    assert _evidence_outcome(annotation) == (
        (policy.PAPERS_ALREADY_RETRIEVED, 0, len(papers), 0) if all_found
        else (policy.PAPERS_ADDED, len(papers) - 1, 1, 1)
    )
    record = annotation.external_evidence  # all of them are OncoTagger's, new or not
    assert [paper["pmid"] for paper in record["papers"]] == papers and record["papers_in_pool"] is True


async def test_oncokb_shortcut_says_the_papers_never_entered_the_pool(mysql_mode, pipeline, monkeypatch):
    async def in_oncokb(gene, lookup=None):
        return True

    monkeypatch.setattr(orchestrator, "check_oncokb_membership", in_oncokb)
    annotation = _one(await orchestrator.run_pipeline(["SYNTHOT2"], skip_literature_for_oncokb=True))
    assert pipeline["efetched"] and pipeline["prompts"] == [] and annotation.error is None
    assert _evidence_outcome(annotation) == (policy.PAPERS_NOT_USED, 0, 0, 0)
    record = annotation.external_evidence
    assert record["papers"] and record["error"] is None and record["papers_in_pool"] is False


async def test_failed_retrieval_says_the_papers_never_entered_the_pool(mysql_mode, pipeline, monkeypatch):
    async def retrieve(gene, fusions, **_kwargs):
        raise literature.LiteratureRetrievalError("synthetic outage")

    monkeypatch.setattr(orchestrator, "retrieve_literature", retrieve)
    annotation = _one(await orchestrator.run_pipeline(["SYNTHOT2"]))
    assert annotation.error and _evidence_outcome(annotation) == (policy.PAPERS_NOT_USED, 0, 0, 0)
    assert annotation.external_evidence["papers_in_pool"] is False


async def test_failed_synthesis_still_counts_the_papers_that_joined_the_pool(
    mysql_mode, pipeline, monkeypatch, classed
):
    async def down(**_kwargs):
        raise RuntimeError("synthetic model outage")

    monkeypatch.setattr(synthesis, "complete_with_tool", down)
    annotation = _one(await orchestrator.run_pipeline(["SYNTHOT2"]))
    added = len(assessment_mode_candidates(classed[1]))
    assert annotation.error and _evidence_outcome(annotation) == (policy.PAPERS_ADDED, added, 0, 0)
    assert annotation.external_evidence["papers_in_pool"] is True


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (dict(listed=5, fetched=4, added=3, cited=2), (policy.PAPERS_ADDED, 3, 1, 2)),
        (dict(listed=12, fetched=10, added=10, cited=0), (policy.PAPERS_ADDED, 10, 0, 0)),
        (dict(listed=5, fetched=4, added=0, cited=0), (policy.PAPERS_ALREADY_RETRIEVED, 0, 4, 0)),
        (dict(listed=5, fetched=4, added=None, cited=0), (policy.PAPERS_NOT_USED, 0, 0, 0)),
        (dict(listed=5, fetched=0, added=None, cited=0), (policy.NO_USABLE_PAPERS, 0, 0, 0)),
        (dict(listed=0, fetched=0, added=None, cited=0), (policy.NO_PAPERS_LISTED, 0, 0, 0)),
        (
            dict(listed=5, fetched=0, added=None, cited=0, error="ConnectError"),
            (policy.FETCH_FAILED, 0, 0, 0),
        ),
    ],
)
def test_evidence_detail_is_read_back(values, expected):
    detail = policy.evidence_detail(
        "OncoTagger (oncotagger_outputs_20261101)", **{"error": None, **values}
    )
    assert policy.evidence_outcome(detail) == expected


def test_unknown_evidence_detail_is_an_error():
    with pytest.raises(ValueError, match="not an OncoTagger evidence detail"):
        policy.evidence_outcome("OncoTagger: 1 paper")


@pytest.mark.parametrize("gene", ["SYNTHOT3", "SYNTHOT4"])  # IIIc, IV
async def test_ignore_tier_changes_nothing(mysql_mode, pipeline, monkeypatch, gene):
    from datetime import datetime, timezone
    from src.models.schema import GeneAnnotation

    class SeededStore(_RunStore):
        async def get_gene_annotation(self, requested_gene, tumor_type=None):
            self.normal_reads.append(requested_gene)
            return {"annotation": GeneAnnotation(gene=gene, cancer_associated=True).model_dump(),
                    "updated_at": seeded_at}

    seeded_at = datetime.now(timezone.utc)
    with_store, without_store = SeededStore(), SeededStore()
    with_result = await orchestrator.run_pipeline([gene], run_store=with_store)
    monkeypatch.setattr(mysql_mode, "assessment_mode_enabled", False)
    without_result = await orchestrator.run_pipeline([gene], run_store=without_store)
    assert _comparable(_one(with_result)) == _comparable(_one(without_result))
    assert with_result.model_dump(exclude={"run_id", "timestamp", "timings_ms", "annotations"}) == (
        without_result.model_dump(exclude={"run_id", "timestamp", "timings_ms", "annotations"})
    )
    assert _one(with_result).cache_status == "reused"
    assert with_store.normal_reads == without_store.normal_reads == [gene]
    assert pipeline["prompts"] == []
    assert pipeline["from_assessment"] == [] and pipeline["efetched"] == []


async def test_ignore_tier_never_marks_a_gene_as_not_cancer(mysql_mode, pipeline):
    annotation = _one(await orchestrator.run_pipeline(["SYNTHOT4"]))  # IV
    assert annotation.cancer_associated is True  # ACGC's own call, not OncoTagger's IV


async def test_without_the_blinding_exemption_no_tier_applies(mysql_mode, pipeline, monkeypatch):
    monkeypatch.setattr(mysql_mode, "assessment_mode_allow_unknown_blinding_producers", "")
    for gene in ("SYNTHOT1", "SYNTHOT2"):  # would be REUSE / EVIDENCE
        annotation = _one(await orchestrator.run_pipeline([gene]))
        assert annotation.external_assessment is None
        assert not [
            f for f in annotation.quality_flags if f.code.startswith(("oncotagger", "assessment"))
        ]
    assert pipeline["from_assessment"] == [] and pipeline["efetched"] == []


async def test_non_oncotagger_producer_in_mysql_is_reused_whatever_its_class(
    mysql_mode, pipeline, monkeypatch, classed
):
    other = [
        _as_class(r, r.decisions.bucket.subtypes[0], producer="other-assessor") for r in classed
    ]
    monkeypatch.setattr(FakeDBStore, "records", other)
    monkeypatch.setattr(mysql_mode, "assessment_mode_db_producer", "other-assessor")
    monkeypatch.setattr(
        mysql_mode, "assessment_mode_allow_unknown_blinding_producers", "other-assessor"
    )
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)
    await orchestrator.run_pipeline(["SYNTHOT4"])  # class IV, but not OncoTagger
    assert pipeline["from_assessment"] == ["SYNTHOT4"]
    assert FakeDBStore.score_reads == 0
    index = await assessments.get_db_assessment_index("other-assessor")
    monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.8)
    assert await assessments.get_db_assessment_index("other-assessor") is index
    assert FakeDBStore.score_reads == 0


@pytest.mark.parametrize("gene", ["SYNTHOT1", "SYNTHOT2", "SYNTHOT3", "SYNTHOT4"])
async def test_each_route_gives_the_same_result_from_a_file_and_from_mysql(
    mysql_mode, pipeline, monkeypatch, tmp_path, classed, gene
):
    from_mysql = _comparable(_one(await orchestrator.run_pipeline([gene], run_store=_RunStore())))
    seen_mysql = {key: list(value) for key, value in pipeline.items()}
    for value in pipeline.values():
        value.clear()
    _use_file(monkeypatch, tmp_path, classed)
    from_file = _comparable(_one(await orchestrator.run_pipeline([gene], run_store=_RunStore())))
    if from_mysql.get("cached_at"):
        from_mysql = {**from_mysql, "cached_at": None, "last_pubmed_checked_at": None}
        from_file = {**from_file, "cached_at": None, "last_pubmed_checked_at": None}
    assert from_file == from_mysql and pipeline == seen_mysql
    route = {"SYNTHOT1": "reuse", "SYNTHOT2": "evidence"}.get(gene, "ignore")
    assert bool(pipeline["from_assessment"]) == (route == "reuse")
    assert bool(pipeline["efetched"]) == (route == "evidence")
    assert bool(pipeline["prompts"]) == (route != "reuse")
