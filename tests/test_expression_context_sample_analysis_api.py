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
from src.expression_context.sample_analysis import runner as runner_module
from src.expression_context.sample_analysis.engine import AnalysisFailed, analyze_sample
from src.expression_context.sample_analysis.models import AnalysisResult
from src.expression_context.sample_analysis.reference import INVALID, NOT_CONFIGURED, ReferenceProvider
from src.expression_context.sample_analysis.runner import (
    CLAIM_LEASE,
    MAX_ATTEMPT,
    SampleAnalysisRunner,
)
from src.expression_context.sample_analysis.store import (
    AnalysisState,
    InMemoryAnalysisStore,
    MySQLAnalysisStore,
)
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
        self.store = InMemoryAnalysisStore(self.runs)
        self.runner = self.new_runner()
        self.service = SampleRunService(store=self.runs, storage=self.storage, analysis=self.runner)

    def new_runner(self, **kwargs):
        return SampleAnalysisRunner(
            runs=self.runs, store=self.store, storage=self.storage,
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
        """(result, reason)"""
        status, result, reason = await self.runner.read(run_id)
        assert status == self.status(run_id)
        return result, reason

    def published(self, run_id):
        return self.storage.root / run_id / f"analysis.{self.store._analyses[run_id].result}.json"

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
    path = bench.published(run_id)
    assert bench.files(run_id) == [path.name, "normalized.tsv.gz", "original.tsv"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    result, reason = await bench.read(run_id)
    assert reason is None and result["lineage"]["call"] == "Neuroendocrine"
    assert result["versions"]["input_normalized_sha256"] == bench.runs.runs[run_id].normalized_sha256
    assert SAMPLE_ID not in path.read_text() and SAMPLE_ID not in caplog.text
    await bench.runner.process(run_id)  # a second worker: nothing left to claim
    assert bench.status(run_id) == "done"


async def test_stored_v1_result_keeps_config_sections_and_reasons(tmp_path, bundle_dir):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    await bench.runner.process(run_id)

    path = bench.published(run_id)
    stored = json.loads(path.read_text())["result"]
    stored["versions"]["config_version"] = stored["config"]["version"] = "1"
    stored["config"]["max_outliers"] = 5
    del stored["config"]["max_ranked"], stored["config"]["lineage_gene_min_z"]
    stored["sections"] = {"fixed": ["NECTIN4", "TACSTD2"], "lineage": [], "actionable_outlier": []}
    for candidate in stored["candidates"]:
        symbol = candidate["symbol"]
        if symbol in stored["sections"]["fixed"]:
            candidate.update(fixed_target=True, section="fixed",
                             rank=stored["sections"]["fixed"].index(symbol) + 1,
                             reason="Standard target for the declared cancer type; always shown.")
        else:
            candidate.update(fixed_target=False, section=None, rank=None)
    path.write_text(json.dumps({"result": stored}))

    loaded, reason = await bench.read(run_id)
    assert reason is None and loaded == stored
    render_input = AnalysisResult.model_validate(loaded)
    assert render_input.config == stored["config"]
    assert render_input.sections.fixed == ["NECTIN4", "TACSTD2"]
    assert next(c for c in render_input.candidates if c.symbol == "NECTIN4").reason == (
        "Standard target for the declared cancer type; always shown."
    )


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
    stored = bench.published(run_id).read_text()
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
    document = json.loads(bench.published(run_id).read_text())
    assert list(document) == ["error"] and document["error"]["code"] == "unknown_cancer_type"
    assert (await bench.read(run_id))[1][0] == "unknown_cancer_type"


async def test_unstorable_result_fails_the_run(tmp_path, bundle_dir, monkeypatch):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()

    def full(source, target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runner_module.os, "replace", full)
    await bench.runner.process(run_id)
    assert bench.status(run_id) == "failed"
    assert (await bench.read(run_id))[1][0] == "interrupted"
    assert bench.files(run_id) == ["normalized.tsv.gz", "original.tsv"]


async def test_done_run_without_its_file_says_so(tmp_path, bundle_dir):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    await bench.runner.process(run_id)
    bench.published(run_id).unlink()
    assert (await bench.read(run_id))[1][0] == "result_missing"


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


def hold_the_write(monkeypatch):
    """The next result file waits, fully written, just before it gets its name."""
    paused, resume = threading.Event(), threading.Event()
    replace = os.replace

    def held(source, target):
        paused.set()
        assert resume.wait(WAIT_SECONDS)
        replace(source, target)

    monkeypatch.setattr(runner_module.os, "replace", held)
    return paused, resume


@pytest.mark.parametrize("database_away", [False, True])
async def test_shutdown_during_a_write_leaves_no_file(
        tmp_path, bundle_dir, monkeypatch, database_away):
    """Review round 2: the file was discarded before its write had finished.
    Shutdown doesn't wait for the write, however long it takes."""
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    paused, resume = hold_the_write(monkeypatch)

    async def away(*args):
        raise ConnectionError("database away")

    if database_away:
        bench.store.release = away
    bench.service.start()
    try:
        await until(paused.is_set)
        await asyncio.wait_for(bench.service.aclose(), WAIT_SECONDS / 4)
        assert not resume.is_set()
        assert bench.status(run_id) == ("analyzing" if database_away else "uploaded")
    finally:
        resume.set()
    await asyncio.to_thread(bench.runner._threads.shutdown)  # the write has finished
    assert bench.files(run_id) == ["normalized.tsv.gz", "original.tsv"]


@pytest.mark.parametrize("published", [True, False])
async def test_shutdown_while_publishing_keeps_only_a_published_file(
        tmp_path, bundle_dir, published):
    """Cancelled around the publishing update: its outcome decides."""
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    publish, reached = bench.store.publish, asyncio.Event()

    async def interrupted(*args):
        if published:
            assert await publish(*args)
        else:  # the run was lost to another process meanwhile
            assert await bench.store.fail_abandoned(
                datetime.now(timezone.utc) + timedelta(days=1), datetime.now(timezone.utc))
        reached.set()
        await asyncio.Event().wait()

    bench.store.publish = interrupted
    bench.service.start()
    await asyncio.wait_for(reached.wait(), WAIT_SECONDS)
    await asyncio.wait_for(bench.service.aclose(), WAIT_SECONDS / 4)
    if published:
        assert bench.status(run_id) == "done" and (await bench.read(run_id))[0] is not None
    else:
        assert bench.status(run_id) == "failed"
        assert bench.files(run_id) == ["normalized.tsv.gz", "original.tsv"]


class Stuck:
    """A database call that stays pending. ``stubborn``: even when cancelled, until
    it gets its answer, like one waiting for the connection pool's lock."""

    def __init__(self, stubborn=False):
        self.entered, self.answer = asyncio.Event(), asyncio.Event()
        self.stubborn = stubborn

    async def __call__(self, *args, **kwargs):
        self.entered.set()
        cancelled = None
        while not self.answer.is_set():
            try:
                await self.answer.wait()
            except asyncio.CancelledError as exc:
                cancelled = exc
                if not self.stubborn:
                    raise
        if cancelled is not None:
            raise cancelled
        raise ConnectionError("database away")


async def close_in_time(bench):
    """Shut down with the database stuck; returns the runner's tasks."""
    tasks = list(bench.runner._tasks)
    await asyncio.wait_for(bench.service.aclose(), WAIT_SECONDS / 4)
    return tasks


@pytest.mark.parametrize("stubborn", [False, True])
@pytest.mark.parametrize("call", ["release", "state", "fail_abandoned"])
async def test_shutdown_does_not_wait_for_a_stuck_handback(tmp_path, bundle_dir, call, stubborn):
    """Review round 3: a handback that never ends kept shutdown pending."""
    clock, gate, stuck = Clock(), Gate(), Stuck(stubborn)
    bench = Bench(tmp_path, bundle_dir, clock=clock, analyze=gate, shutdown_seconds=0.1)
    run_id = await bench.add()
    bench.service.start()
    await until(gate.entered.is_set)
    original = getattr(bench.store, call)
    if call != "release":  # reached only when the release finds the run not ours
        async def refused(*args):
            return False

        bench.store.release = refused
    setattr(bench.store, call, stuck)
    closing = asyncio.create_task(close_in_time(bench))
    try:
        await asyncio.wait_for(stuck.entered.wait(), WAIT_SECONDS)
        gate.release.set()  # the computation finishing doesn't matter
        assert all(task.cancelled() for task in await closing)  # stopped, not carried on
        assert bench.status(run_id) == "analyzing"
    finally:
        gate.release.set()
        stuck.answer.set()
    setattr(bench.store, call, original)
    clock.now += CLAIM_LEASE + timedelta(seconds=1)
    await bench.runner.sweep()
    assert bench.status(run_id) == "failed"  # the lease took care of it
    assert bench.files(run_id) == ["normalized.tsv.gz", "original.tsv"]


@pytest.mark.parametrize("stubborn", [False, True])
@pytest.mark.parametrize("call", [
    "fail_abandoned", "list_waiting", "claim", "get", "renew", "publish"])
async def test_shutdown_does_not_wait_for_any_stuck_call(tmp_path, bundle_dir, call, stubborn):
    """Every other database call of the sweep, the worker and the heartbeat."""
    stuck, gate = Stuck(stubborn), Gate()
    if call != "renew":
        gate.release.set()
    bench = Bench(tmp_path, bundle_dir, analyze=gate, shutdown_seconds=0.1,
                  heartbeat_seconds=0.01 if call == "renew" else 3600)
    run_id = await bench.add()
    setattr(bench.runs if call == "get" else bench.store, call, stuck)
    if call == "fail_abandoned":
        await bench.runner.enqueue(run_id)
    bench.service.start()
    try:
        await asyncio.wait_for(stuck.entered.wait(), WAIT_SECONDS)
        tasks = await close_in_time(bench)
        assert stubborn or all(task.cancelled() for task in tasks)
    finally:
        gate.release.set()
        stuck.answer.set()
    await asyncio.wait(tasks, timeout=WAIT_SECONDS)
    assert all(task.cancelled() for task in tasks)


@pytest.mark.parametrize("call", ["release", "state"])
@pytest.mark.parametrize("committed", ["before", "after"])
async def test_shutdown_keeps_a_file_that_may_be_published(tmp_path, bundle_dir, call, committed):
    """Cancelled while publishing, with no answer on how that ended. The update
    may have been made, or may still be made after shutdown."""
    bench = Bench(tmp_path, bundle_dir, shutdown_seconds=0.1)
    run_id = await bench.add()
    publish, sent, stuck = bench.store.publish, [], Stuck()

    async def unanswered(*args):
        if committed == "before":
            assert await publish(*args)
        sent.append(args)
        await asyncio.Event().wait()

    async def refused(*args):
        return False

    bench.store.publish = unanswered
    if call == "state":
        bench.store.release = refused
    state = bench.store.state
    setattr(bench.store, call, stuck)
    bench.service.start()
    await until(lambda: sent)
    await close_in_time(bench)
    assert stuck.entered.is_set()
    if committed == "after":
        assert await publish(*sent[0])
    bench.store.state = state
    assert bench.status(run_id) == "done" and (await bench.read(run_id))[0] is not None


class Clock:
    def __init__(self):
        self.now, self.calls = datetime.now(timezone.utc), 0

    def __call__(self):
        self.calls += 1
        return self.now


def labelled(label):
    """An analysis whose result says which worker made it."""
    def analyze(*args, **kwargs):
        return analyze_sample(*args, **kwargs).model_copy(update={"warnings": [label]})
    return analyze


async def test_expired_worker_cannot_replace_a_newer_result(tmp_path, bundle_dir, monkeypatch):
    """Review round 1: A pauses just before publishing, its lease lapses, B
    analyzes the run again and finishes, then A resumes."""
    clock = Clock()
    bench = Bench(tmp_path, bundle_dir, clock=clock)
    run_id = await bench.add()
    a, b = bench.new_runner(analyze=labelled("A")), bench.new_runner(analyze=labelled("B"))
    a.heartbeat_seconds = 3600  # A's process is frozen: no heartbeat either
    paused, resume = threading.Event(), threading.Event()
    replace = os.replace

    def pause_once(source, target):
        if not paused.is_set():
            paused.set()
            assert resume.wait(WAIT_SECONDS)
        replace(source, target)

    monkeypatch.setattr(runner_module.os, "replace", pause_once)
    late = asyncio.create_task(a.process(run_id))
    await until(paused.is_set)
    clock.now += timedelta(minutes=11)
    assert await b.rerun(run_id)
    await b.process(run_id)
    assert (await bench.read(run_id))[0]["warnings"] == ["B"]
    winner = bench.files(run_id)
    resume.set()
    await late
    assert bench.status(run_id) == "done"
    assert (await bench.read(run_id))[0]["warnings"] == ["B"]
    assert [f for f in bench.files(run_id) if f.startswith("analysis.")] == [
        f for f in winner if f.endswith(".json")]  # A's own file is gone, B's is not


async def test_a_long_healthy_analysis_keeps_its_lease(tmp_path, bundle_dir):
    """Review round 1: several lease periods pass while the worker is alive."""
    clock, gate = Clock(), Gate()
    bench = Bench(tmp_path, bundle_dir, clock=clock, analyze=gate)
    run_id = await bench.add()
    bench.runner.heartbeat_seconds = 0.01
    other = bench.new_runner(analyze=analyze_sample)
    task = asyncio.create_task(bench.runner.process(run_id))
    await until(gate.entered.is_set)
    try:
        for _ in range(8):  # 4.8 lease periods
            clock.now += CLAIM_LEASE * 0.6
            seen = clock.calls
            await until(lambda: clock.calls > seen + 1)  # a whole heartbeat went by
            await other.sweep()
            assert bench.status(run_id) == "analyzing"
            assert not await other.rerun(run_id)
    finally:
        gate.release.set()
    await task
    assert bench.status(run_id) == "done"


async def test_a_stuck_analysis_gives_up_its_lease(tmp_path, bundle_dir):
    clock, gate = Clock(), Gate()
    bench = Bench(tmp_path, bundle_dir, clock=clock, analyze=gate, heartbeat_seconds=0.01)
    run_id = await bench.add()
    task = asyncio.create_task(bench.runner.process(run_id))
    await until(gate.entered.is_set)
    clock.now += MAX_ATTEMPT + timedelta(seconds=1)
    await asyncio.sleep(0.1)
    await bench.runner.sweep()
    assert bench.status(run_id) == "failed"
    gate.release.set()
    await task  # its late result is discarded
    assert bench.status(run_id) == "failed"
    assert bench.files(run_id) == ["normalized.tsv.gz", "original.tsv"]


async def test_finishing_after_the_heartbeat_cutoff_still_publishes(tmp_path, bundle_dir, caplog):
    """The hour is a heartbeat cutoff, not a deadline: with regular heartbeats up
    to it, a run that finishes before its last lease lapses is published."""
    clock, gate = Clock(), Gate()
    bench = Bench(tmp_path, bundle_dir, clock=clock, analyze=gate, heartbeat_seconds=0.01)
    run_id = await bench.add()
    other = bench.new_runner(analyze=analyze_sample)
    start, step = clock.now, CLAIM_LEASE * 0.6
    lease = lambda: bench.store._analyses[run_id].lease_at  # noqa: E731
    task = asyncio.create_task(bench.runner.process(run_id))
    await until(gate.entered.is_set)
    try:
        while clock.now + step <= start + MAX_ATTEMPT:
            clock.now += step
            await until(lambda: lease() == clock.now)
            await other.sweep()
            assert bench.status(run_id) == "analyzing"
        assert "no more heartbeats" not in caplog.text
        last = clock.now
        clock.now += step
        assert clock.now > start + MAX_ATTEMPT
        await until(lambda: "no more heartbeats" in caplog.text)
        await other.sweep()
        assert (bench.status(run_id), lease()) == ("analyzing", last)
    finally:
        gate.release.set()
    await task
    assert bench.status(run_id) == "done" and (await bench.read(run_id))[0] is not None


HOUR_LEASE = MAX_ATTEMPT + CLAIM_LEASE  # last heartbeat at the hour, then one lease


@pytest.mark.parametrize("sweep_first", [False, True])
@pytest.mark.parametrize("finished, status", [
    (HOUR_LEASE, "done"),  # exactly one lease old: not yet lapsed
    (HOUR_LEASE + timedelta(microseconds=1), "failed"),
    (timedelta(minutes=66), "failed"),
])
async def test_a_lapsed_lease_ends_the_attempt_with_or_without_a_sweep(
        tmp_path, bundle_dir, finished, status, sweep_first):
    """Review round 3: without a sweep in between, a lapsed attempt published."""
    clock, gate = Clock(), Gate()
    bench = Bench(tmp_path, bundle_dir, clock=clock, analyze=gate, heartbeat_seconds=0.01)
    run_id = await bench.add()
    start = clock.now
    task = asyncio.create_task(bench.runner.process(run_id))
    await until(gate.entered.is_set)
    try:
        for minute in range(4, 61, 4):
            clock.now = start + timedelta(minutes=minute)
            await until(lambda: bench.store._analyses[run_id].lease_at == clock.now)
        clock.now = start + finished
        if sweep_first:
            await bench.new_runner().sweep()
    finally:
        gate.release.set()
    await task
    assert bench.status(run_id) == status
    result, reason = await bench.read(run_id)
    if status == "done":
        assert result is not None
    else:
        assert reason[0] == "interrupted"
        assert bench.files(run_id) == ["normalized.tsv.gz", "original.tsv"]


@pytest.mark.parametrize("sweep_first", [False, True])
@pytest.mark.parametrize("over, status", [(timedelta(0), "done"),
                                          (timedelta(microseconds=1), "failed")])
async def test_a_lease_that_lapses_during_the_write(
        tmp_path, bundle_dir, monkeypatch, over, status, sweep_first):
    """Renewed, then lapsed before publishing: the publishing update checks too."""
    clock = Clock()
    bench = Bench(tmp_path, bundle_dir, clock=clock, heartbeat_seconds=3600)
    run_id = await bench.add()
    paused, resume = hold_the_write(monkeypatch)
    task = asyncio.create_task(bench.runner.process(run_id))
    try:
        await until(paused.is_set)
        clock.now += CLAIM_LEASE + over
        if sweep_first:
            await bench.new_runner().sweep()
    finally:
        resume.set()
    await task
    assert bench.status(run_id) == status
    if status == "failed":
        assert (await bench.read(run_id))[1][0] == "interrupted"
        assert bench.files(run_id) == ["normalized.tsv.gz", "original.tsv"]


@pytest.mark.parametrize("sweep_first", [False, True])
async def test_shutdown_fails_a_lapsed_attempt(tmp_path, bundle_dir, sweep_first):
    clock, sent = Clock(), []
    bench = Bench(tmp_path, bundle_dir, clock=clock, heartbeat_seconds=3600)
    run_id = await bench.add()

    async def unanswered(*args):
        sent.append(args)
        await asyncio.Event().wait()

    bench.store.publish = unanswered
    bench.service.start()
    await until(lambda: sent)
    clock.now += CLAIM_LEASE + timedelta(seconds=1)
    if sweep_first:
        await bench.new_runner().sweep()
    await close_in_time(bench)
    assert bench.status(run_id) == "failed"
    assert bench.files(run_id) == ["normalized.tsv.gz", "original.tsv"]


async def test_lease_survives_failed_renewals(tmp_path, bundle_dir):
    gate = Gate()
    bench = Bench(tmp_path, bundle_dir, analyze=gate, heartbeat_seconds=0.01)
    run_id = await bench.add()
    renew, failures = bench.store.renew, []

    async def flaky(*args):
        if len(failures) < 3:
            failures.append(1)
            raise ConnectionError("database away")
        return await renew(*args)

    bench.store.renew = flaky
    task = asyncio.create_task(bench.runner.process(run_id))
    await until(lambda: len(failures) == 3)
    gate.release.set()
    await task
    assert bench.status(run_id) == "done"


async def test_abandoned_claim_is_failed_not_stranded(tmp_path, bundle_dir):
    """Dead means the lease lapsed, however old or young the claim is."""
    clock = Clock()
    bench = Bench(tmp_path, bundle_dir, clock=clock)
    dead, alive = await bench.add(1), await bench.add(2)
    start = clock.now
    for run_id, attempt in ((dead, "d" * 32), (alive, "e" * 32)):
        assert await bench.store.claim(run_id, attempt, start)
    (bench.storage.root / dead / f"analysis.{'d' * 32}.json").write_text("{}")  # died publishing
    clock.now = start + CLAIM_LEASE
    await bench.store.renew(alive, "e" * 32, clock.now, start)
    await bench.runner.sweep()  # exactly one lease old: not yet lapsed
    assert (bench.status(dead), bench.status(alive)) == ("analyzing", "analyzing")
    clock.now += timedelta(seconds=1)
    await bench.runner.sweep()
    assert (bench.status(dead), bench.status(alive)) == ("failed", "analyzing")
    assert (await bench.read(dead))[1][0] == "interrupted"
    assert await bench.runner.rerun(dead) and not await bench.runner.rerun(alive)
    await bench.runner.process(dead)  # and its leftovers go with the next result
    assert bench.files(dead) == [bench.published(dead).name, "normalized.tsv.gz", "original.tsv"]
    # Also without a reference: it must not stay "analyzing".
    bare = Bench(tmp_path / "bare", None, clock=clock)
    dead = await bare.add()
    await bare.store.claim(dead, "d" * 32, start)
    await bare.runner.sweep()
    assert bare.status(dead) == "failed"


async def test_rerun_replaces_the_published_generation(tmp_path, bundle_dir):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    await bench.runner.process(run_id)
    first = bench.published(run_id)
    await bench.runner.rerun(run_id)
    assert first.exists()  # until there is a successor
    await bench.runner.process(run_id)
    assert bench.published(run_id) != first and not first.exists()


async def test_reader_follows_a_generation_published_under_it(tmp_path, bundle_dir):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    await bench.runner.process(run_id)
    load, loaded = bench.runner._load, []

    def superseded(run, generation):
        if not loaded:
            loaded.append(generation)
            return None  # removed after the reader saw its row
        return load(run, generation)

    state, states = bench.store.state, []

    async def counting(run):
        states.append(run)
        if len(states) == 2:
            await bench.runner.rerun(run)
            await bench.runner.process(run)
        return await state(run)

    bench.runner._load, bench.store.state = superseded, counting
    result, reason = await bench.read(run_id)
    assert result is not None and reason is None and len(states) == 2


@pytest.mark.parametrize("how", ["delete", "retention"])
async def test_every_generation_goes_with_the_run(tmp_path, bundle_dir, how):
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    await bench.runner.process(run_id)
    for leftover in (f"analysis.{'a' * 32}.json", f"analysis.{'b' * 32}.tmp"):
        (bench.storage.root / run_id / leftover).write_text("{}")
    if how == "delete":
        assert await bench.service.delete(run_id)
    else:
        bench.service.retention_days = 1
        assert await bench.service.purge_expired(datetime.now(timezone.utc) + timedelta(days=2)) == 1
    assert bench.files(run_id) is None and run_id not in bench.runs.runs


async def test_backlog_above_the_queue_limit_is_drained(tmp_path, bundle_dir):
    """The queue stays bounded; rows beyond it are picked up as it empties,
    without waiting for the next sweep."""
    def instant(*args, **kwargs):
        raise AnalysisFailed("synthetic", "Synthetic.")

    bench = Bench(tmp_path, bundle_dir, queue_limit=3, sweep_interval_seconds=3600, analyze=instant)
    runs = [await bench.add(n) for n in range(1, 9)]  # e.g. uploaded before a bundle existed
    for run_id in runs:
        await bench.runner.enqueue(run_id)
    assert bench.runner._queue.qsize() == len(bench.runner._queued) == 3
    assert {bench.status(r) for r in runs} == {"uploaded"}
    bench.service.start()
    try:
        await until(lambda: all(bench.status(r) == "failed" for r in runs))
    finally:
        await bench.service.aclose()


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
    renew = bench.store.renew

    async def renew_then_delete(*args):
        held = await renew(*args)
        assert held and await bench.service.delete(run_id)
        return held

    bench.store.renew = renew_then_delete
    await bench.runner.process(run_id)
    assert run_id not in bench.runs.runs and bench.files(run_id) is None


async def test_result_written_into_a_failed_deletion_is_taken_back(tmp_path, bundle_dir):
    """Deletion marked, its files not gone yet: our file is withdrawn and the
    retry removes the rest."""
    bench = Bench(tmp_path, bundle_dir)
    run_id = await bench.add()
    renew = bench.store.renew

    async def renew_then_mark(*args):
        held = await renew(*args)
        await bench.runs.mark_deletion(run_id, datetime.now(timezone.utc))
        return held

    bench.store.renew = renew_then_mark
    await bench.runner.process(run_id)
    assert not [f for f in bench.files(run_id) if f.startswith("analysis.")]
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

    a, b = "a" * 32, "b" * 32
    assert await store.state(one) == AnalysisState("uploaded", None)
    assert await store.claim(one, a, start) and not await store.claim(one, b, later)
    assert await store.list_waiting(10) == [two, three]
    for _ in range(2):  # also when the timestamp does not change
        assert await store.renew(one, a, start, start)
    assert not await store.renew(one, b, later, start)
    assert not await store.requeue(one, later)
    assert not await store.publish(one, b, "done", b, later, start)
    assert not await store.release(one, b, later, start)
    assert await store.publish(one, a, "done", a, later, start)
    assert await store.state(one) == AnalysisState("done", a)
    assert not await store.renew(one, a, later, start)
    assert not await store.publish(one, a, "failed", None, later, start)
    assert await store.requeue(one, later)
    assert await store.state(one) == AnalysisState("uploaded", a)
    assert await store.claim(one, b, later) and await store.release(one, b, later, start)
    assert await store.state(one) == AnalysisState("uploaded", a)

    assert await store.claim(two, a, start)
    assert await store.fail_abandoned(start, later) == 0  # strictly older leases only
    assert await store.renew(two, a, later, start)
    assert await store.fail_abandoned(later, later) == 0  # renewed
    assert await store.fail_abandoned(later + timedelta(seconds=1), later) == 1
    assert await store.state(two) == AnalysisState("failed", None)
    # Claimed anew: the late first attempt can do nothing, not even renew.
    assert await store.requeue(two, later) and await store.claim(two, b, later)
    assert not await store.renew(two, a, later, start)
    assert not await store.publish(two, a, "done", a, later, start)
    assert await store.publish(two, b, "done", b, later, start)

    # A lease exactly at the cutoff holds; one older than it has lapsed, for the
    # attempt itself just as for a sweep, and before any sweep.
    assert await store.requeue(two, later) and await store.claim(two, a, start)
    for _ in range(2):  # an unchanged timestamp doesn't hide a lapsed lease either
        assert not await store.renew(two, a, start, later)
    assert not await store.publish(two, a, "done", a, later, later)
    assert not await store.release(two, a, later, later)
    assert await store.state(two) == AnalysisState("analyzing", b)
    assert await store.fail_abandoned(start, later) == 0
    assert await store.renew(two, a, later, start)  # refused calls changed nothing
    assert await store.fail_abandoned(later, later) == 0
    assert await store.publish(two, a, "done", a, later, later)
    assert await store.requeue(two, later) and await store.claim(two, b, start)
    assert await store.release(two, b, later, start)
    assert await store.claim(two, b, start) and await store.fail_abandoned(later, later) == 1
    assert await store.state(two) == AnalysisState("failed", None)

    # A run pending deletion is out of reach, whatever its status.
    assert await store.claim(three, a, start)
    await runs.mark_deletion(three, later)
    assert not await store.renew(three, a, start, start)
    assert not await store.publish(three, a, "done", a, later, start)
    assert not await store.release(three, a, later, start)
    assert await store.fail_abandoned(later, later) == 0
    assert await status(three) == "analyzing"
    await runs.mark_deletion(one, later)
    assert not await store.claim(one, a, later) and not await store.requeue(one, later)
    assert await store.list_waiting(10) == []
    assert not await store.claim(absent, a, start) and not await store.requeue(absent, start)
    assert await store.state(absent) is None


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


def _attach_dna(client, url, sample="SYN-DNA-1"):
    doc = {"schema_version": 1, "impact_sample_id": sample}
    response = client.put(
        f"{url}/impact", headers=SAME_ORIGIN, files={"json": ("dna.json", json.dumps(doc))},
        data={"impact_sample_id": sample, "oncotree_code": "BLCA", "pairing": "same_specimen_confirmed"})
    assert response.status_code == 200, response.text
    return response.json()


def test_dna_preserves_finished_analysis(tmp_path, monkeypatch, bundle_dir):
    from dataclasses import replace

    harness = Harness(tmp_path, monkeypatch, bundle_dir)
    with TestClient(harness.app) as client:
        run_id = upload(client)
        url = f"{URL}/{run_id}"
        result = wait_for(client, run_id, "done").json()
        store = harness.app.state.expression_context_samples.analysis.store
        before = replace(store._analyses[run_id])
        for sample in ("SYN-DNA-1", "SYN-DNA-2", None):
            if sample:
                _attach_dna(client, url, sample)
            else:
                assert client.delete(f"{url}/impact", headers=SAME_ORIGIN).status_code == 204
            assert store._analyses[run_id] == before  # attempt, lease and result generation
            assert client.get(f"{url}/analysis").json() == result


@pytest.mark.parametrize("retry", [False, True])
def test_delete_analysis_and_dna(tmp_path, monkeypatch, bundle_dir, retry):
    from tests.test_expression_context_samples_api import _break_storage

    harness = Harness(tmp_path, monkeypatch, bundle_dir)
    with TestClient(harness.app) as client:
        run_id = upload(client)
        url = f"{URL}/{run_id}"
        wait_for(client, run_id, "done")
        dna = _attach_dna(client, url)
        assert client.post(f"{url}/analysis", headers=SAME_ORIGIN).status_code == 202
        wait_for(client, run_id, "done")
        assert client.get(f"{url}/impact").json() == dna
        directory = harness.dir / run_id
        assert (directory / "impact.json").is_file() and list(directory.glob("analysis.*.json"))
        if retry:
            with monkeypatch.context() as patch:
                _break_storage(patch, harness.app.state.expression_context_samples)
                assert client.delete(url, headers=SAME_ORIGIN).status_code == 503
                assert harness.store.runs[run_id].pending_deletion and directory.exists()
        assert client.delete(url, headers=SAME_ORIGIN).status_code == 204
        assert not directory.exists() and run_id not in harness.store.runs
