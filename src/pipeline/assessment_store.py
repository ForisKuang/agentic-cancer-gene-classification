"""MySQL storage for imported gene assessments (docs/gene-assessment-format.md).

Two tables, created with CREATE TABLE IF NOT EXISTS like run_store.py:

- ``gene_assessments``: one row per record. ``record_json`` stores the assessment;
  ``final_class`` is the producer's exact final class (for OncoTagger the
  triage.tsv headline, e.g. ``Ib``); ``export_id`` says which export a row
  came from and is the durable PUBLICATION MARKER (see below).
- ``assessment_imports``: the ledger, one row per export (``export_id``), with
  its SHA-256, status and the error of a failed load. Statuses: ``running``,
  ``done``, ``failed``, ``superseded`` (refused because a newer export is live).

Scores
------
``gene_assessments`` also has three nullable DOUBLE columns, ``stream1_score``,
``stream2_score`` and ``central_score``, with ``INDEX (export_id,
central_score)``. They come from OncoTagger's ``triage/scores/scores.tsv`` and
are database columns ONLY: they are not part of the gene-assessment/1 record
(``record_json``) or the JSONL (file mode reads central_score from an optional
sidecar, see src/pipeline/oncotagger_policy.py). ``load_export`` takes them as side metadata:
each item may be a ``GeneAssessment`` or a ``(GeneAssessment, scores)`` pair
where ``scores`` has those three attributes (oncotagger_import.GeneScores).
NULL means no scores.tsv, no row for the gene, or a blank/NA value; other
producers' rows are NULL.

The scores are percentile ranks WITHIN ONE EXPORT: never compare them across
exports, and always filter by ``export_id``. Each class sits in its own band
(in the Dec-3 export: I 0.8-1.0, II 0.6-0.8, IIIa/IIIb 0.4-0.6, IIIc 0.2-0.4,
IV 0-0.1), so the class (``final_class``) is the primary filter and a score
only adds information within IIIa/IIIb. The OncoTagger policy reads each
score with its record, class and export ID in one query
(src/pipeline/oncotagger_policy.py).

DOUBLE rather than DECIMAL(6,4): the precision OncoTagger writes is not
confirmed, and DECIMAL(6,4) would silently round (0.87345 -> 0.8735), creating
artificial ties in what is a ranking; DOUBLE keeps the parsed value exactly
and range filters / ORDER BY work the same.

Tables created before these columns existed are upgraded under the load's
named lock (``ensure_schema`` and every load take it, then repair the schema,
so an ALTER never overlaps another process's staging or swap): the missing columns are added in one
``ALTER TABLE ... ADD COLUMN`` (ALGORITHM=INSTANT, falling back to INPLACE,
LOCK=NONE), and the index with ALGORITHM=INPLACE, LOCK=NONE, the pattern
run_store.py uses for ``runs``. The index is verified column by column in
information_schema.STATISTICS and rebuilt if its columns differ. A duplicate
column / key name (an older release upgrading without the lock) is tolerated
and the result re-checked.

These tables are created only by the importer / sync job, or when assessment
mode reads from MySQL; the API never creates them on startup.

Loading an export (``load_export``)
-----------------------------------
Everything below runs on one connection holding a MySQL named lock
(``GET_LOCK``, named after the database and table), so loads never interleave.

1. Reconcile the ledger (:meth:`reconcile`): a ``running`` row left by a load
   that died is resolved from the publication marker. If the live table holds
   rows with that ``export_id`` the swap happened, so the row becomes ``done``;
   otherwise it was never published: ``superseded`` if a NEWER export of the
   same series (same export_id up to its trailing YYYYMMDD) is live, since it
   could no longer be published anyway, else ``failed`` (it will be retried).
   Leftover staging / old tables are dropped.
2. Same export_id + sha256 already ``done`` -> no-op (``already_loaded``).
   Otherwise the ledger row becomes ``running`` in ONE guarded upsert, so a
   concurrent :meth:`record_failure` (which takes no lock) inserting the same
   export_id cannot make the load fail on a duplicate key.
   Same export_id with a DIFFERENT sha256 -> refused (exports are never
   overwritten). An export older than the producer's live export -> refused
   and recorded as ``superseded``, so the live snapshot only moves forward
   (export IDs must sort chronologically; ``oncotagger_outputs_<YYYYMMDD>`` does).
3. Rows go into ``gene_assessments_staging`` (created LIKE the live table),
   after a copy of every OTHER producer's rows: an export replaces only its own
   producer. Inserts are batched: at most 500 rows, and a batch is closed
   before it would pass an 8 MiB target (a target, not a hard ceiling: one
   row larger than that is still inserted, alone in its batch).
4. Publish: ``RENAME TABLE live TO old, staging TO live`` swaps both names in
   one atomic statement, so readers see the complete old or new set. The
   newer-than-live check is repeated right before it, followed by the size guard
   (next section).
5. Mark the ledger ``done``. If that write fails, the rows are already live:
   the export is NEVER marked failed; step 1 of the next load (or
   :meth:`reconcile`) finds the marker and records ``done``.
6. Drop ``old``. Cleanup only: a failure is logged, never recorded as a
   failed export.

A failure before step 4 drops staging, leaves the live table untouched and
records the error. Rows another producer writes into the live table during a
load would be lost; the importer is the only writer today, and any other
producer must load through this class.

Size guard
----------
A truncated or skewed export must not replace a good one unattended. Once an
export is staged, still under the lock, its rows are counted by class group
(:class:`ClassCounts`) and compared with the producer's live rows. If the
total, the strong group (Ia-IIb, whose verdicts are reused directly) or the
middle group (IIIa-IIIb) differs by more than ONCOTAGGER_MAX_CHANGE_FRACTION of
its live count, up or down, the load raises :class:`LargeChangeError`: a
failure before step 4 like any other (ledger ``failed``, retried by the next
sync). With no live rows there is nothing to compare, so a first load passes.

``load_export(accept_large_change=<sha256>)`` skips the comparison for the file
with exactly that SHA-256 and for no other. Nothing is stored, so an acceptance
never extends to a later export, nor to a re-upload under the same name.

The named lock is released explicitly, with RELEASE_LOCK bounded to 5 s. The
connection goes back to the pool only once MySQL confirms the release; on an
error, a timeout or cancellation it is closed instead (MySQL frees a session's
locks when it ends), so a pooled connection never keeps the lock.

Requires MySQL 8.0.19 or later: the ledger upserts use the row alias form
``INSERT ... VALUES (...) AS new ON DUPLICATE KEY UPDATE col = new.col``
(the older ``VALUES(col)`` form is deprecated since 8.0.20). docker-compose
runs ``mysql:8``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

import aiomysql

from src.config import ONCOTAGGER_CLASS_ORDER, settings
from src.models.gene_assessment import GeneAssessment
from src.mysql_tls import create_mysql_pool, verify_pool_tls
from src.pipeline.run_store import (
    _ER_DUP_FIELDNAME,
    _ER_DUP_KEYNAME,
    _INSTANT_UNSUPPORTED_ERRORS,
    _mysql_errno,
)

logger = logging.getLogger(__name__)

STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_SUPERSEDED = "superseded"
_INSERT_BATCH_ROWS = 500
# Batch TARGET, not a ceiling: a batch is closed before it would exceed this,
# so batches stay well under MySQL's default max_allowed_packet (64 MiB), but a
# single row larger than the target is still sent, alone in its batch.
_INSERT_BATCH_BYTES = 8 * 1024 * 1024
_EXPORT_SERIES_RE = re.compile(r"^(?P<series>.*?)(?P<date>[0-9]{8})$")
_LOCK_TIMEOUT_SECONDS = 10
# RELEASE_LOCK gets this long; past it the connection is discarded instead.
_RELEASE_TIMEOUT_SECONDS = 5.0
_ERROR_MAX = 4000
_READ_CHUNK = 50  # keys per IN list, and records per result set
_PREFIX_RE = re.compile(r"[A-Za-z0-9_]{0,32}")
_LOCK_NAME_MAX = 64  # MySQL's limit for GET_LOCK names
_ONCOTAGGER_HEADLINES = ONCOTAGGER_CLASS_ORDER
# The size guard's class groups; every other class counts as "other".
_STRONG_CLASSES = frozenset({"Ia", "Ib", "IIa", "IIb"})
_MIDDLE_CLASSES = frozenset({"IIIa", "IIIb"})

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
    stream1_score DOUBLE NULL,
    stream2_score DOUBLE NULL,
    central_score DOUBLE NULL,
    INDEX idx_gene_assessments_gene (gene),
    INDEX idx_gene_assessments_hgnc_id (hgnc_id),
    INDEX idx_gene_assessments_producer (producer),
    INDEX idx_gene_assessments_export_id (export_id),
    INDEX idx_gene_assessments_export_score (export_id, central_score)
)
"""
# Added after the first release of the table: _ensure_score_columns adds them
# (and the index) to tables created with the older DDL. Same order as above.
SCORE_COLUMNS = ("stream1_score", "stream2_score", "central_score")
_SCORE_COLUMN_TYPE = "DOUBLE NULL"
_SCORE_INDEX = "idx_gene_assessments_export_score"
_SCORE_INDEX_COLUMNS = ("export_id", "central_score")
_GENE_ASSESSMENT_COLUMNS = (
    "assessment_id",
    "gene",
    "hgnc_id",
    "producer",
    "export_id",
    "final_class",
    "record_json",
    "created_at",
    *SCORE_COLUMNS,
)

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


class StaleExportError(RuntimeError):
    """The export is older than the producer's live export, so it is not published."""


class LargeChangeError(RuntimeError):
    """The export's gene counts differ too much from the live ones, so it is not published."""

    def __init__(self, message: str, counts: "CountChange"):
        super().__init__(message)
        self.counts = counts


@dataclass(frozen=True)
class ClassCounts:
    """One producer's rows by class group (see "Size guard" above)."""

    total: int = 0
    strong: int = 0  # Ia-IIb
    middle: int = 0  # IIIa-IIIb
    other: int = 0  # everything else (IIIc, IV)


@dataclass(frozen=True)
class CountChange:
    before: ClassCounts  # the live rows
    after: ClassCounts  # the staged export

    def as_dict(self) -> Dict[str, Dict[str, int]]:
        return asdict(self)

    def too_large(self, max_fraction: float) -> List[str]:
        """The guarded counts that moved by more than ``max_fraction``, described.

        Empty with nothing live. A group that is empty in the live rows
        may not appear at all: any growth from zero exceeds every fraction.
        """
        if not self.before.total:
            return []
        problems = []
        for name in ("total", "strong", "middle"):
            old, new = getattr(self.before, name), getattr(self.after, name)
            # The epsilon keeps a change of exactly the fraction allowed (0.29 * 100 < 29).
            if abs(new - old) > max_fraction * old + 1e-9:
                percent = f" ({(new - old) / old:+.1%})" if old else ""
                problems.append(f"{name} {old} -> {new}{percent}")
        return problems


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
    counts: Optional[CountChange] = None  # None when nothing was staged

    def as_dict(self) -> Dict[str, Any]:
        return {"export_id": self.export_id, "status": self.status, "n_records": self.n_records}


def _newer_in_series(candidate: str, export_id: str) -> bool:
    """Whether ``candidate`` is a later export of the same series as ``export_id``.

    A series is the export_id without its trailing YYYYMMDD
    (``oncotagger_outputs_``); IDs without a trailing date never match.
    """
    a, b = _EXPORT_SERIES_RE.match(candidate), _EXPORT_SERIES_RE.match(export_id)
    return bool(a and b and a["series"] == b["series"] and a["date"] > b["date"])


async def _discard(conn: Any) -> None:
    """End the MySQL session (and every lock it holds); errors only on cancellation."""
    try:
        # COM_QUIT, then close the socket: the server ends the session now.
        await asyncio.wait_for(conn.ensure_closed(), timeout=5)
    except Exception:
        conn.close()  # transport-level close; the server notices the EOF
    except BaseException:  # cancelled: still drop the session, then propagate
        conn.close()
        raise


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def connection_kwargs() -> Dict[str, Any]:
    from src.pipeline.run_store import _mysql_connection_kwargs

    return _mysql_connection_kwargs()


def final_class(record: GeneAssessment) -> str:
    """The producer's exact final class for the ``final_class`` column.

    OncoTagger records carry the triage.tsv headline as the only bucket
    subtype (src/pipeline/oncotagger_import.py); other producers store the
    bucket.
    """
    if record.provenance.producer != "oncotagger":
        return record.decisions.bucket.value
    subtypes = record.decisions.bucket.subtypes
    if len(subtypes) != 1 or subtypes[0] not in _ONCOTAGGER_HEADLINES:
        raise ValueError(
            f"{record.assessment_id}: an OncoTagger record needs exactly one headline subtype, "
            f"got {subtypes}"
        )
    return subtypes[0]


def parse_rows(rows: Iterable[Sequence[Any]]) -> list:
    """(record_json, final_class, export_id, central_score) rows with the record validated.

    CPU-bound (about 0.4 ms a record): call it off the event loop for more than a few rows.
    """
    return [
        (GeneAssessment.model_validate(json.loads(value) if isinstance(value, (str, bytes)) else value),
         *metadata)
        for value, *metadata in rows
    ]


def _split(item: Any) -> Tuple[GeneAssessment, Any]:
    """``GeneAssessment`` or ``(GeneAssessment, scores)`` -> (record, scores or None)."""
    if isinstance(item, tuple):
        record, scores = item
        return record, scores
    return item, None


def _row(
    record: GeneAssessment, export_id: str, created_at: datetime, scores: Any = None
) -> Tuple[Any, ...]:
    # record_json must stay at index 6 (batches(json_index=6)).
    return (
        record.assessment_id,
        record.gene.symbol,
        record.gene.hgnc_id,
        record.provenance.producer,
        export_id,
        final_class(record),
        record.model_dump_json(),
        created_at,
        *(getattr(scores, column, None) for column in SCORE_COLUMNS),
    )


def batches(
    rows: Iterable[Tuple[Any, ...]],
    *,
    max_rows: Optional[int] = None,
    max_bytes: Optional[int] = None,
    json_index: int = 6,
) -> Iterator[List[Tuple[Any, ...]]]:
    """Group rows into batches capped by count and by the size of their JSON column.

    A single row larger than ``max_bytes`` goes alone in its batch.
    """
    max_rows = _INSERT_BATCH_ROWS if max_rows is None else max_rows
    max_bytes = _INSERT_BATCH_BYTES if max_bytes is None else max_bytes
    batch: List[Tuple[Any, ...]] = []
    size = 0
    for row in rows:
        row_bytes = len(row[json_index].encode("utf-8")) + 256
        if batch and (len(batch) >= max_rows or size + row_bytes > max_bytes):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += row_bytes
    if batch:
        yield batch


class AssessmentStore:
    """gene_assessments / assessment_imports access. Callers never issue raw SQL."""

    def __init__(self, pool: aiomysql.Pool, table_prefix: Optional[str] = None):
        self._pool = pool
        prefix = settings.assessment_db_table_prefix if table_prefix is None else table_prefix
        if not _PREFIX_RE.fullmatch(prefix):
            raise ValueError(
                f"table prefix must be at most 32 ASCII letters, digits or underscores: {prefix!r}"
            )
        self.table = f"{prefix}gene_assessments"
        self.staging_table = f"{prefix}gene_assessments_staging"
        self.old_table = f"{prefix}gene_assessments_old"
        self.imports_table = f"{prefix}assessment_imports"

    @classmethod
    async def create(cls, table_prefix: Optional[str] = None) -> "AssessmentStore":
        # aiomysql.create_pool itself unless MySQL TLS is on.
        kwargs = connection_kwargs()
        pool = await create_mysql_pool(**kwargs, autocommit=True, minsize=1, maxsize=2)
        try:
            if kwargs.get("ssl"):
                await verify_pool_tls(pool)
            return cls(pool, table_prefix)
        except BaseException:
            pool.close()
            await pool.wait_closed()
            raise

    async def close(self) -> None:
        self._pool.close()
        await self._pool.wait_closed()

    async def ensure_schema(self) -> None:
        """Create the tables and repair the score columns / index, under the load lock."""
        async with self._locked():
            pass

    async def _ensure_schema(self, cursor) -> None:
        """Only ever called with the load lock held (see :meth:`_locked`)."""
        await cursor.execute(_CREATE_GENE_ASSESSMENTS_SQL.format(table=self.table))
        await self._ensure_score_columns(cursor)
        await self._ensure_score_index(cursor)
        await cursor.execute(_CREATE_ASSESSMENT_IMPORTS_SQL.format(table=self.imports_table))

    async def _columns(self, cursor) -> set:
        await cursor.execute(f"SHOW COLUMNS FROM {self.table}")
        return {row[0] for row in await cursor.fetchall()}

    async def _alter_instant(self, cursor, changes: str) -> None:
        await cursor.execute(f"ALTER TABLE {self.table} {changes}, ALGORITHM=INSTANT")

    async def _alter_inplace(self, cursor, changes: str) -> None:
        await cursor.execute(f"ALTER TABLE {self.table} {changes}, ALGORITHM=INPLACE, LOCK=NONE")

    async def _ensure_score_columns(self, cursor) -> None:
        """Add the score columns to a table created with the older DDL.

        Column order does not matter: every statement names its columns.
        """
        present = await self._columns(cursor)
        missing = [c for c in SCORE_COLUMNS if c not in present]
        if not missing:
            return
        add = ", ".join(f"ADD COLUMN {c} {_SCORE_COLUMN_TYPE}" for c in missing)
        logger.info("Adding %s to %s", ", ".join(missing), self.table)
        try:
            try:
                await self._alter_instant(cursor, add)
            except aiomysql.MySQLError as exc:
                if _mysql_errno(exc) not in _INSTANT_UNSUPPORTED_ERRORS:
                    raise
                logger.info("ALGORITHM=INSTANT not possible (%s); using INPLACE", exc)
                await self._alter_inplace(cursor, add)
        except aiomysql.MySQLError as exc:
            # A process running without this lock (an older release) added them.
            if _mysql_errno(exc) != _ER_DUP_FIELDNAME:
                raise
        present = await self._columns(cursor)
        still = [c for c in SCORE_COLUMNS if c not in present]
        if still:
            raise RuntimeError(f"{self.table} is still missing {still} after the upgrade")

    async def _index_columns(self, cursor, index: str) -> List[str]:
        await cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s "
            "ORDER BY SEQ_IN_INDEX",
            (self.table, index),
        )
        return [row[0] for row in await cursor.fetchall()]

    async def _ensure_score_index(self, cursor) -> None:
        """INDEX (export_id, central_score), checked column by column in order.

        An index of that name with other columns or another order is dropped
        and re-added in the same ALTER.
        """
        current = await self._index_columns(cursor, _SCORE_INDEX)
        if current == list(_SCORE_INDEX_COLUMNS):
            return
        add = f"ADD INDEX {_SCORE_INDEX} ({', '.join(_SCORE_INDEX_COLUMNS)})"
        if current:
            logger.warning(
                "%s.%s is on %s, expected %s; rebuilding it",
                self.table,
                _SCORE_INDEX,
                current,
                list(_SCORE_INDEX_COLUMNS),
            )
            add = f"DROP INDEX {_SCORE_INDEX}, {add}"
        try:
            await self._alter_inplace(cursor, add)
        except aiomysql.MySQLError as exc:
            if _mysql_errno(exc) != _ER_DUP_KEYNAME:
                raise
        if await self._index_columns(cursor, _SCORE_INDEX) != list(_SCORE_INDEX_COLUMNS):
            raise RuntimeError(f"{self.table}.{_SCORE_INDEX} could not be repaired")

    # --- lock ---------------------------------------------------------------------

    async def _lock_name(self, cursor) -> str:
        await cursor.execute("SELECT DATABASE()")
        (database,) = await cursor.fetchone()
        name = f"acgc:{database}.{self.table}:load"
        if len(name) > _LOCK_NAME_MAX:
            name = "acgc:load:" + hashlib.sha256(name.encode()).hexdigest()[:40]
        return name

    async def _acquire(self, cursor) -> str:
        name = await self._lock_name(cursor)
        await cursor.execute("SELECT GET_LOCK(%s, %s)", (name, _LOCK_TIMEOUT_SECONDS))
        (locked,) = await cursor.fetchone()
        if locked != 1:
            raise RuntimeError(f"another load holds {name}; try again later")
        return name

    async def _release_lock(self, cursor, name: str) -> Any:
        await cursor.execute("SELECT RELEASE_LOCK(%s)", (name,))
        (released,) = await cursor.fetchone()
        return released

    async def _release(self, cursor, name: str) -> bool:
        """RELEASE_LOCK, bounded by _RELEASE_TIMEOUT_SECONDS.

        True only once MySQL has answered 1 (this session released it). An
        error, a timeout or any other answer is False; cancellation propagates.
        """
        try:
            released = await asyncio.wait_for(
                self._release_lock(cursor, name), timeout=_RELEASE_TIMEOUT_SECONDS
            )
        except Exception:  # includes TimeoutError
            logger.warning("Could not release %s; discarding the connection", name, exc_info=True)
            return False
        if released != 1:
            logger.warning("RELEASE_LOCK(%s) returned %r", name, released)
            return False
        return True

    @asynccontextmanager
    async def _locked(self) -> AsyncIterator[Any]:
        """A cursor on a pooled connection that holds the load lock, schema in place.

        The lock is taken FIRST, then the tables are created and the score
        columns / index repaired, so schema changes never run concurrently with
        another load's staging or publication.

        The connection goes back to the pool only if RELEASE_LOCK was confirmed.
        Anything else (no lock taken, an error, a release timeout, or
        cancellation at any point) discards it (COM_QUIT, falling back to
        closing the socket), which ends the session and with it the lock;
        aiomysql's pool drops a closed connection instead of reusing it.
        """
        async with self._pool.acquire() as conn:
            keep = False
            try:
                async with conn.cursor() as cursor:
                    name = await self._acquire(cursor)
                    try:
                        await self._ensure_schema(cursor)
                        yield cursor
                    finally:
                        keep = await self._release(cursor, name)
            finally:
                if not keep:
                    await _discard(conn)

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

    async def live_export_ids(self, producer: str) -> List[str]:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                return await self._live_export_ids(cursor, producer)

    async def _live_export_ids(self, cursor, producer: str) -> List[str]:
        await cursor.execute(
            f"SELECT DISTINCT export_id FROM {self.table} WHERE producer = %s ORDER BY export_id",
            (producer,),
        )
        return [row[0] for row in await cursor.fetchall()]

    async def _mark(self, cursor, export_id: str, **values: Any) -> None:
        sets = ", ".join(f"{key} = %s" for key in values)
        await cursor.execute(
            f"UPDATE {self.imports_table} SET {sets} WHERE export_id = %s",
            (*values.values(), export_id),
        )

    async def record_failure(self, export_id: str, file_name: str, error: str) -> None:
        """Record a failure that happened before load_export started (e.g. the download).

        One conditional upsert, so it needs no lock: it never overwrites a
        ``done`` export, a ``running`` load or a ``superseded`` export (a late
        download failure must not reopen an export a newer one has settled).
        (Assignments run left to right, so ``status`` is set last.)
        """
        await self._upsert_unloaded(
            export_id,
            file_name,
            STATUS_FAILED,
            error,
            keep=(STATUS_DONE, STATUS_RUNNING, STATUS_SUPERSEDED),
        )

    # --- reconcile ------------------------------------------------------------------

    async def reconcile(self) -> List[Tuple[str, str]]:
        """Resolve ``running`` ledger rows left by a load that died (takes the lock).

        Returns [(export_id, new status)].
        """
        async with self._locked() as cursor:
            return await self._reconcile_locked(cursor)

    async def _reconcile_locked(self, cursor) -> List[Tuple[str, str]]:
        await cursor.execute(
            f"SELECT export_id FROM {self.imports_table} WHERE status = %s", (STATUS_RUNNING,)
        )
        running = [row[0] for row in await cursor.fetchall()]
        live: List[str] = []
        if running:
            await cursor.execute(f"SELECT DISTINCT export_id FROM {self.table}")
            live = [row[0] for row in await cursor.fetchall()]
        resolved = []
        for export_id in running:
            await cursor.execute(
                f"SELECT COUNT(*) FROM {self.table} WHERE export_id = %s", (export_id,)
            )
            (live_rows,) = await cursor.fetchone()
            if live_rows:
                await self._mark(
                    cursor,
                    export_id,
                    status=STATUS_DONE,
                    n_records=live_rows,
                    finished_at=_now(),
                    error=None,
                )
                resolved.append((export_id, STATUS_DONE))
                logger.warning("Ledger: %s was published but not marked done; fixed", export_id)
            else:
                newer = [e for e in live if _newer_in_series(e, export_id)]
                status = STATUS_SUPERSEDED if newer else STATUS_FAILED
                error = "interrupted before publication (recovered by reconcile)"
                if newer:
                    error += f"; {max(newer)} is live, so it can no longer be published"
                await self._mark(cursor, export_id, status=status, finished_at=_now(), error=error)
                resolved.append((export_id, status))
        # Leftovers of an interrupted load: staging was never published, and
        # old is the previous snapshot already replaced by the live table.
        await self._drop_quietly(cursor, self.staging_table)
        await self._drop_quietly(cursor, self.old_table)
        return resolved

    async def _drop_quietly(self, cursor, table: str) -> bool:
        try:
            await cursor.execute(f"DROP TABLE IF EXISTS {table}")
            return True
        except Exception:
            logger.warning("Could not drop %s; the next load retries", table, exc_info=True)
            return False

    # --- load -------------------------------------------------------------------

    async def load_export(
        self,
        export: Any,
        records: Iterable[GeneAssessment],
        *,
        producer: str = "oncotagger",
        accept_large_change: Optional[str] = None,
    ) -> LoadResult:
        """Replace ``producer``'s rows with ``records`` in one atomic swap.

        ``export`` needs ``export_id``, ``file_name`` and ``sha256`` (an
        oncotagger_import.ExportInfo). ``records`` is consumed lazily, so a
        no-op or refused load never converts anything. Each item is a
        ``GeneAssessment`` or a ``(GeneAssessment, scores)`` pair (see
        "Scores" above). ``accept_large_change`` is the SHA-256 of the one file
        that may exceed the size guard (see "Size guard" above).
        """
        async with self._locked() as cursor:
            return await self._load_locked(cursor, export, records, producer, accept_large_change)

    async def _class_counts(self, cursor, table: str, producer: str) -> ClassCounts:
        await cursor.execute(
            f"SELECT final_class, COUNT(*) FROM {table} WHERE producer = %s "
            "GROUP BY final_class, CAST(final_class AS BINARY)",  # exact in any collation
            (producer,),
        )
        by_class = dict(await cursor.fetchall())
        total = sum(by_class.values())
        strong = sum(n for name, n in by_class.items() if name in _STRONG_CLASSES)
        middle = sum(n for name, n in by_class.items() if name in _MIDDLE_CLASSES)
        return ClassCounts(total, strong, middle, total - strong - middle)

    def _check_change(self, export: Any, counts: CountChange, accepted: Optional[str]) -> None:
        limit = settings.oncotagger_max_change_fraction
        problems = counts.too_large(limit)
        if not problems:
            return
        detail = (
            f"{export.export_id}: gene counts changed by more than {limit:.1%} "
            f"(old -> new): {'; '.join(problems)}"
        )
        if accepted == export.sha256:
            logger.warning("%s; accepted for sha256 %s", detail, export.sha256)
            return
        raise LargeChangeError(
            f"{detail}. Not published; all counts: {json.dumps(counts.as_dict())}. If this "
            f"export is right, accept this one file with --accept-large-change {export.sha256}",
            counts,
        )

    async def _check_not_stale(self, cursor, export_id: str, producer: str) -> None:
        newer = [e for e in await self._live_export_ids(cursor, producer) if e > export_id]
        if newer:
            raise StaleExportError(
                f"{export_id} is older than the live {producer} export {newer[-1]}; "
                "the live snapshot only moves forward"
            )

    async def _load_locked(
        self, cursor, export, records, producer: str, accept_large_change: Optional[str]
    ) -> LoadResult:
        await self._reconcile_locked(cursor)
        existing = await self._ledger_row(cursor, export.export_id)
        if existing is not None and existing[1] == STATUS_DONE:
            if existing[0] == export.sha256:
                logger.info("Export %s already loaded (sha256 matches)", export.export_id)
                return LoadResult(export.export_id, "already_loaded", 0)
            raise AssessmentImportConflict(
                f"{export.export_id} is already loaded with sha256 {existing[0]}, but this file's "
                f"sha256 is {export.sha256}; exports are never overwritten, so refusing"
            )
        # New, or an earlier failed / superseded / interrupted attempt: retry it.
        await self._mark_running(cursor, export)

        try:
            await self._check_not_stale(cursor, export.export_id, producer)
            count = await self._stage(cursor, export.export_id, records, producer)
            counts = CountChange(
                before=await self._class_counts(cursor, self.table, producer),
                after=await self._class_counts(cursor, self.staging_table, producer),
            )
            # Staleness first: an overtaken export is superseded, whatever its size.
            await self._check_not_stale(cursor, export.export_id, producer)
            self._check_change(export, counts, accept_large_change)
        except BaseException as exc:
            await self._drop_quietly(cursor, self.staging_table)
            status = STATUS_SUPERSEDED if isinstance(exc, StaleExportError) else STATUS_FAILED
            await self._record_unpublished(cursor, export.export_id, status, exc)
            raise

        await self._publish(cursor, export.export_id)
        try:
            await self._record_published(cursor, export.export_id, count)
        except Exception:
            # The rows are live; never call this export failed. One more try
            # through the marker; if that fails too the next load reconciles.
            logger.exception("Published %s but could not mark it done", export.export_id)
            await self._reconcile_locked(cursor)
        if not await self._drop_quietly(cursor, self.old_table):
            logger.warning(
                "%s is live; %s is left for the next load", export.export_id, self.old_table
            )
        logger.info("Loaded %d %s assessment(s) from %s", count, producer, export.export_id)
        return LoadResult(export.export_id, "loaded", count, counts)

    async def _ledger_row(self, cursor, export_id: str) -> Optional[Tuple[str, str]]:
        """(sha256, status) of ``export_id`` in the ledger, or None."""
        await cursor.execute(
            f"SELECT sha256, status FROM {self.imports_table} WHERE export_id = %s",
            (export_id,),
        )
        return await cursor.fetchone()

    async def _mark_running(self, cursor, export: Any) -> None:
        """Insert or reset the ledger row to ``running`` in one statement.

        Atomic against :meth:`record_failure`, which takes no lock: if it
        inserted the row after :meth:`_ledger_row` looked, this updates that
        row instead of failing on the duplicate key. A ``done`` row is never
        touched (only locked code writes ``done``, so it cannot appear here;
        the guard and the check below make sure). Assignments run left to
        right, so ``status`` is set last.
        """
        t = self.imports_table
        keep = f"{t}.status = '{STATUS_DONE}'"
        columns = ("file_name", "sha256", "n_records", "started_at", "finished_at", "error")
        updates = ", ".join(f"{c} = IF({keep}, {t}.{c}, new.{c})" for c in columns)
        await cursor.execute(
            f"INSERT INTO {t} (export_id, {', '.join(columns)}, status) "
            f"VALUES (%s, %s, %s, NULL, %s, NULL, NULL, %s) AS new "
            f"ON DUPLICATE KEY UPDATE {updates}, status = IF({keep}, {t}.status, new.status)",
            (export.export_id, export.file_name[:255], export.sha256, _now(), STATUS_RUNNING),
        )
        row = await self._ledger_row(cursor, export.export_id)
        if row is None or row[1] != STATUS_RUNNING:  # pragma: no cover - defensive
            raise RuntimeError(f"could not mark {export.export_id} running (ledger: {row})")

    async def mark_superseded(self, export_id: str, file_name: str, reason: str) -> None:
        """Record that ``export_id`` will not be loaded because a newer export is live.

        Used by the sync job for exports it skips WITHOUT downloading. One
        conditional upsert, no lock: it never overwrites ``done`` or a
        ``running`` load.
        """
        await self._upsert_unloaded(
            export_id, file_name, STATUS_SUPERSEDED, reason, keep=(STATUS_DONE, STATUS_RUNNING)
        )

    async def _upsert_unloaded(
        self, export_id: str, file_name: str, status: str, error: str, *, keep: Sequence[str]
    ) -> None:
        """Insert ``status`` or update to it, unless the row's status is in ``keep``."""
        now = _now()
        t = self.imports_table
        keep = f"{t}.status IN ({', '.join(repr(k) for k in keep)})"
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"INSERT INTO {t} (export_id, file_name, sha256, n_records, "
                    f"status, started_at, finished_at, error) "
                    f"VALUES (%s, %s, '', NULL, %s, %s, %s, %s) AS new "
                    f"ON DUPLICATE KEY UPDATE "
                    f"error = IF({keep}, {t}.error, new.error), "
                    f"finished_at = IF({keep}, {t}.finished_at, new.finished_at), "
                    f"status = IF({keep}, {t}.status, new.status)",
                    (export_id, file_name[:255], status, now, now, error[:_ERROR_MAX]),
                )

    async def _record_unpublished(self, cursor, export_id: str, status: str, exc: BaseException):
        try:
            await self._mark(
                cursor,
                export_id,
                status=status,
                finished_at=_now(),
                error=f"{type(exc).__name__}: {exc}"[:_ERROR_MAX],
            )
        except Exception:  # the original error matters more; reconcile fixes the row
            logger.exception("Could not record the failed load of %s", export_id)

    async def _stage(self, cursor, export_id: str, records, producer: str) -> int:
        await cursor.execute(f"DROP TABLE IF EXISTS {self.staging_table}")
        await cursor.execute(f"CREATE TABLE {self.staging_table} LIKE {self.table}")
        # Keep every other producer's rows: an export replaces only its own.
        # Named columns (not SELECT *), so the score columns are carried as-is.
        columns = ", ".join(_GENE_ASSESSMENT_COLUMNS)
        await cursor.execute(
            f"INSERT INTO {self.staging_table} ({columns}) "
            f"SELECT {columns} FROM {self.table} WHERE producer <> %s",
            (producer,),
        )
        placeholders = ", ".join(["%s"] * len(_GENE_ASSESSMENT_COLUMNS))
        insert = f"INSERT INTO {self.staging_table} ({columns}) VALUES ({placeholders})"
        created_at = _now()
        count = 0

        def rows() -> Iterator[Tuple[Any, ...]]:
            nonlocal count
            for item in records:
                record, scores = _split(item)
                if record.provenance.producer != producer:
                    raise ValueError(
                        f"{record.assessment_id}: producer {record.provenance.producer!r} "
                        f"is not {producer!r}"
                    )
                count += 1
                yield _row(record, export_id, created_at, scores)

        for batch in batches(rows()):
            await self._insert_batch(cursor, insert, batch)
        if count == 0:
            raise ValueError(f"{export_id}: the export produced no records; refusing to publish")
        return count

    async def _insert_batch(self, cursor, insert: str, batch: Sequence[Tuple[Any, ...]]) -> None:
        await cursor.executemany(insert, batch)

    async def _publish(self, cursor, export_id: str) -> None:
        """The swap: one RENAME, so readers see the old or the new table, never a mix.

        RENAME TABLE is atomic. If it raises, the marker decides: rows with this
        export_id in the live table mean it happened (the error came after).
        """
        try:
            await cursor.execute(
                f"RENAME TABLE {self.table} TO {self.old_table}, "
                f"{self.staging_table} TO {self.table}"
            )
        except BaseException as exc:
            try:
                await cursor.execute(
                    f"SELECT COUNT(*) FROM {self.table} WHERE export_id = %s", (export_id,)
                )
                (live_rows,) = await cursor.fetchone()
            except Exception:
                logger.exception("Could not tell whether %s was published", export_id)
                raise exc  # ledger stays running; reconcile decides later
            if live_rows:
                return
            await self._drop_quietly(cursor, self.staging_table)
            await self._record_unpublished(cursor, export_id, STATUS_FAILED, exc)
            raise

    async def _record_published(self, cursor, export_id: str, count: int) -> None:
        await self._mark(
            cursor, export_id, status=STATUS_DONE, finished_at=_now(), n_records=count, error=None
        )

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

    async def fetch_oncotagger_rows(self, producer: str) -> list:
        """Read records and policy metadata together in one database snapshot."""
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT record_json, final_class, export_id, central_score FROM {self.table} "
                    "WHERE producer = %s ORDER BY assessment_id", (producer,),
                )
                rows = await cursor.fetchall()
        return parse_rows(rows)

    @asynccontextmanager
    async def read_snapshot(self, producer: str) -> AsyncIterator["AssessmentSnapshot"]:
        """Several reads of ``producer``'s rows that all see one published export.

        One transaction: its first SELECT takes a shared metadata lock on the
        table, so the publishing RENAME waits for the end of this block. Keep the
        block short (no parsing, no other I/O): new readers queue behind that RENAME.
        """
        async with self._pool.acquire() as conn:
            await conn.begin()
            async with conn.cursor() as cursor:
                snapshot = AssessmentSnapshot(cursor, self.table, producer)
                await snapshot.open()
                yield snapshot
            # On an error the pool closes the connection instead, which also ends it.
            await conn.rollback()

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


def _marks(values: Sequence[Any]) -> str:
    return ", ".join(["%s"] * len(values))


class AssessmentSnapshot:
    """Reads inside one :meth:`AssessmentStore.read_snapshot` transaction."""

    def __init__(self, cursor: Any, table: str, producer: str):
        self._cursor = cursor
        self._table = table
        self._producer = producer
        self._case_insensitive = True
        # Changes whenever the producer's rows are replaced; None when it has no rows.
        # A load gives all of them one export_id and created_at, so the first row is enough.
        self.signature: Optional[Tuple[Any, ...]] = None

    async def _query(self, sql: str, args: Sequence[Any]) -> list:
        await self._cursor.execute(sql, args)
        return list(await self._cursor.fetchall())

    async def open(self) -> None:
        rows = await self._query(
            f"SELECT export_id, created_at, COLLATION(gene) FROM {self._table} "
            "WHERE producer = %s ORDER BY assessment_id LIMIT 1",
            (self._producer,),
        )
        if not rows:
            return
        export_id, created_at, collation = rows[0]
        ((count,),) = await self._query(
            f"SELECT COUNT(*) FROM {self._table} WHERE producer = %s", (self._producer,)
        )
        self._case_insensitive = "_ci" in collation
        self.signature = (count, export_id, created_at)

    async def has_duplicate_genes(self) -> bool:
        """Whether two of the producer's rows share a symbol (ignoring case) or an HGNC ID."""
        for index, column, key in (
            ("idx_gene_assessments_gene", "gene", "CAST(UPPER(g.gene) AS BINARY)"),
            ("idx_gene_assessments_hgnc_id", "hgnc_id", "CAST(g.hgnc_id AS BINARY)"),
        ):
            # Joined on the primary key that both secondary indexes carry, so the
            # large rows themselves are never read.
            if await self._query(
                f"SELECT 1 FROM {self._table} p FORCE INDEX (idx_gene_assessments_producer) "
                f"JOIN {self._table} g FORCE INDEX ({index}) USING (assessment_id) "
                f"WHERE p.producer = %s AND g.{column} IS NOT NULL "
                f"GROUP BY {key} HAVING COUNT(*) > 1 LIMIT 1",
                (self._producer,),
            ):
                return True
        return False

    async def score_counts(
        self,
        final_classes: Sequence[str],
        *,
        allow_synthetic: bool,
        blinding_modes: Optional[Sequence[str]],
    ) -> Tuple[int, int]:
        """(rows, rows without a central_score) in ``final_classes``, counting only
        records assessments.build_index would keep (``blinding_modes`` None: any)."""
        if not final_classes:
            return 0, 0
        where = f"producer = %s AND final_class IN ({_marks(final_classes)})"
        args = [self._producer, *final_classes]
        if not allow_synthetic:
            where += " AND COALESCE(record_json->>'$.synthetic', 'false') <> 'true'"
        if blinding_modes is not None:
            where += f" AND record_json->>'$.provenance.blinding_mode' IN ({_marks(blinding_modes)})"
            args += blinding_modes
        ((total, scored),) = await self._query(
            f"SELECT COUNT(*), COUNT(central_score) FROM {self._table} WHERE {where}", args
        )
        return total, total - scored

    async def fetch_rows(self, symbols: Iterable[str], hgnc_ids: Iterable[str]) -> list:
        """Unparsed rows (see :func:`parse_rows`) of the genes with one of these symbols
        (ignoring case) or HGNC IDs. May include near matches of a symbol (the
        column's collation also ignores accents); the caller matches exactly.
        """
        symbols, hgnc_ids = sorted(set(symbols)), sorted(set(hgnc_ids))
        # A case-sensitive collation (a database default we do not control) cannot
        # use the index: slower, same rows.
        by_symbol = (
            "FORCE INDEX (idx_gene_assessments_gene) WHERE gene"
            if self._case_insensitive
            else "WHERE UPPER(gene)"
        )
        by_hgnc = "FORCE INDEX (idx_gene_assessments_hgnc_id) WHERE hgnc_id"
        ids: set = set()
        for where, keys in ((by_symbol, symbols), (by_hgnc, hgnc_ids)):
            for chunk in _chunks(keys):
                ids.update(
                    row[0]
                    for row in await self._query(
                        f"SELECT assessment_id FROM {self._table} {where} IN ({_marks(chunk)})", chunk
                    )
                )
        rows: list = []
        for chunk in _chunks(sorted(ids)):
            rows += await self._query(
                f"SELECT record_json, final_class, export_id, central_score FROM {self._table} "
                f"FORCE INDEX (PRIMARY) WHERE assessment_id IN ({_marks(chunk)}) AND producer = %s",
                (*chunk, self._producer),
            )
        return rows


def _chunks(keys: Sequence[str]) -> Iterator[Sequence[str]]:
    for start in range(0, len(keys), _READ_CHUNK):
        yield keys[start : start + _READ_CHUNK]
