"""Runs analyses in the background and keeps their results with the run's files.

Every attempt has a unique id, which is also its result's generation:
``<EXPRESSION_SAMPLES_DIR>/<run_id>/analysis.<attempt>.json`` (0600) is written
once and never replaced, and holds ``{"result": ...}`` or
``{"error": {"code", "message"}}``. An attempt publishes by a conditional update
of the run's row; readers open only the generation that row names, so a worker
that lost its run can write its own file but never change what is served.

While an attempt runs it renews its lease, for at most ``MAX_ATTEMPT``. A lease
that lapses means the process died or the analysis is stuck: any live process
then marks the run failed, and the attempt can no longer publish even if it
finishes before that happens.

The files live in the run's directory, so deleting the run deletes them, and
that directory is never created here: a result computed for a run deleted
meanwhile has nowhere to go. Logs name the run id and error types only, never
sample ids or values.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from src.expression_context.sample_analysis.engine import AnalysisFailed, analyze_sample
from src.expression_context.sample_analysis.reference import Reference, ReferenceProvider
from src.expression_context.sample_analysis.store import AnalysisStore
from src.expression_context.sample_runs.models import SampleRunRecord
from src.expression_context.sample_runs.storage import SampleStorage, sha256_hex

logger = logging.getLogger(__name__)

# Ten missed heartbeats, not the age of the attempt, mean its process is gone.
CLAIM_LEASE = timedelta(minutes=5)
HEARTBEAT_SECONDS = 30.0
# An analysis takes seconds. After this it gets no more heartbeats, so that a stuck
# one doesn't stay "analyzing" for ever. A heartbeat cutoff, not a deadline: the
# analysis isn't stopped, and may publish if it finishes while it owns the run.
MAX_ATTEMPT = timedelta(hours=1)
SWEEP_INTERVAL_SECONDS = 60.0
# How long shutdown waits for the database to take a run back. After that the run
# stays "analyzing" until its lease lapses.
SHUTDOWN_SECONDS = 5.0
# Run ids held in memory. The rest of a backlog waits as ``uploaded`` rows.
QUEUE_LIMIT = 200

INTERNAL_ERROR = ("internal_error", "The analysis failed unexpectedly. Re-run it or contact an administrator.")
INTERRUPTED = ("interrupted", "The analysis did not complete. Re-run it.")
RESULT_MISSING = ("result_missing", "The stored analysis could not be read. Re-run it.")
FILE_UNREADABLE = ("file_unreadable", "The stored expression file could not be read.")
FILE_CHANGED = ("file_changed", "The stored expression file does not match its recorded checksum.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _read_values(path: Path, sha256: str) -> Dict[str, float]:
    """The normalized table written at upload, checked against its digest."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise AnalysisFailed(*FILE_UNREADABLE) from exc
    if sha256_hex(data) != sha256:
        raise AnalysisFailed(*FILE_CHANGED)
    try:
        rows = gzip.decompress(data).decode("utf-8").splitlines()[1:]
        return {symbol: float(tpm) for symbol, tpm in (row.split("\t") for row in rows)}
    except (OSError, EOFError, ValueError) as exc:
        raise AnalysisFailed(*FILE_UNREADABLE) from exc


def _result_name(generation: str) -> str:
    return f"analysis.{generation}.json"


def _write_generation(run_dir: Path, attempt: str, document: bytes) -> List[Path]:
    """Write this attempt's file (private, atomic, only into a directory that
    exists). Returns the analysis files that were there before: leftovers of
    earlier attempts if, and only if, this attempt goes on to publish, because
    owning the run until then means no later attempt has started."""
    earlier = [path for path in run_dir.glob("analysis.*") if attempt not in path.name]
    path = run_dir / _result_name(attempt)
    tmp = path.with_suffix(".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(document)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return earlier


def _remove(paths: List[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:  # gone with the run at the latest
            logger.warning("Could not remove an old analysis file (%s)", type(exc).__name__)


class SampleAnalysisRunner:
    def __init__(
        self,
        *,
        runs: Any,  # SampleRunStore
        store: AnalysisStore,
        storage: SampleStorage,
        reference: ReferenceProvider,
        concurrency: int = 1,
        clock: Callable[[], datetime] = _now,
        claim_lease: timedelta = CLAIM_LEASE,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        max_attempt: timedelta = MAX_ATTEMPT,
        queue_limit: int = QUEUE_LIMIT,
        sweep_interval_seconds: float = SWEEP_INTERVAL_SECONDS,
        shutdown_seconds: float = SHUTDOWN_SECONDS,
        analyze: Callable[..., Any] = analyze_sample,
    ) -> None:
        self.runs = runs
        self.store = store
        self.storage = storage
        self.reference = reference
        self.concurrency = concurrency
        self.clock = clock
        self.claim_lease = claim_lease
        self.heartbeat_seconds = heartbeat_seconds
        self.max_attempt = max_attempt
        self.queue_limit = queue_limit
        self.sweep_interval_seconds = sweep_interval_seconds
        self.shutdown_seconds = shutdown_seconds
        self.analyze = analyze
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=queue_limit)
        self._queued: Set[str] = set()
        # More runs are waiting in the table than the queue could take.
        self._overflow = False
        self._tasks: List[asyncio.Task] = []
        # Own threads: analyses never take the default pool's (uploads, files).
        self._threads = ThreadPoolExecutor(concurrency, thread_name_prefix="sample-analysis")

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._tasks:
            return
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._sweep_forever())]
        self._tasks += [loop.create_task(self._work()) for _ in range(self.concurrency)]

    async def aclose(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            # A worker hands its run back within shutdown_seconds. The rest is for a
            # database call that doesn't end when cancelled (the pool's lock can't).
            _, pending = await asyncio.wait(self._tasks, timeout=2 * self.shutdown_seconds)
            if pending:
                logger.warning("%d sample analysis task(s) did not stop at shutdown", len(pending))
        self._tasks = []
        self._threads.shutdown(wait=False, cancel_futures=True)

    async def _sweep_forever(self) -> None:
        while True:
            try:
                await self.sweep()
            except Exception as exc:
                logger.error("Sample analysis sweep failed (%s)", type(exc).__name__)
            await asyncio.sleep(self.sweep_interval_seconds)

    async def sweep(self) -> None:
        """Recover from restarts: fail runs whose process died, and queue runs
        still waiting (uploaded while no reference was configured, or queued in,
        or released by, a process that stopped)."""
        await self._fail_abandoned(self.clock())
        await self._refill()

    async def _fail_abandoned(self, now: datetime) -> None:
        abandoned = await self.store.fail_abandoned(now - self.claim_lease, now)
        if abandoned:
            logger.warning("%d abandoned sample analysis run(s) marked failed", abandoned)

    async def _refill(self) -> None:
        if await self.reference.get() is None:
            return
        waiting = await self.store.list_waiting(self.queue_limit)
        self._overflow = len(waiting) == self.queue_limit
        for run_id in waiting:
            self._put(run_id)

    # ---------------------------------------------------------------- queue
    def _put(self, run_id: str) -> None:
        """Queue a run, or leave it to a refill: its row says it is waiting."""
        if run_id in self._queued:
            return
        if self._queue.full():
            self._overflow = True
            return
        self._queued.add(run_id)
        self._queue.put_nowait(run_id)

    async def enqueue(self, run_id: str) -> None:
        """The upload hook. Without a reference the run just stays ``uploaded``."""
        if self.reference.unavailable_reason is None:
            self._put(run_id)

    async def rerun(self, run_id: str) -> bool:
        """Queue a run again; False while it is being analyzed (or gone)."""
        now = self.clock()
        await self._fail_abandoned(now)
        if not await self.store.requeue(run_id, now):
            return False
        self._put(run_id)
        return True

    async def _work(self) -> None:
        while True:
            run_id = await self._queue.get()
            self._queued.discard(run_id)
            try:
                await self.process(run_id)
                if self._overflow and self._queue.empty():
                    await self._refill()
            except Exception as exc:  # e.g. the database: a sweep picks the run up again
                logger.error("Sample analysis of run %s was not completed (%s)",
                             run_id, type(exc).__name__)

    # ------------------------------------------------------------- analysis
    async def process(self, run_id: str) -> None:
        reference = await self.reference.get()
        if reference is None:
            return
        attempt = uuid.uuid4().hex
        claimed_at = self.clock()
        if not await self.store.claim(run_id, attempt, claimed_at):
            return  # deleted, or another worker has it
        heartbeat = asyncio.create_task(self._keep_lease(run_id, attempt, claimed_at))
        try:
            await self._process_claimed(run_id, attempt, reference)
        except asyncio.CancelledError:  # shutting down: hand it to the next process
            await self._hand_back(run_id, attempt)
            raise
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _hand_back(self, run_id: str, attempt: str) -> None:
        """``_release``, for at most ``shutdown_seconds``. Not ``wait_for``, which
        would wait on for a database call that doesn't end when cancelled."""
        task = asyncio.create_task(self._release(run_id, attempt))
        try:
            done, _ = await asyncio.wait({task}, timeout=self.shutdown_seconds)
        finally:
            task.cancel()
        if not done:
            logger.warning("Handing back sample run %s at shutdown timed out", run_id)

    async def _release(self, run_id: str, attempt: str) -> None:
        """Release the run and remove this attempt's file, unless it was, or may
        yet be, published. Never raises: an error here would replace the
        cancellation, and the worker would carry on instead of stopping."""
        try:
            now = self.clock()
            if not await self.store.release(run_id, attempt, now, now - self.claim_lease):
                await self._fail_abandoned(now)  # if it was ours, but lapsed
                state = await self.store.state(run_id)
                if state is not None and (state.result == attempt or state.status == "analyzing"):
                    return
            await asyncio.to_thread(self._discard, run_id, attempt)
        except Exception as exc:  # the lease lapses, and the next result clears the file
            logger.warning("Could not hand back sample run %s at shutdown (%s)",
                           run_id, type(exc).__name__)

    async def _keep_lease(self, run_id: str, attempt: str, claimed_at: datetime) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            now = self.clock()
            if now - claimed_at > self.max_attempt:
                logger.error("Analysis of sample run %s is still running after %s: no more "
                             "heartbeats. It is marked failed if its lease lapses first.",
                             run_id, self.max_attempt)
                return
            try:
                if not await self.store.renew(run_id, attempt, now, now - self.claim_lease):
                    return  # deleted, lapsed or taken over; publishing will fail too
            except Exception as exc:  # the lease outlasts several failed renewals
                logger.warning("Could not renew the analysis lease of sample run %s (%s)",
                               run_id, type(exc).__name__)

    async def _process_claimed(self, run_id: str, attempt: str, reference: Reference) -> None:
        record = await self.runs.get(run_id)
        if record is None:
            return
        status, document = await asyncio.get_running_loop().run_in_executor(
            self._threads, self._compute, record, reference)
        now = self.clock()
        if not await self.store.renew(run_id, attempt, now, now - self.claim_lease):
            # Deleted, lapsed or taken over meanwhile: write nothing. A lapsed run
            # fails now, as if a sweep had come first.
            await self._fail_abandoned(now)
            return
        generation: Optional[str] = attempt
        earlier: List[Path] = []
        write = self._threads.submit(
            _write_generation, self.storage.resolve(run_id), attempt, document)
        try:
            earlier = await asyncio.wrap_future(write)
        except asyncio.CancelledError:
            # The thread can't be interrupted and shutdown doesn't wait for it.
            # Nothing was published, so the file goes as soon as it is written.
            write.add_done_callback(lambda _: self._discard(run_id, attempt))
            raise
        except OSError as exc:
            logger.error("Could not store the analysis of sample run %s (%s)",
                         run_id, type(exc).__name__)
            status, generation = "failed", None
        now = self.clock()
        if await self.store.publish(run_id, attempt, status, generation, now,
                                    now - self.claim_lease):
            await asyncio.to_thread(_remove, earlier)
        else:
            await asyncio.to_thread(self._discard, run_id, attempt)
            await self._fail_abandoned(now)

    def _discard(self, run_id: str, attempt: str) -> None:
        """Remove the file of an attempt that did not publish; only its own."""
        _remove([self.storage.resolve(run_id) / _result_name(attempt)])

    def _compute(self, record: SampleRunRecord, reference: Reference) -> Tuple[str, bytes]:
        try:
            values = _read_values(self.storage.resolve(record.normalized_path),
                                  record.normalized_sha256)
            result = self.analyze(
                values, record.cancer_type_resolved, reference,
                normalized_sha256=record.normalized_sha256, original_sha256=record.sha256,
            )
            return "done", b'{"result":' + result.model_dump_json().encode() + b"}"
        except AnalysisFailed as exc:
            code, message = exc.code, str(exc)
        except Exception as exc:  # its message could quote the input: log the type only
            logger.error("Analysis of sample run %s raised %s", record.run_id, type(exc).__name__)
            code, message = INTERNAL_ERROR
        return "failed", json.dumps({"error": {"code": code, "message": message}}).encode()

    # -------------------------------------------------------------- reading
    async def read(self, run_id: str) -> Optional[
        Tuple[str, Optional[Dict[str, Any]], Optional[Tuple[str, str]]]
    ]:
        """(status, result, reason), with exactly one of result and reason
        (code, message); None if the run is gone."""
        state = await self.store.state(run_id)
        while state is not None and state.status in ("done", "failed"):
            document = await asyncio.to_thread(self._load, run_id, state.result)
            if document is None:
                # A newer generation may have been published, and this one
                # removed, since the row was read.
                latest = await self.store.state(run_id)
                if latest != state:
                    state = latest
                    continue
            document = document or {}
            if state.status == "failed":
                error = document.get("error")
                return "failed", None, (error["code"], error["message"]) if error else INTERRUPTED
            if "result" in document:
                return "done", document["result"], None
            return "done", None, RESULT_MISSING
        if state is None:
            return None
        if state.status == "analyzing":
            return state.status, None, ("analyzing", "The analysis is running.")
        if self.reference.unavailable_reason is not None:
            return state.status, None, ("reference_unavailable", self.reference.unavailable_reason)
        return state.status, None, ("queued", "The analysis is waiting to start.")

    def _load(self, run_id: str, generation: Optional[str]) -> Optional[Dict[str, Any]]:
        if generation is None:
            return None
        try:
            return json.loads((self.storage.resolve(run_id) / _result_name(generation)).read_bytes())
        except (OSError, ValueError):
            return None
