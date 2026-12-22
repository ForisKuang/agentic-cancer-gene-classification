"""Load and index external gene assessments (docs/gene-assessment-format.md).

Only used when settings.assessment_mode_enabled is on; with the flag off
``load_assessment_index_for_run`` returns immediately without touching the
filesystem.

A file is validated as a whole: one malformed record, mixed schema versions or
two records for the same gene make the whole file unusable (a partially
applied release would silently mix verdicts from different runs).

A run reading MySQL fetches and validates only its own genes' rows
(:func:`read_db_assessment_index`), never the whole table.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import os
import weakref
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Iterable, List, Optional, Tuple

from pydantic import ValidationError

from src.config import settings
from src.models.gene_assessment import GeneAssessment
from src.models.schema import ResolvedGene

if TYPE_CHECKING:
    from src.pipeline.assessment_store import AssessmentSnapshot

logger = logging.getLogger(__name__)


class AssessmentFileError(RuntimeError):
    """The configured assessment file is missing, unreadable or invalid."""


class AssessmentScoresError(AssessmentFileError):
    """ONCOTAGGER_EVIDENCE_MIN_SCORE is set but the file's scores sidecar is malformed or unreadable.

    Absent scores (no sidecar, no row, a blank value) are not an error: they are
    NULL scores, as in MySQL (:func:`apply_oncotagger_policy`)."""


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
    # run warning: the score filter is on but no evidence-class record has a score
    scores_warning: Optional[str] = None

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


# path -> (signature, index): file and scores-sidecar stat, index and policy settings
_INDEX_CACHE: Dict[str, Tuple[tuple, AssessmentIndex]] = {}


def get_assessment_index(path: str) -> AssessmentIndex:
    """Load (or reuse) the index for ``path``; reloads when the file changes."""
    try:
        stat = Path(path).stat()
    except OSError as exc:
        raise AssessmentFileError(f"Assessment file not found: {path}") from exc
    signature = (
        stat.st_mtime_ns, stat.st_size, _scores_stat(path), *_index_settings().values(), *_policy_settings()
    )
    cached = _INDEX_CACHE.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1]
    index = build_index(read_assessments(path), path=path, **_index_settings())
    index = apply_oncotagger_policy(index, _file_metadata(index, path))
    logger.info(
        "Loaded %d usable gene assessment(s) from %s (ignored: %s)", len(index), path, index.ignored or "none"
    )
    _INDEX_CACHE[path] = (signature, index)
    return index


def load_assessment_index_for_run() -> Tuple[Optional[AssessmentIndex], Optional[str]]:
    """(index, run warning). (None, None) when assessment mode is off.

    A configured-but-unusable file degrades to the normal pipeline for every
    gene, with a run-level warning, instead of failing the whole run. An index
    can also come with a warning (``scores_warning``).
    """
    if not settings.assessment_mode_enabled:
        return None, None
    path = settings.assessment_mode_file.strip()
    if not path:
        logger.error("ASSESSMENT_MODE_ENABLED is set but ASSESSMENT_MODE_FILE is empty")
        return None, "Assessment mode is enabled but no assessment file is configured; normal pipeline used."
    try:
        index = get_assessment_index(path)
        return index, index.scores_warning
    except AssessmentScoresError as exc:
        logger.error("Assessment scores unusable, falling back to the normal pipeline: %s", exc)
        return None, (
            "ONCOTAGGER_EVIDENCE_MIN_SCORE is set but the assessment file's central scores could not be "
            "loaded; normal pipeline used for every gene."
        )
    except AssessmentFileError as exc:
        logger.error("Assessment file unusable, falling back to the normal pipeline: %s", exc)
        return None, "Assessment file could not be loaded; normal pipeline used for every gene."


# --- OncoTagger class policy (file and MySQL sources) ------------------------------


def _policy_settings() -> tuple:
    return (
        settings.oncotagger_reuse_min_class,
        settings.oncotagger_evidence_min_class,
        settings.oncotagger_evidence_min_score,
    )


def apply_oncotagger_policy(
    index: AssessmentIndex,
    metadata: Dict[str, tuple[str, str, Optional[float]]],
    *,
    whole_export: bool = True,
) -> AssessmentIndex:
    """Tier every OncoTagger record of ``index`` (src/pipeline/oncotagger_policy.py).

    IGNORE records are removed (counted as ``oncotagger_ignored:<class>``, or
    ``oncotagger_ignored:<class>:score`` when only the score filter excluded
    them); EVIDENCE records stay, tagged in ``tiers``. Records of other
    producers are left exactly as they are. Metadata contains the class, export
    ID and central score, keyed by assessment ID: the stored columns for MySQL,
    :func:`_file_metadata` for a file. This is the only place the policy is applied.

    Under a score filter a record without a score is ignored on its own; every
    other record keeps its route. If that is every evidence-class record, the
    filter has silently switched the evidence tier off, so ``scores_warning`` says so.
    That is a statement about the export: pass ``whole_export=False`` when ``index``
    holds only some of its records, and no ``scores_warning`` is derived.
    """
    from src.pipeline import oncotagger_policy as policy

    reuse_min, evidence_min, min_score = _policy_settings()
    by_hgnc, by_symbol = dict(index.by_hgnc), dict(index.by_symbol)
    ignored, tiers = dict(index.ignored), {}
    evidence_class = unscored_evidence = 0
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
        unfiltered = policy.tier(
            final_class,
            None,
            reuse_min_class=reuse_min,
            evidence_min_class=evidence_min,
            evidence_min_score=None,
        )
        if unfiltered == policy.EVIDENCE:
            evidence_class += 1
            unscored_evidence += score is None
        if tier == policy.IGNORE:
            reason = f"oncotagger_ignored:{final_class or 'unknown_class'}"
            if unfiltered != policy.IGNORE:
                reason += ":score"
            ignored[reason] = ignored.get(reason, 0) + 1
            by_symbol.pop(record.gene.symbol.upper(), None)
            if record.gene.hgnc_id:
                by_hgnc.pop(record.gene.hgnc_id, None)
        elif tier == policy.EVIDENCE:
            tiers[record.assessment_id] = tier
    scores_warning = None
    if min_score is not None and whole_export:
        scores_warning = _missing_scores_warning(index.path, evidence_class, unscored_evidence)
    return AssessmentIndex(
        path=index.path, by_hgnc=by_hgnc, by_symbol=by_symbol, ignored=ignored, tiers=tiers,
        scores_warning=scores_warning,
    )


def _missing_scores_warning(path: str, evidence_class: int, unscored: int) -> Optional[str]:
    """The run warning, if any, for an export with ``unscored`` of its ``evidence_class``
    evidence-class records lacking a score while the score filter is on."""
    if not unscored:
        return None
    logger.warning("%s: ONCOTAGGER_EVIDENCE_MIN_SCORE is set but %d of %d evidence-class OncoTagger "
                   "record(s) have no central score; those are ignored", path, unscored, evidence_class)
    if unscored < evidence_class:
        return None
    return (
        "ONCOTAGGER_EVIDENCE_MIN_SCORE is set but no evidence-class OncoTagger record has a central "
        "score, so none was used as evidence; those genes got the normal pipeline."
    )


def _scores_stat(path: str) -> Optional[tuple]:
    """Cache-signature part for the scores sidecar; None when the score filter is off."""
    from src.pipeline.oncotagger_policy import scores_path

    if settings.oncotagger_evidence_min_score is None:
        return None
    try:
        stat = scores_path(path).stat()
    except OSError:
        return ()
    return stat.st_mtime_ns, stat.st_size


def _file_metadata(index: AssessmentIndex, path: str) -> Dict[str, tuple[Optional[str], str, Optional[float]]]:
    """apply_oncotagger_policy's metadata for the OncoTagger records of a file.

    The class is the record's own headline (None unless it is exactly one known
    class; never derived from the bucket). Scores come from the sidecar, and only
    when the score filter is set and a record is in the evidence class range. A
    score the file does not supply (no sidecar, no row for the record, a blank
    value) is None, like a NULL in MySQL, and apply_oncotagger_policy ignores
    that record only. A sidecar that exists but is malformed or unreadable
    raises AssessmentScoresError: its values cannot be trusted.
    """
    from src.pipeline import oncotagger_policy as policy

    reuse_min, evidence_min, min_score = _policy_settings()
    records = [r for r in index.by_symbol.values() if r.provenance.producer == policy.PRODUCER]
    classes = {r.assessment_id: policy.headline(r) for r in records}
    scores: Dict[str, Optional[float]] = {}
    needed = [] if min_score is None else [
        assessment_id for assessment_id, final_class in classes.items()
        if policy.tier(final_class, None, reuse_min_class=reuse_min, evidence_min_class=evidence_min,
                       evidence_min_score=None) == policy.EVIDENCE
    ]
    if needed:
        sidecar = policy.scores_path(path)
        try:
            scores = policy.read_scores(sidecar)
        except FileNotFoundError:
            logger.warning("No scores sidecar %s; write it with oncotagger_import --write-scores", sidecar)
        except (OSError, ValueError) as exc:
            raise AssessmentScoresError(
                f"ONCOTAGGER_EVIDENCE_MIN_SCORE is set but {sidecar} is not usable ({exc}); write it with "
                "oncotagger_import --write-scores, or unset the score filter"
            ) from exc
        else:
            missing = [assessment_id for assessment_id in needed if assessment_id not in scores]
            if missing:
                logger.warning("%s has no row for %d evidence-class record(s) of %s, first %s; it may belong "
                               "to another export", sidecar, len(missing), path, missing[0])
    return {
        r.assessment_id: (classes[r.assessment_id], r.provenance.run_id.split(":")[0], scores.get(r.assessment_id))
        for r in records
    }


# --- MySQL source (ASSESSMENT_MODE_SOURCE=mysql) ---------------------------------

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


# A run waits at most this long for the table before using the normal pipeline.
_DB_READ_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True)
class _ExportFacts:
    """What a run must know about the whole export, beyond its own genes' rows."""

    has_duplicate_genes: bool
    scores_warning: Optional[str]


# source -> (signature, facts): computed in SQL once per published export and settings.
_DB_FACTS_CACHE: Dict[str, Tuple[tuple, _ExportFacts]] = {}
# An asyncio.Lock binds to one event loop, so one of each kind per loop.
_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _lock(name: str) -> asyncio.Lock:
    locks = _LOCKS.setdefault(asyncio.get_running_loop(), {})
    return locks.setdefault(name, asyncio.Lock())


async def _export_facts(snapshot: "AssessmentSnapshot", source: str, producer: str) -> _ExportFacts:
    """Facts of the export ``snapshot`` reads, from the cache when it is unchanged."""
    signature = (
        *snapshot.signature,
        *_index_settings().values(),
        *(_policy_settings() if producer == "oncotagger" else ()),
    )
    cached = _DB_FACTS_CACHE.get(source)
    if cached is not None and cached[0] == signature:
        return cached[1]
    warning = None
    if producer == "oncotagger" and settings.oncotagger_evidence_min_score is not None:
        warning = _missing_scores_warning(source, *await _evidence_score_counts(snapshot, producer))
    facts = _ExportFacts(await snapshot.has_duplicate_genes(), warning)
    _DB_FACTS_CACHE[source] = (signature, facts)
    return facts


async def _evidence_score_counts(snapshot: "AssessmentSnapshot", producer: str) -> Tuple[int, int]:
    """(evidence-class records, those without a score), as apply_oncotagger_policy counts them."""
    from src.config import ONCOTAGGER_CLASS_ORDER
    from src.pipeline import oncotagger_policy as policy

    reuse_min, evidence_min, _min_score = _policy_settings()
    blinding_modes = None
    if settings.assessment_mode_require_full_blinding:
        trusted = producer in settings.assessment_mode_allow_unknown_blinding_producers_list
        blinding_modes = ["all_curated_blinded", *(["unknown"] if trusted else [])]
    return await snapshot.score_counts(
        [c for c in ONCOTAGGER_CLASS_ORDER
         if policy.tier(c, None, reuse_min_class=reuse_min, evidence_min_class=evidence_min,
                        evidence_min_score=None) == policy.EVIDENCE],
        allow_synthetic=settings.assessment_mode_allow_synthetic,
        blinding_modes=blinding_modes,
    )


async def _read_genes(producer: str, genes: Iterable[ResolvedGene]) -> Tuple[str, _ExportFacts, list]:
    """(source, export facts, parsed rows of ``genes``), all from one published export."""
    from src.pipeline.assessment_store import AssessmentStore, parse_rows

    # The keys AssessmentIndex.lookup uses. Aliases and previous symbols were already
    # resolved to the canonical symbol and HGNC ID by normalization.
    usable = [g for g in genes if g.resolved and not g.unresolvable]
    symbols = {g.canonical_symbol.upper() for g in usable if g.canonical_symbol}
    hgnc_ids = {g.hgnc_id for g in usable if g.hgnc_id}
    try:
        store = await AssessmentStore.create()
    except Exception as exc:
        raise AssessmentFileError(f"gene_assessments unreachable: {type(exc).__name__}") from exc
    source = f"mysql:{store.table}?producer={producer}"
    try:
        async with store.read_snapshot(producer) as snapshot:
            if snapshot.signature is None:
                raise AssessmentFileError(f"{source}: no records")
            facts = await _export_facts(snapshot, source, producer)
            raw = [] if facts.has_duplicate_genes else await snapshot.fetch_rows(symbols, hgnc_ids)
        # The transaction is over: parsing never delays an import.
        return source, facts, await asyncio.to_thread(parse_rows, raw)
    except ValidationError as exc:
        raise AssessmentFileError(f"{source}: a stored record is not a valid gene assessment") from exc
    except AssessmentFileError:
        raise
    except Exception as exc:
        raise AssessmentFileError(f"{source}: unreadable ({type(exc).__name__})") from exc
    finally:
        await store.close()


async def read_db_assessment_index(producer: str, genes: Iterable[ResolvedGene]) -> AssessmentIndex:
    """The part of ``producer``'s table one run needs: an index whose lookup of each of
    ``genes`` equals the whole table's.

    Reads those rows by indexed key in one snapshot, so a run never mixes two
    exports, and validates them in a worker thread. Rules about the whole export (no
    two records for one gene, the missing-scores warning) are checked in SQL.
    A record that does not validate rejects the table for the runs that need it;
    the importer validates every record before publishing.
    Raises AssessmentFileError like get_db_assessment_index.
    """
    async def read() -> Tuple[str, _ExportFacts, list]:
        # One run at a time (tens of ms each): simultaneous runs would pile their work onto
        # the same event-loop turn, and each compute the export facts.
        async with _lock("table"):
            return await _read_genes(producer, genes)

    try:
        source, facts, rows = await asyncio.wait_for(read(), timeout=_DB_READ_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise AssessmentFileError(f"gene_assessments: no answer in {_DB_READ_TIMEOUT_SECONDS:g} s") from exc
    if facts.has_duplicate_genes:
        raise AssessmentFileError(f"{source}: more than one assessment for a gene")
    index = build_index([row[0] for row in rows], path=source, **_index_settings())
    if producer == "oncotagger":
        metadata = {record.assessment_id: tuple(rest) for record, *rest in rows}
        index = apply_oncotagger_policy(index, metadata, whole_export=False)
    logger.info("Read %d usable gene assessment(s) for this run from %s (ignored: %s)",
                len(index), source, index.ignored or "none")
    return replace(index, scores_warning=facts.scores_warning)


async def load_assessment_index_for_run_async(
    genes: Optional[Iterable[ResolvedGene]] = None,
) -> Tuple[Optional[AssessmentIndex], Optional[str]]:
    """Like load_assessment_index_for_run, honouring ASSESSMENT_MODE_SOURCE.

    ``genes`` are the run's resolved genes: from MySQL only their records are read.
    Without them the whole table is loaded and kept in memory (hundreds of MiB for a
    full OncoTagger export), which a server must not do.

    "file" (default) is exactly load_assessment_index_for_run. "mysql" reads the
    gene_assessments table; if that is unreachable, empty or invalid it falls
    back to ASSESSMENT_MODE_FILE (when set), with a run warning either way.
    """
    if not settings.assessment_mode_enabled:
        return None, None
    if settings.assessment_mode_source != "mysql":
        return load_assessment_index_for_run()
    try:
        producer = settings.assessment_mode_db_producer
        if genes is None:
            index = await get_db_assessment_index(producer)
        else:
            index = await read_db_assessment_index(producer, genes)
        return index, index.scores_warning
    except AssessmentFileError as exc:
        logger.error("Assessment table unusable: %s", exc)
    if not settings.assessment_mode_file.strip():
        return None, "Assessment table could not be loaded; normal pipeline used for every gene."
    async with _lock("file"):  # concurrent runs parse the file once, off the event loop
        index, warning = await asyncio.to_thread(load_assessment_index_for_run)
    if index is None:
        return None, warning
    fallback = "Assessment table could not be loaded; the assessment file was used instead."
    return index, f"{fallback} {warning}" if warning else fallback
