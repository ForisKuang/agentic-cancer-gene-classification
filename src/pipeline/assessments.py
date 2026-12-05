"""Load and index external gene assessments (docs/gene-assessment-format.md).

Only used when settings.assessment_mode_enabled is on; with the flag off
``load_assessment_index_for_run`` returns immediately without touching the
filesystem.

A file is validated as a whole: one malformed record, mixed schema versions or
two records for the same gene make the whole file unusable (a partially
applied release would silently mix verdicts from different runs).
"""

from __future__ import annotations

import gzip
import logging
import os
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from pydantic import ValidationError

from src.config import settings
from src.models.gene_assessment import GeneAssessment
from src.models.schema import ResolvedGene

logger = logging.getLogger(__name__)


class AssessmentFileError(RuntimeError):
    """The configured assessment file is missing, unreadable or invalid."""


@dataclass(frozen=True)
class AssessmentIndex:
    path: str
    by_hgnc: Dict[str, GeneAssessment] = field(default_factory=dict)
    by_symbol: Dict[str, GeneAssessment] = field(default_factory=dict)
    # reason -> number of records ignored for it (blinding, synthetic, class policy)
    ignored: Dict[str, int] = field(default_factory=dict)
    # assessment_id -> oncotagger_policy tier, only for records the OncoTagger
    # class policy applies to; everything else is REUSE (assessment mode as before).
    tiers: Dict[str, str] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.by_symbol)

    def tier(self, record: GeneAssessment) -> str:
        from src.pipeline.oncotagger_policy import REUSE

        return self.tiers.get(record.assessment_id, REUSE)

    def lookup(self, resolved_gene: ResolvedGene) -> Optional[GeneAssessment]:
        """Assessment for a resolved gene: by HGNC ID first, else by symbol.

        A symbol match whose record names a different HGNC ID is refused:
        symbols get reassigned, HGNC IDs do not.
        """
        if not resolved_gene.resolved or resolved_gene.unresolvable:
            return None
        hgnc_id = resolved_gene.hgnc_id
        if hgnc_id and hgnc_id in self.by_hgnc:
            return self.by_hgnc[hgnc_id]
        symbol = (resolved_gene.canonical_symbol or "").upper()
        record = self.by_symbol.get(symbol)
        if record is None:
            return None
        if hgnc_id and record.gene.hgnc_id and record.gene.hgnc_id != hgnc_id:
            logger.warning(
                "Assessment %s for symbol %s names %s but the gene resolved to %s; ignoring it",
                record.assessment_id, symbol, record.gene.hgnc_id, hgnc_id,
            )
            return None
        return record


def _jsonl_lines(path: Path) -> Iterable[Tuple[int, str]]:
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if line.strip():
                yield number, line


def _parquet_lines(path: Path) -> Iterable[Tuple[int, str]]:
    try:
        import pyarrow.parquet as pq  # optional: only needed for .parquet files
    except ImportError as exc:
        raise AssessmentFileError(
            "Reading a .parquet assessment file needs pyarrow; install it or use the JSONL form"
        ) from exc
    try:
        table = pq.read_table(path, columns=["record_json"])
        values = table.column("record_json").to_pylist()
    except Exception as exc:  # pyarrow raises ArrowInvalid / KeyError / OSError subclasses
        raise AssessmentFileError(
            f"{path}: not a readable Parquet assessment file with a record_json column "
            f"({type(exc).__name__})"
        ) from exc
    for number, value in enumerate(values, start=1):
        if not isinstance(value, str):
            raise AssessmentFileError(f"{path}: row {number} has no record_json string")
        yield number, value


def read_assessments(path: str | os.PathLike) -> List[GeneAssessment]:
    """Parse and validate every record of a JSONL(.gz) or Parquet assessment file."""
    file_path = Path(path)
    if not file_path.is_file():
        raise AssessmentFileError(f"Assessment file not found: {file_path}")
    lines = _parquet_lines(file_path) if file_path.suffix == ".parquet" else _jsonl_lines(file_path)
    records: List[GeneAssessment] = []
    try:
        for number, line in lines:
            try:
                records.append(GeneAssessment.model_validate_json(line))
            except ValidationError as exc:
                raise AssessmentFileError(
                    f"{file_path}: record {number} is not a valid gene assessment: "
                    f"{exc.error_count()} error(s), first: {exc.errors()[0]['msg']}"
                ) from exc
    except AssessmentFileError:
        raise
    except (OSError, EOFError, zlib.error, UnicodeDecodeError) as exc:
        # gzip.BadGzipFile is an OSError; a truncated .gz raises EOFError.
        raise AssessmentFileError(
            f"Could not read assessment file {file_path}: {type(exc).__name__}: {exc}"
        ) from exc
    return records


def build_index(
    records: List[GeneAssessment],
    *,
    path: str = "",
    require_full_blinding: bool = True,
    allow_synthetic: bool = False,
    allow_unknown_blinding_producers: Iterable[str] = (),
) -> AssessmentIndex:
    """Validate and index ``records``.

    With ``require_full_blinding``, a record is used only if its blinding_mode
    is "all_curated_blinded", or if it is "unknown" AND its producer is listed
    in ``allow_unknown_blinding_producers`` (ASSESSMENT_MODE_ALLOW_UNKNOWN_
    BLINDING_PRODUCERS, a per-producer trust decision; empty by default).
    """
    trusted_unknown = frozenset(allow_unknown_blinding_producers)
    versions = {record.schema_version for record in records}
    if len(versions) > 1:
        raise AssessmentFileError(f"{path}: mixed schema versions {sorted(versions)}")
    ids = [record.assessment_id for record in records]
    if len(set(ids)) != len(ids):
        raise AssessmentFileError(f"{path}: duplicate assessment_id")

    by_hgnc: Dict[str, GeneAssessment] = {}
    by_symbol: Dict[str, GeneAssessment] = {}
    ignored: Dict[str, int] = {}
    for record in records:
        # Uniqueness is checked over the whole file, before any filtering.
        symbol = record.gene.symbol.upper()
        if symbol in by_symbol or (record.gene.hgnc_id and record.gene.hgnc_id in by_hgnc):
            raise AssessmentFileError(
                f"{path}: more than one assessment for {record.gene.hgnc_id or symbol}"
            )
        by_symbol[symbol] = record
        if record.gene.hgnc_id:
            by_hgnc[record.gene.hgnc_id] = record

    def drop(record: GeneAssessment, reason: str) -> None:
        ignored[reason] = ignored.get(reason, 0) + 1
        by_symbol.pop(record.gene.symbol.upper(), None)
        if record.gene.hgnc_id:
            by_hgnc.pop(record.gene.hgnc_id, None)

    for record in records:
        if record.synthetic and not allow_synthetic:
            drop(record, "synthetic")
        elif require_full_blinding and not _blinding_ok(record, trusted_unknown):
            drop(record, f"blinding_mode:{record.provenance.blinding_mode}")
    return AssessmentIndex(path=path, by_hgnc=by_hgnc, by_symbol=by_symbol, ignored=ignored)


def _blinding_ok(record: GeneAssessment, trusted_unknown: frozenset) -> bool:
    mode = record.provenance.blinding_mode
    if mode == "all_curated_blinded":
        return True
    return mode == "unknown" and record.provenance.producer in trusted_unknown


def _index_settings() -> dict:
    return dict(
        require_full_blinding=settings.assessment_mode_require_full_blinding,
        allow_synthetic=settings.assessment_mode_allow_synthetic,
        allow_unknown_blinding_producers=tuple(
            settings.assessment_mode_allow_unknown_blinding_producers_list
        ),
    )


# path -> ((mtime_ns, size, *index settings), index)
_INDEX_CACHE: Dict[str, Tuple[tuple, AssessmentIndex]] = {}


def get_assessment_index(path: str) -> AssessmentIndex:
    """Load (or reuse) the index for ``path``; reloads when the file changes."""
    try:
        stat = Path(path).stat()
    except OSError as exc:
        raise AssessmentFileError(f"Assessment file not found: {path}") from exc
    signature = (stat.st_mtime_ns, stat.st_size, *_index_settings().values())
    cached = _INDEX_CACHE.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1]
    index = build_index(read_assessments(path), path=path, **_index_settings())
    logger.info(
        "Loaded %d usable gene assessment(s) from %s (ignored: %s)", len(index), path, index.ignored or "none"
    )
    _INDEX_CACHE[path] = (signature, index)
    return index


def load_assessment_index_for_run() -> Tuple[Optional[AssessmentIndex], Optional[str]]:
    """(index, run warning). (None, None) when assessment mode is off.

    A configured-but-unusable file degrades to the normal pipeline for every
    gene, with a run-level warning, instead of failing the whole run.
    """
    if not settings.assessment_mode_enabled:
        return None, None
    path = settings.assessment_mode_file.strip()
    if not path:
        logger.error("ASSESSMENT_MODE_ENABLED is set but ASSESSMENT_MODE_FILE is empty")
        return None, "Assessment mode is enabled but no assessment file is configured; normal pipeline used."
    try:
        return get_assessment_index(path), None
    except AssessmentFileError as exc:
        logger.error("Assessment file unusable, falling back to the normal pipeline: %s", exc)
        return None, "Assessment file could not be loaded; normal pipeline used for every gene."


# --- MySQL source (ASSESSMENT_MODE_SOURCE=mysql) ---------------------------------


def _policy_settings() -> tuple:
    return (
        settings.oncotagger_reuse_min_class,
        settings.oncotagger_evidence_min_class,
        settings.oncotagger_evidence_min_score,
    )


def apply_oncotagger_policy(
    index: AssessmentIndex, metadata: Dict[str, tuple[str, str, Optional[float]]]
) -> AssessmentIndex:
    """Tier every OncoTagger record of ``index`` (src/pipeline/oncotagger_policy.py).

    IGNORE records are removed (counted as ``oncotagger_ignored:<class>``, or
    ``oncotagger_ignored:<class>:score`` when only the score filter excluded
    them); EVIDENCE records stay, tagged in ``tiers``. Records of other
    producers are left exactly as they are. Metadata contains the stored class,
    export ID and score, keyed by assessment ID.
    """
    from src.pipeline import oncotagger_policy as policy

    reuse_min, evidence_min, min_score = _policy_settings()
    by_hgnc, by_symbol = dict(index.by_hgnc), dict(index.by_symbol)
    ignored, tiers = dict(index.ignored), {}
    for record in list(index.by_symbol.values()):
        if record.provenance.producer != policy.PRODUCER:
            continue
        final_class, export_id, score = metadata[record.assessment_id]
        headline = policy.headline(record)
        if headline != final_class:
            logger.warning("OncoTagger assessment %s export %s: record headline %r differs from final_class %r",
                           record.assessment_id, export_id, headline, final_class)
        tier = policy.tier(
            final_class,
            score,
            reuse_min_class=reuse_min,
            evidence_min_class=evidence_min,
            evidence_min_score=min_score,
        )
        if tier == policy.IGNORE:
            unscored = policy.tier(
                final_class,
                None,
                reuse_min_class=reuse_min,
                evidence_min_class=evidence_min,
                evidence_min_score=None,
            )
            reason = f"oncotagger_ignored:{final_class or 'unknown_class'}"
            if unscored != policy.IGNORE:
                reason += ":score"
            ignored[reason] = ignored.get(reason, 0) + 1
            by_symbol.pop(record.gene.symbol.upper(), None)
            if record.gene.hgnc_id:
                by_hgnc.pop(record.gene.hgnc_id, None)
        elif tier == policy.EVIDENCE:
            tiers[record.assessment_id] = tier
    return AssessmentIndex(
        path=index.path, by_hgnc=by_hgnc, by_symbol=by_symbol, ignored=ignored, tiers=tiers
    )

# producer -> (signature, index); the signature changes whenever an import swaps rows in.
_DB_INDEX_CACHE: Dict[str, Tuple[tuple, AssessmentIndex]] = {}


async def get_db_assessment_index(producer: str) -> AssessmentIndex:
    """Index of ``producer``'s rows in gene_assessments (src/pipeline/assessment_store.py).

    Raises AssessmentFileError when the table cannot be read, holds no rows for
    the producer, or holds invalid records (the same all-or-nothing rule as a file).
    """
    from src.pipeline.assessment_store import AssessmentStore

    try:
        store = await AssessmentStore.create()
    except Exception as exc:
        raise AssessmentFileError(f"gene_assessments unreachable: {type(exc).__name__}") from exc
    source = f"mysql:{store.table}?producer={producer}"
    try:
        try:
            signature = (
                *await store.snapshot_signature(producer),
                *_index_settings().values(),
                *(_policy_settings() if producer == "oncotagger" else ()),
            )
        except Exception as exc:
            raise AssessmentFileError(f"{source}: unreadable ({type(exc).__name__})") from exc
        if not signature[0]:
            raise AssessmentFileError(f"{source}: no records")
        cached = _DB_INDEX_CACHE.get(producer)
        if cached is not None and cached[0] == signature:
            return cached[1]
        try:
            metadata = {}
            if producer == "oncotagger":
                rows = await store.fetch_oncotagger_rows(producer)
                records = [row[0] for row in rows]
                metadata = {record.assessment_id: (final_class, export_id, score)
                            for record, final_class, export_id, score in rows}
            else:
                records = await store.fetch_records(producer)
        except ValidationError as exc:
            raise AssessmentFileError(f"{source}: a stored record is not a valid gene assessment") from exc
        except Exception as exc:
            raise AssessmentFileError(f"{source}: unreadable ({type(exc).__name__})") from exc
    finally:
        await store.close()
    index = build_index(records, path=source, **_index_settings())
    if producer == "oncotagger":
        index = apply_oncotagger_policy(index, metadata)
    logger.info(
        "Loaded %d usable gene assessment(s) from %s (ignored: %s)", len(index), source, index.ignored or "none"
    )
    _DB_INDEX_CACHE[producer] = (signature, index)
    return index


async def load_assessment_index_for_run_async() -> Tuple[Optional[AssessmentIndex], Optional[str]]:
    """Like load_assessment_index_for_run, honouring ASSESSMENT_MODE_SOURCE.

    "file" (default) is exactly load_assessment_index_for_run. "mysql" reads the
    gene_assessments table; if that is unreachable, empty or invalid it falls
    back to ASSESSMENT_MODE_FILE (when set), with a run warning either way.
    """
    if not settings.assessment_mode_enabled:
        return None, None
    if settings.assessment_mode_source != "mysql":
        return load_assessment_index_for_run()
    try:
        return await get_db_assessment_index(settings.assessment_mode_db_producer), None
    except AssessmentFileError as exc:
        logger.error("Assessment table unusable: %s", exc)
    if not settings.assessment_mode_file.strip():
        return None, "Assessment table could not be loaded; normal pipeline used for every gene."
    index, warning = load_assessment_index_for_run()
    if index is None:
        return None, warning
    return index, "Assessment table could not be loaded; the assessment file was used instead."
