"""Convert an OncoTagger export tarball into ``gene-assessment/1`` records.

Input: ``oncotagger_outputs_<YYYYMMDD>.tar.gz`` (about 374 MB compressed, 2.7 GB
uncompressed) with one top directory ``oncotagger_outputs_<YYYYMMDD>/``:

- ``triage/classes/triage.tsv``: the FINAL class per gene. Its ``headline``
  column (Ia, Ib, IIa, IIb, IIIa, IIIb, IIIc, IV) is authoritative and can
  disagree with the ``bucket`` inside the gene record; the headline always wins.
- ``triage/gene_records/{protein_coding,ncrna,pseudogene}/genes/<GENE>.json``:
  one JSON object per gene (~43,700 of them).
- ``triage/gene_records/manifest.tsv``: gene, subfolder, source_run, class.
- ``triage/scores/scores.tsv`` (optional): per-gene stream 1, stream 2 and
  central scores. They are NOT part of the gene-assessment/1 record: they
  travel beside it (:class:`GeneScores`, :func:`iter_scored_assessments`) into
  the ``gene_assessments`` score columns and, with ``--write-scores``, the
  central score into the JSONL's ``<out>.scores.tsv`` sidecar. See :func:`_score_columns` for
  the accepted headers and "Scores" in src/pipeline/assessment_store.py for
  what they mean.
- ``tags/`` and ``site/``: never read. Tag calls partly reflect curated
  knowledge (OncoKB); nothing from them may reach a rule-based decision.

Streaming and memory
--------------------
The archive is read with ``tarfile`` mode ``"r|gz"`` (forward-only stream);
nothing is extracted to disk. The small TSVs may come AFTER the gene records
in the archive, so conversion makes TWO sequential passes over the compressed
file:

1. pass 1 reads ``triage.tsv``, ``manifest.tsv`` and ``scores.tsv`` into dicts keyed by gene
   (~44k short rows, a few MB) and parses each gene record, one at a time, only
   to collect the export-wide set of retracted PMIDs (a handful of strings);
2. pass 2 streams the gene records again and converts them, holding one record
   at a time.

Peak memory is therefore the two TSV dicts, the retracted-PMID set and one
gene record, independent of archive size. Decompressing and parsing twice
costs CPU, not memory.

A two-pass read needs a re-readable source that cannot change: the SHA-256 is
what an operator accepts and what the ledger records, so both passes must read
exactly the bytes that were hashed. Every source, a local path as well as a
non-seekable stream (e.g. an HTTP download), is therefore first spooled, still
compressed, to a private temporary file in fixed-size chunks while its SHA-256
is computed (:func:`materialize`), and only that copy is read afterwards. Disk
use is the compressed size, memory one chunk.
Buffering only the TSVs instead would be unbounded in the worst case (they
can follow 2.7 GB of gene records), so it is not offered.

Mapping (docs/gene-assessment-format.md, "Mapping from OncoTagger")
------------------------------------------------------------------
- bucket: ``headline`` from classes/triage.tsv (Ia/Ib -> I, IIa/IIb -> II,
  IIIa-c -> III, IV); rule text and supporting IDs from ``four_class``. The
  exact headline is ``decisions.bucket.subtypes == [headline]`` (always one
  element; the record's own subtypes are never added) and is what
  ``gene_assessments.final_class`` stores.
- levels: highest level per (OncoTree L1 code, category) from
  ``per_cancer_type_level1``; supporting IDs from ``basis[<level>]``. OncoTagger
  does not record IDs per (cancer type, level), so the IDs are the level's IDs
  across all cancer types; the rule text says so and keeps ``basis_detail``
  source/rule so drug-label-driven alterations stay traceable.
- gene-wide levels: the record's ``levels`` block (highest_*_level,
  functional_level) becomes ``LevelDecision`` entries with
  ``cancer_type: null``; functional_direction, headline_level, gate_pass and
  flags are kept in their rule text.

Completeness
------------
An export is all-or-nothing: any gene record that cannot be converted
(unparseable JSON, no or unknown headline, a malformed HGNC ID, a record the
model rejects, a gene missing from triage.tsv or a triage.tsv gene without a
record) raises :class:`GeneReconcileError`, so nothing is written or loaded.
The only tolerated skip is an exact duplicate (the same gene record member
bytes in two places); a copy that differs in any byte is a conflicting
duplicate and an error. In the TSVs, a gene row repeated with identical values
is ignored, conflicting rows for one gene are an error, and a repeated TSV
member is accepted only if byte-identical.
- actionable: the export has no actionability field -> ``null`` (not decided).
- provenance: run_id/model_id from the record (manifest ``source_run`` as a
  fallback) and the export ID. Fields the export lacks are ``"unknown"``,
  never guessed (docs/gene-assessment-format.md#unknown-provenance).
- retracted abstracts (export-wide: a PMID any record marks as retracted is
  treated as retracted in every gene; collected in pass 1) are dropped from
  ``pmids_considered``, from every
  supporting-ID list, from ``basis_detail`` (an entry that cites a retracted ID
  is dropped whole, so none of its text is rendered) and from the alias-noise
  flagged call (:func:`is_retracted_item`).
- ``reviewed`` entries whose free-text note mentions an alias and the triage
  ``driver`` column are kept only as ``flagged_calls`` (never consumed).

CLI::

    python -m src.pipeline.oncotagger_import --tarball <path> --out <file.jsonl> [--write-scores]
    python -m src.pipeline.oncotagger_import --tarball <path> --load-mysql
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import decimal
import hashlib
import io
import json
import logging
import os
import re
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Any, Dict, Iterable, Iterator, List, Optional, Tuple

from pydantic import ValidationError

from src.config import settings
from src.models.gene_assessment import LEVEL_LADDERS, UNKNOWN, GeneAssessment

logger = logging.getLogger(__name__)

PRODUCER = "oncotagger"
EXPORT_NAME_RE = re.compile(r"^oncotagger_outputs_(?P<date>[0-9]{8})\.tar\.gz$")
_TOP_DIR_RE = re.compile(r"^oncotagger_outputs_(?P<date>[0-9]{8})$")
TRIAGE_TSV = "triage/classes/triage.tsv"
MANIFEST_TSV = "triage/gene_records/manifest.tsv"
SCORES_TSV = "triage/scores/scores.tsv"
# The three scores.tsv header variants seen so far (canonical name -> header).
# Exactly these are accepted; anything else is refused, never guessed.
SCORE_HEADER_VARIANTS: Tuple[Dict[str, str], ...] = (
    # older runs (alongside s1_strength, s2_strength, level, label, ...)
    {"stream1_score": "s1_score", "stream2_score": "s2_score", "central_score": "central"},
    # the Dec-3 flat download
    {
        "stream1_score": "stream1_score",
        "stream2_score": "stream2_score",
        "central_score": "central_score",
    },
    # the Dec-10 export
    {
        "stream1_score": "stream1_score_v10",
        "stream2_score": "stream2_score_v10",
        "central_score": "central_score_v10",
    },
)
# A score column of any version, in any case. A *_score stem ends there or goes on with a
# separator, a digit or a "v" ("central_score-new", "s1_score.2"). The bare stem "central" is
# also a plain word, so after any separators only the end, a digit, or v / ver / version
# followed by the end, a digit or a final "next" makes it one ("central.2", "centralVNext");
# any other word is unrelated ("central_vein", "central_verified", "central_scorer").
_SCORE_SHAPED_RE = re.compile(
    r"(?:stream[12]|s[12]|central)[\W_]*score(?:$|[\W_0-9v])"
    r"|central[\W_]*(?:$|[0-9]|v(?:er(?:sion)?)?[\W_]*(?:$|[0-9]|next$))",
    re.IGNORECASE,
)
_SCORE_NULLS = frozenset({"", "na", "nan"})
_GENE_RECORD_RE = re.compile(r"^triage/gene_records/(?P<sub>[^/]+)/genes/(?P<file>[^/]+)\.json$")
SPOOL_CHUNK_BYTES = 1024 * 1024
# A gene record is ~60 KB on average; refuse absurd members instead of reading them.
MAX_GENE_RECORD_BYTES = 64 * 1024 * 1024
MAX_TSV_BYTES = 256 * 1024 * 1024

HEADLINE_TO_BUCKET = {
    "Ia": "I",
    "Ib": "I",
    "IIa": "II",
    "IIb": "II",
    "IIIa": "III",
    "IIIb": "III",
    "IIIc": "III",
    "IV": "IV",
}
_LEVEL_CATEGORY = {
    level: category for category, ladder in LEVEL_LADDERS.items() for level in ladder
}
_ASSESSMENT_ID_UNSAFE = re.compile(r"[^A-Za-z0-9._:-]")
_RULE_MAX = 500


class OncoTaggerExportError(RuntimeError):
    """The tarball is not a usable OncoTagger export."""


class GeneReconcileError(OncoTaggerExportError):
    """One gene could not be converted, so the whole export is refused."""

    def __init__(self, gene: str, reason: str, detail: str = ""):
        super().__init__(f"gene {gene or '?'}: {reason}" + (f" ({detail})" if detail else ""))
        self.gene = gene
        self.reason = reason


@dataclass(frozen=True)
class ExportInfo:
    export_id: str  # oncotagger_outputs_<YYYYMMDD>
    export_date: str  # YYYYMMDD
    file_name: str
    sha256: str


@dataclass
class ConversionStats:
    records: int = 0
    skipped: Dict[str, int] = field(default_factory=dict)
    retracted_pmids_dropped: int = 0
    class_disagreements: int = 0
    levels_without_ids: int = 0
    unrepresentable_ids: int = 0
    unrecognised_levels: int = 0
    genes_without_scores: int = 0
    score_rows_not_in_triage: int = 0

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def as_dict(self) -> Dict[str, Any]:
        return {
            "records": self.records,
            "skipped": dict(sorted(self.skipped.items())),
            "retracted_pmids_dropped": self.retracted_pmids_dropped,
            "class_disagreements": self.class_disagreements,
            "levels_without_ids": self.levels_without_ids,
            "unrepresentable_ids": self.unrepresentable_ids,
            "unrecognised_levels": self.unrecognised_levels,
            "genes_without_scores": self.genes_without_scores,
            "score_rows_not_in_triage": self.score_rows_not_in_triage,
        }


# --- source handling ---------------------------------------------------------


def export_date_from_name(name: str) -> Optional[str]:
    """YYYYMMDD from ``oncotagger_outputs_<YYYYMMDD>.tar.gz`` (any directory), else None."""
    match = EXPORT_NAME_RE.match(PurePosixPath(name).name)
    return match.group("date") if match else None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(SPOOL_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def spool_stream(stream: IO[bytes], directory: Optional[str] = None) -> Tuple[Path, str, int]:
    """Copy a (non-seekable) binary stream to a temp file in fixed-size chunks.

    Returns (path, sha256, size). The caller deletes the file. Memory use is one
    chunk; disk use is the compressed size of the stream.
    """
    digest = hashlib.sha256()
    size = 0
    handle = tempfile.NamedTemporaryFile(
        prefix="oncotagger-export-", suffix=".tar.gz", dir=directory or None, delete=False
    )
    try:
        with handle:
            while True:
                chunk = stream.read(SPOOL_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                handle.write(chunk)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise
    return Path(handle.name), digest.hexdigest(), size


@contextmanager
def materialize(
    source: "str | os.PathLike[str] | IO[bytes]", spool_dir: Optional[str] = None
) -> Iterator[Tuple[Path, str]]:
    """Yield (re-readable private copy, sha256) for a path or a binary stream.

    The source is read once, into a temp file (deleted on exit) hashed as it is
    written. A path is copied too: the file there can be replaced or overwritten
    (say, by a download still running) after hashing or between the converter's
    two passes, and the copy cannot.
    """
    if isinstance(source, (str, os.PathLike)):
        path = Path(source)
        if not path.is_file():
            raise OncoTaggerExportError(f"Export tarball not found: {path}")
        with open(path, "rb") as stream:
            spooled, digest, _size = spool_stream(stream, spool_dir)
        logger.info("Reading %s from the private copy %s", path, spooled)
        path = spooled
    else:
        path, digest, _size = spool_stream(source, spool_dir)
    try:
        yield path, digest
    finally:
        path.unlink(missing_ok=True)


def _relative_member_name(name: str) -> Optional[str]:
    """Member path below the ``oncotagger_outputs_<date>/`` top directory."""
    parts = PurePosixPath(name.lstrip("./")).parts if name else ()
    if len(parts) < 2 or not _TOP_DIR_RE.match(parts[0]):
        return None
    if any(part in ("..", "") for part in parts):
        return None
    return "/".join(parts[1:])


def _iter_members(path: Path) -> Iterator[Tuple[str, tarfile.TarFile, tarfile.TarInfo]]:
    """Forward-only walk over regular files: (relative name, archive, member).

    Calls ``TarFile.next()`` and then ``TarFile.members.clear()`` after every
    header. ``next()`` appends each header it reads to ``TarFile.members``, also
    when the archive is opened with mode ``"r|gz"`` (checked on CPython 3.11.14,
    3.12.12 and 3.14.2), so without the clear the list would hold all 43k+
    TarInfo objects; iterating the TarFile itself would also index into that
    list. (3.14's ``TarFile(stream=True)`` constructor flag, which skips the
    caching, is a different thing from the ``"|"`` modes: ``tarfile.open`` does
    not set it for them.)
    """
    try:
        with tarfile.open(path, mode="r|gz") as archive:
            while True:
                member = archive.next()
                archive.members.clear()
                if member is None:
                    break
                if not member.isfile():
                    continue
                relative = _relative_member_name(member.name)
                if relative is None:
                    continue
                top = relative.split("/", 1)[0]
                if top in ("tags", "site"):
                    continue  # never read; see module docstring
                yield relative, archive, member
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise OncoTaggerExportError(
            f"{path.name}: unreadable tarball ({type(exc).__name__}: {exc})"
        ) from exc


def _read_member(archive: tarfile.TarFile, member: tarfile.TarInfo, limit: int) -> bytes:
    if member.size > limit:
        raise OncoTaggerExportError(
            f"{member.name}: {member.size} bytes exceeds the {limit}-byte limit"
        )
    handle = archive.extractfile(member)
    if handle is None:
        raise OncoTaggerExportError(f"{member.name}: not a regular file")
    return handle.read()


def _tsv_header(data: bytes, name: str) -> List[str]:
    """The header row of a TSV; column names must be unique (else the export is refused)."""
    header = next(csv.reader(io.StringIO(data.decode("utf-8")), delimiter="\t"), [])
    seen: set = set()
    repeated = sorted({column for column in header if column in seen or seen.add(column)})
    if repeated:
        raise OncoTaggerExportError(
            f"{name}: repeated column name(s) {', '.join(map(repr, repeated))}; "
            "which one counts would be a guess"
        )
    return header


def _read_tsv(
    data: bytes, name: str, key: str, required: Tuple[str, ...] = ()
) -> Dict[str, Dict[str, str]]:
    """Rows keyed by ``key``. Column names must be unique, and every row must have
    exactly as many cells as the header (an explicitly blank cell is fine; a
    missing or extra cell is a GeneReconcileError naming the file and line).
    Fully empty lines are skipped.
    """
    header = _tsv_header(data, name)
    for column in (key, *required):
        if column not in header:
            raise OncoTaggerExportError(f"{name}: no {column!r} column")
    reader = csv.reader(io.StringIO(data.decode("utf-8")), delimiter="\t")
    next(reader, None)
    key_index = header.index(key)
    rows: Dict[str, Dict[str, str]] = {}
    for cells in reader:
        if not cells:
            continue
        if len(cells) != len(header):
            gene = cells[key_index].strip() if key_index < len(cells) else ""
            raise GeneReconcileError(
                gene or name,
                "tsv_row_width",
                f"{name} line {reader.line_num}: {len(cells)} cells, the header has {len(header)}",
            )
        gene = cells[key_index].strip()
        if not gene:
            continue
        values = {k: v.strip() for k, v in zip(header, cells) if k}
        previous = rows.get(gene)
        if previous is None:
            rows[gene] = values
        elif previous != values:
            # Which row is "the" class would be a guess: refuse the export.
            raise OncoTaggerExportError(f"{name}: conflicting duplicate rows for gene {gene!r}")
        # else: an identical repeated row (same values in every column) is
        # tolerated and ignored; it cannot change any decision.
    return rows


# --- record mapping -------------------------------------------------------------


# "Retracted Article: ...", "[RETRACTED ARTICLE] ...", "Retracted Note. ...": the
# label must end there (punctuation, a spaced dash or the end of the title), so
# "Retracted articles in oncology" or "Retracted article citations ..." is not one.
_RETRACTED_TITLE_RE = re.compile(
    r"[\s\[({<\"'*]*retracted\s+(?:article|note)\s*(?:[:.;,\])}>\"'*]|[-\u2013\u2014]\s|$)",
    re.IGNORECASE,
)
# The bracketed label: "[Retracted] ...", "[Retracted: ...]", "[Retracted Publication] ...".
# It must end there too: "[Retracted articles in oncology: a review]" is a translated title.
_RETRACTED_BRACKET_RE = re.compile(
    r"\s*\[\s*retracted(?:\s*(?:[\]:.]|[-\u2013\u2014]\s|$)|\s+(?:paper|publication)\s*\])",
    re.IGNORECASE,
)


def is_retracted_item(item: Dict[str, Any]) -> bool:
    """Whether an ``items.abstracts[]`` entry is a retracted publication.

    In the Dec-10 export the title is the only marker: its abstracts have no
    ``retracted`` field and never the publication type "Retracted Publication".
    ("Retraction Notice" does occur there, on retraction notices as well as on
    some retracted papers, so it is not used.) The other two markers are kept for exports that have them:
    - a ``retracted`` (or ``is_retracted``) boolean;
    - ``publication_types`` / ``pub_types`` containing "Retracted Publication"
      (PubMed's publication type for a retracted article);
    - a title starting with "Retracted:" (any case), the bracketed label
      "[Retracted]" (``_RETRACTED_BRACKET_RE``), or the label "Retracted
      Article" / "Retracted Note" (``_RETRACTED_TITLE_RE``).
    """
    if item.get("retracted") is True or item.get("is_retracted") is True:
        return True
    for key in ("publication_types", "pub_types", "publication_type"):
        values = item.get(key)
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list) and any(
            isinstance(v, str) and v.strip().lower() == "retracted publication" for v in values
        ):
            return True
    title = str(item.get("title") or "")
    return title.lstrip().lower().startswith("retracted:") or bool(
        _RETRACTED_BRACKET_RE.match(title) or _RETRACTED_TITLE_RE.match(title)
    )


def _abstract_items(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = record.get("items")
    abstracts = items.get("abstracts") if isinstance(items, dict) else None
    return [a for a in abstracts if isinstance(a, dict)] if isinstance(abstracts, list) else []


def _record_retracted_pmids(record: Dict[str, Any]) -> set:
    """PMIDs this record's ``items.abstracts`` mark as retracted."""
    found = set()
    for item in _abstract_items(record):
        pmid = _item_pmid(item)
        if pmid is not None and is_retracted_item(item):
            found.add(pmid)
    return found


def _item_pmid(item: Dict[str, Any]) -> Optional[str]:
    raw = item.get("pmid") or item.get("id")
    if raw is None:
        return None
    text = str(raw).strip()
    if text.upper().startswith("PMID:"):
        text = text[5:].strip()
    return text if re.fullmatch(r"[1-9][0-9]{0,9}", text) else None


def _typed_id(raw: Any, stats: ConversionStats) -> Optional[Dict[str, str]]:
    """OncoTagger typed ID -> EvidenceId dict; None for what the format cannot express."""
    if not isinstance(raw, str):
        stats.unrepresentable_ids += 1
        return None
    text = raw.strip()
    prefix, sep, rest = text.partition(":")
    kind = prefix.upper() if sep else ""
    rest = rest.strip()
    evidence: Optional[Dict[str, str]] = None
    if kind == "PMID" and re.fullmatch(r"[1-9][0-9]{0,9}", rest):
        evidence = {"type": "pmid", "id": rest}
    elif kind == "NCT":
        nct = rest if rest.upper().startswith("NCT") else f"NCT{rest}"
        if re.fullmatch(r"NCT[0-9]{8}", nct.upper()):
            evidence = {"type": "nct", "id": nct.upper()}
    elif kind == "CDX" and rest:
        evidence = {"type": "cdx", "id": rest}
    elif kind == "FDAPGX" and rest:
        evidence = {"type": "fda", "id": f"pgx:{rest}"}
    elif kind == "FDA" and rest:
        evidence = {"type": "fda", "id": rest}
    elif re.match(r"https?://\S+$", text):
        evidence = {"type": "url", "id": text}
    elif kind in ("WEB", "URL") and re.match(r"https?://\S+$", rest):
        evidence = {"type": "url", "id": rest}
    if evidence is None or len(evidence["id"]) > 2048:
        # e.g. GL:<source>:<id> (guideline adapters): not representable yet.
        stats.unrepresentable_ids += 1
        return None
    return evidence


_DETAIL_ID_KEYS = (
    "source",
    "source_id",
    "source_ids",
    "id",
    "ids",
    "pmid",
    "pmids",
    "basis",
    "evidence",
    "citation",
    "citations",
    "reference",
    "references",
)
# Keys whose bare numeric value is read as a PMID (besides "PMID:<n>" anywhere).
_BARE_PMID_KEYS = frozenset({"pmid", "pmids", "id", "ids", "source_id", "source_ids"})
_PMID_RE = re.compile(r"[1-9][0-9]{0,9}")
_MAX_REFERENCE_DEPTH = 8


def _referenced_pmids(entry: Any, _depth: int = 0) -> set:
    """PMIDs a basis_detail / reviewed entry cites, in any of the plausible forms.

    Accepted: ``"PMID:<n>"`` (any case, optional spaces) under any of
    ``_DETAIL_ID_KEYS``; a bare number (int or digit string) under a pmid/id
    key (``_BARE_PMID_KEYS``), e.g. a review whose ``id`` is ``"91000009"`` or
    ``91000009``; and the same forms inside nested objects or lists under
    those keys (e.g. ``"evidence": {"pmid": ...}``). A bare number under an
    ``id`` key is treated as a PMID even when it might be another kind of
    number: this set is only used to DROP entries citing a retracted PMID, so a
    collision can only hide an entry, never surface a retracted one.
    """
    found: set = set()
    if _depth > _MAX_REFERENCE_DEPTH:
        return found
    if isinstance(entry, list):
        for value in entry:
            found |= _referenced_pmids(value, _depth + 1)
        return found
    if not isinstance(entry, dict):
        return found
    for key in _DETAIL_ID_KEYS:
        value = entry.get(key)
        values = value if isinstance(value, list) else [value]
        for raw in values:
            if isinstance(raw, (dict, list)):
                found |= _referenced_pmids(raw, _depth + 1)
                continue
            if isinstance(raw, int) and not isinstance(raw, bool):
                raw = str(raw)
            if not isinstance(raw, str):
                continue
            text = raw.strip()
            if text.upper().startswith("PMID"):
                text = text[4:].lstrip(" :").strip()
            elif key not in _BARE_PMID_KEYS:
                continue
            if _PMID_RE.fullmatch(text):
                found.add(text)
    return found


def _live_details(detail: Any, level: str, retracted: set) -> List[Dict[str, Any]]:
    """basis_detail[level] entries that cite no retracted ID (others are dropped whole)."""
    entries = detail.get(level) if isinstance(detail, dict) else None
    return [
        entry
        for entry in entries or []
        if isinstance(entry, dict) and not (_referenced_pmids(entry) & retracted)
    ]


def _detail_text(entries: List[Dict[str, Any]]) -> str:
    return " | ".join(
        f"source={e.get('source')}; rule={e.get('rule')}; alteration={e.get('alteration')}"
        for e in entries
    )


def _evidence(
    raw_ids: Iterable[Any], retracted: set, stats: ConversionStats
) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    seen = set()
    for raw in raw_ids or []:
        evidence = _typed_id(raw, stats)
        if evidence is None:
            continue
        if evidence["type"] == "pmid" and evidence["id"] in retracted:
            continue
        key = (evidence["type"], evidence["id"])
        if key not in seen:
            seen.add(key)
            out.append(evidence)
    return out


def _flatten_basis(basis: Any) -> List[Any]:
    if isinstance(basis, dict):
        return [raw for values in basis.values() if isinstance(values, list) for raw in values]
    if isinstance(basis, list):
        return list(basis)
    return []


def _clip(text: str, limit: int = _RULE_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _strings(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if isinstance(v, (str, int)) and str(v).strip()]
    if isinstance(value, dict):
        return [str(k).strip() for k in value if str(k).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def alias_noise_reviews(
    record: Dict[str, Any], retracted: frozenset = frozenset()
) -> List[Dict[str, Any]]:
    """``reviewed`` entries whose review mentions an alias, as annotations only.

    The Dec-10 export has no structured alias-noise marker: a review holds only
    directness, design_fit, independence, overstatement and a free-text
    ``note``. A note with the word "alias" may report a wrong match or
    confirm a right one, so it can never justify dropping anything. The result goes only
    into ``flagged_calls``; no evidence ID, level or class depends on it. An
    explicit ``alias_noise`` / ``alias_mismatch`` boolean is also accepted, for
    an export that adds one, with the same effect.
    """
    flagged = []
    for entry in record.get("reviewed") or []:
        if not isinstance(entry, dict) or (_referenced_pmids(entry) & retracted):
            continue
        review = entry.get("review") if isinstance(entry.get("review"), dict) else {}
        note = str(review.get("note") or "")
        marked = any(
            source.get(key) is True
            for source in (entry, review)
            for key in ("alias_noise", "alias_mismatch")
        )
        if marked or "alias" in note.lower():
            flagged.append(
                {
                    "source": entry.get("source"),
                    "id": entry.get("id"),
                    "note": _clip(note, 300) if note else None,
                }
            )
    return flagged


def _levels(record: Dict[str, Any], retracted: set, stats: ConversionStats) -> List[Dict[str, Any]]:
    per_type = record.get("per_cancer_type_level1") or {}
    level_block = record.get("levels") if isinstance(record.get("levels"), dict) else {}
    basis = record.get("basis") or level_block.get("basis") or {}
    detail = record.get("basis_detail") or level_block.get("basis_detail") or {}
    if not isinstance(per_type, dict):
        per_type = {}
    if not isinstance(basis, dict):
        basis = {}
    decisions = []
    for cancer_type in sorted(per_type):
        best: Dict[str, str] = {}
        for level in per_type.get(cancer_type) or []:
            category = _LEVEL_CATEGORY.get(str(level))
            if category is None:
                continue  # *_candidate, blocked, web_* ...: not decisions
            ladder = LEVEL_LADDERS[category]
            if category not in best or ladder.index(level) < ladder.index(best[category]):
                best[category] = str(level)
        for category in LEVEL_LADDERS:
            if category not in best:
                continue
            level = best[category]
            ids = _evidence(basis.get(level) or [], retracted, stats)
            if not ids:
                stats.levels_without_ids += 1
                continue
            sources = _live_details(detail, level, retracted)
            rule = (
                f"OncoTagger level {level} for {cancer_type} (per_cancer_type_level1). Supporting IDs "
                f"are the export's level-{level} basis across all cancer types (not recorded per "
                "cancer type)."
            )
            if sources:
                rule += " basis_detail: " + _detail_text(sources)
            decisions.append(
                {
                    "cancer_type": str(cancer_type),
                    "category": category,
                    "level": level,
                    "rule": _clip(rule),
                    "supporting_ids": ids,
                }
            )
    return decisions + _gene_wide_levels(level_block, basis, detail, retracted, stats)


# levels block key -> category of the gene-wide (not cancer-type-specific) level
_GENE_WIDE_KEYS = (
    ("highest_sensitive_level", "sensitivity"),
    ("highest_resistance_level", "resistance"),
    ("highest_diagnostic_level", "diagnostic"),
    ("highest_prognostic_level", "prognostic"),
    ("functional_level", "functional"),
)


def _gene_wide_levels(
    level_block: Dict[str, Any],
    basis: Dict[str, Any],
    detail: Any,
    retracted: set,
    stats: ConversionStats,
) -> List[Dict[str, Any]]:
    """The record's gene-wide highest levels as LevelDecisions with ``cancer_type: null``."""
    context = (
        f"headline_level={level_block.get('headline_level')}; "
        f"gate_pass={json.dumps(level_block.get('gate_pass'))}; "
        f"flags={json.dumps(level_block.get('flags') or [], sort_keys=True)}"
    )
    decisions = []
    for key, category in _GENE_WIDE_KEYS:
        level = level_block.get(key)
        if level is None or level == "":
            continue
        level = str(level)
        if level not in LEVEL_LADDERS[category]:
            stats.unrecognised_levels += 1
            continue
        ids = _evidence(basis.get(level) or [], retracted, stats)
        if not ids:
            stats.levels_without_ids += 1
            continue
        rule = f"OncoTagger gene-wide {key}={level} (levels block); {context}."
        if category == "functional":
            rule += (
                " functional_direction="
                f"{json.dumps(level_block.get('functional_direction'), sort_keys=True)}."
            )
        sources = _live_details(detail, level, retracted)
        if sources:
            rule += " basis_detail: " + _detail_text(sources)
        decisions.append(
            {
                "cancer_type": None,
                "category": category,
                "level": level,
                "rule": _clip(rule),
                "supporting_ids": ids,
            }
        )
    return decisions


def _assessment_id(export_date: str, hgnc_id: Optional[str], symbol: str) -> str:
    key = hgnc_id or _ASSESSMENT_ID_UNSAFE.sub("_", symbol)
    return f"{PRODUCER}:{export_date}:{key}"[:128]


def convert_record(
    record: Dict[str, Any],
    triage_row: Optional[Dict[str, str]],
    manifest_row: Optional[Dict[str, str]],
    export: ExportInfo,
    stats: Optional[ConversionStats] = None,
    retracted_in_export: frozenset = frozenset(),
) -> GeneAssessment:
    """Map one OncoTagger gene record to a validated GeneAssessment.

    ``retracted_in_export`` is every PMID any record of the export marks as
    retracted (collected by :func:`_read_tables` with
    :func:`_record_retracted_pmids`); a PMID retracted in one gene is
    dropped from every gene. Raises GeneReconcileError when the gene cannot be
    represented faithfully.
    """
    stats = stats if stats is not None else ConversionStats()
    symbol = str(record.get("gene") or "").strip()
    if not symbol:
        raise GeneReconcileError(symbol, "no_gene_symbol")
    if len(symbol) > 64:
        raise GeneReconcileError(symbol[:64], "symbol_too_long")
    if triage_row is None:
        raise GeneReconcileError(symbol, "not_in_triage_tsv")
    headline = triage_row.get("headline", "")
    bucket = HEADLINE_TO_BUCKET.get(headline)
    if bucket is None:
        raise GeneReconcileError(symbol, "unknown_headline", repr(headline))

    hgnc_id = str(record.get("hgnc_id") or "").strip() or None
    if hgnc_id is not None and not re.fullmatch(r"HGNC:[0-9]+", hgnc_id):
        raise GeneReconcileError(symbol, "malformed_hgnc_id", repr(hgnc_id))

    retracted = set(retracted_in_export) | _record_retracted_pmids(record)
    considered: List[str] = []
    cited: set = set()
    for item in _abstract_items(record):
        pmid = _item_pmid(item)
        if pmid is None:
            continue
        cited.add(pmid)
        if pmid not in retracted and pmid not in considered:
            considered.append(pmid)
    # Counted per gene: retracted PMIDs among this gene's own abstracts.
    stats.retracted_pmids_dropped += len(cited & retracted)

    four_class = record.get("four_class") if isinstance(record.get("four_class"), dict) else {}
    record_class = str(four_class.get("class") or record.get("bucket") or "").strip()
    record_subtypes = _strings(four_class.get("class_i_ii_subtypes")) + _strings(
        four_class.get("class_iii_subtype")
    )
    # Agreement needs the same bucket AND, if the record names exact classes, the
    # headline among them: Ia in the record vs Ib in triage.tsv is a disagreement.
    # Exports also put marker names in these fields; those say nothing about the
    # class, so they are ignored here and the bucket alone decides.
    record_classes = [s for s in record_subtypes if s in HEADLINE_TO_BUCKET]
    agrees = record_class == bucket and (not record_classes or headline in record_classes)
    if not agrees:
        stats.class_disagreements += 1
    if agrees and four_class.get("rule"):
        rule = f"{four_class['rule']} (OncoTagger headline {headline})"
    elif agrees:
        rule = f"OncoTagger final triage headline {headline} (triage/classes/triage.tsv)"
    else:
        own = record_class or "none"
        if record_subtypes:
            own += f" ({', '.join(record_subtypes)})"
        rule = (
            f"OncoTagger final triage headline {headline} (triage/classes/triage.tsv); the gene "
            f"record's own class {own} is superseded. Supporting IDs are the record's four_class "
            "basis."
        )
    floor = four_class.get("class_before_curated_floor")
    if floor:
        rule += f" Raised from class {floor} by the curated-database floor."

    model = str(record.get("model_id") or "").strip() or UNKNOWN
    record_run = str(record.get("run_id") or "").strip()
    manifest_run = str((manifest_row or {}).get("source_run") or "").strip()
    run_id = f"{export.export_id}:{record_run or manifest_run or UNKNOWN}"[:128]

    flagged: List[Dict[str, Any]] = []
    noise = alias_noise_reviews(record, frozenset(retracted))
    if noise:
        flagged.append({"name": "review:alias_noise", "value": noise})
    driver = triage_row.get("driver", "")
    if driver:
        flagged.append({"name": "triage:driver", "value": driver})

    payload = {
        "schema_version": "gene-assessment/1",
        "assessment_id": _assessment_id(export.export_date, hgnc_id, symbol),
        "synthetic": False,
        "gene": {
            "hgnc_id": hgnc_id,
            "symbol": symbol,
            "aliases_searched": _strings((record.get("retrieval") or {}).get("aliases")),
        },
        "provenance": {
            "producer": PRODUCER,
            "run_id": run_id,
            # Not in the export: explicit "unknown", never a guess.
            "produced_at": UNKNOWN,
            "code_version": UNKNOWN,
            "model": model[:128],
            "prompt_versions": UNKNOWN,
            "config_version": UNKNOWN,
            "blinding_mode": UNKNOWN,
            "literature_cutoff_date": UNKNOWN,
            "pmids_considered": considered,
        },
        "decisions": {
            "bucket": {
                "value": bucket,
                "rule": _clip(rule),
                # Exactly the triage.tsv headline; gene_assessments.final_class.
                "subtypes": [headline],
                "supporting_ids": _evidence(
                    _flatten_basis(four_class.get("basis")), retracted, stats
                ),
            },
            "cancer_relevant": bucket != "IV",
            "actionable": {
                "value": None,
                "rule": "Not decided: the OncoTagger export has no actionability field.",
                "supporting_ids": [],
            },
            "cancer_type_vocabulary": str(record.get("vocabulary") or "oncotree_level1"),
            "levels": _levels(record, retracted, stats),
        },
        "flagged_calls": flagged,
    }
    try:
        return GeneAssessment.model_validate(payload)
    except ValidationError as exc:
        raise GeneReconcileError(symbol, "invalid_record", exc.errors()[0]["msg"]) from exc


# --- archive conversion -------------------------------------------------------


@dataclass(frozen=True)
class GeneScores:
    """One gene's scores.tsv values (0-1, or None). Never part of the record."""

    stream1_score: Optional[float] = None
    stream2_score: Optional[float] = None
    central_score: Optional[float] = None


NO_SCORES = GeneScores()


def _score_columns(header: List[str], name: str) -> Dict[str, str]:
    """canonical column -> header, for the ONE score family scores.tsv uses.

    Exactly one SCORE_HEADER_VARIANTS family must be present, complete, and no
    column of another family may appear (``central`` beside
    ``stream1_score``/``stream2_score``/``central_score`` is ambiguous), nor a
    score column of an unknown version (``central_score_v11``).
    Unrelated columns (gene, level, label, s1_strength, ...) are ignored.
    Column names are already unique (:func:`_tsv_header`).
    """
    present = set(header)
    touched = [v for v in SCORE_HEADER_VARIANTS if present & set(v.values())]
    expected = " or ".join(", ".join(v.values()) for v in SCORE_HEADER_VARIANTS)
    found = ", ".join(header) or "none"
    known = {column for variant in SCORE_HEADER_VARIANTS for column in variant.values()}
    unsupported = [h for h in header if h not in known and _SCORE_SHAPED_RE.match(h)]
    if len(touched) > 1:
        problem = "columns from more than one known score header set"
    elif unsupported:
        problem = f"unsupported score columns ({', '.join(unsupported)})"
    elif not touched or not set(touched[0].values()) <= present:
        problem = "no complete known score header set"
    else:
        return touched[0]
    raise OncoTaggerExportError(
        f"{name}: has {problem} (expected exactly one of: {expected}); headers found: {found}"
    )


_SCORE_LITERAL_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _parse_score(gene: str, column: str, raw: str) -> Optional[float]:
    """A score in [0, 1], judged on the exact decimal literal, then as float.

    Parsed with :class:`decimal.Decimal`, so ``1.00000000000000001`` (which
    float rounds to 1.0) and ``-1e-400`` (float: -0.0) are out of range. Only
    plain decimal literals are numbers here: inf, Infinity, underscores, hex
    and the like are rejected. Blank / NA / nan are NULL.
    """
    text = raw.strip()
    if text.lower() in _SCORE_NULLS:
        return None
    if not _SCORE_LITERAL_RE.fullmatch(text):
        raise GeneReconcileError(gene, "invalid_score", f"{column}={raw!r} is not a number")
    try:
        value = decimal.Decimal(text)
    except decimal.InvalidOperation:  # e.g. an exponent beyond Decimal's limits
        raise GeneReconcileError(
            gene, "invalid_score", f"{column}={raw!r} is not a representable number"
        ) from None
    if not (value.is_finite() and 0 <= value <= 1):
        raise GeneReconcileError(gene, "invalid_score", f"{column}={raw!r} is outside [0, 1]")
    return float(value) + 0.0  # + 0.0 turns -0 into 0.0


def gene_scores(gene: str, row: Optional[Dict[str, str]], columns: Dict[str, str]) -> GeneScores:
    """Parse one scores.tsv row; GeneReconcileError for a non-numeric or out-of-range value."""
    if row is None:
        return NO_SCORES
    return GeneScores(**{c: _parse_score(gene, h, row.get(h, "")) for c, h in columns.items()})


@dataclass
class _Tables:
    triage: Dict[str, Dict[str, str]]
    manifest: Dict[str, Dict[str, str]]
    retracted: frozenset = frozenset()
    scores: Dict[str, Dict[str, str]] = field(default_factory=dict)
    score_columns: Dict[str, str] = field(default_factory=dict)


def _read_tables(path: Path) -> _Tables:
    """Pass 1: the small TSVs, plus the export-wide set of retracted PMIDs.

    scores.tsv is optional; when present it must use one of
    SCORE_HEADER_VARIANTS (else OncoTaggerExportError naming the headers).

    A TSV member that appears twice is tolerated only if both copies are
    byte-identical; otherwise the export is refused. Every gene record is also
    parsed here (one at a time) to collect the PMIDs any record marks as
    retracted, so that pass 2 can drop such a PMID from EVERY gene, not only
    the gene whose abstracts carry the marker. The set is a few strings per
    retraction (memory stays bounded by it); the cost is parsing each record
    twice (CPU). Records that do not parse are left to pass 2, which rejects
    the export with a GeneReconcileError naming the gene.
    """
    tsvs: Dict[str, Tuple[str, Dict[str, Dict[str, str]]]] = {}
    retracted: set = set()
    score_columns: Dict[str, str] = {}
    for relative, archive, member in _iter_members(path):
        if relative in (TRIAGE_TSV, MANIFEST_TSV, SCORES_TSV):
            data = _read_member(archive, member, MAX_TSV_BYTES)
            digest = hashlib.sha256(data).hexdigest()
            if relative in tsvs:
                if tsvs[relative][0] != digest:
                    raise OncoTaggerExportError(
                        f"{path.name}: {relative} appears twice with different content"
                    )
                continue
            if relative == TRIAGE_TSV:
                tsvs[relative] = (digest, _read_tsv(data, relative, "gene", ("headline",)))
            elif relative == SCORES_TSV:
                columns = _score_columns(_tsv_header(data, relative), relative)
                rows = _read_tsv(data, relative, "gene", tuple(columns.values()))
                tsvs[relative] = (digest, rows)
                score_columns = columns
            else:
                tsvs[relative] = (digest, _read_tsv(data, relative, "gene"))
        elif _GENE_RECORD_RE.match(relative):
            raw = _read_member(archive, member, MAX_GENE_RECORD_BYTES)
            try:
                record = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(record, dict):
                retracted |= _record_retracted_pmids(record)
    if TRIAGE_TSV not in tsvs:
        raise OncoTaggerExportError(f"{path.name}: no {TRIAGE_TSV}")
    manifest = tsvs.get(MANIFEST_TSV, ("", {}))[1]
    scores = tsvs.get(SCORES_TSV, ("", {}))[1]
    if SCORES_TSV not in tsvs:
        logger.info("%s: no %s; score columns will be NULL", path.name, SCORES_TSV)
    return _Tables(
        triage=tsvs[TRIAGE_TSV][1],
        manifest=manifest,
        retracted=frozenset(retracted),
        scores=scores,
        score_columns=score_columns,
    )


def iter_assessments(
    path: Path, export: ExportInfo, stats: Optional[ConversionStats] = None
) -> Iterator[GeneAssessment]:
    """The gene-assessment/1 records only; see :func:`iter_scored_assessments`."""
    for assessment, _scores in iter_scored_assessments(path, export, stats):
        yield assessment


def iter_scored_assessments(
    path: Path, export: ExportInfo, stats: Optional[ConversionStats] = None
) -> Iterator[Tuple[GeneAssessment, GeneScores]]:
    """Two sequential streaming passes over ``path``; yields (record, scores) per gene.

    ``scores`` is side metadata for the database columns (never part of the
    record); NO_SCORES (all None) when scores.tsv is absent or has no row for
    the gene (counted in ``genes_without_scores``). scores.tsv rows for genes
    not in triage.tsv are ignored and counted (``score_rows_not_in_triage``).
    A non-numeric or out-of-range score is a GeneReconcileError (invalid_score).

    All-or-nothing (see "Completeness" above): raises GeneReconcileError for any
    gene it cannot convert, for two different records of one gene (by symbol or
    HGNC ID), and, after the last record, for triage.tsv genes that had none.
    Only byte-identical duplicate records (the same raw member bytes) are
    skipped (``exact_duplicate``); a copy that differs in any byte, even only
    whitespace or key order, is a conflicting duplicate.
    Memory: the TSV dicts, the retracted-PMID set, and one SHA-256 per gene.
    """
    stats = stats if stats is not None else ConversionStats()
    tables = _read_tables(path)
    stats.score_rows_not_in_triage = sum(1 for g in tables.scores if g not in tables.triage)
    by_symbol: Dict[str, str] = {}  # upper symbol -> sha256 of the raw member bytes
    by_hgnc: Dict[str, str] = {}  # hgnc id -> upper symbol
    for relative, archive, member in _iter_members(path):
        if not _GENE_RECORD_RE.match(relative):
            continue
        raw = _read_member(archive, member, MAX_GENE_RECORD_BYTES)
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise GeneReconcileError(relative, "unparseable_json", str(exc)[:200]) from exc
        if not isinstance(record, dict):
            raise GeneReconcileError(relative, "not_a_json_object")
        symbol = str(record.get("gene") or "").strip()
        digest = hashlib.sha256(raw).hexdigest()
        previous = by_symbol.get(symbol.upper())
        if previous is not None:
            if previous == digest:
                stats.skip("exact_duplicate")
                continue
            raise GeneReconcileError(symbol, "conflicting_duplicate_records", relative)
        assessment = convert_record(
            record,
            tables.triage.get(symbol),
            tables.manifest.get(symbol),
            export,
            stats,
            retracted_in_export=tables.retracted,
        )
        hgnc_id = assessment.gene.hgnc_id
        if hgnc_id and by_hgnc.get(hgnc_id, symbol.upper()) != symbol.upper():
            raise GeneReconcileError(
                symbol, "conflicting_duplicate_records", f"{hgnc_id} is also {by_hgnc[hgnc_id]}"
            )
        by_symbol[symbol.upper()] = digest
        if hgnc_id:
            by_hgnc[hgnc_id] = symbol.upper()
        scores = gene_scores(symbol, tables.scores.get(symbol), tables.score_columns)
        if symbol not in tables.scores:
            stats.genes_without_scores += 1
        stats.records += 1
        yield assessment, scores
    missing = sorted(g for g in tables.triage if g.upper() not in by_symbol)
    if missing:
        raise GeneReconcileError(
            missing[0], "no_gene_record", f"{len(missing)} triage.tsv gene(s) have no record"
        )
    if stats.genes_without_scores:
        logger.info("%d gene(s) have no scores.tsv row", stats.genes_without_scores)
    if stats.score_rows_not_in_triage:
        logger.info(
            "%d scores.tsv row(s) for genes not in triage.tsv ignored",
            stats.score_rows_not_in_triage,
        )


def export_info(
    path: Path, sha256: str, file_name: Optional[str] = None, export_date: Optional[str] = None
) -> ExportInfo:
    name = file_name or path.name
    date = export_date or export_date_from_name(name)
    if not date or not re.fullmatch(r"[0-9]{8}", date):
        raise OncoTaggerExportError(
            f"{name}: cannot tell the export date; expected oncotagger_outputs_<YYYYMMDD>.tar.gz "
            "or pass --export-date"
        )
    return ExportInfo(
        export_id=f"oncotagger_outputs_{date}", export_date=date, file_name=name, sha256=sha256
    )


def _temp_beside(out: Path) -> Tuple[IO[str], Path]:
    """A new, uniquely named temp file in ``out``'s directory (same filesystem)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=out.parent, prefix=f".{out.name}.", suffix=".tmp")
    return os.fdopen(fd, "w", encoding="utf-8"), Path(name)


def _promote(handle: IO[str], tmp: Path, out: Path) -> None:
    handle.flush()
    os.fsync(handle.fileno())
    handle.close()
    os.replace(tmp, out)


def write_jsonl(records: Iterable[GeneAssessment], out: Path) -> int:
    """Write records to ``out`` atomically (unique temp file + rename); returns the count.

    On any failure the temp file is removed and an existing ``out`` is untouched.
    """
    handle, tmp = _temp_beside(out)
    count = 0
    try:
        with handle:
            for record in records:
                handle.write(record.model_dump_json() + "\n")
                count += 1
            _promote(handle, tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return count


# --- CLI ------------------------------------------------------------------------


def _collect_scores(
    scored: Iterable[Tuple[GeneAssessment, GeneScores]], rows: List[Tuple[str, Optional[float]]]
) -> Iterator[GeneAssessment]:
    """The records only; each one's (assessment_id, central_score) is appended to ``rows``."""
    for record, scores in scored:
        rows.append((record.assessment_id, scores.central_score))
        yield record


def write_scores(rows: Iterable[Tuple[str, Optional[float]]], out: Path) -> Path:
    """Atomically write ``out``'s central_score sidecar (oncotagger_policy.scores_path)."""
    from src.pipeline.oncotagger_policy import SCORES_HEADER, scores_path

    target = scores_path(out)
    handle, tmp = _temp_beside(target)
    try:
        with handle:
            handle.write("\t".join(SCORES_HEADER) + "\n")
            for assessment_id, score in rows:
                handle.write(f"{assessment_id}\t{'' if score is None else repr(score)}\n")
            _promote(handle, tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


async def _load_mysql(
    path: Path,
    info: ExportInfo,
    out: Optional[Path],
    stats: ConversionStats,
    with_scores: bool = False,
    accept_large_change: Optional[str] = None,
):
    """Load into MySQL; with ``out``, also write the JSONL from the same conversion.

    The JSONL goes to a uniquely named temp file beside ``out`` while the
    records stream into the staging table. It is renamed to ``out`` only after
    ``load_export`` returns ``loaded``, i.e. after the staging table was swapped
    in and recorded. If conversion, staging, the swap or anything else fails,
    the temp file is removed and an existing ``out`` is left untouched.
    ``with_scores`` also writes ``out``'s scores sidecar, after ``out`` itself.
    """
    from src.pipeline.assessment_store import AssessmentStore

    store = await AssessmentStore.create()
    handle: Optional[IO[str]] = None
    tmp: Optional[Path] = None
    try:
        await store.ensure_schema()
        if out is None:
            return await store.load_export(
                info,
                iter_scored_assessments(path, info, stats),
                accept_large_change=accept_large_change,
            )
        handle, tmp = _temp_beside(out)
        complete = []
        score_rows: List[Tuple[str, Optional[float]]] = []

        def records() -> Iterator[Tuple[GeneAssessment, GeneScores]]:
            # One conversion feeds both MySQL and the JSONL temp file (the
            # JSONL gets the record only, never the scores).
            for record, scores in iter_scored_assessments(path, info, stats):
                handle.write(record.model_dump_json() + "\n")
                score_rows.append((record.assessment_id, scores.central_score))
                yield record, scores
            # Runs when the store drains the iterator, i.e. on the next() call
            # after the final yield. Invariant: load_export's staging always
            # drains the iterator completely BEFORE it publishes (it must count
            # every record and refuse an empty export), so a write / flush /
            # fsync / close error here raises inside staging and nothing is
            # published.
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            complete.append(True)

        result = await store.load_export(
            info, records(), accept_large_change=accept_large_change
        )
        if result.status == "loaded":
            if not complete:  # pragma: no cover - load_export always drains the records
                raise RuntimeError("load_export published without reading every record")
            os.replace(tmp, out)  # the file is already flushed, fsynced and closed
            tmp = None
        else:  # already_loaded: nothing was converted; write the file on its own
            handle.close()
            tmp.unlink(missing_ok=True)
            tmp = None
            write_jsonl(_collect_scores(iter_scored_assessments(path, info, stats), score_rows), out)
        if with_scores:
            write_scores(score_rows, out)
        return result
    finally:
        try:
            if handle is not None and not handle.closed:
                try:
                    handle.close()
                except Exception:  # the temp file is removed below anyway
                    logger.warning("Could not close %s", tmp, exc_info=True)
        finally:
            try:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
            finally:
                await store.close()


def sha256_arg(value: str) -> str:
    """argparse type of --accept-large-change (this module and oncotagger_sync)."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise argparse.ArgumentTypeError("expected the export file's SHA-256 (64 hex digits)")
    return value.lower()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.pipeline.oncotagger_import",
        description="Convert an OncoTagger export tarball to gene-assessment/1 records.",
    )
    parser.add_argument("--tarball", required=True, help="oncotagger_outputs_<YYYYMMDD>.tar.gz")
    parser.add_argument("--out", help="Write the records to this .jsonl file")
    parser.add_argument(
        "--load-mysql",
        action="store_true",
        help="Load the records into MySQL gene_assessments (staging table + swap)",
    )
    parser.add_argument(
        "--write-scores",
        action="store_true",
        help="With --out: also write <out>.scores.tsv (central_score per record), which file mode "
        "needs when ONCOTAGGER_EVIDENCE_MIN_SCORE is set",
    )
    parser.add_argument("--export-date", help="YYYYMMDD, if the file name does not carry it")
    parser.add_argument(
        "--accept-large-change",
        metavar="SHA256",
        type=sha256_arg,
        help="With --load-mysql: publish the file with this SHA-256 even if its gene counts "
        "differ from the live export by more than ONCOTAGGER_MAX_CHANGE_FRACTION",
    )
    args = parser.parse_args(argv)
    if not args.out and not args.load_mysql:
        parser.error("give --out, --load-mysql, or both")
    if args.write_scores and not args.out:
        parser.error("--write-scores needs --out")
    if args.accept_large_change and not args.load_mysql:
        parser.error("--accept-large-change needs --load-mysql")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    tarball = Path(args.tarball)
    out = Path(args.out) if args.out else None
    stats = ConversionStats()
    try:
        with materialize(tarball, settings.oncotagger_spool_dir or None) as (path, digest):
            info = export_info(path, digest, file_name=tarball.name, export_date=args.export_date)
            if args.load_mysql:
                result = asyncio.run(
                    _load_mysql(
                        path, info, out, stats, args.write_scores, args.accept_large_change
                    )
                )
                print(
                    json.dumps(
                        {
                            "export_id": info.export_id,
                            "load": result.as_dict(),
                            "counts": result.counts.as_dict() if result.counts else None,
                            "conversion": stats.as_dict(),
                        },
                        indent=2,
                    )
                )
            else:
                score_rows: List[Tuple[str, Optional[float]]] = []
                write_jsonl(_collect_scores(iter_scored_assessments(path, info, stats), score_rows), out)
                if args.write_scores:
                    write_scores(score_rows, out)
                print(
                    json.dumps(
                        {
                            "export_id": info.export_id,
                            "out": str(out),
                            "conversion": stats.as_dict(),
                        },
                        indent=2,
                    )
                )
    except OncoTaggerExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        from src.pipeline.assessment_store import (
            AssessmentImportConflict,
            LargeChangeError,
            StaleExportError,
        )

        if not isinstance(exc, (AssessmentImportConflict, LargeChangeError, StaleExportError)):
            raise
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
