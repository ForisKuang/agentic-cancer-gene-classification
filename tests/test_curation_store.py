"""Tests for the curated_overrides / curation_history store.

Lock-error retry runs against a scripted fake pool. The rest run against a
real MySQL like tests/test_run_store.py and are skipped when none is reachable.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
import pymysql
import pytest

from src import main
from src.api import curation_routes
from src.models.schema import LiteratureRecord
from src.pipeline import curation_store
from src.pipeline.curation_store import CurationStorageContention, CurationVersionConflict
from src.pipeline.run_store import RunStore

SUBJECT = {"subject_type": "gene", "subject_key": "CURTEST1", "tumor_type": "luad"}


# ---------------------------------------------------------------------------
# Lock-error retry (scripted fake pool; no MySQL needed)
# ---------------------------------------------------------------------------


class _ScriptedCursor:
    def __init__(self, pool):
        self.pool = pool
        self._result = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        self.pool.statements.append(sql.split()[0])
        if "FOR UPDATE" in sql and self.pool.lock_errors:
            raise pymysql.err.OperationalError(self.pool.lock_errors.pop(0), "Deadlock found")
        if sql.lstrip().startswith("SELECT COALESCE"):
            self._result = (0,)
        elif sql.lstrip().startswith("SELECT version"):
            self._result = (self.pool.current_version,) if self.pool.current_version else None
        else:
            self._result = None

    async def fetchone(self):
        return self._result


class _ScriptedConn:
    def __init__(self, pool):
        self.pool = pool

    async def begin(self):
        self.pool.transactions += 1

    async def commit(self):
        self.pool.commits += 1

    async def rollback(self):
        self.pool.rollbacks += 1

    def cursor(self):
        return _ScriptedCursor(self.pool)


class _ScriptedPool:
    """Raises the given MySQL errnos on successive FOR UPDATE selects."""

    def __init__(self, lock_errors, current_version=0):
        self.lock_errors = list(lock_errors)
        self.current_version = current_version
        self.statements = []
        self.transactions = self.commits = self.rollbacks = 0

    @asynccontextmanager
    async def acquire(self):
        yield _ScriptedConn(self)


@pytest.fixture
def no_backoff(monkeypatch):
    monkeypatch.setattr(curation_store, "_LOCK_RETRY_BACKOFF_SECONDS", 0)


async def test_save_retries_deadlock_then_succeeds(no_backoff):
    pool = _ScriptedPool(lock_errors=[1213, 1205])
    store = RunStore(pool)
    saved = await _save(store, 0, {"citations": ["111"]})
    assert saved.version == 1
    assert pool.transactions == 3 and pool.rollbacks == 2 and pool.commits == 1


async def test_save_exhausting_lock_retries_unchanged_version_is_contention(no_backoff):
    pool = _ScriptedPool(lock_errors=[1213, 1213, 1213], current_version=0)
    with pytest.raises(CurationStorageContention):
        await _save(RunStore(pool), 0, {"citations": ["111"]})
    assert pool.transactions == 3 and pool.commits == 0


async def test_save_exhausting_lock_retries_changed_version_is_conflict(no_backoff):
    pool = _ScriptedPool(lock_errors=[1213, 1213, 1213], current_version=3)
    with pytest.raises(CurationVersionConflict) as conflict:
        await _save(RunStore(pool), 0, {"citations": ["111"]})
    assert conflict.value.current_version == 3  # rechecked after the retries


async def test_delete_exhausting_lock_retries_without_version_is_contention(no_backoff):
    pool = _ScriptedPool(lock_errors=[1205, 1205, 1205], current_version=2)
    with pytest.raises(CurationStorageContention):
        await RunStore(pool).delete_curated_override(**SUBJECT, curator_email="c@mskcc.org")


async def test_non_lock_operational_errors_are_not_retried(no_backoff):
    pool = _ScriptedPool(lock_errors=[2006])  # server has gone away
    with pytest.raises(pymysql.err.OperationalError):
        await _save(RunStore(pool), 0, {"citations": ["111"]})
    assert pool.transactions == 1


async def test_delete_with_expected_version_after_revert_is_conflict(no_backoff):
    pool = _ScriptedPool(lock_errors=[], current_version=0)
    store = RunStore(pool)
    with pytest.raises(CurationVersionConflict) as conflict:
        await store.delete_curated_override(**SUBJECT, curator_email="c@mskcc.org", expected_version=2)
    assert conflict.value.current_version == 0
    assert await store.delete_curated_override(**SUBJECT, curator_email="c@mskcc.org") is None


# ---------------------------------------------------------------------------
# Real MySQL
# ---------------------------------------------------------------------------


@pytest.fixture
async def mysql_store():
    try:
        store = await RunStore.create()
    except Exception as exc:
        pytest.skip(f"MySQL not reachable: {exc}")
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("DELETE FROM curated_overrides WHERE subject_key LIKE 'CURTEST%%'")
            await cursor.execute("DELETE FROM curation_history WHERE subject_key LIKE 'CURTEST%%'")
    yield store
    await store.close()


async def _save(store, expected_version, payload, **extra):
    return await store.save_curated_override(
        **SUBJECT,
        payload=payload,
        curator_email="curator@mskcc.org",
        expected_version=expected_version,
        pipeline_pmids_snapshot=extra.pop("snapshot", ["111"]),
        **extra,
    )


async def test_save_get_conflict_revert_history_roundtrip(mysql_store):
    run_store = mysql_store
    assert await run_store.get_curated_override("gene", "CURTEST1", "luad") is None

    first = await _save(run_store, 0, {"citations": ["111"]}, note="first")
    assert first.version == 1

    fetched = await run_store.get_curated_override("gene", "CURTEST1", "luad")
    assert fetched.payload == {"citations": ["111"]}
    assert fetched.pipeline_pmids_snapshot == ["111"]
    assert fetched.curator_email == "curator@mskcc.org"

    with pytest.raises(CurationVersionConflict) as conflict:
        await _save(run_store, 0, {"citations": ["222"]})
    assert conflict.value.current_version == 1

    second = await _save(run_store, 1, {"citations": ["222"]}, snapshot=None)
    assert second.version == 2
    assert second.created_at == first.created_at
    batch = await run_store.get_curated_overrides("gene", [("CURTEST1", "luad"), ("CURTEST2", "")])
    assert list(batch) == [("gene", "CURTEST1", "luad")]
    assert batch[("gene", "CURTEST1", "luad")].pipeline_pmids_snapshot is None

    with pytest.raises(CurationVersionConflict):
        await run_store.delete_curated_override(**SUBJECT, curator_email="c@mskcc.org", expected_version=1)
    assert await run_store.delete_curated_override(**SUBJECT, curator_email="c@mskcc.org", note="undo") == 2
    assert await run_store.get_curated_override("gene", "CURTEST1", "luad") is None
    assert await run_store.delete_curated_override(**SUBJECT, curator_email="c@mskcc.org") is None
    with pytest.raises(CurationVersionConflict):
        await run_store.delete_curated_override(**SUBJECT, curator_email="c@mskcc.org", expected_version=2)

    third = await _save(run_store, 0, {"citations": ["333"]})
    assert third.version == 4  # continues after the revert's history row

    history = await run_store.list_curation_history("gene", "CURTEST1", "luad")
    assert [(e.version, e.action) for e in history] == [(4, "save"), (3, "revert"), (2, "save"), (1, "save")]
    assert history[1].payload is None and history[1].note == "undo"
    assert history[3].payload == {"citations": ["111"]} and history[3].note == "first"


async def test_api_save_keeps_a_stored_section_whose_paper_was_since_retracted(mysql_store, monkeypatch):
    async def efetch(pmids, _client, **_kwargs):
        return [
            LiteratureRecord(
                pmid=pmid, title="Title now", abstract="Abstract now.", journal="J",
                publication_types=["Retracted Publication" if pmid == "666" else "Journal Article"],
            )
            for pmid in pmids
        ]

    monkeypatch.setattr(curation_routes.literature, "_efetch", efetch)
    monkeypatch.setattr(main.app.state, "run_store", mysql_store, raising=False)
    precedent = {"summary": "S.", "precedents": [
        {"pmid": "666", "therapies": ["crizotinib"], "evidence_type": "clinical", "title": "Title when saved"}]}
    await _save(mysql_store, 0, {"citations": ["222"], "therapeutic_precedent": precedent})
    url = "/v1/curation/gene/CURTEST1?tumor_type=luad"
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
        loaded = (await api.get(url)).json()["override"]["payload"]
        kept = {"expected_version": 1, "payload": {**loaded, "citations": ["111"]}}
        saved = await api.put(url, json=kept)
        assert saved.status_code == 200, saved.text
        assert (await api.put(url, json=kept)).status_code == 409
        edited = {"expected_version": 2, "payload": {**loaded, "therapeutic_precedent": {**precedent, "summary": "E."}}}
        assert (await api.put(url, json=edited)).status_code == 422
    current = await mysql_store.get_curated_override("gene", "CURTEST1", "luad")
    assert current.version == 2 and current.payload == {"citations": ["111"], "therapeutic_precedent": precedent}


async def test_concurrent_first_saves_yield_one_winner_and_conflicts(mysql_store):
    results = await asyncio.gather(
        *(_save(mysql_store, 0, {"citations": [str(100 + i)]}) for i in range(5)),
        return_exceptions=True,
    )
    winners = [r for r in results if not isinstance(r, Exception)]
    assert len(winners) == 1 and winners[0].version == 1
    assert all(isinstance(r, CurationVersionConflict) for r in results if r not in winners)
    history = await mysql_store.list_curation_history("gene", "CURTEST1", "luad")
    assert [e.version for e in history] == [1]


async def test_removing_sole_call_races_concurrent_save_without_lost_update(mysql_store):
    # Curator A removes the call (its only section, so the override is reverted)
    # while curator B saves an edit; both read v1. Exactly one write wins, the
    # other gets a version conflict, and the stored state is the winner's.
    await _save(mysql_store, 0, {"cancer_associated": False})
    b_payload = {"cancer_associated": False, "citations": ["222"]}
    revert, save = await asyncio.gather(
        mysql_store.delete_curated_override(**SUBJECT, curator_email="a@mskcc.org", expected_version=1),
        _save(mysql_store, 1, b_payload),
        return_exceptions=True,
    )
    current = await mysql_store.get_curated_override("gene", "CURTEST1", "luad")
    history = await mysql_store.list_curation_history("gene", "CURTEST1", "luad")
    assert [e.version for e in history] == [2, 1]
    if isinstance(revert, CurationVersionConflict):
        assert save.version == 2 and current.payload == b_payload  # B's edit survives
        assert history[0].action == "save"
    else:
        assert revert == 1 and isinstance(save, CurationVersionConflict)
        assert current is None and history[0].action == "revert"  # B must reload; nothing overwritten


async def test_run_updates_are_key_scoped_and_compare_and_swap(mysql_store):
    run_id = "curtest-run-0001"
    async with mysql_store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("DELETE FROM runs WHERE run_id = %s", (run_id,))
    await mysql_store.save_run(
        run_id, "2026-10-12T12:00:00+00:00", {"fusions": []},
        {"run_id": run_id, "annotations": [{"gene": "KAT6A", "citations": ["111"]}], "fusion_evidence": []},
    )
    stored, revision = await mysql_store.get_run_with_revision(run_id)
    assert revision == 0 and "annotation_tumor_types" not in stored

    # Key-scoped atomic updates (also creating the map when absent).
    await mysql_store.set_run_annotation_tumor_types(run_id, {"KAT6A": "AML", 'odd"gene\\x': None})
    await mysql_store.set_run_annotation_tumor_types(run_id, {"BRAF": "melanoma", "KAT6A": "ignored"})
    await mysql_store.merge_run_result(  # the row-locked merge fusion-evidence jobs use
        run_id, lambda stored: {**stored, "fusion_evidence": [{"fusion": "KAT6A::CREBBP", "pmids": ["222"]}]}
    )
    current, current_revision = await mysql_store.get_run_with_revision(run_id)
    assert current_revision == 3
    # JSON_INSERT: an existing entry (KAT6A) is never overwritten by reconstruction.
    assert current["annotation_tumor_types"] == {"KAT6A": "AML", 'odd"gene\\x': None, "BRAF": "melanoma"}
    assert current["fusion_evidence"] == [{"fusion": "KAT6A::CREBBP", "pmids": ["222"]}]
    assert current["annotations"] == [{"gene": "KAT6A", "citations": ["111"]}]

    # A whole-result write from the stale read is refused; from the fresh one it lands.
    stale = {**stored, "annotations": [{"gene": "KAT6A", "citations": []}]}
    assert await mysql_store.update_run_result_if_unchanged(run_id, stale, revision) is False
    fresh = {**current, "annotations": [{"gene": "KAT6A", "citations": []}]}
    assert await mysql_store.update_run_result_if_unchanged(run_id, fresh, current_revision) is True
    final, final_revision = await mysql_store.get_run_with_revision(run_id)
    assert final == fresh and final_revision == 4
    await mysql_store.update_run_result(run_id, final)  # plain writes bump the revision too
    assert (await mysql_store.get_run_with_revision(run_id))[1] == 5


async def test_replace_check_runs_in_the_save_transaction(mysql_store):
    from tests.test_curation_extended import assert_replace_check_contract

    await assert_replace_check_contract(mysql_store, "CURTEST-PARTNER")


# ---------------------------------------------------------------------------
# Real MySQL: an automated run write vs a curator's save
# (RunStore.merge_run_result_unless_curated, used by run retries)
# ---------------------------------------------------------------------------

_GUARD_RUN = "curtest-guarded-run"
_GUARD_KEY = ("CURTEST1", "luad")


async def _guarded_run(store):
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("DELETE FROM runs WHERE run_id = %s", (_GUARD_RUN,))
    await store.save_run(
        _GUARD_RUN, "2026-12-21T00:00:00+00:00", {"fusions": []},
        {"run_id": _GUARD_RUN, "annotations": [{"gene": "CURTEST1", "gene_summary": "pipeline"}]},
    )


async def _until_waiting_on_a_lock(store, table, task, timeout=30.0):
    """Poll until a statement on `table` from another connection is waiting on
    a lock, while `task` (the statement's caller) hasn't finished. Returns how
    that was seen: an InnoDB transaction in LOCK WAIT (needs the PROCESS
    privilege), else, for a user without it, the statement still running on
    the user's own processlist while this transaction holds its locks."""
    deadline = asyncio.get_running_loop().time() + timeout
    precise = True
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            while True:
                assert not task.done(), "the save finished without waiting on the lock"
                if precise:
                    try:
                        await cursor.execute(
                            "SELECT COUNT(*) FROM information_schema.innodb_trx "
                            "WHERE trx_state = 'LOCK WAIT' AND trx_query LIKE %s",
                            (f"%{table}%",),
                        )
                        if (await cursor.fetchone())[0]:
                            return "innodb_trx LOCK WAIT"
                    except pymysql.err.OperationalError as error:
                        if error.args[0] != 1227:  # ER_SPECIFIC_ACCESS_DENIED_ERROR (PROCESS)
                            raise
                        precise = False
                if not precise:
                    await cursor.execute(
                        "SELECT COUNT(*) FROM information_schema.processlist "
                        "WHERE id <> CONNECTION_ID() AND info LIKE %s AND info NOT LIKE %s AND time >= 1",
                        (f"%{table}%", "%information_schema%"),
                    )
                    if (await cursor.fetchone())[0]:
                        return "processlist"
                assert asyncio.get_running_loop().time() < deadline, "the save never waited on the lock"
                # InnoDB refreshes the innodb_trx view only when it hasn't been
                # read for 0.1s: polling faster would keep reading a stale copy.
                await asyncio.sleep(0.25)


def _write_unless_curated(seen):
    """A mutate that records what it saw and writes only when nothing is curated."""

    def mutate(stored, curated):
        seen.append(set(curated))
        if not curated:
            stored["annotations"][0]["gene_summary"] = "automated"
        return stored

    return mutate


async def test_guarded_merge_sees_a_save_committed_inside_its_transaction(mysql_store):
    """The save commits after the run row is locked but before ownership is read:
    the write sees it and leaves the gene alone."""
    await _guarded_run(mysql_store)
    seen = []

    async def keys(_stored):
        # Another connection; the run row lock doesn't block a curator's save.
        await asyncio.wait_for(_save(mysql_store, 0, {"citations": ["111"]}), timeout=10)
        return [_GUARD_KEY]

    await mysql_store.merge_run_result_unless_curated(_GUARD_RUN, _write_unless_curated(seen), keys)

    assert seen == [{_GUARD_KEY}]
    stored = await mysql_store.get_run(_GUARD_RUN)
    assert stored["annotations"][0]["gene_summary"] == "pipeline"


async def test_a_save_started_after_the_ownership_read_waits_for_the_write(mysql_store):
    """No override when ownership is read: a save that starts then is held by the
    locking read's gap lock until the write commits, so it lands after it."""
    await _guarded_run(mysql_store)
    seen = []
    write = _write_unless_curated(seen)
    save = {}

    async def mutate(stored, curated):
        save["task"] = asyncio.create_task(_save(mysql_store, 0, {"citations": ["111"]}))
        # Released only once the save is seen waiting on this transaction's lock.
        save["evidence"] = await _until_waiting_on_a_lock(mysql_store, "curated_overrides", save["task"])
        save["blocked"] = not save["task"].done()
        return write(stored, curated)

    await mysql_store.merge_run_result_unless_curated(_GUARD_RUN, mutate, lambda _stored: [_GUARD_KEY])
    saved = await asyncio.wait_for(save["task"], timeout=30)

    assert seen == [set()]
    assert save["blocked"], "the save did not wait for the automated write"
    assert save["evidence"] in ("innodb_trx LOCK WAIT", "processlist")
    assert saved.version == 1
    stored = await mysql_store.get_run(_GUARD_RUN)
    assert stored["annotations"][0]["gene_summary"] == "automated"
    assert (await mysql_store.get_curated_override("gene", *_GUARD_KEY)).version == 1


async def test_guarded_merge_writes_nothing_when_its_check_fails(mysql_store):
    await _guarded_run(mysql_store)

    def keys(_stored):
        raise RuntimeError("tumor context unknown")

    with pytest.raises(RuntimeError):
        await mysql_store.merge_run_result_unless_curated(_GUARD_RUN, _write_unless_curated([]), keys)
    stored = await mysql_store.get_run(_GUARD_RUN)
    assert stored["annotations"][0]["gene_summary"] == "pipeline"
