"""Module-owned table ``expression_context_sample_runs`` (one row per upload).

Created only when the samples feature is enabled; no foreign keys to, and no
columns on, any other table. Uses the expression-context module's own pool.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol, Tuple

from src.expression_context.sample_runs.models import SampleRunRecord
from src.expression_context.store import _naive_utc, _utc

SAMPLE_RUNS_TABLE = "expression_context_sample_runs"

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
    INDEX idx_expression_context_sample_runs_owner (owner, created_at),
    INDEX idx_expression_context_sample_runs_created (created_at),
    INDEX idx_expression_context_sample_runs_status (status, created_at)
)
"""

_COLUMNS = (
    "id, owner, sample_id, cancer_type_raw, cancer_type_resolved, assay, notes, gene_id_type, "
    "value_column, n_genes, n_unmapped, warnings_json, report_json, status, original_filename, "
    "original_path, normalized_path, sha256, normalized_sha256, size_bytes, created_at, updated_at"
)


class SampleRunStore(Protocol):
    async def ensure_schema(self) -> None: ...

    async def insert(self, record: SampleRunRecord) -> None: ...

    async def get(self, run_id: str) -> Optional[SampleRunRecord]: ...

    async def list(self, owner: Optional[str], limit: int = 50) -> List[SampleRunRecord]: ...

    async def delete(self, run_id: str) -> bool: ...

    async def set_status(self, run_id: str, status: str, at: datetime) -> bool: ...

    async def list_created_before(self, cutoff: datetime, limit: int = 500) -> List[str]: ...

    async def list_with_status(self, status: str, limit: int = 500) -> List[str]: ...


def _sort_key(record: SampleRunRecord) -> Tuple[datetime, str]:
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
        runs = [r for r in self.runs.values() if owner is None or r.owner == owner]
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

    async def list_created_before(self, cutoff: datetime, limit: int = 500) -> List[str]:
        old = sorted((r for r in self.runs.values() if r.created_at < cutoff), key=_sort_key)
        return [r.run_id for r in old[:limit]]

    async def list_with_status(self, status: str, limit: int = 500) -> List[str]:
        hits = sorted((r for r in self.runs.values() if r.status == status), key=_sort_key)
        return [r.run_id for r in hits[:limit]]


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, (str, bytes)) else value


class MySQLSampleRunStore:
    """Uses the module's pool; never closes it (the main store owns it)."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(CREATE_SAMPLE_RUNS_SQL)

    @staticmethod
    def _row(row: Tuple[Any, ...]) -> SampleRunRecord:
        (run_id, owner, sample_id, raw, resolved, assay, notes, id_type, value_column, n_genes,
         n_unmapped, warnings, report, status, filename, original, normalized, sha, norm_sha,
         size, created, updated) = row
        return SampleRunRecord(
            run_id=run_id, owner=owner, sample_id=sample_id, cancer_type_raw=raw,
            cancer_type_resolved=resolved, assay=assay, notes=notes, gene_id_type=id_type,
            value_column=value_column, n_genes=int(n_genes), n_unmapped=int(n_unmapped),
            warnings=list(_json(warnings) or []), report=dict(_json(report) or {}),
            status=status, original_filename=filename, original_path=original,
            normalized_path=normalized, sha256=sha, normalized_sha256=norm_sha,
            size_bytes=int(size), created_at=_utc(created), updated_at=_utc(updated),
        )

    async def insert(self, record: SampleRunRecord) -> None:
        placeholders = ", ".join(["%s"] * 22)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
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
                    ),
                )

    async def get(self, run_id: str) -> Optional[SampleRunRecord]:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT {_COLUMNS} FROM {SAMPLE_RUNS_TABLE} WHERE id = %s", (run_id,)
                )
                row = await cursor.fetchone()
        return self._row(row) if row else None

    async def list(self, owner: Optional[str], limit: int = 50) -> List[SampleRunRecord]:
        where = "WHERE owner = %s " if owner is not None else ""
        params: List[Any] = [owner] if owner is not None else []
        params.append(max(1, int(limit)))
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT {_COLUMNS} FROM {SAMPLE_RUNS_TABLE} {where}"
                    "ORDER BY created_at DESC, id DESC LIMIT %s",
                    tuple(params),
                )
                rows = await cursor.fetchall()
        return [self._row(row) for row in rows]

    async def delete(self, run_id: str) -> bool:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(f"DELETE FROM {SAMPLE_RUNS_TABLE} WHERE id = %s", (run_id,))
                return cursor.rowcount > 0

    async def set_status(self, run_id: str, status: str, at: datetime) -> bool:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"UPDATE {SAMPLE_RUNS_TABLE} SET status = %s, updated_at = %s WHERE id = %s",
                    (status, _naive_utc(at), run_id),
                )
                return cursor.rowcount > 0

    async def list_created_before(self, cutoff: datetime, limit: int = 500) -> List[str]:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT id FROM {SAMPLE_RUNS_TABLE} WHERE created_at < %s "
                    "ORDER BY created_at, id LIMIT %s",
                    (_naive_utc(cutoff), int(limit)),
                )
                rows = await cursor.fetchall()
        return [row[0] for row in rows]

    async def list_with_status(self, status: str, limit: int = 500) -> List[str]:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT id FROM {SAMPLE_RUNS_TABLE} WHERE status = %s "
                    "ORDER BY created_at, id LIMIT %s",
                    (status, int(limit)),
                )
                rows = await cursor.fetchall()
        return [row[0] for row in rows]
