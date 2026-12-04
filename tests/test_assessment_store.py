"""MySQL gene_assessments / assessment_imports store (src/pipeline/assessment_store.py).

Runs against a real MySQL (no mocking: the point is the staging swap in real
SQL). tests/conftest.py only allows that with ACGC_ALLOW_DESTRUCTIVE_TESTS=1
and a MYSQL_DATABASE whose name contains "test"; otherwise every test here
skips. Each test uses its own random table prefix and drops its tables.
Data is SYNTHETIC (tests/fixtures/oncotagger_export/).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import pymysql
import pytest

from src.config import settings
from src.models.gene_assessment import GeneAssessment
from src.pipeline import oncotagger_import as oi
from src.pipeline.assessment_store import (
    STATUS_DONE,
    STATUS_FAILED,
    AssessmentImportConflict,
    AssessmentStore,
    connection_kwargs,
)
from tests.oncotagger_fixture import build_tarball

SYNTHETIC_ASSESSMENTS = (
    Path(__file__).parent / "fixtures" / "assessment_mode" / "synthetic_assessments.jsonl"
)
SKIP_REASON = (
    "MySQL not reachable or not allowed (set ACGC_ALLOW_DESTRUCTIVE_TESTS=1 and MYSQL_* to a "
    "disposable database whose name contains 'test')"
)


@pytest.fixture
async def store():
    prefix = f"ot_test_{uuid.uuid4().hex[:8]}_"
    try:
        store = await AssessmentStore.create(prefix)
        await store.ensure_schema()
    except Exception as exc:
        pytest.skip(f"{SKIP_REASON}: {exc}")
    yield store
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            for table in (store.table, store.staging_table, store.old_table, store.imports_table):
                await cursor.execute(f"DROP TABLE IF EXISTS {table}")
    await store.close()


def _export(tmp_path: Path, date: str):
    path = build_tarball(tmp_path / date, date)
    return path, oi.export_info(path, oi.sha256_file(path))


def _sync_query(sql: str, args=()) -> list:
    """A second, independent connection, like a concurrent reader."""
    kwargs = connection_kwargs()
    conn = pymysql.connect(
        host=kwargs["host"],
        port=kwargs["port"],
        user=kwargs["user"],
        password=kwargs["password"],
        database=kwargs["db"],
        autocommit=True,
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, args)
            return list(cursor.fetchall())
    finally:
        conn.close()


async def _live(store) -> set:
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(f"SELECT assessment_id, export_id FROM {store.table}")
            return set(await cursor.fetchall())


async def test_load_records_rows_and_import_status(store, tmp_path):
    path, info = _export(tmp_path, "20261101")
    result = await store.load_export(info, oi.iter_assessments(path, info))
    assert result.status == "loaded" and result.n_records == 4
    live = await _live(store)
    assert {export for _, export in live} == {"oncotagger_outputs_20261101"}
    assert "oncotagger:20261101:HGNC:999101" in {aid for aid, _ in live}
    record = await store.get_import(info.export_id)
    assert record.status == STATUS_DONE and record.sha256 == info.sha256
    assert record.n_records == 4 and record.finished_at and record.error is None
    rows = _sync_query(
        f"SELECT gene, hgnc_id, producer, final_class FROM {store.table} ORDER BY gene"
    )
    assert rows[0] == ("SYNTHOT1", "HGNC:999101", "oncotagger", "I")
    assert rows[3] == ("SYNTHOT4", None, "oncotagger", "II")
    fetched = await store.fetch_records("oncotagger")
    assert {r.gene.symbol for r in fetched} == {"SYNTHOT1", "SYNTHOT2", "SYNTHOT3", "SYNTHOT4"}


async def test_reloading_a_loaded_export_is_a_no_op(store, tmp_path):
    path, info = _export(tmp_path, "20261101")
    await store.load_export(info, oi.iter_assessments(path, info))
    before = await store.get_import(info.export_id)

    def must_not_convert():
        raise AssertionError("an already-loaded export must not be converted again")
        yield  # pragma: no cover

    result = await store.load_export(info, must_not_convert())
    assert result.status == "already_loaded"
    assert await store.get_import(info.export_id) == before


async def test_same_export_id_with_different_contents_is_refused(store, tmp_path):
    path, info = _export(tmp_path, "20261101")
    await store.load_export(info, oi.iter_assessments(path, info))
    before = await store.get_import(info.export_id)
    other = oi.ExportInfo(info.export_id, info.export_date, info.file_name, "f" * 64)
    with pytest.raises(AssessmentImportConflict):
        await store.load_export(other, oi.iter_assessments(path, info))
    assert await store.get_import(info.export_id) == before


async def test_readers_see_the_old_export_until_the_swap(store, tmp_path, monkeypatch):
    monkeypatch.setattr("src.pipeline.assessment_store._INSERT_BATCH", 1)
    old_path, old_info = _export(tmp_path, "20261101")
    await store.load_export(old_info, oi.iter_assessments(old_path, old_info))
    old_rows = await _live(store)
    new_path, new_info = _export(tmp_path, "20261201")
    seen_mid_load = []

    def watched():
        for i, record in enumerate(oi.iter_assessments(new_path, new_info)):
            if i == 2:  # two new rows already sit in staging
                staged = _sync_query(f"SELECT COUNT(*) FROM {store.staging_table}")[0][0]
                live = set(_sync_query(f"SELECT assessment_id, export_id FROM {store.table}"))
                seen_mid_load.append((staged, live))
            yield record

    await store.load_export(new_info, watched())
    ((staged, live_mid_load),) = seen_mid_load
    assert staged == 2
    assert live_mid_load == old_rows  # complete old set, nothing of the new one
    after = await _live(store)
    assert {export for _, export in after} == {"oncotagger_outputs_20261201"}
    assert len(after) == 4
    assert not _sync_query("SHOW TABLES LIKE %s", (store.staging_table,))
    assert not _sync_query("SHOW TABLES LIKE %s", (store.old_table,))


async def test_failed_load_keeps_previous_data_and_records_error(store, tmp_path):
    old_path, old_info = _export(tmp_path, "20261101")
    await store.load_export(old_info, oi.iter_assessments(old_path, old_info))
    old_rows = await _live(store)
    new_path, new_info = _export(tmp_path, "20261201")

    def broken():
        for i, record in enumerate(oi.iter_assessments(new_path, new_info)):
            if i == 2:
                raise oi.OncoTaggerExportError("synthetic failure mid-export")
            yield record

    with pytest.raises(oi.OncoTaggerExportError):
        await store.load_export(new_info, broken())
    assert await _live(store) == old_rows
    failed = await store.get_import(new_info.export_id)
    assert failed.status == STATUS_FAILED
    assert "synthetic failure mid-export" in failed.error
    assert failed.finished_at is not None
    assert not _sync_query("SHOW TABLES LIKE %s", (store.staging_table,))
    assert await store.done_export_ids() == {old_info.export_id: old_info.sha256}

    # A failed export can be retried and then succeeds.
    result = await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    assert result.status == "loaded"
    assert (await store.get_import(new_info.export_id)).error is None


async def test_empty_export_never_replaces_data(store, tmp_path):
    old_path, old_info = _export(tmp_path, "20261101")
    await store.load_export(old_info, oi.iter_assessments(old_path, old_info))
    old_rows = await _live(store)
    _, new_info = _export(tmp_path, "20261201")
    with pytest.raises(ValueError, match="no records"):
        await store.load_export(new_info, iter(()))
    assert await _live(store) == old_rows
    assert (await store.get_import(new_info.export_id)).status == STATUS_FAILED


async def test_other_producers_rows_survive_the_swap(store, tmp_path):
    other = GeneAssessment.model_validate(
        json.loads(SYNTHETIC_ASSESSMENTS.read_text().splitlines()[0])
    )
    _sync_query(
        f"INSERT INTO {store.table} (assessment_id, gene, hgnc_id, producer, export_id, final_class, "
        "record_json, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())",
        (
            other.assessment_id,
            other.gene.symbol,
            other.gene.hgnc_id,
            other.provenance.producer,
            "synthetic-export",
            other.decisions.bucket.value,
            other.model_dump_json(),
        ),
    )
    for date in ("20261101", "20261201"):
        path, info = _export(tmp_path, date)
        await store.load_export(info, oi.iter_assessments(path, info))
    kept = await store.fetch_records("synthetic-fixture")
    assert [r.assessment_id for r in kept] == [other.assessment_id]
    assert len(await store.fetch_records("oncotagger")) == 4


async def test_cli_load_mysql_and_out(store, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        settings, "assessment_db_table_prefix", store.table[: -len("gene_assessments")]
    )
    path, info = _export(tmp_path, "20261101")
    out = tmp_path / "records.jsonl"
    assert (
        await asyncio.to_thread(
            oi.main, ["--tarball", str(path), "--load-mysql", "--out", str(out)]
        )
        == 0
    )
    first = json.loads(capsys.readouterr().out)
    assert first["load"]["status"] == "loaded" and first["load"]["n_records"] == 4
    assert len(out.read_text().splitlines()) == 4
    out.unlink()
    assert (
        await asyncio.to_thread(
            oi.main, ["--tarball", str(path), "--load-mysql", "--out", str(out)]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["load"]["status"] == "already_loaded"
    assert len(out.read_text().splitlines()) == 4  # JSONL still written on a no-op load
