"""Assessment mode reading from gene_assessments (ASSESSMENT_MODE_SOURCE=mysql).

The fake-store tests need no database; the last test runs against real MySQL
when allowed (see tests/test_assessment_store.py), else skips. All records
are SYNTHETIC.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.models.gene_assessment import GeneAssessment
from src.pipeline import assessment_store, assessments, oncotagger_import as oi
from src.pipeline import orchestrator
from tests.assessment_fakes import fake_read_snapshot
from tests.oncotagger_fixture import build_tarball
from tests.test_assessment_store import store  # noqa: F401  (real-MySQL fixture)

FIXTURE = Path(__file__).parent / "fixtures" / "assessment_mode" / "synthetic_assessments.jsonl"


def _records() -> list[GeneAssessment]:
    return [GeneAssessment.model_validate_json(line) for line in FIXTURE.read_text().splitlines()]


class FakeStore:
    table = "gene_assessments"
    fetches = 0
    signature: tuple = ()
    records: list = []
    fail: Exception | None = None

    @classmethod
    async def create(cls, table_prefix=None):
        if cls.fail is not None:
            raise cls.fail
        return cls()

    async def snapshot_signature(self, producer):
        return FakeStore.signature

    async def fetch_records(self, producer):
        FakeStore.fetches += 1
        return [r for r in FakeStore.records if r.provenance.producer == producer]

    def read_snapshot(self, producer):
        return fake_read_snapshot(FakeStore.signature, [
            (r, r.decisions.bucket.value, "synthetic-export", None)
            for r in FakeStore.records if r.provenance.producer == producer
        ])

    async def close(self):
        pass


@pytest.fixture
def db_mode(monkeypatch):
    s = assessments.settings
    monkeypatch.setattr(s, "assessment_mode_enabled", True)
    monkeypatch.setattr(s, "assessment_mode_source", "mysql")
    monkeypatch.setattr(s, "assessment_mode_db_producer", "synthetic-fixture")
    monkeypatch.setattr(s, "assessment_mode_file", "")
    monkeypatch.setattr(s, "assessment_mode_allow_synthetic", True)
    monkeypatch.setattr(s, "assessment_mode_require_full_blinding", True)
    monkeypatch.setattr(assessment_store, "AssessmentStore", FakeStore)
    FakeStore.fetches, FakeStore.fail = 0, None
    FakeStore.records = _records()
    FakeStore.signature = (len(FakeStore.records), "synthetic-export", "2026-11-01 00:00:00")
    assessments._INDEX_CACHE.clear()
    assessments._DB_INDEX_CACHE.clear()
    yield
    assessments._INDEX_CACHE.clear()
    assessments._DB_INDEX_CACHE.clear()


async def test_default_source_is_file_and_never_touches_the_database(monkeypatch):
    assert assessments.settings.assessment_mode_source == "file"
    monkeypatch.setattr(assessments.settings, "assessment_mode_enabled", True)
    monkeypatch.setattr(assessments.settings, "assessment_mode_file", str(FIXTURE))
    monkeypatch.setattr(assessments.settings, "assessment_mode_allow_synthetic", True)

    async def boom(_producer):
        raise AssertionError("file mode must not read MySQL")

    monkeypatch.setattr(assessments, "get_db_assessment_index", boom)
    assessments._INDEX_CACHE.clear()
    assert await assessments.load_assessment_index_for_run_async() == (
        assessments.load_assessment_index_for_run()
    )


async def test_flag_off_reads_nothing(monkeypatch):
    monkeypatch.setattr(assessments.settings, "assessment_mode_enabled", False)
    monkeypatch.setattr(assessments.settings, "assessment_mode_source", "mysql")

    async def boom(_producer):
        raise AssertionError("assessment table read while assessment mode is off")

    monkeypatch.setattr(assessments, "get_db_assessment_index", boom)
    assert await assessments.load_assessment_index_for_run_async() == (None, None)
    assert "load_assessment_index_for_run_async" not in vars(orchestrator)


async def test_mysql_source_builds_the_index_from_the_table(db_mode):
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert warning is None
    assert index.path == "mysql:gene_assessments?producer=synthetic-fixture"
    # Same filtering as a file: SYNTHGENE4 is oncokb_blinded in the fixture.
    expected = assessments.build_index(_records(), allow_synthetic=True)
    assert set(index.by_symbol) == set(expected.by_symbol)
    assert index.ignored == expected.ignored


async def test_index_is_cached_until_the_table_changes(db_mode):
    await assessments.load_assessment_index_for_run_async()
    await assessments.load_assessment_index_for_run_async()
    assert FakeStore.fetches == 1
    FakeStore.signature = (len(FakeStore.records), "synthetic-export-2", "2026-12-01 00:00:00")
    await assessments.load_assessment_index_for_run_async()
    assert FakeStore.fetches == 2


async def test_unreachable_table_falls_back_to_the_file(db_mode, monkeypatch):
    FakeStore.fail = ConnectionRefusedError("synthetic")
    monkeypatch.setattr(assessments.settings, "assessment_mode_file", str(FIXTURE))
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert index is not None and index.path == str(FIXTURE)
    assert "assessment file was used instead" in warning


async def test_empty_table_falls_back_to_the_file(db_mode, monkeypatch):
    FakeStore.records, FakeStore.signature = [], (0, None, None)
    monkeypatch.setattr(assessments.settings, "assessment_mode_file", str(FIXTURE))
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert index.path == str(FIXTURE) and warning


async def test_unreachable_table_without_file_degrades_to_normal_pipeline(db_mode):
    FakeStore.fail = ConnectionRefusedError("synthetic")
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert index is None and "normal pipeline" in warning


async def test_duplicate_genes_in_table_reject_it_whole(db_mode):
    FakeStore.records = _records() + [
        _records()[0].model_copy(update={"assessment_id": "synthetic:dup"})
    ]
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert index is None and warning


async def test_imported_oncotagger_rows_are_read_back(store, tmp_path, monkeypatch):  # noqa: F811
    s = assessments.settings
    monkeypatch.setattr(s, "assessment_db_table_prefix", store.table[: -len("gene_assessments")])
    monkeypatch.setattr(s, "assessment_mode_enabled", True)
    monkeypatch.setattr(s, "assessment_mode_source", "mysql")
    monkeypatch.setattr(s, "assessment_mode_db_producer", "oncotagger")
    assessments._DB_INDEX_CACHE.clear()
    path = build_tarball(tmp_path, "20261101")
    info = oi.export_info(path, oi.sha256_file(path))
    await store.load_export(info, oi.iter_assessments(path, info))

    # Default: blinding "unknown" is not all_curated_blinded, so nothing is used.
    monkeypatch.setattr(s, "assessment_mode_require_full_blinding", True)
    index, warning = await assessments.load_assessment_index_for_run_async()
    assert warning is None and len(index) == 0
    assert index.ignored == {"blinding_mode:unknown": 4}

    monkeypatch.setattr(s, "assessment_mode_require_full_blinding", False)
    index, _ = await assessments.load_assessment_index_for_run_async()
    # SYNTHOT3 (headline IV) is in the IGNORE tier of the OncoTagger class policy.
    assert sorted(index.by_symbol) == ["SYNTHOT1", "SYNTHOT2", "SYNTHOT4"]
    assert index.ignored == {"oncotagger_ignored:IV": 1}
    assert index.by_hgnc["HGNC:999101"].decisions.bucket.value == "I"
    assessments._DB_INDEX_CACHE.clear()


async def test_oncotagger_class_policy_on_imported_rows(store, tmp_path, monkeypatch):  # noqa: F811
    """Fixture headlines: SYNTHOT1 Ib, SYNTHOT2 IIIa (central 0.4721), SYNTHOT3 IV,
    SYNTHOT4 IIa (no scores row)."""
    s = assessments.settings
    monkeypatch.setattr(s, "assessment_db_table_prefix", store.table[: -len("gene_assessments")])
    monkeypatch.setattr(s, "assessment_mode_enabled", True)
    monkeypatch.setattr(s, "assessment_mode_source", "mysql")
    monkeypatch.setattr(s, "assessment_mode_db_producer", "oncotagger")
    monkeypatch.setattr(s, "assessment_mode_require_full_blinding", True)
    monkeypatch.setattr(s, "assessment_mode_allow_unknown_blinding_producers", "oncotagger")
    monkeypatch.setattr(s, "oncotagger_reuse_min_class", "IIb")
    monkeypatch.setattr(s, "oncotagger_evidence_min_class", "IIIb")
    monkeypatch.setattr(s, "oncotagger_evidence_min_score", None)
    assessments._DB_INDEX_CACHE.clear()
    path = build_tarball(tmp_path, "20261101")
    info = oi.export_info(path, oi.sha256_file(path))
    await store.load_export(info, oi.iter_scored_assessments(path, info))
    try:
        index, warning = await assessments.load_assessment_index_for_run_async()
        assert warning is None
        tiers = {symbol: index.tier(record) for symbol, record in index.by_symbol.items()}
        assert tiers == {"SYNTHOT1": "reuse", "SYNTHOT2": "evidence", "SYNTHOT4": "reuse"}
        assert index.ignored == {"oncotagger_ignored:IV": 1}

        # The column wins over a conflicting JSON headline, with the score from
        # the same stored row and its export identity.
        async with store._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"UPDATE {store.table} SET final_class = %s WHERE gene = %s",
                    ("IIIa", "SYNTHOT1"),
                )
        assessments._DB_INDEX_CACHE.clear()
        rows = await store.fetch_oncotagger_rows("oncotagger")
        record, final_class, export_id, score = next(row for row in rows if row[0].gene.symbol == "SYNTHOT1")
        assert (record.decisions.bucket.subtypes[0], final_class, export_id, score) == (
            "Ib", "IIIa", info.export_id, 0.93456789
        )
        index, _ = await assessments.load_assessment_index_for_run_async()
        assert index.tier(index.by_symbol["SYNTHOT1"]) == "evidence"
        async with store._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"UPDATE {store.table} SET final_class = %s WHERE gene = %s",
                    ("Ib", "SYNTHOT1"),
                )
        assessments._DB_INDEX_CACHE.clear()

        # The score filter reads central_score from the table (0.4721 for SYNTHOT2).
        monkeypatch.setattr(s, "oncotagger_evidence_min_score", 0.5)
        index, _ = await assessments.load_assessment_index_for_run_async()
        assert sorted(index.by_symbol) == ["SYNTHOT1", "SYNTHOT4"]
        assert index.ignored["oncotagger_ignored:IIIa:score"] == 1
        monkeypatch.setattr(s, "oncotagger_evidence_min_score", 0.47)
        index, _ = await assessments.load_assessment_index_for_run_async()
        assert index.tier(index.by_symbol["SYNTHOT2"]) == "evidence"
        assert {record.assessment_id: score for record, _, _, score in await store.fetch_oncotagger_rows("oncotagger")} == {
            "oncotagger:20261101:HGNC:999101": 0.93456789,
            "oncotagger:20261101:HGNC:999102": 0.4721,
            "oncotagger:20261101:HGNC:999103": 0.0312,
            next(
                r.assessment_id for r in index.by_symbol.values() if r.gene.symbol == "SYNTHOT4"
            ): None,
        }
    finally:
        assessments._DB_INDEX_CACHE.clear()
