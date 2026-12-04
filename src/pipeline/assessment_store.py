"""MySQL storage for imported gene assessments (docs/gene-assessment-format.md).

Two tables, created with CREATE TABLE IF NOT EXISTS like run_store.py:

- ``gene_assessments``: one row per record, ``record_json`` authoritative.
- ``assessment_imports``: one row per export (``export_id``), with its SHA-256,
  status (running / done / failed) and the error of a failed load.

These tables are created only by the importer / sync job, or when assessment
mode reads from MySQL; the API never creates them on startup, so with
assessment mode off nothing changes.

Loading an export (``load_export``)
-----------------------------------
1. Same export_id + sha256 already ``done`` -> no-op (``already_loaded``).
   Same export_id with a DIFFERENT sha256 -> refused: exports are never
   overwritten, so this is a different file under a reused name.
2. The new rows go into ``gene_assessments_staging`` (created LIKE the live
   table). Rows of OTHER producers are copied into staging first: the table is
   shared by producers and an export replaces only its own producer's rows.
3. ``RENAME TABLE live TO old, staging TO live`` swaps both names in one atomic
   statement, so a reader sees the complete previous set or the complete new
   set, never a partial export. ``old`` is then dropped.
4. Any failure drops staging, leaves the live table untouched and records the
   error in ``assessment_imports``.

Loads are serialised with a MySQL named lock (GET_LOCK) so two loaders never
interleave. Rows another producer writes into the live table during a load
(between the copy and the swap) would be lost; today the importer is the only
writer, and any future producer must load through this class.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

import aiomysql

from src.config import settings
from src.models.gene_assessment import GeneAssessment

logger = logging.getLogger(__name__)

STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
_INSERT_BATCH = 500
_LOCK_TIMEOUT_SECONDS = 10
_ERROR_MAX = 4000

_CREATE_GENE_ASSESSMENTS_SQL = """
CREATE TABLE IF NOT EXISTS {table} (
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
    INDEX idx_gene_assessments_producer (producer)
)
"""

_CREATE_ASSESSMENT_IMPORTS_SQL = """
CREATE TABLE IF NOT EXISTS {table} (
    export_id VARCHAR(128) NOT NULL PRIMARY KEY,
    file_name VARCHAR(255) NOT NULL,
    sha256 CHAR(64) NOT NULL,
    n_records INT NULL,
    status VARCHAR(16) NOT NULL,
    started_at DATETIME NOT NULL,
    finished_at DATETIME NULL,
    error TEXT NULL
)
"""


class AssessmentImportConflict(RuntimeError):
    """An export_id that is already loaded arrived with different contents."""


@dataclass(frozen=True)
class ImportRecord:
    export_id: str
    file_name: str
    sha256: str
    n_records: Optional[int]
    status: str
    started_at: datetime
    finished_at: Optional[datetime]
    error: Optional[str]


@dataclass(frozen=True)
class LoadResult:
    export_id: str
    status: str  # "loaded" | "already_loaded"
    n_records: int

    def as_dict(self) -> Dict[str, Any]:
        return {"export_id": self.export_id, "status": self.status, "n_records": self.n_records}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def connection_kwargs() -> Dict[str, Any]:
    from src.pipeline.run_store import _mysql_connection_kwargs

    return _mysql_connection_kwargs()


def _row(record: GeneAssessment, export_id: str, created_at: datetime) -> Tuple[Any, ...]:
    return (
        record.assessment_id,
        record.gene.symbol,
        record.gene.hgnc_id,
        record.provenance.producer,
        export_id,
        record.decisions.bucket.value,
        record.model_dump_json(),
        created_at,
    )


class AssessmentStore:
    """gene_assessments / assessment_imports access. Callers never issue raw SQL."""

    def __init__(self, pool: aiomysql.Pool, table_prefix: Optional[str] = None):
        self._pool = pool
        prefix = settings.assessment_db_table_prefix if table_prefix is None else table_prefix
        if prefix and not prefix.replace("_", "").isalnum():
            raise ValueError(f"table prefix must be alphanumeric/underscore: {prefix!r}")
        self.table = f"{prefix}gene_assessments"
        self.staging_table = f"{prefix}gene_assessments_staging"
        self.old_table = f"{prefix}gene_assessments_old"
        self.imports_table = f"{prefix}assessment_imports"
        self._lock_name = f"acgc:{self.table}:load"

    @classmethod
    async def create(cls, table_prefix: Optional[str] = None) -> "AssessmentStore":
        pool = await aiomysql.create_pool(
            **connection_kwargs(), autocommit=True, minsize=1, maxsize=2
        )
        return cls(pool, table_prefix)

    async def close(self) -> None:
        self._pool.close()
        await self._pool.wait_closed()

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(_CREATE_GENE_ASSESSMENTS_SQL.format(table=self.table))
                await cursor.execute(
                    _CREATE_ASSESSMENT_IMPORTS_SQL.format(table=self.imports_table)
                )

    # --- assessment_imports ---------------------------------------------------

    async def get_import(self, export_id: str) -> Optional[ImportRecord]:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT export_id, file_name, sha256, n_records, status, started_at, "
                    f"finished_at, error FROM {self.imports_table} WHERE export_id = %s",
                    (export_id,),
                )
                row = await cursor.fetchone()
        return ImportRecord(*row) if row else None

    async def list_imports(self) -> List[ImportRecord]:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT export_id, file_name, sha256, n_records, status, started_at, "
                    f"finished_at, error FROM {self.imports_table} ORDER BY export_id"
                )
                rows = await cursor.fetchall()
        return [ImportRecord(*row) for row in rows]

    async def done_export_ids(self) -> Dict[str, str]:
        """export_id -> sha256 of every successfully loaded export."""
        return {r.export_id: r.sha256 for r in await self.list_imports() if r.status == STATUS_DONE}

    async def _mark(self, cursor, export_id: str, **values: Any) -> None:
        sets = ", ".join(f"{key} = %s" for key in values)
        await cursor.execute(
            f"UPDATE {self.imports_table} SET {sets} WHERE export_id = %s",
            (*values.values(), export_id),
        )

    async def record_failure(self, export_id: str, file_name: str, error: str) -> None:
        """Record a failure that happened before load_export started (e.g. the download).

        Never touches an export that is already ``done``.
        """
        now = _now()
        message = error[:_ERROR_MAX]
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT status FROM {self.imports_table} WHERE export_id = %s", (export_id,)
                )
                row = await cursor.fetchone()
                if row is None:
                    await cursor.execute(
                        f"INSERT INTO {self.imports_table} (export_id, file_name, sha256, "
                        f"n_records, status, started_at, finished_at, error) "
                        f"VALUES (%s, %s, %s, NULL, %s, %s, %s, %s)",
                        (export_id, file_name[:255], "", STATUS_FAILED, now, now, message),
                    )
                elif row[0] != STATUS_DONE:
                    await self._mark(
                        cursor, export_id, status=STATUS_FAILED, finished_at=now, error=message
                    )

    # --- load -------------------------------------------------------------------

    async def load_export(
        self,
        export: Any,
        records: Iterable[GeneAssessment],
        *,
        producer: str = "oncotagger",
    ) -> LoadResult:
        """Replace ``producer``'s rows with ``records`` in one atomic swap.

        ``export`` needs ``export_id``, ``file_name`` and ``sha256`` (an
        oncotagger_import.ExportInfo). ``records`` is consumed lazily, so a
        no-op re-run never converts anything.
        """
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT GET_LOCK(%s, %s)", (self._lock_name, _LOCK_TIMEOUT_SECONDS)
                )
                (locked,) = await cursor.fetchone()
                if locked != 1:
                    raise RuntimeError(f"another load holds {self._lock_name}; try again later")
                try:
                    return await self._load_locked(cursor, export, records, producer)
                finally:
                    await cursor.execute("SELECT RELEASE_LOCK(%s)", (self._lock_name,))
                    await cursor.fetchone()

    async def _load_locked(self, cursor, export, records, producer: str) -> LoadResult:
        await cursor.execute(_CREATE_GENE_ASSESSMENTS_SQL.format(table=self.table))
        await cursor.execute(_CREATE_ASSESSMENT_IMPORTS_SQL.format(table=self.imports_table))
        await cursor.execute(
            f"SELECT sha256, status FROM {self.imports_table} WHERE export_id = %s",
            (export.export_id,),
        )
        existing = await cursor.fetchone()
        if existing is not None and existing[1] == STATUS_DONE:
            if existing[0] == export.sha256:
                logger.info(
                    "Export %s already loaded (sha256 matches); nothing to do", export.export_id
                )
                return LoadResult(export.export_id, "already_loaded", 0)
            raise AssessmentImportConflict(
                f"{export.export_id} is already loaded with sha256 {existing[0]}, but this file's "
                f"sha256 is {export.sha256}; exports are never overwritten, so refusing"
            )
        started = _now()
        if existing is None:
            await cursor.execute(
                f"INSERT INTO {self.imports_table} (export_id, file_name, sha256, n_records, "
                f"status, started_at, finished_at, error) "
                f"VALUES (%s, %s, %s, NULL, %s, %s, NULL, NULL)",
                (export.export_id, export.file_name[:255], export.sha256, STATUS_RUNNING, started),
            )
        else:  # an earlier failed or interrupted attempt: retry it
            await self._mark(
                cursor,
                export.export_id,
                file_name=export.file_name[:255],
                sha256=export.sha256,
                n_records=None,
                status=STATUS_RUNNING,
                started_at=started,
                finished_at=None,
                error=None,
            )
        try:
            count = await self._stage_and_swap(cursor, export.export_id, records, producer)
        except BaseException as exc:
            await self._drop_staging(cursor)
            message = f"{type(exc).__name__}: {exc}"[:_ERROR_MAX]
            try:
                await self._mark(
                    cursor,
                    export.export_id,
                    status=STATUS_FAILED,
                    finished_at=_now(),
                    error=message,
                )
            except Exception:  # pragma: no cover - the original error matters more
                logger.exception("Could not record the failed load of %s", export.export_id)
            raise
        await self._mark(
            cursor, export.export_id, status=STATUS_DONE, finished_at=_now(), n_records=count
        )
        logger.info("Loaded %d %s assessment(s) from %s", count, producer, export.export_id)
        return LoadResult(export.export_id, "loaded", count)

    async def _drop_staging(self, cursor) -> None:
        try:
            await cursor.execute(f"DROP TABLE IF EXISTS {self.staging_table}")
        except Exception:  # pragma: no cover
            logger.exception("Could not drop %s", self.staging_table)

    async def _stage_and_swap(self, cursor, export_id: str, records, producer: str) -> int:
        await cursor.execute(f"DROP TABLE IF EXISTS {self.staging_table}")
        await cursor.execute(f"DROP TABLE IF EXISTS {self.old_table}")
        await cursor.execute(f"CREATE TABLE {self.staging_table} LIKE {self.table}")
        # Keep every other producer's rows: an export replaces only its own.
        await cursor.execute(
            f"INSERT INTO {self.staging_table} SELECT * FROM {self.table} WHERE producer <> %s",
            (producer,),
        )
        insert = (
            f"INSERT INTO {self.staging_table} (assessment_id, gene, hgnc_id, producer, export_id, "
            f"final_class, record_json, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
        )
        created_at = _now()
        batch: List[Tuple[Any, ...]] = []
        count = 0
        for record in records:
            if record.provenance.producer != producer:
                raise ValueError(
                    f"{record.assessment_id}: producer {record.provenance.producer!r} is not {producer!r}"
                )
            batch.append(_row(record, export_id, created_at))
            count += 1
            if len(batch) >= _INSERT_BATCH:
                await cursor.executemany(insert, batch)
                batch = []
        if batch:
            await cursor.executemany(insert, batch)
        if count == 0:
            raise ValueError(f"{export_id}: the export produced no records; refusing to swap")
        # One statement: readers see the old or the new table, never neither or a mix.
        await cursor.execute(
            f"RENAME TABLE {self.table} TO {self.old_table}, {self.staging_table} TO {self.table}"
        )
        await cursor.execute(f"DROP TABLE IF EXISTS {self.old_table}")
        return count

    # --- read -------------------------------------------------------------------

    async def snapshot_signature(self, producer: str) -> Tuple[Any, ...]:
        """Cheap value that changes whenever ``producer``'s rows are replaced."""
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT COUNT(*), MAX(export_id), MAX(created_at) FROM {self.table} "
                    "WHERE producer = %s",
                    (producer,),
                )
                return tuple(await cursor.fetchone())

    async def fetch_records(self, producer: str) -> List[GeneAssessment]:
        """Every stored record of ``producer``, validated."""
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT record_json FROM {self.table} WHERE producer = %s ORDER BY assessment_id",
                    (producer,),
                )
                rows = await cursor.fetchall()
        records = []
        for (value,) in rows:
            data = json.loads(value) if isinstance(value, (str, bytes)) else value
            records.append(GeneAssessment.model_validate(data))
        return records
