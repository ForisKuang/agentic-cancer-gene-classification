"""Analysis transitions of a sample run, on the sample-runs table.

``status`` moves uploaded -> analyzing -> done|failed. Every transition is one
conditional UPDATE, so replicas sharing the table never analyze a run twice,
and none touches a run pending deletion. While a run is ``analyzing`` its
``updated_at`` is the claim: only the holder of that exact timestamp can finish
or release it, and a claim older than the lease belongs to a dead process.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, List, Protocol, Tuple

from src.expression_context.sample_runs.store import SAMPLE_RUNS_TABLE, InMemorySampleRunStore
from src.expression_context.store import _naive_utc


class AnalysisStore(Protocol):
    async def claim(self, run_id: str, at: datetime) -> bool:
        """uploaded -> analyzing, claimed at ``at``."""

    async def holds(self, run_id: str, claimed_at: datetime) -> bool:
        """The claim still stands and the run is not pending deletion."""

    async def finish(self, run_id: str, claimed_at: datetime, status: str, at: datetime) -> bool:
        """The claimed run becomes ``status`` (done, failed, or uploaded to release it)."""

    async def requeue(self, run_id: str, at: datetime) -> bool:
        """uploaded|done|failed -> uploaded; False while it is being analyzed."""

    async def fail_stale(self, claimed_before: datetime, at: datetime) -> int:
        """Claims of dead processes -> failed; how many."""

    async def list_waiting(self, limit: int) -> List[str]:
        """Runs still ``uploaded``, oldest first."""


class InMemoryAnalysisStore:
    def __init__(self, runs: InMemorySampleRunStore) -> None:
        self._runs = runs.runs

    def _set(self, run_id: str, allowed, status: str, at: datetime) -> bool:
        record = self._runs.get(run_id)
        if record is None or record.pending_deletion or not allowed(record):
            return False
        record.status, record.updated_at = status, at
        return True

    async def claim(self, run_id, at):
        return self._set(run_id, lambda r: r.status == "uploaded", "analyzing", at)

    async def holds(self, run_id, claimed_at):
        record = self._runs.get(run_id)
        return (record is not None and not record.pending_deletion
                and record.status == "analyzing" and record.updated_at == claimed_at)

    async def finish(self, run_id, claimed_at, status, at):
        return self._set(
            run_id, lambda r: r.status == "analyzing" and r.updated_at == claimed_at, status, at
        )

    async def requeue(self, run_id, at):
        return self._set(run_id, lambda r: r.status != "analyzing", "uploaded", at)

    async def fail_stale(self, claimed_before, at):
        return sum(
            self._set(run_id, lambda r: r.status == "analyzing" and r.updated_at < claimed_before,
                      "failed", at)
            for run_id in list(self._runs)
        )

    async def list_waiting(self, limit):
        waiting = sorted((r.created_at, r.run_id) for r in self._runs.values()
                         if r.status == "uploaded" and not r.pending_deletion)
        return [run_id for _, run_id in waiting[:limit]]


_ACTIVE = "deletion_requested_at IS NULL"


class MySQLAnalysisStore:
    """Uses the module's pool; never closes it."""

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

    async def claim(self, run_id, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = 'analyzing', updated_at = %s "
            f"WHERE id = %s AND status = 'uploaded' AND {_ACTIVE}",
            (_naive_utc(at), run_id),
        ) > 0

    async def holds(self, run_id, claimed_at):
        return bool(await self._fetch(
            f"SELECT 1 FROM {SAMPLE_RUNS_TABLE} "
            f"WHERE id = %s AND status = 'analyzing' AND updated_at = %s AND {_ACTIVE}",
            (run_id, _naive_utc(claimed_at)),
        ))

    async def finish(self, run_id, claimed_at, status, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = %s, updated_at = %s "
            f"WHERE id = %s AND status = 'analyzing' AND updated_at = %s AND {_ACTIVE}",
            (status, _naive_utc(at), run_id, _naive_utc(claimed_at)),
        ) > 0

    async def requeue(self, run_id, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = 'uploaded', updated_at = %s "
            f"WHERE id = %s AND status <> 'analyzing' AND {_ACTIVE}",
            (_naive_utc(at), run_id),
        ) > 0

    async def fail_stale(self, claimed_before, at):
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = 'failed', updated_at = %s "
            f"WHERE status = 'analyzing' AND updated_at < %s AND {_ACTIVE}",
            (_naive_utc(at), _naive_utc(claimed_before)),
        )

    async def list_waiting(self, limit):
        rows = await self._fetch(
            f"SELECT id FROM {SAMPLE_RUNS_TABLE} WHERE status = 'uploaded' AND {_ACTIVE} "
            "ORDER BY created_at, id LIMIT %s",
            (int(limit),),
        )
        return [row[0] for row in rows]
