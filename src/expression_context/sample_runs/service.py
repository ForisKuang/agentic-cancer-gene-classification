"""Upload flow, retention purge and the analysis hook for sample runs."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Protocol, Tuple

from src.expression_context.sample_runs.cancer_types import cancer_type_names, resolve_cancer_type
from src.expression_context.sample_runs.gene_map import GeneMapper
from src.expression_context.sample_runs.models import (
    SAMPLE_ID_PATTERN,
    SampleRunDetail,
    SampleRunRecord,
    SampleRunSummary,
    ValidationReport,
    ValidationWarning,
)
from src.expression_context.sample_runs.parser import (
    MIN_MAPPED_GENES,
    ParsedSample,
    SampleFileError,
    parse_expression_file,
    split_filename,
)
from src.expression_context.sample_runs.storage import SampleStorage, sha256_hex
from src.expression_context.sample_runs.store import COLUMN_LIMITS, PageKey, SampleRunStore

if TYPE_CHECKING:
    from src.expression_context.sample_analysis.runner import SampleAnalysisRunner

logger = logging.getLogger(__name__)

SAMPLES_PREFIX = "/v1/expression-context/samples"
PURGE_INTERVAL_SECONDS = 3600.0
PURGE_PAGE_SIZE = 500
MAX_ASSAY_CHARS = 128
MAX_NOTES_CHARS = 2000


class InvalidUpload(ValueError):
    """A form field (not the file) is invalid."""


class SampleDeleteFailed(RuntimeError):
    """A run's files could not be removed; the run stays pending deletion."""


class GeneMapSource(Protocol):
    async def load(self, bundle_tag: str) -> GeneMapper: ...


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def enqueue_analysis(run_id: str) -> None:
    """The analysis hook of a service built without an analysis runner.

    Called once a run is stored with status ``uploaded``; the run stays so.
    With a runner the hook is ``SampleAnalysisRunner.enqueue``, which moves the
    run to ``analyzing`` and then ``done``/``failed``.
    """
    return None


def summary_of(record: SampleRunRecord) -> SampleRunSummary:
    return SampleRunSummary(
        run_id=record.run_id,
        owner=record.owner,
        sample_id=record.sample_id,
        cancer_type_raw=record.cancer_type_raw,
        cancer_type_resolved=record.cancer_type_resolved,
        cancer_type_name=cancer_type_names().get(record.cancer_type_resolved),
        assay=record.assay,
        gene_id_type=record.gene_id_type,
        n_genes=record.n_genes,
        n_unmapped=record.n_unmapped,
        n_warnings=len(record.warnings),
        status=record.status,  # type: ignore[arg-type]
        original_filename=record.original_filename,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def detail_of(record: SampleRunRecord) -> SampleRunDetail:
    return SampleRunDetail(
        **summary_of(record).model_dump(),
        notes=record.notes,
        value_column=record.value_column,
        sha256=record.sha256,
        normalized_sha256=record.normalized_sha256,
        size_bytes=record.size_bytes,
        warnings=[ValidationWarning.model_validate(w) for w in record.warnings],
        report=ValidationReport.model_validate(record.report),
        download_url=f"{SAMPLES_PREFIX}/{record.run_id}/normalized.tsv.gz",
    )


def _optional_text(value: Optional[str], limit: int, label: str) -> Optional[str]:
    text = (value or "").strip()
    if len(text) > limit:
        raise InvalidUpload(f"{label} is longer than {limit} characters.")
    return text or None


class SampleRunService:
    def __init__(
        self,
        *,
        store: SampleRunStore,
        storage: SampleStorage,
        catalog: Any = None,
        gene_maps: Optional[GeneMapSource] = None,
        max_upload_bytes: int = 50 * 1024 * 1024,
        max_decompressed_bytes: Optional[int] = None,
        retention_days: int = 0,
        min_genes: Optional[int] = None,
        min_mapped_genes: int = MIN_MAPPED_GENES,
        analysis: Optional[SampleAnalysisRunner] = None,
        analysis_hook: Optional[Callable[[str], Awaitable[None]]] = None,
        clock: Callable[[], datetime] = _now,
        purge_interval_seconds: float = PURGE_INTERVAL_SECONDS,
        purge_page_size: int = PURGE_PAGE_SIZE,
    ) -> None:
        self.store = store
        self.storage = storage
        self.catalog = catalog
        self.gene_maps = gene_maps
        self.max_upload_bytes = max_upload_bytes
        # The expanded (gunzipped) cap defaults to the upload limit.
        self.max_decompressed_bytes = max_decompressed_bytes or max_upload_bytes
        self.retention_days = retention_days
        self.min_genes = min_genes
        self.min_mapped_genes = min_mapped_genes
        # Started and closed with this service.
        self.analysis = analysis
        self.analysis_hook = analysis_hook or (analysis.enqueue if analysis else enqueue_analysis)
        self.clock = clock
        self.purge_interval_seconds = purge_interval_seconds
        self.purge_page_size = purge_page_size
        # One remover per run in this process (DELETE and the purge can race);
        # across processes, the row is only deleted once the files are
        # confirmed gone, whichever remover gets there.
        self._delete_locks: Dict[str, Tuple[asyncio.Lock, int]] = {}
        self._mapper: Optional[GeneMapper] = None
        self._mapper_tag: Optional[str] = None
        self._purge_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.storage.ensure_root()
        # Hourly: retries runs pending deletion and, with a retention set,
        # purges expired runs.
        if self._purge_task is None:
            self._purge_task = asyncio.get_running_loop().create_task(self._purge_forever())
        if self.analysis is not None:
            self.analysis.start()

    async def aclose(self) -> None:
        if self.analysis is not None:
            await self.analysis.aclose()
        if self._purge_task is not None:
            self._purge_task.cancel()
            await asyncio.gather(self._purge_task, return_exceptions=True)
            self._purge_task = None

    async def _purge_forever(self) -> None:
        while True:
            try:
                removed = await self.purge_expired()
                if removed:
                    logger.info("Purged %d sample run(s)", removed)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Sample run purge failed")
            await asyncio.sleep(self.purge_interval_seconds)

    # ------------------------------------------------------------- mapping
    async def gene_mapper(self) -> GeneMapper:
        """The active bundle's gene map (cached per bundle tag); an
        'unavailable' mapper when no bundle is loaded."""
        if self.catalog is None or self.gene_maps is None:
            return GeneMapper.unavailable()
        try:
            bundle = await self.catalog.active()
        except Exception:  # BundleNotLoaded / BundleGone / store hiccup
            return GeneMapper.unavailable()
        if self._mapper is None or self._mapper_tag != bundle.tag:
            self._mapper = await self.gene_maps.load(bundle.tag)
            self._mapper_tag = bundle.tag
        return self._mapper

    # -------------------------------------------------------------- upload
    async def upload(
        self,
        *,
        owner: Optional[str],
        data: bytes,
        filename: str,
        sample_id: str,
        cancer_type: str,
        assay: Optional[str] = None,
        notes: Optional[str] = None,
        gene_column: Optional[str] = None,
        value_column: Optional[str] = None,
    ) -> SampleRunRecord:
        """Validate, store and return the run. Raises ``InvalidUpload`` (form
        fields, unknown cancer type) or ``SampleFileError`` (the file).
        ``gene_column`` / ``value_column`` (header name or 1-based index)
        override the detected columns."""
        sample_id = (sample_id or "").strip()
        if not SAMPLE_ID_PATTERN.match(sample_id):
            raise InvalidUpload(
                "sample_id is required: letters, digits, '.', '_' or '-' (e.g. P-0000000-T01-TG1)."
            )
        cancer_raw = (cancer_type or "").strip()
        if len(cancer_raw) > 255:
            raise InvalidUpload("cancer_type is longer than 255 characters.")
        try:
            resolved = resolve_cancer_type(cancer_raw)
        except ValueError as exc:
            raise InvalidUpload(str(exc)) from exc
        assay = _optional_text(assay, MAX_ASSAY_CHARS, "assay")
        notes = _optional_text(notes, MAX_NOTES_CHARS, "notes")
        if not data:
            raise InvalidUpload("The uploaded file is empty.")
        if len(data) > self.max_upload_bytes:
            raise SampleFileError(ValidationReport(
                accepted=False,
                errors=[f"The file is larger than the {self.max_upload_bytes} byte limit."],
            ))
        base_suffix, gz = split_filename(filename)

        mapper = await self.gene_mapper()
        kwargs = {"min_mapped_genes": self.min_mapped_genes}
        if self.min_genes is not None:
            kwargs["min_genes"] = self.min_genes
        parsed: ParsedSample = await asyncio.to_thread(
            parse_expression_file,
            data,
            filename,
            mapper=mapper,
            max_decompressed_bytes=self.max_decompressed_bytes,
            gene_column=gene_column,
            value_column=value_column,
            **kwargs,
        )
        report = parsed.report
        _check_column_limits(
            sample_id=sample_id, cancer_type_raw=cancer_raw, cancer_type_resolved=resolved,
            assay=assay, notes=notes, gene_id_type=report.gene_id_type or "symbol",
            value_column=report.value_column or "",
        )
        run_id = uuid.uuid4().hex
        now = self.clock()
        original_suffix = base_suffix + (".gz" if gz else "")
        original_path, normalized_path, normalized_sha = await asyncio.to_thread(
            self.storage.save, run_id, data, original_suffix, parsed.normalized_tsv()
        )
        record = SampleRunRecord(
            run_id=run_id,
            owner=owner,
            sample_id=sample_id,
            cancer_type_raw=cancer_raw,
            cancer_type_resolved=resolved,
            assay=assay,
            notes=notes,
            gene_id_type=report.gene_id_type or "symbol",
            value_column=report.value_column or "",
            n_genes=report.n_genes,
            n_unmapped=report.n_unmapped,
            warnings=[w.model_dump() for w in report.warnings],
            report=report.model_dump(),
            status="uploaded",
            original_filename=_safe_filename(filename),
            original_path=original_path,
            normalized_path=normalized_path,
            sha256=sha256_hex(data),
            normalized_sha256=normalized_sha,
            size_bytes=len(data),
            created_at=now,
            updated_at=now,
        )
        try:
            await self.store.insert(record)
        except BaseException:
            try:
                await asyncio.to_thread(self.storage.delete, run_id)
            except OSError as exc:
                logger.error(
                    "Could not remove files of unsaved sample run %s: %s",
                    run_id, type(exc).__name__,
                )
            raise
        try:
            await self.analysis_hook(run_id)
        except Exception:
            logger.exception("Sample analysis hook failed for run %s", run_id)
        return record

    # ------------------------------------------------------------- reading
    async def get(self, run_id: str, *, include_pending: bool = False) -> Optional[SampleRunRecord]:
        """The run; runs pending deletion only with ``include_pending``."""
        record = await self.store.get(run_id)
        if record is None or (record.pending_deletion and not include_pending):
            return None
        return record

    async def list(self, owner: Optional[str], limit: int) -> List[SampleRunRecord]:
        return await self.store.list(owner, limit=limit)

    async def delete(self, run_id: str) -> bool:
        """Mark the run pending deletion, remove its files, and delete the row
        only once its directory is confirmed absent. If the files can't be
        removed the row stays pending (hidden, retried by a later DELETE or
        the hourly purge) and ``SampleDeleteFailed`` is raised. Files already
        gone count as removed. Logs name the run id only, never the sample id."""
        lock, users = self._delete_locks.get(run_id, (asyncio.Lock(), 0))
        self._delete_locks[run_id] = (lock, users + 1)
        try:
            async with lock:
                record = await self.store.get(run_id)
                if record is None:
                    return False
                if not record.pending_deletion:
                    await self.store.mark_deletion(run_id, self.clock())
                try:
                    from ..sample_impact.storage import delete_run

                    await asyncio.to_thread(delete_run, self.storage, run_id)
                    still_there = await asyncio.to_thread(self.storage.exists, run_id)
                except OSError as exc:
                    logger.error(
                        "Could not remove files of sample run %s (%s: %s); kept pending deletion",
                        run_id, type(exc).__name__, getattr(exc, "strerror", None) or "error",
                    )
                    raise SampleDeleteFailed(run_id) from exc
                if still_there:
                    logger.error(
                        "Files of sample run %s are still present after removal; kept pending "
                        "deletion", run_id,
                    )
                    raise SampleDeleteFailed(run_id)
                return await self.store.delete(run_id)
        finally:
            lock, users = self._delete_locks[run_id]
            if users <= 1:
                del self._delete_locks[run_id]
            else:
                self._delete_locks[run_id] = (lock, users - 1)

    # ----------------------------------------------------------- retention
    async def purge_expired(self, now: Optional[datetime] = None) -> int:
        """Retry every run pending deletion and, with a retention set, delete
        runs (files, then rows) older than it; 0 days keeps everything. Both
        are paged by (created_at, id), so runs that keep failing never starve
        the rest; a run whose files can't be removed is retried next pass."""
        removed = 0
        failed = 0

        async def sweep(list_page) -> None:
            nonlocal removed, failed
            after: Optional[PageKey] = None
            while True:
                page = await list_page(after)
                if not page:
                    return
                for _, run_id in page:
                    try:
                        if await self.delete(run_id):
                            removed += 1
                    except SampleDeleteFailed:
                        failed += 1
                after = page[-1]

        size = self.purge_page_size
        await sweep(lambda after: self.store.list_pending_deletion(limit=size, after=after))
        if self.retention_days > 0:
            cutoff = (now or self.clock()) - timedelta(days=self.retention_days)
            await sweep(lambda after: self.store.list_created_before(cutoff, limit=size, after=after))
        if failed:
            logger.error("Sample purge: %d run(s) could not be removed; will retry", failed)
        return removed


def _check_column_limits(**values: Optional[str]) -> None:
    """Refuse values the table can't hold, before any file is written."""
    for column, value in values.items():
        if value is not None and len(value) > COLUMN_LIMITS[column]:
            raise InvalidUpload(f"{column} is longer than {COLUMN_LIMITS[column]} characters.")


def _safe_filename(filename: str) -> str:
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable())
    return name[:255] or "upload"
