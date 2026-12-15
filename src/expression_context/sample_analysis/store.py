"""Analysis transitions of a sample run, on the sample-runs table.

``status`` moves uploaded -> analyzing -> done|failed. Every transition is one
conditional UPDATE, so replicas sharing the table never analyze a run twice,
and none touches a run pending deletion.

- ``analysis_attempt``: the unique id of the attempt that owns an ``analyzing``
  run. An attempt that has lost ownership never gets it back.
- ``analysis_lease_at``: when that attempt last said it is alive. Only a lease
  that has not been renewed for a while is evidence of a dead process.
- ``analysis_result``: the attempt whose result file is the published one. It is
  written in the same UPDATE that ends the attempt, so exactly one attempt wins.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol, Tuple

from src.expression_context.sample_runs.store import SAMPLE_RUNS_TABLE, InMemorySampleRunStore
from src.expression_context.store import _naive_utc


@dataclass(frozen=True)
class AnalysisState:
    status: str
    result: Optional[str]  # generation of the published result


class AnalysisStore(Protocol):
    async def state(self, run_id: str) -> Optional[AnalysisState]:
        """Status and published generation, read together."""

    async def claim(self, run_id: str, attempt: str, at: datetime) -> bool:
        """uploaded -> analyzing, owned by ``attempt``."""

    async def renew(self, run_id: str, attempt: str, at: datetime) -> bool:
        """Extend the lease; False once the attempt no longer owns the run."""

    async def publish(self, run_id: str, attempt: str, status: str, result: Optional[str],
                      at: datetime) -> bool:
        """End the owning attempt as done|failed with this generation."""

    async def release(self, run_id: str, attempt: str, at: datetime) -> bool:
        """The owning attempt gives the run back (uploaded)."""

    async def requeue(self, run_id: str, at: datetime) -> bool:
        """uploaded|done|failed -> uploaded; False while it is being analyzed."""

    async def fail_abandoned(self, renewed_before: datetime, at: datetime) -> int:
        """Runs whose lease has lapsed -> failed; how many."""

    async def list_waiting(self, limit: int) -> List[str]:
        """Runs still ``uploaded``, oldest first."""


@dataclass
class _Analysis:
    attempt: Optional[str] = None
    lease_at: Optional[datetime] = None
    result: Optional[str] = None


class InMemoryAnalysisStore:
    """Share one instance between runners: it holds the analysis columns."""

    def __init__(self, runs: InMemorySampleRunStore) -> None:
        self._runs = runs.runs
        self._analyses: Dict[str, _Analysis] = {}

    def _analysis(self, run_id: str) -> _Analysis:
        return self._analyses.setdefault(run_id, _Analysis())

    def _live(self, run_id: str):
        record = self._runs.get(run_id)
        return None if record is None or record.pending_deletion else record

    def _owned(self, run_id: str, attempt: str):
        record = self._live(run_id)
        if record is None or record.status != "analyzing":
            return None
        return record if self._analysis(run_id).attempt == attempt else None

    async def state(self, run_id):
        record = self._runs.get(run_id)
        return AnalysisState(record.status, self._analysis(run_id).result) if record else None

    async def claim(self, run_id, attempt, at):
        record = self._live(run_id)
        if record is None or record.status != "uploaded":
            return False
        record.status, record.updated_at = "analyzing", at
        analysis = self._analysis(run_id)
        analysis.attempt, analysis.lease_at = attempt, at
        return True

    async def renew(self, run_id, attempt, at):
        if self._owned(run_id, attempt) is None:
            return False
        self._analysis(run_id).lease_at = at
        return True

    async def publish(self, run_id, attempt, status, result, at):
        record = self._owned(run_id, attempt)
        if record is None:
            return False
        record.status, record.updated_at = status, at
        self._analyses[run_id] = _Analysis(result=result)
        return True

    async def release(self, run_id, attempt, at):
        record = self._owned(run_id, attempt)
        if record is None:
            return False
        record.status, record.updated_at = "uploaded", at
        self._analyses[run_id] = _Analysis(result=self._analysis(run_id).result)
        return True

    async def requeue(self, run_id, at):
        record = self._live(run_id)
        if record is None or record.status == "analyzing":
            return False
        record.status, record.updated_at = "uploaded", at
        return True

    async def fail_abandoned(self, renewed_before, at):
        failed = 0
        for run_id in list(self._runs):
            record = self._live(run_id)
            if record is None or record.status != "analyzing":
                continue
            if (self._analysis(run_id).lease_at or record.updated_at) < renewed_before:
                record.status, record.updated_at = "failed", at
                self._analyses[run_id] = _Analysis()
                failed += 1
        return failed

    async def list_waiting(self, limit):
        waiting = sorted((r.created_at, r.run_id) for r in self._runs.values()
                         if r.status == "uploaded" and not r.pending_deletion)
        return [run_id for _, run_id in waiting[:limit]]


_LIVE = "deletion_requested_at IS NULL"
_OWNED = f"id = %s AND status = 'analyzing' AND analysis_attempt = %s AND {_LIVE}"


class MySQLAnalysisStore:
    """Uses the module's pool; never closes it. The columns are created and
    upgraded by ``MySQLSampleRunStore.ensure_schema``."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def _execute(self, sql: str, params: Tuple[Any, ...]) -> int:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(sql, params)
                return cursor.rowcount

    async def _fetch(self, sql: str, params: Tuple[Any, ...]) -> List[Tuple[Any, ...]]:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(sql, params)
                return list(await cursor.fetchall())

    async def state(self, run_id):
        rows = await self._fetch(
            f"SELECT status, analysis_result FROM {SAMPLE_RUNS_TABLE} WHERE id = %s", (run_id,))
        return AnalysisState(*rows[0]) if rows else None

    async def claim(self, run_id, attempt, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = 'analyzing', analysis_attempt = %s, "
            f"analysis_lease_at = %s, updated_at = %s "
            f"WHERE id = %s AND status = 'uploaded' AND {_LIVE}",
            (attempt, _naive_utc(at), _naive_utc(at), run_id),
        ) > 0

    async def renew(self, run_id, attempt, at):
        if await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET analysis_lease_at = %s WHERE {_OWNED}",
            (_naive_utc(at), run_id, attempt),
        ) > 0:
            return True
        # MySQL counts changed rows: an unchanged timestamp also reports 0.
        return bool(await self._fetch(
            f"SELECT 1 FROM {SAMPLE_RUNS_TABLE} WHERE {_OWNED}", (run_id, attempt)))

    async def publish(self, run_id, attempt, status, result, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = %s, analysis_result = %s, "
            f"analysis_attempt = NULL, analysis_lease_at = NULL, updated_at = %s WHERE {_OWNED}",
            (status, result, _naive_utc(at), run_id, attempt),
        ) > 0

    async def release(self, run_id, attempt, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = 'uploaded', analysis_attempt = NULL, "
            f"analysis_lease_at = NULL, updated_at = %s WHERE {_OWNED}",
            (_naive_utc(at), run_id, attempt),
        ) > 0

    async def requeue(self, run_id, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = 'uploaded', updated_at = %s "
            f"WHERE id = %s AND status <> 'analyzing' AND {_LIVE}",
            (_naive_utc(at), run_id),
        ) > 0

    async def fail_abandoned(self, renewed_before, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = 'failed', analysis_attempt = NULL, "
            f"analysis_lease_at = NULL, analysis_result = NULL, updated_at = %s "
            f"WHERE status = 'analyzing' AND COALESCE(analysis_lease_at, updated_at) < %s "
            f"AND {_LIVE}",
            (_naive_utc(at), _naive_utc(renewed_before)),
        )

    async def list_waiting(self, limit):
        rows = await self._fetch(
            f"SELECT id FROM {SAMPLE_RUNS_TABLE} WHERE status = 'uploaded' AND {_LIVE} "
            "ORDER BY created_at, id LIMIT %s",
            (int(limit),),
        )
        return [row[0] for row in rows]
