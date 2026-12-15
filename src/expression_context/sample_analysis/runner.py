"""Runs analyses in the background and keeps their results with the run's files.

``<EXPRESSION_SAMPLES_DIR>/<run_id>/analysis.json`` (0600) holds either
``{"result": ...}`` or ``{"error": {"code", "message"}}``. It lives in the run's
directory so that deleting the run deletes it, and that directory is never
created here: a result computed for a run deleted meanwhile has nowhere to go.

Logs name the run id and error types only, never sample ids or values.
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

RESULT_NAME = "analysis.json"
# An analysis takes seconds; a claim this old belongs to a process that died.
CLAIM_LEASE = timedelta(minutes=10)
SWEEP_INTERVAL_SECONDS = 60.0
SWEEP_LIMIT = 200

INTERNAL_ERROR = ("internal_error", "The analysis failed unexpectedly. Re-run it or contact an administrator.")
INTERRUPTED = ("interrupted", "The analysis did not complete. Re-run it.")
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


def _write_result(run_dir: Path, document: bytes) -> None:
    """Atomic, private, and only into a directory that exists."""
    tmp = run_dir / f"{RESULT_NAME}.{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(document)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, run_dir / RESULT_NAME)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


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
        sweep_interval_seconds: float = SWEEP_INTERVAL_SECONDS,
        analyze: Callable[..., Any] = analyze_sample,
    ) -> None:
        self.runs = runs
        self.store = store
        self.storage = storage
        self.reference = reference
        self.concurrency = concurrency
        self.clock = clock
        self.claim_lease = claim_lease
        self.sweep_interval_seconds = sweep_interval_seconds
        self.analyze = analyze
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._queued: Set[str] = set()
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
        await asyncio.gather(*self._tasks, return_exceptions=True)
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
        """Recover from restarts: fail the claims of dead processes, and queue
        runs still waiting (uploaded while no reference was configured, or
        queued in, or released by, a process that stopped)."""
        now = self.clock()
        stale = await self.store.fail_stale(now - self.claim_lease, now)
        if stale:
            logger.warning("%d interrupted sample analysis run(s) marked failed", stale)
        if await self.reference.get() is not None:
            for run_id in await self.store.list_waiting(SWEEP_LIMIT):
                self._put(run_id)

    # ---------------------------------------------------------------- queue
    def _put(self, run_id: str) -> None:
        if run_id not in self._queued:
            self._queued.add(run_id)
            self._queue.put_nowait(run_id)

    async def enqueue(self, run_id: str) -> None:
        """The upload hook. Without a reference the run just stays ``uploaded``."""
        if self.reference.unavailable_reason is None:
            self._put(run_id)

    async def rerun(self, run_id: str) -> bool:
        """Queue a run again; False while it is being analyzed (or gone)."""
        now = self.clock()
        await self.store.fail_stale(now - self.claim_lease, now)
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
            except Exception as exc:  # e.g. the database: the sweep picks the run up again
                logger.error("Sample analysis of run %s was not completed (%s)",
                             run_id, type(exc).__name__)

    # ------------------------------------------------------------- analysis
    async def process(self, run_id: str) -> None:
        reference = await self.reference.get()
        if reference is None:
            return
        claimed_at = self.clock()
        if not await self.store.claim(run_id, claimed_at):
            return  # deleted, or another worker has it
        try:
            await self._process_claimed(run_id, claimed_at, reference)
        except asyncio.CancelledError:  # shutting down: hand it to the next process
            await self.store.finish(run_id, claimed_at, "uploaded", self.clock())
            raise

    async def _process_claimed(self, run_id: str, claimed_at: datetime, reference: Reference) -> None:
        loop = asyncio.get_running_loop()
        record = await self.runs.get(run_id)
        if record is None:
            return
        status, document = await loop.run_in_executor(self._threads, self._compute, record, reference)
        if not await self.store.holds(run_id, claimed_at):
            return  # deleted meanwhile: write nothing
        run_dir = self.storage.resolve(run_id)
        try:
            await loop.run_in_executor(self._threads, _write_result, run_dir, document)
        except OSError as exc:
            logger.error("Could not store the analysis of sample run %s (%s)",
                         run_id, type(exc).__name__)
            status = "failed"
        if not await self.store.finish(run_id, claimed_at, status, self.clock()):
            # Deleted between the check and the write. The deletion may have
            # listed the directory before our file appeared, so take it back.
            current = await self.runs.get(run_id)
            if current is None or current.pending_deletion:
                await asyncio.to_thread((run_dir / RESULT_NAME).unlink, missing_ok=True)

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
    async def read(self, record: SampleRunRecord) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[str, str]]]:
        """(result, None) for a finished run, else (None, (code, message))."""
        if record.status == "uploaded":
            if self.reference.unavailable_reason is not None:
                return None, ("reference_unavailable", self.reference.unavailable_reason)
            return None, ("queued", "The analysis is waiting to start.")
        if record.status == "analyzing":
            return None, ("analyzing", "The analysis is running.")
        path = self.storage.resolve(f"{record.run_id}/{RESULT_NAME}")
        try:
            document = json.loads(await asyncio.to_thread(path.read_bytes))
        except (OSError, ValueError):
            document = {}
        if record.status == "done":
            if "result" in document:
                return document["result"], None
            return None, ("result_missing", "The stored analysis could not be read. Re-run it.")
        error = document.get("error")
        return None, (error["code"], error["message"]) if error else INTERRUPTED
