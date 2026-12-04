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
from pymysql.err import OperationalError

from src.config import settings
from src.models.gene_assessment import GeneAssessment
from src.pipeline import oncotagger_import as oi
from src.pipeline.assessment_store import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUPERSEDED,
    AssessmentImportConflict,
    AssessmentStore,
    StaleExportError,
    batches,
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


# Only "cannot connect / not allowed" skips: tests/conftest.py refuses with
# ConnectionRefusedError; otherwise only these MySQL client/server codes:
# 2002/2003/2005 cannot connect (socket, TCP, unknown host), 2013 connection
# lost during the handshake, 1045 access denied, 1044 no access to the
# database, 1049 unknown database. Any other error fails the test.
MYSQL_UNAVAILABLE_CODES = frozenset({2002, 2003, 2005, 2013, 1044, 1045, 1049})


def mysql_unavailable(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionRefusedError):
        return True
    return (
        isinstance(exc, OperationalError)
        and bool(exc.args)
        and exc.args[0] in MYSQL_UNAVAILABLE_CODES
    )


@pytest.fixture
async def store():
    prefix = f"ot_test_{uuid.uuid4().hex[:8]}_"
    try:
        store = await AssessmentStore.create(prefix)
    except Exception as exc:
        if not mysql_unavailable(exc):
            raise
        pytest.skip(f"{SKIP_REASON}: {exc}")
    try:
        await store.ensure_schema()
    except BaseException:
        await store.close()
        raise
    yield store
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            for table in (store.table, store.staging_table, store.old_table, store.imports_table):
                await cursor.execute(f"DROP TABLE IF EXISTS {table}")
    await store.close()


def _export(tmp_path: Path, date: str):
    path = build_tarball(tmp_path / date, date)
    return path, oi.export_info(path, oi.sha256_file(path))


def _pymysql_kwargs() -> dict:
    kwargs = connection_kwargs()
    return dict(
        host=kwargs["host"],
        port=kwargs["port"],
        user=kwargs["user"],
        password=kwargs["password"],
        database=kwargs["db"],
        autocommit=True,
    )


def _sync_query(sql: str, args=()) -> list:
    """A second, independent connection, like a concurrent reader."""
    conn = pymysql.connect(**_pymysql_kwargs())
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
    # final_class is the exact triage.tsv headline, not the bucket.
    assert [row[3] for row in rows] == ["Ib", "IIIa", "IV", "IIa"]
    assert rows[0] == ("SYNTHOT1", "HGNC:999101", "oncotagger", "Ib")
    assert rows[3] == ("SYNTHOT4", None, "oncotagger", "IIa")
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
    monkeypatch.setattr("src.pipeline.assessment_store._INSERT_BATCH_ROWS", 1)
    old_path, old_info = _export(tmp_path, "20261101")
    await store.load_export(old_info, oi.iter_assessments(old_path, old_info))
    old_rows = await _live(store)
    new_path, new_info = _export(tmp_path, "20261201")
    seen_mid_load = []

    def watched():
        for i, record in enumerate(oi.iter_assessments(new_path, new_info)):
            # Batches of one, pulled one row ahead: when record 3 is produced,
            # records 0 and 1 are inserted into staging.
            if i == 3:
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


async def _cli_with_existing_out(store, tmp_path, monkeypatch):
    monkeypatch.setattr(
        settings, "assessment_db_table_prefix", store.table[: -len("gene_assessments")]
    )
    path, info = _export(tmp_path, "20261101")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = out_dir / "records.jsonl"
    out.write_text("PREVIOUS\n")
    return path, info, out


def _assert_out_untouched(out: Path) -> None:
    assert out.read_text() == "PREVIOUS\n"
    assert [p.name for p in out.parent.iterdir()] == ["records.jsonl"]  # no temp file left


async def test_cli_failure_in_final_batch_keeps_existing_out(store, tmp_path, monkeypatch):
    path, info, out = await _cli_with_existing_out(store, tmp_path, monkeypatch)
    monkeypatch.setattr("src.pipeline.assessment_store._INSERT_BATCH_ROWS", 2)
    real_insert = AssessmentStore._insert_batch
    calls = []

    async def fail_last(self, cursor, insert, batch):
        calls.append(len(batch))
        if len(calls) == 2:  # 4 records in batches of 2: the second is the final one
            raise RuntimeError("synthetic failure in the final batch")
        await real_insert(self, cursor, insert, batch)

    monkeypatch.setattr(AssessmentStore, "_insert_batch", fail_last)
    argv = ["--tarball", str(path), "--load-mysql", "--out", str(out)]
    with pytest.raises(RuntimeError, match="final batch"):
        await asyncio.to_thread(oi.main, argv)
    assert calls == [2, 2]
    _assert_out_untouched(out)
    assert (await store.get_import(info.export_id)).status == STATUS_FAILED
    assert await _live(store) == set()


async def test_cli_failure_in_rename_keeps_existing_out(store, tmp_path, monkeypatch):
    path, info, out = await _cli_with_existing_out(store, tmp_path, monkeypatch)

    async def fail_rename(self, cursor, export_id):
        # Every record has been converted and staged (and written to the temp
        # file) by now; the swap itself fails.
        await cursor.execute("RENAME TABLE no_such_table_x TO no_such_table_y")

    monkeypatch.setattr(AssessmentStore, "_publish", fail_rename)
    argv = ["--tarball", str(path), "--load-mysql", "--out", str(out)]
    with pytest.raises(pymysql.err.MySQLError):
        await asyncio.to_thread(oi.main, argv)
    _assert_out_untouched(out)
    assert await _live(store) == set()


async def test_cli_jsonl_fsync_failure_stops_publication(store, tmp_path, monkeypatch):
    import errno

    path, info, out = await _cli_with_existing_out(store, tmp_path, monkeypatch)

    def disk_full(fd):
        raise OSError(errno.ENOSPC, "synthetic: no space left on device")

    monkeypatch.setattr(oi.os, "fsync", disk_full)
    argv = ["--tarball", str(path), "--load-mysql", "--out", str(out)]
    with pytest.raises(OSError, match="no space left"):
        await asyncio.to_thread(oi.main, argv)
    _assert_out_untouched(out)
    assert await _live(store) == set()  # never published
    record = await store.get_import(info.export_id)
    assert record.status == STATUS_FAILED and "no space left" in record.error


# --- all-or-nothing exports (item: partial exports) --------------------------------


def _bad_headline(relative, data):
    if relative.endswith("triage.tsv"):
        return data.replace(b"\tIIa\t", b"\tIIz\t")
    return data


async def test_one_bad_gene_keeps_the_snapshot_and_writes_no_jsonl(
    store, tmp_path, monkeypatch, capsys
):
    old_path, old_info = _export(tmp_path, "20261101")
    await store.load_export(old_info, oi.iter_assessments(old_path, old_info))
    old_rows = await _live(store)
    bad = build_tarball(tmp_path / "bad", "20261201", mutate=_bad_headline)
    monkeypatch.setattr(
        settings, "assessment_db_table_prefix", store.table[: -len("gene_assessments")]
    )
    out = tmp_path / "out" / "records.jsonl"
    code = await asyncio.to_thread(
        oi.main, ["--tarball", str(bad), "--load-mysql", "--out", str(out)]
    )
    assert code == 2
    assert "unknown_headline" in capsys.readouterr().err
    assert await _live(store) == old_rows
    failed = await store.get_import("oncotagger_outputs_20261201")
    assert failed.status == STATUS_FAILED and "unknown_headline" in failed.error
    assert not out.exists() and not list(out.parent.glob("*"))  # no partial JSONL
    assert not _sync_query("SHOW TABLES LIKE %s", (store.staging_table,))


# --- publication / ledger consistency ------------------------------------------------


class SimulatedCrash(BaseException):
    """Stands in for the process dying: nothing after it runs in this load."""


async def _two_exports(store, tmp_path):
    old_path, old_info = _export(tmp_path, "20261101")
    await store.load_export(old_info, oi.iter_assessments(old_path, old_info))
    new_path, new_info = _export(tmp_path, "20261201")
    return new_path, new_info


async def test_crash_right_after_the_rename_is_reconciled_as_done(store, tmp_path, monkeypatch):
    new_path, new_info = await _two_exports(store, tmp_path)
    real_publish = AssessmentStore._publish

    async def publish_then_die(self, cursor, export_id):
        await real_publish(self, cursor, export_id)
        raise SimulatedCrash()

    monkeypatch.setattr(AssessmentStore, "_publish", publish_then_die)
    with pytest.raises(SimulatedCrash):
        await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    monkeypatch.undo()
    # New rows are live; the ledger still says running, never failed.
    assert {e for _, e in await _live(store)} == {new_info.export_id}
    assert (await store.get_import(new_info.export_id)).status == STATUS_RUNNING

    assert await store.reconcile() == [(new_info.export_id, STATUS_DONE)]
    record = await store.get_import(new_info.export_id)
    assert record.status == STATUS_DONE and record.n_records == 4 and record.error is None
    assert not _sync_query("SHOW TABLES LIKE %s", (store.old_table,))

    def must_not_convert():
        raise AssertionError("a reconciled export must not be loaded again")
        yield  # pragma: no cover

    result = await store.load_export(new_info, must_not_convert())
    assert result.status == "already_loaded"


async def test_next_load_reconciles_a_crashed_publication_first(store, tmp_path, monkeypatch):
    new_path, new_info = await _two_exports(store, tmp_path)
    real_publish = AssessmentStore._publish

    async def publish_then_die(self, cursor, export_id):
        await real_publish(self, cursor, export_id)
        raise SimulatedCrash()

    monkeypatch.setattr(AssessmentStore, "_publish", publish_then_die)
    with pytest.raises(SimulatedCrash):
        await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    monkeypatch.undo()
    result = await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    assert result.status == "already_loaded"
    assert (await store.get_import(new_info.export_id)).status == STATUS_DONE


async def test_status_update_failure_after_publish_never_marks_failed(store, tmp_path, monkeypatch):
    new_path, new_info = await _two_exports(store, tmp_path)

    async def status_write_fails(self, cursor, export_id, count):
        raise OperationalError(2013, "synthetic: lost connection during the status update")

    monkeypatch.setattr(AssessmentStore, "_record_published", status_write_fails)
    result = await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    assert result.status == "loaded"
    record = await store.get_import(new_info.export_id)
    assert record.status == STATUS_DONE  # recovered from the publication marker
    assert {e for _, e in await _live(store)} == {new_info.export_id}


async def test_status_update_and_recovery_failing_leave_running_not_failed(
    store, tmp_path, monkeypatch
):
    new_path, new_info = await _two_exports(store, tmp_path)
    published = []
    real_reconcile = AssessmentStore._reconcile_locked

    async def status_write_fails(self, cursor, export_id, count):
        published.append(export_id)
        raise OperationalError(2013, "synthetic: lost connection")

    async def reconcile_fails_after_publish(self, cursor):
        if published:
            raise OperationalError(2013, "synthetic: still no connection")
        return await real_reconcile(self, cursor)

    monkeypatch.setattr(AssessmentStore, "_record_published", status_write_fails)
    monkeypatch.setattr(AssessmentStore, "_reconcile_locked", reconcile_fails_after_publish)
    with pytest.raises(OperationalError):
        await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    monkeypatch.undo()
    assert (await store.get_import(new_info.export_id)).status == STATUS_RUNNING
    await store.reconcile()
    assert (await store.get_import(new_info.export_id)).status == STATUS_DONE


async def test_failed_cleanup_of_old_table_does_not_fail_the_export(store, tmp_path, monkeypatch):
    new_path, new_info = await _two_exports(store, tmp_path)
    real_drop = AssessmentStore._drop_quietly
    state = {"published": False}
    real_publish = AssessmentStore._publish

    async def publish(self, cursor, export_id):
        await real_publish(self, cursor, export_id)
        state["published"] = True

    class FailingCursor:
        async def execute(self, *args):
            raise OperationalError(1205, "synthetic: lock wait timeout on DROP")

    async def drop(self, cursor, table):
        if state["published"] and table == self.old_table:
            return await real_drop(self, FailingCursor(), table)
        return await real_drop(self, cursor, table)

    monkeypatch.setattr(AssessmentStore, "_publish", publish)
    monkeypatch.setattr(AssessmentStore, "_drop_quietly", drop)
    result = await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    monkeypatch.undo()
    assert result.status == "loaded"
    record = await store.get_import(new_info.export_id)
    assert record.status == STATUS_DONE and record.error is None
    assert _sync_query("SHOW TABLES LIKE %s", (store.old_table,))  # left over...
    await store.reconcile()
    assert not _sync_query("SHOW TABLES LIKE %s", (store.old_table,))  # ...and cleaned later


async def test_rename_failure_is_recorded_and_keeps_the_old_snapshot(store, tmp_path, monkeypatch):
    new_path, new_info = await _two_exports(store, tmp_path)
    old_rows = await _live(store)
    # An existing _old table makes the RENAME fail (it is never published).
    real_stage = AssessmentStore._stage

    async def stage_then_block(self, cursor, export_id, records, producer):
        count = await real_stage(self, cursor, export_id, records, producer)
        await cursor.execute(f"CREATE TABLE {self.old_table} (x INT)")
        return count

    monkeypatch.setattr(AssessmentStore, "_stage", stage_then_block)
    with pytest.raises(OperationalError):
        await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    monkeypatch.undo()
    assert await _live(store) == old_rows
    record = await store.get_import(new_info.export_id)
    assert record.status == STATUS_FAILED
    assert not _sync_query("SHOW TABLES LIKE %s", (store.staging_table,))


# --- monotonic snapshot ------------------------------------------------------------


async def test_an_older_export_never_replaces_a_newer_live_one(store, tmp_path):
    new_path, new_info = _export(tmp_path, "20261201")
    await store.load_export(new_info, oi.iter_assessments(new_path, new_info))
    live = await _live(store)
    old_path, old_info = _export(tmp_path, "20261101")

    def must_not_convert():
        raise AssertionError("a stale export must be refused before converting")
        yield  # pragma: no cover

    with pytest.raises(StaleExportError):
        await store.load_export(old_info, must_not_convert())
    assert await _live(store) == live
    record = await store.get_import(old_info.export_id)
    assert record.status == STATUS_SUPERSEDED and "20261201" in record.error


async def test_newer_export_published_during_a_load_wins(store, tmp_path):
    """The check is repeated under the lock right before publishing."""
    old_path, old_info = _export(tmp_path, "20261101")
    new_path, new_info = _export(tmp_path, "20261201")

    def old_records_while_newer_appears():
        for i, record in enumerate(oi.iter_assessments(old_path, old_info)):
            if i == 1:
                # Simulates a newer export becoming live (rows written directly,
                # since the lock is held by this very load).
                for rec in oi.iter_assessments(new_path, new_info):
                    _sync_query(
                        f"INSERT INTO {store.table} (assessment_id, gene, hgnc_id, producer, "
                        "export_id, final_class, record_json, created_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())",
                        (
                            rec.assessment_id,
                            rec.gene.symbol,
                            rec.gene.hgnc_id,
                            "oncotagger",
                            new_info.export_id,
                            "Ib",
                            rec.model_dump_json(),
                        ),
                    )
            yield record

    with pytest.raises(StaleExportError):
        await store.load_export(old_info, old_records_while_newer_appears())
    assert {e for _, e in await _live(store)} == {new_info.export_id}
    assert (await store.get_import(old_info.export_id)).status == STATUS_SUPERSEDED


# --- download failures, lock name -------------------------------------------------------


async def test_record_failure_never_overwrites_running_or_done(store, tmp_path):
    path, info = _export(tmp_path, "20261101")
    await store.load_export(info, oi.iter_assessments(path, info))
    await store.record_failure(info.export_id, info.file_name, "synthetic download failure")
    assert (await store.get_import(info.export_id)).status == STATUS_DONE

    _sync_query(
        f"INSERT INTO {store.imports_table} (export_id, file_name, sha256, status, started_at) "
        "VALUES ('oncotagger_outputs_20261201', 'x', '', 'running', NOW())"
    )
    await store.record_failure("oncotagger_outputs_20261201", "x", "synthetic download failure")
    running = await store.get_import("oncotagger_outputs_20261201")
    assert running.status == STATUS_RUNNING and running.error is None

    await store.record_failure("oncotagger_outputs_20270101", "y", "first failure")
    await store.record_failure("oncotagger_outputs_20270101", "y", "second failure")
    failed = await store.get_import("oncotagger_outputs_20270101")
    assert failed.status == STATUS_FAILED and failed.error == "second failure"


def _prefix(store) -> str:
    return store.table[: -len("gene_assessments")]


async def test_failure_row_inserted_between_lookup_and_write_does_not_break_the_load(
    store, tmp_path, monkeypatch
):
    """A download-failure upsert (no lock) lands after the loader looked up the
    ledger and before it wrote 'running': the load must still go through."""
    path, info = _export(tmp_path, "20261101")
    other = await AssessmentStore.create(_prefix(store))  # another pod's connection
    real_lookup = AssessmentStore._ledger_row
    injected = []

    async def lookup_then_race(self, cursor, export_id):
        row = await real_lookup(self, cursor, export_id)
        if not injected:
            assert row is None
            await other.record_failure(export_id, info.file_name, "synthetic racing failure")
            injected.append(True)
        return row

    monkeypatch.setattr(AssessmentStore, "_ledger_row", lookup_then_race)
    try:
        result = await store.load_export(info, oi.iter_assessments(path, info))
    finally:
        await other.close()
    assert injected and result.status == "loaded" and result.n_records == 4
    record = await store.get_import(info.export_id)
    assert record.status == STATUS_DONE and record.error is None
    assert record.sha256 == info.sha256 and record.n_records == 4


async def test_interrupted_older_load_with_a_newer_live_export_is_superseded(store, tmp_path):
    """Recovery state: 20261201 is live; a 'running' row for 20261101 has no
    live rows (that load died before publishing). It can never be published
    now, so reconcile records it 'superseded' (not 'failed', which would
    suggest a retry could succeed)."""
    path, info = _export(tmp_path, "20261201")
    await store.load_export(info, oi.iter_assessments(path, info))
    _sync_query(
        f"INSERT INTO {store.imports_table} (export_id, file_name, sha256, status, started_at) "
        "VALUES ('oncotagger_outputs_20261101', 'oncotagger_outputs_20261101.tar.gz', "
        "'', 'running', NOW())"
    )
    # An interrupted load NEWER than live stays retryable: 'failed'.
    _sync_query(
        f"INSERT INTO {store.imports_table} (export_id, file_name, sha256, status, started_at) "
        "VALUES ('oncotagger_outputs_20270101', 'oncotagger_outputs_20270101.tar.gz', "
        "'', 'running', NOW())"
    )
    resolved = dict(await store.reconcile())
    assert resolved == {
        "oncotagger_outputs_20261101": STATUS_SUPERSEDED,
        "oncotagger_outputs_20270101": STATUS_FAILED,
    }
    older = await store.get_import("oncotagger_outputs_20261101")
    assert "oncotagger_outputs_20261201 is live" in older.error
    assert (await store.get_import(info.export_id)).status == STATUS_DONE


async def test_unconfirmed_lock_release_closes_the_connection(store, tmp_path, monkeypatch):
    path, info = _export(tmp_path, "20261101")
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            name = await store._lock_name(cursor)

    async def release_not_confirmed(self, cursor, lock_name):
        return False  # e.g. RELEASE_LOCK timed out or returned NULL/0

    monkeypatch.setattr(AssessmentStore, "_release", release_not_confirmed)
    assert (await store.load_export(info, oi.iter_assessments(path, info))).status == "loaded"
    # The connection that still held the lock was closed, not pooled, so
    # another session gets the lock right away.
    # (In a thread: a blocking query on the event loop thread would stall it.)
    got = await asyncio.to_thread(_sync_query, "SELECT GET_LOCK(%s, 2)", (name,))
    assert got == [(1,)]
    monkeypatch.undo()
    assert await store.reconcile() == []  # the pool still works afterwards


async def test_release_reports_failure_when_mysql_does_not_confirm(store):
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            # Never acquired by this session: RELEASE_LOCK returns 0 / NULL.
            assert await store._release(cursor, "acgc:never-acquired") is False
            name = await store._acquire(cursor)
            assert await store._release(cursor, name) is True


async def test_lock_name_includes_the_database(store):
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            name = await store._lock_name(cursor)
    assert settings.mysql_database in name and store.table in name and len(name) <= 64


# --- scores.tsv columns ---------------------------------------------------------------

# gene_assessments as first released (before the score columns), verbatim.
_PREVIOUS_GENE_ASSESSMENTS_DDL = """
CREATE TABLE {table} (
    assessment_id VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
    gene VARCHAR(64) NOT NULL,
    hgnc_id VARCHAR(32) NULL,
    producer VARCHAR(64) NOT NULL,
    export_id VARCHAR(128) NOT NULL,
    final_class VARCHAR(8) NOT NULL,
    record_json JSON NOT NULL,
    created_at DATETIME NOT NULL,
    INDEX idx_gene_assessments_gene (gene),
    INDEX idx_gene_assessments_hgnc_id (hgnc_id),
    INDEX idx_gene_assessments_producer (producer),
    INDEX idx_gene_assessments_export_id (export_id)
)
"""


def _scores_by_gene(store) -> dict:
    rows = _sync_query(
        f"SELECT gene, stream1_score, stream2_score, central_score, export_id "
        f"FROM {store.table} WHERE producer = 'oncotagger'"
    )
    return {gene: (s1, s2, c, export) for gene, s1, s2, c, export in rows}


async def _load_scored(store, path, info):
    return await store.load_export(info, oi.iter_scored_assessments(path, info))


async def test_scores_land_in_the_columns_of_the_right_gene(store, tmp_path):
    path, info = _export(tmp_path, "20261101")
    await _load_scored(store, path, info)
    export = info.export_id
    assert _scores_by_gene(store) == {
        "SYNTHOT1": (0.9123, 0.8876, 0.93456789, export),  # DOUBLE: no rounding
        "SYNTHOT2": (0.51, None, 0.4721, export),
        "SYNTHOT3": (0.02, None, 0.0312, export),
        "SYNTHOT4": (None, None, None, export),  # no scores.tsv row
    }
    # The record itself carries no scores.
    for (value,) in _sync_query(f"SELECT record_json FROM {store.table}"):
        assert "central" not in value and "stream1" not in value
    # Plain records (no side metadata) still load, with NULL scores.
    other_path, other_info = _export(tmp_path, "20261201")
    await store.load_export(other_info, oi.iter_assessments(other_path, other_info))
    assert {v[:3] for v in _scores_by_gene(store).values()} == {(None, None, None)}


async def test_missing_scores_tsv_loads_with_null_scores(store, tmp_path):
    def drop_scores(relative, data):
        return None if relative == oi.SCORES_TSV else data

    path = build_tarball(tmp_path, "20261101", mutate=drop_scores)
    info = oi.export_info(path, oi.sha256_file(path))
    assert (await _load_scored(store, path, info)).n_records == 4
    assert {v[:3] for v in _scores_by_gene(store).values()} == {(None, None, None)}


async def test_staging_swap_keeps_the_scores(store, tmp_path):
    path, info = _export(tmp_path, "20261101")
    await _load_scored(store, path, info)
    # Another producer's row that happens to have scores: copied as-is.
    _sync_query(
        f"INSERT INTO {store.table} (assessment_id, gene, hgnc_id, producer, export_id, "
        "final_class, record_json, created_at, stream1_score, stream2_score, central_score) "
        "SELECT 'synthetic:other', 'SYNTHOTHER', NULL, 'synthetic-fixture', 'other-export', "
        "'I', record_json, created_at, 0.1, 0.2, 0.3 FROM "
        f"{store.table} WHERE gene = 'SYNTHOT1'"
    )

    def rescore(relative, data):
        if relative == oi.SCORES_TSV:
            return data.replace(b"0.93456789", b"0.95").replace(b"0.4721", b"0.5")
        return data

    new_path = build_tarball(tmp_path / "new", "20261201", mutate=rescore)
    new_info = oi.export_info(new_path, oi.sha256_file(new_path))
    await _load_scored(store, new_path, new_info)
    scores = _scores_by_gene(store)
    assert scores["SYNTHOT1"] == (0.9123, 0.8876, 0.95, new_info.export_id)
    assert scores["SYNTHOT2"] == (0.51, None, 0.5, new_info.export_id)
    assert scores["SYNTHOT4"] == (None, None, None, new_info.export_id)
    assert _sync_query(
        f"SELECT stream1_score, stream2_score, central_score FROM {store.table} "
        "WHERE assessment_id = 'synthetic:other'"
    ) == [(0.1, 0.2, 0.3)]
    # The score index is on the swapped-in table too.
    assert _sync_query(
        f"SHOW INDEX FROM {store.table} WHERE Key_name = 'idx_gene_assessments_export_score'"
    )


async def test_cli_load_mysql_writes_scores(store, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "assessment_db_table_prefix", _prefix(store))
    path, _ = _export(tmp_path, "20261101")
    out = tmp_path / "records.jsonl"
    argv = ["--tarball", str(path), "--load-mysql", "--out", str(out)]
    assert await asyncio.to_thread(oi.main, argv) == 0
    assert _scores_by_gene(store)["SYNTHOT1"][2] == 0.93456789
    assert b"0.93456789" not in out.read_bytes()


async def test_migration_adds_score_columns_to_a_table_with_the_previous_ddl(store, tmp_path):
    # Recreate the live table as an existing deployment has it, with a row.
    path, info = _export(tmp_path, "20261101")
    _sync_query(f"DROP TABLE {store.table}")
    _sync_query(_PREVIOUS_GENE_ASSESSMENTS_DDL.format(table=store.table))
    _sync_query(
        f"INSERT INTO {store.table} VALUES ('synthetic:old', 'SYNTHOLD', NULL, "
        "'synthetic-fixture', 'old-export', 'I', '{{}}', NOW())".replace("{{}}", "{}")
    )
    columns = {row[0] for row in _sync_query(f"SHOW COLUMNS FROM {store.table}")}
    assert not columns & {"stream1_score", "stream2_score", "central_score"}

    await store.ensure_schema()
    await store.ensure_schema()  # idempotent
    described = {
        row[0]: (row[1].lower(), row[2]) for row in _sync_query(f"SHOW COLUMNS FROM {store.table}")
    }
    for column in ("stream1_score", "stream2_score", "central_score"):
        assert described[column] == ("double", "YES")
    index = _sync_query(
        f"SHOW INDEX FROM {store.table} WHERE Key_name = 'idx_gene_assessments_export_score'"
    )
    assert [row[4] for row in sorted(index, key=lambda r: r[3])] == ["export_id", "central_score"]
    assert _sync_query(
        f"SELECT stream1_score, stream2_score, central_score FROM {store.table}"
    ) == [(None, None, None)]

    # A load on the migrated table works and keeps the old producer's row.
    await _load_scored(store, path, info)
    assert _scores_by_gene(store)["SYNTHOT1"][2] == 0.93456789
    assert _sync_query(
        f"SELECT gene, central_score FROM {store.table} WHERE producer = 'synthetic-fixture'"
    ) == [("SYNTHOLD", None)]


async def test_migration_tolerates_a_concurrent_upgrade(store, monkeypatch):
    """Another process adds the columns between our check and our ALTER."""
    _sync_query(f"DROP TABLE {store.table}")
    _sync_query(_PREVIOUS_GENE_ASSESSMENTS_DDL.format(table=store.table))
    real_columns = AssessmentStore._columns
    calls = []

    async def stale_then_real(self, cursor):
        calls.append(1)
        if len(calls) == 1:
            found = await real_columns(self, cursor)
            _sync_query(
                f"ALTER TABLE {store.table} ADD COLUMN stream1_score DOUBLE NULL, "
                "ADD COLUMN stream2_score DOUBLE NULL, ADD COLUMN central_score DOUBLE NULL"
            )
            return found  # what we saw before the other process's ALTER
        return await real_columns(self, cursor)

    monkeypatch.setattr(AssessmentStore, "_columns", stale_then_real)
    await store.ensure_schema()
    assert len(calls) == 2


# --- round 3: failure records, schema repair under the lock, bounded release ------------


async def test_record_failure_never_reopens_a_superseded_export(store):
    await store.mark_superseded("oncotagger_outputs_20261101", "x", "synthetic: newer is live")
    await store.record_failure("oncotagger_outputs_20261101", "x", "synthetic late failure")
    record = await store.get_import("oncotagger_outputs_20261101")
    assert record.status == STATUS_SUPERSEDED and "newer is live" in record.error


async def _previous_ddl_table(store) -> None:
    _sync_query(f"DROP TABLE {store.table}")
    _sync_query(_PREVIOUS_GENE_ASSESSMENTS_DDL.format(table=store.table))


def _table_columns(store) -> list:
    return [row[0] for row in _sync_query(f"SHOW COLUMNS FROM {store.table}")]


async def test_schema_repair_waits_for_the_load_lock(store, monkeypatch):
    await _previous_ddl_table(store)
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            name = await store._lock_name(cursor)
    holder = pymysql.connect(**_pymysql_kwargs())  # another process mid-load
    try:
        with holder.cursor() as cursor:
            cursor.execute("SELECT GET_LOCK(%s, 1)", (name,))
            assert cursor.fetchone() == (1,)
        monkeypatch.setattr("src.pipeline.assessment_store._LOCK_TIMEOUT_SECONDS", 1)
        with pytest.raises(RuntimeError, match="another load holds"):
            await store.ensure_schema()
        assert "central_score" not in _table_columns(store)  # no ALTER without the lock
    finally:
        holder.close()
    monkeypatch.undo()
    await store.ensure_schema()
    assert "central_score" in _table_columns(store)


async def test_score_columns_fall_back_to_inplace(store, monkeypatch):
    await _previous_ddl_table(store)
    used = []
    real_inplace = AssessmentStore._alter_inplace

    async def instant_unsupported(self, cursor, changes):
        used.append("instant")
        raise OperationalError(1845, "synthetic: ALGORITHM=INSTANT is not supported")

    async def inplace(self, cursor, changes):
        used.append("inplace" if "ADD COLUMN" in changes else "index")
        await real_inplace(self, cursor, changes)

    monkeypatch.setattr(AssessmentStore, "_alter_instant", instant_unsupported)
    monkeypatch.setattr(AssessmentStore, "_alter_inplace", inplace)
    await store.ensure_schema()
    assert used == ["instant", "inplace", "index"]
    assert {"stream1_score", "stream2_score", "central_score"} <= set(_table_columns(store))


async def test_other_instant_errors_are_not_retried(store, monkeypatch):
    await _previous_ddl_table(store)

    async def other_error(self, cursor, changes):
        raise OperationalError(1205, "synthetic lock wait timeout")

    monkeypatch.setattr(AssessmentStore, "_alter_instant", other_error)
    with pytest.raises(OperationalError, match="lock wait timeout"):
        await store.ensure_schema()
    assert "central_score" not in _table_columns(store)


async def test_score_index_with_the_wrong_column_order_is_rebuilt(store, tmp_path):
    _sync_query(
        f"ALTER TABLE {store.table} DROP INDEX idx_gene_assessments_export_score, "
        "ADD INDEX idx_gene_assessments_export_score (central_score, export_id)"
    )
    await store.ensure_schema()
    rows = _sync_query(
        "SELECT COLUMN_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = %s AND INDEX_NAME = 'idx_gene_assessments_export_score' "
        "ORDER BY SEQ_IN_INDEX",
        (store.table,),
    )
    assert [r[0] for r in rows] == ["export_id", "central_score"]


async def test_upgraded_table_with_score_columns_in_another_physical_order(store, tmp_path):
    await _previous_ddl_table(store)
    # Upgraded by hand, columns placed differently (central first, in the middle).
    _sync_query(
        f"ALTER TABLE {store.table} ADD COLUMN central_score DOUBLE NULL AFTER gene, "
        "ADD COLUMN stream2_score DOUBLE NULL AFTER hgnc_id, "
        "ADD COLUMN stream1_score DOUBLE NULL FIRST"
    )
    _sync_query(
        f"INSERT INTO {store.table} (assessment_id, gene, hgnc_id, producer, export_id, "
        "final_class, record_json, created_at, stream1_score, stream2_score, central_score) "
        "VALUES ('synthetic:other', 'SYNTHOTHER', NULL, 'synthetic-fixture', 'other', 'I', "
        "'{}', NOW(), 0.1, 0.2, 0.3)"
    )
    assert _table_columns(store)[:3] == ["stream1_score", "assessment_id", "gene"]
    for date in ("20261101", "20261201"):  # two swaps on the reordered table
        path, info = _export(tmp_path, date)
        await _load_scored(store, path, info)
    assert _scores_by_gene(store)["SYNTHOT1"] == (0.9123, 0.8876, 0.93456789, info.export_id)
    assert _scores_by_gene(store)["SYNTHOT2"] == (0.51, None, 0.4721, info.export_id)
    assert _sync_query(
        f"SELECT stream1_score, stream2_score, central_score FROM {store.table} "
        "WHERE assessment_id = 'synthetic:other'"
    ) == [(0.1, 0.2, 0.3)]


async def _lock_is_free(store) -> bool:
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            name = await store._lock_name(cursor)
    got = await asyncio.to_thread(_sync_query, "SELECT GET_LOCK(%s, 2)", (name,))
    return got == [(1,)]


async def test_stalled_release_is_bounded_and_discards_the_connection(store, tmp_path, monkeypatch):
    path, info = _export(tmp_path, "20261101")

    async def hang(self, cursor, name):
        await asyncio.sleep(3600)

    monkeypatch.setattr(AssessmentStore, "_release_lock", hang)
    monkeypatch.setattr("src.pipeline.assessment_store._RELEASE_TIMEOUT_SECONDS", 0.2)
    result = await asyncio.wait_for(store.load_export(info, oi.iter_assessments(path, info)), 30)
    assert result.status == "loaded"
    assert await _lock_is_free(store)
    monkeypatch.undo()
    assert await store.reconcile() == []  # the pool still works


@pytest.mark.parametrize("where", ["release", "staging"])
async def test_cancellation_discards_the_connection_and_frees_the_lock(
    store, tmp_path, monkeypatch, where
):
    path, info = _export(tmp_path, "20261101")
    entered = asyncio.Event()

    async def stall(self, cursor, *args):
        entered.set()
        await asyncio.sleep(3600)

    target = "_release_lock" if where == "release" else "_insert_batch"
    monkeypatch.setattr(AssessmentStore, target, stall)
    task = asyncio.create_task(store.load_export(info, oi.iter_assessments(path, info)))
    await asyncio.wait_for(entered.wait(), 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _lock_is_free(store)
    monkeypatch.undo()
    assert await store.reconcile() is not None


# --- no database needed ------------------------------------------------------------------


def test_batches_are_capped_by_rows_and_bytes():
    rows = [("id", 0, 0, 0, 0, 0, "x" * 1000, 0)] * 10
    assert [len(b) for b in batches(rows, max_rows=4, max_bytes=10**9)] == [4, 4, 2]
    assert [len(b) for b in batches(rows, max_rows=100, max_bytes=2600)] == [2] * 5
    huge = [("id", 0, 0, 0, 0, 0, "x" * 5000, 0)]
    assert [len(b) for b in batches(huge + rows[:1], max_rows=100, max_bytes=2000)] == [1, 1]


@pytest.mark.parametrize("prefix", ["", "ot_test_1_", "A" * 32])
def test_table_prefix_allowlist_accepts(prefix):
    assert AssessmentStore(None, prefix).table == f"{prefix}gene_assessments"


@pytest.mark.parametrize("prefix", ["a-b", "a b", "x;DROP", "é_", "a" * 33, "a`"])
def test_table_prefix_allowlist_rejects(prefix):
    with pytest.raises(ValueError):
        AssessmentStore(None, prefix)


async def test_cli_refuses_an_older_export_cleanly(store, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        settings, "assessment_db_table_prefix", store.table[: -len("gene_assessments")]
    )
    new_path, _ = _export(tmp_path, "20261201")
    old_path, _ = _export(tmp_path, "20261101")
    assert await asyncio.to_thread(oi.main, ["--tarball", str(new_path), "--load-mysql"]) == 0
    capsys.readouterr()
    assert await asyncio.to_thread(oi.main, ["--tarball", str(old_path), "--load-mysql"]) == 3
    assert "older than the live" in capsys.readouterr().err


@pytest.mark.parametrize("code", sorted(MYSQL_UNAVAILABLE_CODES))
def test_store_fixture_skips_only_when_mysql_is_unavailable(code):
    assert mysql_unavailable(OperationalError(code, "synthetic"))
    assert mysql_unavailable(ConnectionRefusedError("refused by tests/conftest.py"))


@pytest.mark.parametrize(
    "exc",
    [
        OperationalError(1064, "synthetic SQL syntax error"),
        OperationalError(1205, "synthetic lock wait timeout"),
        OperationalError(),
        OSError("synthetic disk error"),
        RuntimeError("synthetic"),
    ],
)
def test_store_fixture_does_not_hide_other_errors(exc):
    assert not mysql_unavailable(exc)
