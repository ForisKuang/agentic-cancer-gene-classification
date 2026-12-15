"""Background analysis of sample runs: status flow, recovery, deletion races,
the curator routes, and the store (in-memory always, real MySQL when reachable)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import auth
from src.config import settings as acgc_settings
from src.expression_context import register_expression_context
from src.expression_context.sample_analysis.engine import analyze_sample
from src.expression_context.sample_analysis.reference import INVALID, NOT_CONFIGURED, ReferenceProvider
from src.expression_context.sample_analysis.runner import CLAIM_LEASE, SampleAnalysisRunner
from src.expression_context.sample_analysis.store import InMemoryAnalysisStore, MySQLAnalysisStore
from src.expression_context.sample_runs.models import SampleRunRecord
from src.expression_context.sample_runs.service import SampleRunService
from src.expression_context.sample_runs.storage import SampleStorage, sha256_hex
from src.expression_context.sample_runs.store import (
    SAMPLE_RUNS_TABLE,
    InMemorySampleRunStore,
    MySQLSampleRunStore,
)
from src.expression_context.store import MySQLExpressionContextStore
from tests.expression_context_analysis_helpers import ne_like_bladder, write_bundle
from tests.expression_context_helpers import (
    FakeLiteratureGate,
    make_service,
    make_settings,
    seeded_bundles,
)
from tests.test_expression_context_samples_api import ADMIN, CURATOR, OTHER, SAME_ORIGIN, URL, VIEWER

pytestmark = [
    pytest.mark.no_real_redis,
    pytest.mark.httpx_mock(assert_all_responses_were_requested=False),
]

SAMPLE_ID = "SYN-SECRET-77"
WAIT_SECONDS = 60


@pytest.fixture(scope="module")
def bundle_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp("bundle") / "v1"
    write_bundle(path)
    return path


# ------------------------------------------------------------ runner alone


class Bench:
    """A runner over in-memory rows and real files, without a web app."""

    def __init__(self, tmp_path, reference_dir, **kwargs):
        self.runs = InMemorySampleRunStore()
        self.storage = SampleStorage(tmp_path / "samples")
        self.reference = ReferenceProvider(str(reference_dir) if reference_dir else None)
        self.kwargs = kwargs
        self.runner = self.new_runner()
        self.service = SampleRunService(store=self.runs, storage=self.storage, analysis=self.runner)

    def new_runner(self, **kwargs):
        return SampleAnalysisRunner(
            runs=self.runs, store=InMemoryAnalysisStore(self.runs), storage=self.storage,
            reference=self.reference, **{**self.kwargs, **kwargs})

    async def add(self, n=1, status="uploaded", updated_at=None, cancer="BLCA") -> str:
        run_id = f"{n:032x}"
        table = "hugo_symbol\ttpm\n" + "".join(f"{g}\t{v!r}\n" for g, v in ne_like_bladder().items())
        original, normalized, sha = self.storage.save(run_id, b"raw", ".tsv", table.encode())
        now = datetime.now(timezone.utc)
        await self.runs.insert(SampleRunRecord(
            run_id=run_id, owner="cura@example.org", sample_id=SAMPLE_ID, cancer_type_raw=cancer,
            cancer_type_resolved=cancer, gene_id_type="symbol", value_column="TPM", n_genes=1,
            n_unmapped=0, warnings=[], report={"accepted": True}, status=status,
            original_filename="x.tsv", original_path=original, normalized_path=normalized,
            sha256=sha256_hex(b"raw"), normalized_sha256=sha, size_bytes=3, created_at=now,
            updated_at=updated_at or now))
        return run_id

    def status(self, run_id):
        return self.runs.runs[run_id].status

    async def read(self, run_id):
        return await self.runner.read(await self.runs.get(run_id))

    def files(self, run_id):
        path = self.storage.root / run_id
        return sorted(p.name for p in path.iterdir()) if path.exists() else None


async def until(condition):
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


class Gate:
    """An analysis that waits in its worker thread until released."""

    def __init__(self):
        self.entered, self.release = threading.Event(), threading.Event()
        self.running = self.peak = 0
        self.lock = threading.Lock()

    def __call__(self, *args, **kwargs):
        with self.lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        self.entered.set()
        assert self.release.wait(WAIT_SECONDS)
        with self.lock:
            self.running -= 1
        return analyze_sample(*args, **kwargs)


async def test_process_stores_a_private_result(tmp_path, bundle_dir, caplog):
    caplog.set_level(logging.DEBUG)
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    await bench.runner.process(run_id)
    assert bench.status(run_id) == "done"
    assert bench.files(run_id) == ["analysis.json", "normalized.tsv.gz", "original.tsv"]
    path = bench.storage.root / run_id / "analysis.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    result, reason = await bench.read(run_id)
    assert reason is None and result["lineage"]["call"] == "Neuroendocrine"
    assert result["versions"]["input_normalized_sha256"] == bench.runs.runs[run_id].normalized_sha256
    assert SAMPLE_ID not in path.read_text() and SAMPLE_ID not in caplog.text
    await bench.runner.process(run_id)  # a second worker: nothing left to claim
    assert bench.status(run_id) == "done"


async def test_without_a_reference_runs_stay_uploaded(tmp_path):
    bad = tmp_path / "bad"
    bad.mkdir()
    for directory, message in ((None, NOT_CONFIGURED), (bad, INVALID)):
        bench = Bench(tmp_path / str(directory is None), directory)
        run_id = await bench.add()
        await bench.runner.sweep()
        await bench.runner.enqueue(run_id)
        await bench.runner.process(run_id)
        assert bench.status(run_id) == "uploaded" and not bench.runner._queued
        assert await bench.read(run_id) == (None, ("reference_unavailable", message))


async def test_failures_are_safe_and_can_be_rerun(tmp_path, bundle_dir, caplog):
    caplog.set_level(logging.DEBUG)

    def explode(*args, **kwargs):
        raise RuntimeError("TP53=123.456 of " + SAMPLE_ID)

    bench = Bench(tmp_path, bundle_dir, analyze=explode)
    run_id = await bench.add()
    await bench.runner.process(run_id)
    result, (code, message) = await bench.read(run_id)
    assert (bench.status(run_id), result, code) == ("failed", None, "internal_error")
    stored = (bench.storage.root / run_id / "analysis.json").read_text()
    for text in (message, caplog.text, stored):
        assert "123.456" not in text and SAMPLE_ID not in text
    assert "RuntimeError" in caplog.text

    bench.runner.analyze = analyze_sample
    assert await bench.runner.rerun(run_id)
    assert bench.status(run_id) == "uploaded"
    await bench.runner.process(run_id)
    assert bench.status(run_id) == "done" and (await bench.read(run_id))[0] is not None

    (bench.storage.root / run_id / "normalized.tsv.gz").write_bytes(b"changed")
    await bench.runner.rerun(run_id)
    await bench.runner.process(run_id)
    assert (await bench.read(run_id))[1][0] == "file_changed"
    (bench.storage.root / run_id / "normalized.tsv.gz").unlink()
    await bench.runner.rerun(run_id)
    await bench.runner.process(run_id)
    assert (await bench.read(run_id))[1][0] == "file_unreadable"


async def test_unknown_cancer_type_fails_with_its_reason(tmp_path, bundle_dir):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add(cancer="nonsense")
    await bench.runner.process(run_id)
    document = json.loads((bench.storage.root / run_id / "analysis.json").read_text())
    assert list(document) == ["error"] and document["error"]["code"] == "unknown_cancer_type"
    assert (await bench.read(run_id))[1][0] == "unknown_cancer_type"


async def test_unstorable_result_fails_the_run(tmp_path, bundle_dir):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    (bench.storage.root / run_id / "analysis.json").mkdir()  # the rename can't replace it
    await bench.runner.process(run_id)
    assert bench.status(run_id) == "failed"
    assert (await bench.read(run_id))[1][0] == "interrupted"
    assert not [f for f in bench.files(run_id) if f.endswith(".tmp")]


async def test_concurrency_is_bounded_and_off_the_event_loop(tmp_path, bundle_dir):
    gate = Gate()
    bench = Bench(tmp_path, bundle_dir, concurrency=2, analyze=gate)
    runs = [await bench.add(n) for n in range(1, 6)]
    bench.service.start()
    try:
        await until(lambda: gate.running == 2)  # the loop is still turning
        await asyncio.sleep(0.05)
        assert sorted(bench.status(r) for r in runs) == ["analyzing"] * 2 + ["uploaded"] * 3
        gate.release.set()
        await until(lambda: all(bench.status(r) == "done" for r in runs))
        assert gate.peak == 2
    finally:
        gate.release.set()
        await bench.service.aclose()


async def test_shutdown_hands_the_run_to_the_next_process(tmp_path, bundle_dir):
    gate = Gate()
    bench = Bench(tmp_path, bundle_dir, analyze=gate)
    run_id = await bench.add()
    bench.service.start()
    await until(gate.entered.is_set)
    assert bench.status(run_id) == "analyzing"
    await bench.service.aclose()
    assert bench.status(run_id) == "uploaded"
    gate.release.set()

    successor = bench.new_runner(analyze=analyze_sample)
    successor.start()
    try:
        await until(lambda: bench.status(run_id) == "done")
    finally:
        await successor.aclose()


async def test_crash_mid_analysis_is_not_stranded(tmp_path, bundle_dir):
    bench = Bench(tmp_path, bundle_dir)
    now = datetime.now(timezone.utc)
    dead = await bench.add(1, "analyzing", now - CLAIM_LEASE - timedelta(seconds=1))
    alive = await bench.add(2, "analyzing", now)  # perhaps another replica's
    await bench.runner.sweep()
    assert (bench.status(dead), bench.status(alive)) == ("failed", "analyzing")
    assert (await bench.read(dead))[1][0] == "interrupted"
    assert await bench.runner.rerun(dead) and not await bench.runner.rerun(alive)
    # Also without a reference: it must not stay "analyzing".
    bare = Bench(tmp_path / "bare", None)
    dead = await bare.add(1, "analyzing", now - CLAIM_LEASE - timedelta(seconds=1))
    await bare.runner.sweep()
    assert bare.status(dead) == "failed"


async def test_delete_during_analysis_leaves_nothing(tmp_path, bundle_dir):
    gate = Gate()
    bench = Bench(tmp_path, bundle_dir, analyze=gate)
    run_id = await bench.add()
    task = asyncio.create_task(bench.runner.process(run_id))
    await until(gate.entered.is_set)
    assert await bench.service.delete(run_id)
    gate.release.set()
    await task
    assert run_id not in bench.runs.runs and bench.files(run_id) is None


async def test_delete_between_the_last_check_and_the_write(tmp_path, bundle_dir):
    """The check passed, then the run is deleted: the directory is gone, so the
    write has nowhere to go and must not recreate it."""
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    holds = bench.runner.store.holds

    async def holds_then_delete(*args):
        held = await holds(*args)
        assert held and await bench.service.delete(run_id)
        return held

    bench.runner.store.holds = holds_then_delete
    await bench.runner.process(run_id)
    assert run_id not in bench.runs.runs and bench.files(run_id) is None


async def test_result_written_into_a_failed_deletion_is_taken_back(tmp_path, bundle_dir):
    """Deletion marked, its files not gone yet: our file is withdrawn and the
    retry removes the rest."""
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    holds = bench.runner.store.holds

    async def holds_then_mark(*args):
        held = await holds(*args)
        await bench.runs.mark_deletion(run_id, datetime.now(timezone.utc))
        return held

    bench.runner.store.holds = holds_then_mark
    await bench.runner.process(run_id)
    assert "analysis.json" not in bench.files(run_id)
    assert await bench.service.purge_expired() == 1
    assert bench.files(run_id) is None and run_id not in bench.runs.runs


async def test_deleting_a_finished_run_removes_the_result(tmp_path, bundle_dir):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    await bench.runner.process(run_id)
    assert await bench.service.delete(run_id) and bench.files(run_id) is None


# --------------------------------------------------------------------- API


class Harness:
    def __init__(self, tmp_path, monkeypatch, reference_dir, **runner_kwargs):
        self.user = CURATOR
        self.dir = tmp_path / "samples"
        self.store = InMemorySampleRunStore()
        self.app = FastAPI()
        settings = make_settings(
            samples_enabled=True, samples_dir=str(self.dir),
            samples_reference_dir=str(reference_dir) if reference_dir else None)

        async def factory(app, s):
            return make_service(gate=FakeLiteratureGate(), bundles=seeded_bundles())

        async def samples_factory(app, s, service):
            # No gene map: symbols are kept as uploaded.
            storage = SampleStorage(s.samples_dir)
            return SampleRunService(
                store=self.store, storage=storage, min_genes=100, min_mapped_genes=100,
                analysis=SampleAnalysisRunner(
                    runs=self.store, store=InMemoryAnalysisStore(self.store), storage=storage,
                    reference=ReferenceProvider(s.samples_reference_dir), **runner_kwargs))

        assert register_expression_context(
            self.app, settings=settings, service_factory=factory, samples_factory=samples_factory)

        async def fake_require_auth(request):
            return self.user

        monkeypatch.setattr(auth, "require_auth", fake_require_auth)
        monkeypatch.setattr(acgc_settings, "auth_enabled", True)


def upload(client) -> str:
    rows = [f"{gene}\t{tpm!r}" for gene, tpm in ne_like_bladder().items()]
    response = client.post(
        URL, files={"file": ("s.tsv", "\n".join(["gene\tTPM", *rows, ""]).encode())},
        headers=SAME_ORIGIN, data={"sample_id": SAMPLE_ID, "cancer_type": "BLCA"})
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "uploaded"
    return response.json()["run_id"]


def wait_for(client, run_id, *statuses):
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        response = client.get(f"{URL}/{run_id}/analysis")
        assert response.status_code == 200, response.text
        if response.json()["status"] in statuses:
            return response
        assert time.monotonic() < deadline, response.text
        time.sleep(0.02)


def test_upload_is_analyzed_and_readable(tmp_path, monkeypatch, bundle_dir):
    harness = Harness(tmp_path, monkeypatch, bundle_dir)
    with TestClient(harness.app) as client:
        run_id = upload(client)
        response = wait_for(client, run_id, "done", "failed")
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert (body["run_id"], body["status"], body["reason"]) == (run_id, "done", None)
        assert {"SEZ6", "DLL3"} <= set(body["result"]["sections"]["lineage"])
        assert client.get(f"{URL}/{run_id}").json()["status"] == "done"

        again = client.post(f"{URL}/{run_id}/analysis", headers=SAME_ORIGIN)
        assert again.status_code == 202 and again.headers["cache-control"] == "no-store"
        assert wait_for(client, run_id, "done").json()["result"] == body["result"]

        assert client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN).status_code == 204
        assert not (harness.dir / run_id).exists()
        assert client.get(f"{URL}/{run_id}/analysis").status_code == 404
        assert client.post(f"{URL}/{run_id}/analysis", headers=SAME_ORIGIN).status_code == 404


def test_authorization_same_origin_and_404(tmp_path, monkeypatch, bundle_dir):
    harness = Harness(tmp_path, monkeypatch, bundle_dir)
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        url = f"{URL}/{run_id}/analysis"
        for headers in ({}, {"Sec-Fetch-Site": "cross-site"}):
            assert client.post(url, headers=headers).status_code == 403
        assert client.get(f"{URL}/not-a-run/analysis").status_code == 404
        assert client.get(f"{URL}/{'0' * 32}/analysis").status_code == 404
        harness.user = OTHER
        assert client.get(url).status_code == 404
        assert client.post(url, headers=SAME_ORIGIN).status_code == 404
        harness.user = VIEWER
        assert client.get(url).status_code == 403
        assert client.post(url, headers=SAME_ORIGIN).status_code == 403
        harness.user = ADMIN
        assert client.get(url).json()["status"] == "done"
        harness.user = CURATOR.model_copy(update={"auth_method": "api_key"})
        assert client.post(url).status_code == 202
        wait_for(client, run_id, "done")
        monkeypatch.setattr(acgc_settings, "auth_enabled", False)
        assert client.get(url).status_code == 403


@pytest.mark.parametrize("configured", [False, True])
def test_reference_unavailable(tmp_path, monkeypatch, configured):
    harness = Harness(tmp_path, monkeypatch, tmp_path / "absent" if configured else None)
    with TestClient(harness.app) as client:
        run_id = upload(client)  # the app starts and uploads work
        deadline = time.monotonic() + WAIT_SECONDS
        while (body := client.get(f"{URL}/{run_id}/analysis").json())["reason"]["code"] == "queued":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert (body["status"], body["result"]) == ("uploaded", None)
        assert body["reason"] == {"code": "reference_unavailable",
                                  "message": INVALID if configured else NOT_CONFIGURED}
        response = client.post(f"{URL}/{run_id}/analysis", headers=SAME_ORIGIN)
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["detail"]["code"] == "reference_unavailable"
        assert str(tmp_path) not in response.text


def test_rerun_while_analyzing_is_409(tmp_path, monkeypatch, bundle_dir):
    gate = Gate()
    harness = Harness(tmp_path, monkeypatch, bundle_dir, analyze=gate)
    with TestClient(harness.app) as client:
        try:
            run_id = upload(client)
            body = wait_for(client, run_id, "analyzing").json()
            assert body["reason"]["code"] == "analyzing"
            response = client.post(f"{URL}/{run_id}/analysis", headers=SAME_ORIGIN)
            assert response.status_code == 409
        finally:
            gate.release.set()
        wait_for(client, run_id, "done")


# ------------------------------------------------------------------- store


@pytest.fixture
async def mysql_stores():
    try:
        base = await MySQLExpressionContextStore.create(maxsize=2)
    except Exception as exc:
        pytest.skip(f"MySQL not reachable: {exc}")

    async def drop():
        async with base.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(f"DROP TABLE IF EXISTS {SAMPLE_RUNS_TABLE}")

    await drop()
    runs = MySQLSampleRunStore(base.pool)
    await runs.ensure_schema()
    yield runs, MySQLAnalysisStore(base.pool)
    await drop()
    await base.close()


async def _store_contract(runs, store):
    start = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)
    later = start + timedelta(microseconds=1)
    one, two, three, absent = (f"{n:032x}" for n in (1, 2, 3, 4))

    async def status(run_id):
        return (await runs.get(run_id)).status

    for n, run_id in ((2, two), (1, one), (3, three)):
        await runs.insert(SampleRunRecord(
            run_id=run_id, owner="o", sample_id="SYN-1", cancer_type_raw="BLCA",
            cancer_type_resolved="BLCA", gene_id_type="symbol", value_column="TPM", n_genes=1,
            n_unmapped=0, warnings=[], report={}, status="uploaded", original_filename="f",
            original_path="p", normalized_path="p", sha256="0" * 64, normalized_sha256="0" * 64,
            size_bytes=1, created_at=start + timedelta(seconds=n), updated_at=start))
    assert await store.list_waiting(10) == [one, two, three]
    assert await store.list_waiting(2) == [one, two]

    assert await store.claim(one, start) and not await store.claim(one, later)
    assert await store.list_waiting(10) == [two, three]
    assert await store.holds(one, start) and not await store.holds(one, later)
    assert not await store.requeue(one, later)
    assert not await store.finish(one, later, "done", later)  # someone else's claim
    assert await store.finish(one, start, "done", later) and await status(one) == "done"
    assert not await store.holds(one, start) and not await store.claim(one, later)
    assert await store.requeue(one, later) and await status(one) == "uploaded"

    assert await store.claim(two, start)
    assert await store.fail_stale(start, later) == 0  # strictly older claims only
    assert await store.fail_stale(later, later) == 1 and await status(two) == "failed"
    # The run is claimed anew: the late first worker can neither write nor finish.
    assert await store.requeue(two, later) and await store.claim(two, later)
    assert not await store.holds(two, start)
    assert not await store.finish(two, start, "done", later)

    # A run pending deletion is out of reach, whatever its status.
    assert await store.claim(three, start)
    await runs.mark_deletion(three, later)
    assert not await store.holds(three, start)
    assert not await store.finish(three, start, "done", later)
    assert await store.fail_stale(later, later) == 0
    assert await status(three) == "analyzing"
    await runs.mark_deletion(one, later)
    assert not await store.claim(one, later) and not await store.requeue(one, later)
    assert await store.list_waiting(10) == []
    assert not await store.claim(absent, start) and not await store.requeue(absent, start)


async def test_in_memory_store_contract():
    runs = InMemorySampleRunStore()
    await _store_contract(runs, InMemoryAnalysisStore(runs))


async def test_mysql_store_contract(mysql_stores):
    await _store_contract(*mysql_stores)


def test_settings(tmp_path):
    assert make_settings().samples_reference_dir is None
    assert make_settings(samples_reference_dir="  ").samples_reference_dir is None
    assert make_settings(samples_reference_dir=str(tmp_path)).samples_reference_dir == str(tmp_path)
    assert make_settings().samples_analysis_concurrency == 1


async def test_default_wiring(tmp_path, monkeypatch):
    """What production builds: uploads feed the runner, on the module's pool."""
    from types import SimpleNamespace

    from src.expression_context import _default_samples_factory

    async def no_schema(self):
        return None

    monkeypatch.setattr(MySQLSampleRunStore, "ensure_schema", no_schema)
    settings = make_settings(samples_enabled=True, samples_dir=str(tmp_path),
                             samples_reference_dir=str(tmp_path), samples_analysis_concurrency=3)
    pool = object()
    service = await _default_samples_factory(
        None, settings, SimpleNamespace(store=SimpleNamespace(pool=pool), catalog=None))
    runner = service.analysis
    assert service.analysis_hook == runner.enqueue
    assert runner.runs is service.store and runner.storage is service.storage
    assert isinstance(runner.store, MySQLAnalysisStore) and runner.store._pool is pool
    assert runner.concurrency == 3 and runner.reference._directory == str(tmp_path)
