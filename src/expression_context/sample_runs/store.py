"""Module-owned table ``expression_context_sample_runs`` (one row per upload).

Created only when the samples feature is enabled; no foreign keys to, and no
columns on, any other table. Uses the expression-context module's own pool.

``status`` is the analysis status only (``uploaded|analyzing|done|failed``).
Pending deletion is the separate ``deletion_requested_at`` marker: such runs
are left out of ``list`` and are paged through by ``list_pending_deletion``
until their files are confirmed gone and the row is deleted.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol, Tuple

from src.expression_context.sample_runs.models import SampleRunRecord
from src.expression_context.store import _naive_utc, _utc

SAMPLE_RUNS_TABLE = "expression_context_sample_runs"

# Column sizes the service checks before writing any file.
COLUMN_LIMITS = {
    "sample_id": 128,
    "cancer_type_raw": 255,
    "cancer_type_resolved": 32,
    "assay": 128,
    "notes": 2000,
    "gene_id_type": 16,
    "value_column": 255,
    "original_filename": 255,
    "original_path": 512,
    "normalized_path": 512,
}

CREATE_SAMPLE_RUNS_SQL = f"""
CREATE TABLE IF NOT EXISTS {SAMPLE_RUNS_TABLE} (
    id CHAR(32) NOT NULL PRIMARY KEY,
    owner VARCHAR(255) NULL,
    sample_id VARCHAR(128) NOT NULL,
    cancer_type_raw VARCHAR(255) NOT NULL,
    cancer_type_resolved VARCHAR(32) NOT NULL,
    assay VARCHAR(128) NULL,
    notes VARCHAR(2000) NULL,
    gene_id_type VARCHAR(16) NOT NULL,
    value_column VARCHAR(255) NOT NULL,
    n_genes INT NOT NULL,
    n_unmapped INT NOT NULL,
    warnings_json JSON NOT NULL,
    report_json JSON NOT NULL,
    status VARCHAR(16) NOT NULL,
    original_filename VARCHAR(255) NOT NULL,
    original_path VARCHAR(512) NOT NULL,
    normalized_path VARCHAR(512) NOT NULL,
    sha256 CHAR(64) NOT NULL,
    normalized_sha256 CHAR(64) NOT NULL,
    size_bytes BIGINT NOT NULL,
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    deletion_requested_at DATETIME(6) NULL,
    analysis_attempt CHAR(32) NULL,
    analysis_lease_at DATETIME(6) NULL,
    analysis_result CHAR(32) NULL,
    INDEX idx_expression_context_sample_runs_owner (owner, created_at),
    INDEX idx_expression_context_sample_runs_created (created_at, id),
    INDEX idx_expression_context_sample_runs_deletion (deletion_requested_at, created_at, id)
)
"""

# (existence check, DDL, MySQL errno meaning "already exists").
SCHEMA_UPGRADES: Tuple[Tuple[str, str, int], ...] = (
    (f"SHOW COLUMNS FROM {SAMPLE_RUNS_TABLE} LIKE 'deletion_requested_at'",
     f"ALTER TABLE {SAMPLE_RUNS_TABLE} ADD COLUMN deletion_requested_at DATETIME(6) NULL",
     1060),
    (f"SHOW INDEX FROM {SAMPLE_RUNS_TABLE} WHERE Key_name = 'idx_expression_context_sample_runs_created'",
     f"ALTER TABLE {SAMPLE_RUNS_TABLE} ADD INDEX idx_expression_context_sample_runs_created "
     "(created_at, id)",
     1061),
    (f"SHOW INDEX FROM {SAMPLE_RUNS_TABLE} WHERE Key_name = 'idx_expression_context_sample_runs_deletion'",
     f"ALTER TABLE {SAMPLE_RUNS_TABLE} ADD INDEX idx_expression_context_sample_runs_deletion "
     "(deletion_requested_at, created_at, id)",
     1061),
    # Owned by sample_analysis/store.py; this store neither reads nor writes them.
    *((f"SHOW COLUMNS FROM {SAMPLE_RUNS_TABLE} LIKE '{column}'",
       f"ALTER TABLE {SAMPLE_RUNS_TABLE} ADD COLUMN {column} {kind} NULL",
       1060)
      for column, kind in (("analysis_attempt", "CHAR(32)"), ("analysis_lease_at", "DATETIME(6)"),
                           ("analysis_result", "CHAR(32)"))),
)

# Before the marker existed, pending deletion was a 'deleting' status. Its
# prior analysis state is unknown; such runs are hidden and about to go, so
# 'uploaded' is only a placeholder that keeps status within the four states.
BACKFILL_LEGACY_DELETING_SQL = (
    f"UPDATE {SAMPLE_RUNS_TABLE} "
    "SET deletion_requested_at = COALESCE(deletion_requested_at, updated_at), status = 'uploaded' "
    "WHERE status = 'deleting'"
)


def _mysql_errno(exc: Exception) -> Any:
    errno = getattr(exc, "errno", None)
    if errno is None and getattr(exc, "args", None):
        errno = exc.args[0]
    return errno


_COLUMNS = (
    "id, owner, sample_id, cancer_type_raw, cancer_type_resolved, assay, notes, gene_id_type, "
    "value_column, n_genes, n_unmapped, warnings_json, report_json, status, original_filename, "
    "original_path, normalized_path, sha256, normalized_sha256, size_bytes, created_at, updated_at, "
    "deletion_requested_at"
)

# Keyset position for paging: (created_at, id).
PageKey = Tuple[datetime, str]


class SampleRunStore(Protocol):
    async def ensure_schema(self) -> None: ...

    async def insert(self, record: SampleRunRecord) -> None: ...

    async def get(self, run_id: str) -> Optional[SampleRunRecord]:
        """The run, including one pending deletion."""

    async def list(self, owner: Optional[str], limit: int = 50) -> List[SampleRunRecord]:
        """Newest first; runs pending deletion are left out."""

    async def delete(self, run_id: str) -> bool: ...

    async def set_status(self, run_id: str, status: str, at: datetime) -> bool: ...

    async def mark_deletion(self, run_id: str, at: datetime) -> bool:
        """Set ``deletion_requested_at`` unless already set; False if no row."""

    async def list_pending_deletion(
        self, limit: int = 500, after: Optional[PageKey] = None
    ) -> List[PageKey]: ...

    async def list_created_before(
        self, cutoff: datetime, limit: int = 500, after: Optional[PageKey] = None
    ) -> List[PageKey]:
        """Runs not pending deletion created before ``cutoff``, oldest first."""


def _sort_key(record: SampleRunRecord) -> PageKey:
    return (record.created_at, record.run_id)


class InMemorySampleRunStore:
    def __init__(self) -> None:
        self.runs: Dict[str, SampleRunRecord] = {}

    async def ensure_schema(self) -> None:
        return None

    async def insert(self, record: SampleRunRecord) -> None:
        if record.run_id in self.runs:
            raise ValueError(f"duplicate run id {record.run_id}")
        self.runs[record.run_id] = replace(record)

    async def get(self, run_id: str) -> Optional[SampleRunRecord]:
        record = self.runs.get(run_id)
        return replace(record) if record else None

    async def list(self, owner: Optional[str], limit: int = 50) -> List[SampleRunRecord]:
        runs = [
            r for r in self.runs.values()
            if (owner is None or r.owner == owner) and not r.pending_deletion
        ]
        runs.sort(key=_sort_key, reverse=True)
        return [replace(r) for r in runs[: max(1, int(limit))]]

    async def delete(self, run_id: str) -> bool:
        return self.runs.pop(run_id, None) is not None

    async def set_status(self, run_id: str, status: str, at: datetime) -> bool:
        record = self.runs.get(run_id)
        if record is None:
            return False
        record.status, record.updated_at = status, at
        return True

    async def mark_deletion(self, run_id: str, at: datetime) -> bool:
        record = self.runs.get(run_id)
        if record is None:
            return False
        if record.deletion_requested_at is None:
            record.deletion_requested_at = at
        return True

    def _page(self, records, limit: int, after: Optional[PageKey]) -> List[PageKey]:
        keys = sorted(_sort_key(r) for r in records)
        if after is not None:
            keys = [k for k in keys if k > after]
        return keys[: max(1, int(limit))]

    async def list_pending_deletion(self, limit=500, after=None):
        return self._page((r for r in self.runs.values() if r.pending_deletion), limit, after)

    async def list_created_before(self, cutoff, limit=500, after=None):
        return self._page(
            (r for r in self.runs.values() if r.created_at < cutoff and not r.pending_deletion),
            limit, after,
        )


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, (str, bytes)) else value


class MySQLSampleRunStore:
    """Uses the module's pool; never closes it (the main store owns it)."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def ensure_schema(self) -> None:
        """Create the table, then upgrade one created by an earlier version of
        this module (idempotent; the same pattern as the module's main store):
        add ``deletion_requested_at`` and the paging indexes if missing, and
        turn legacy ``status = 'deleting'`` rows into pending deletions."""
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(CREATE_SAMPLE_RUNS_SQL)
                for check, ddl, duplicate in SCHEMA_UPGRADES:
                    await cursor.execute(check)
                    if await cursor.fetchone():
                        continue
                    try:
                        await cursor.execute(ddl)
                    except Exception as exc:
                        # Swallow ONLY "already there" (a concurrent upgrade).
                        if _mysql_errno(exc) != duplicate:
                            raise
                await cursor.execute(BACKFILL_LEGACY_DELETING_SQL)

    @staticmethod
    def _row(row: Tuple[Any, ...]) -> SampleRunRecord:
        (run_id, owner, sample_id, raw, resolved, assay, notes, id_type, value_column, n_genes,
         n_unmapped, warnings, report, status, filename, original, normalized, sha, norm_sha,
         size, created, updated, deletion) = row
        return SampleRunRecord(
            run_id=run_id, owner=owner, sample_id=sample_id, cancer_type_raw=raw,
            cancer_type_resolved=resolved, assay=assay, notes=notes, gene_id_type=id_type,
            value_column=value_column, n_genes=int(n_genes), n_unmapped=int(n_unmapped),
            warnings=list(_json(warnings) or []), report=dict(_json(report) or {}),
            status=status, original_filename=filename, original_path=original,
            normalized_path=normalized, sha256=sha, normalized_sha256=norm_sha,
            size_bytes=int(size), created_at=_utc(created), updated_at=_utc(updated),
            deletion_requested_at=_utc(deletion) if deletion is not None else None,
        )

    async def _fetch(self, sql: str, params: Tuple[Any, ...]) -> List[Tuple[Any, ...]]:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(sql, params)
                return list(await cursor.fetchall())

    async def _execute(self, sql: str, params: Tuple[Any, ...]) -> int:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(sql, params)
                return cursor.rowcount

    async def insert(self, record: SampleRunRecord) -> None:
        placeholders = ", ".join(["%s"] * 23)
        await self._execute(
            f"INSERT INTO {SAMPLE_RUNS_TABLE} ({_COLUMNS}) VALUES ({placeholders})",
            (
                record.run_id, record.owner, record.sample_id, record.cancer_type_raw,
                record.cancer_type_resolved, record.assay, record.notes,
                record.gene_id_type, record.value_column, record.n_genes,
                record.n_unmapped, json.dumps(record.warnings), json.dumps(record.report),
                record.status, record.original_filename, record.original_path,
                record.normalized_path, record.sha256, record.normalized_sha256,
                record.size_bytes, _naive_utc(record.created_at),
                _naive_utc(record.updated_at),
                _naive_utc(record.deletion_requested_at)
                if record.deletion_requested_at is not None else None,
            ),
        )

    async def get(self, run_id: str) -> Optional[SampleRunRecord]:
        rows = await self._fetch(
            f"SELECT {_COLUMNS} FROM {SAMPLE_RUNS_TABLE} WHERE id = %s", (run_id,)
        )
        return self._row(rows[0]) if rows else None

    async def list(self, owner: Optional[str], limit: int = 50) -> List[SampleRunRecord]:
        where = "WHERE deletion_requested_at IS NULL "
        params: List[Any] = []
        if owner is not None:
            where += "AND owner = %s "
            params.append(owner)
        params.append(max(1, int(limit)))
        rows = await self._fetch(
            f"SELECT {_COLUMNS} FROM {SAMPLE_RUNS_TABLE} {where}"
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            tuple(params),
        )
        return [self._row(row) for row in rows]

    async def delete(self, run_id: str) -> bool:
        return await self._execute(f"DELETE FROM {SAMPLE_RUNS_TABLE} WHERE id = %s", (run_id,)) > 0

    async def set_status(self, run_id: str, status: str, at: datetime) -> bool:
        return await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET status = %s, updated_at = %s WHERE id = %s",
            (status, _naive_utc(at), run_id),
        ) > 0

    async def mark_deletion(self, run_id: str, at: datetime) -> bool:
        await self._execute(
            f"UPDATE {SAMPLE_RUNS_TABLE} SET deletion_requested_at = %s "
            "WHERE id = %s AND deletion_requested_at IS NULL",
            (_naive_utc(at), run_id),
        )
        return bool(await self._fetch(f"SELECT 1 FROM {SAMPLE_RUNS_TABLE} WHERE id = %s", (run_id,)))

    async def _page(self, where: str, params: Tuple[Any, ...], limit: int,
                    after: Optional[PageKey]) -> List[PageKey]:
        if after is not None:
            where += " AND (created_at > %s OR (created_at = %s AND id > %s))"
            params += (_naive_utc(after[0]), _naive_utc(after[0]), after[1])
        rows = await self._fetch(
            f"SELECT created_at, id FROM {SAMPLE_RUNS_TABLE} WHERE {where} "
            "ORDER BY created_at, id LIMIT %s",
            params + (max(1, int(limit)),),
        )
        return [(_utc(created), run_id) for created, run_id in rows]

    async def list_pending_deletion(self, limit=500, after=None):
        return await self._page("deletion_requested_at IS NOT NULL", (), limit, after)

    async def list_created_before(self, cutoff, limit=500, after=None):
        return await self._page(
            "created_at < %s AND deletion_requested_at IS NULL", (_naive_utc(cutoff),), limit, after
        )
