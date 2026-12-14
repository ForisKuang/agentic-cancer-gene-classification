"""Parse and validate one sample's gene-level expression file.

Accepted: ``.tsv`` / ``.csv`` / ``.txt``, optionally gzip-compressed (``.gz``).
Lines starting with ``#`` and blank lines are ignored.

- **Limits**: gzip is inflated in bounded chunks up to the expanded-size cap
  (by default the upload limit); rows are then split, validated and
  aggregated one at a time with explicit caps on columns, field length and
  rows (``ParseLimits``). Only the first ``profile_rows`` rows are kept in
  memory, to detect the layout.
- **Delimiter**: tab, comma, or runs of whitespace, whichever every sampled
  line after the first uses (tab first).
- **Header**: only with positive evidence: a recognized header name (``gene``,
  ``gene_id``, ``TPM``, ``entrez_id``…) or a non-numeric, non-missing entry
  heading a numeric column. Otherwise the first row is data (so a headerless
  ``TP53,NaN`` first row is validated, and rejected). Without a header,
  columns are named ``column_1``… A header one field shorter than the data
  rows (R row names) gets an empty first name.
- **Gene column**: candidates are HGNC symbol, Ensembl gene id or Entrez id
  columns (shape from the values). They are ranked by (1) a recognized
  identifier header — type-specific (``hugo_symbol``, ``ensembl_gene_id``,
  ``entrez_id``…) above generic (``gene``, ``gene_id``, ``id``…) above none —
  then (2) mapping coverage, then (3) symbol > Ensembl > Entrez among
  recognized headers. A tie that this leaves is rejected as ambiguous.
- **Value column**: the one column whose header contains the token ``tpm``;
  otherwise the single remaining numeric column. Several candidates → rejected.
- **Values** are validated before the identifier is looked at: numeric,
  finite, non-negative, or the file is rejected. Rows whose identifier is not
  valid for the column's type are then skipped (warning). Duplicate genes are
  summed (warning); every sum, and the total, must stay finite. Fewer than
  ``min_genes`` distinct genes, or fewer than ``min_mapped_genes`` genes mapped
  to an HGNC symbol, → rejected. A TPM sum outside 0.5e6–1.5e6 (FPKM or
  counts?) and a maximum under 30 (log scale?) are warnings.

Normalization maps every gene to its canonical symbol with a ``GeneMapper``
(genes mapping to the same symbol are summed); unmapped genes are counted and
left out of the normalized table. Nothing is written by this module: a
rejection happens before any file or row is stored.
"""

from __future__ import annotations

import csv
import io
import math
import re
import zlib
from dataclasses import dataclass, field
from itertools import chain, islice
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from src.expression_context.sample_runs.gene_map import GeneMapper
from src.expression_context.sample_runs.models import ValidationReport, ValidationWarning

MIN_GENES = 10_000
MIN_MAPPED_GENES = 5_000
DEFAULT_MAX_EXPANDED_BYTES = 50 * 1024 * 1024
TPM_SUM_RANGE = (0.5e6, 1.5e6)
LOG_SCALE_MAX = 30.0
ALLOWED_SUFFIXES = (".tsv", ".csv", ".txt")
MAX_ERRORS_SHOWN = 10
MAX_UNMAPPED_EXAMPLES = 10
INFLATE_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True)
class ParseLimits:
    max_columns: int = 64
    # RSEM's transcript_id(s) column lists every transcript of a gene.
    max_field_chars: int = 16_384
    max_rows: int = 1_000_000
    # Rows kept in memory to detect the layout (delimiter, header, columns).
    profile_rows: int = 5_000


_ENSEMBL = re.compile(r"ENSG\d{6,}(\.\d+)?(_PAR_Y)?\Z", re.IGNORECASE)
_ENSEMBL_ANY = re.compile(r"ENS[A-Z]*[GTP]\d{6,}", re.IGNORECASE)
_INT = re.compile(r"\d{1,12}\Z")
_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-/@:]{0,63}\Z")
_TPM_HEADER = re.compile(r"(?<![a-z])tpm(?![a-z])")
_OTHER_UNIT_HEADER = re.compile(r"fpkm|rpkm|count|reads|cpm")
_MISSING = {"", "na", "nan", "n/a", "null", "none", "-", "inf", "-inf", "+inf", "infinity",
            "-infinity", "+infinity"}

# Identifier headers: type-specific ones rank above generic ones.
_SPECIFIC_HEADERS = {
    "symbol": {"hugo_symbol", "gene_symbol", "gene_name", "symbol", "genename", "external_gene_name",
               "hgnc_symbol", "genesymbol"},
    "ensembl": {"ensembl_gene_id", "ensembl_id", "ensembl", "ensg", "ensembl_gene"},
    "entrez": {"entrez_gene_id", "entrez_id", "entrez", "entrezid", "entrez_gene", "ncbi_gene_id"},
}
_GENERIC_HEADERS = {"gene", "gene_id", "geneid", "gene_ids", "id", "name", "genes"}
_OTHER_HEADERS = {
    "tpm", "fpkm", "rpkm", "cpm", "count", "counts", "expected_count", "est_counts", "numreads",
    "length", "effective_length", "efflength", "eff_length", "effectivelength",
    "transcript_id(s)", "transcript_ids", "transcript_id", "value", "expression", "description",
}
_TYPE_PREFERENCE = {"symbol": 3, "ensembl": 2, "entrez": 1}


class SampleFileError(ValueError):
    """The file was rejected; ``report`` says why."""

    def __init__(self, report: ValidationReport) -> None:
        super().__init__("; ".join(report.errors) or "invalid expression file")
        self.report = report


@dataclass
class ParsedSample:
    report: ValidationReport
    values: Dict[str, float]  # input gene id (normalized form) -> TPM
    normalized: Dict[str, float]  # canonical symbol -> TPM
    warnings: List[ValidationWarning] = field(default_factory=list)

    def normalized_tsv(self) -> bytes:
        lines = ["hugo_symbol\ttpm"]
        lines += [f"{symbol}\t{value!r}" for symbol, value in sorted(self.normalized.items())]
        return ("\n".join(lines) + "\n").encode("utf-8")


def _reject(*errors: str, **fields) -> SampleFileError:
    return SampleFileError(ValidationReport(accepted=False, errors=list(errors), **fields))


def split_filename(filename: str) -> Tuple[str, bool]:
    """(base suffix, gzip?) of an upload name; rejects anything else."""
    name = (filename or "").strip().lower()
    gz = name.endswith(".gz")
    if gz:
        name = name[:-3]
    for suffix in ALLOWED_SUFFIXES:
        if name.endswith(suffix):
            return suffix, gz
    raise _reject(
        "Unsupported file type: upload a .tsv, .csv or .txt file (optionally .gz compressed)."
    )


def decompress(data: bytes, max_bytes: int, chunk_bytes: int = INFLATE_CHUNK_BYTES) -> bytes:
    """Gunzip every member, feeding at most ``chunk_bytes`` of input and
    asking for at most the remaining budget of output per step; refuses output
    larger than ``max_bytes``. Input is read through a memoryview, so
    concatenated members never copy the rest of the upload."""
    too_large = f"The decompressed file is larger than the {max_bytes} byte limit."
    out = bytearray()
    view = memoryview(data)
    position, end = 0, len(data)
    try:
        while position < end:
            inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
            while not inflater.eof:
                if position >= end:
                    raise _reject("The gzip file is truncated.")
                chunk = view[position:position + chunk_bytes]
                position += len(chunk)
                pending: bytes | memoryview = chunk
                while pending and not inflater.eof:
                    out += inflater.decompress(pending, max_bytes + 1 - len(out))
                    if len(out) > max_bytes:
                        raise _reject(too_large)
                    pending = inflater.unconsumed_tail
            # Bytes of this chunk past the member's end start the next member.
            position -= len(inflater.unused_data)
    except zlib.error as exc:
        raise _reject(f"The file is not valid gzip data ({exc}).") from exc
    return bytes(out)


def _decode(data: bytes) -> str:
    if b"\x00" in data[:65536]:
        raise _reject("The file looks binary; upload a text table (TSV/CSV).")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return text.strip().lower() not in _MISSING


def _clean(field_text: str) -> str:
    text = field_text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def _header_key(name: str) -> str:
    return re.sub(r"[\s.\-]+", "_", name.strip().lower())


def _is_header_token(name: str) -> bool:
    key = _header_key(name)
    return bool(
        key in _GENERIC_HEADERS or key in _OTHER_HEADERS
        or any(key in names for names in _SPECIFIC_HEADERS.values())
        or _TPM_HEADER.search(key)
    )


def _data_lines(text: str) -> Iterator[Tuple[int, str]]:
    for number, line in enumerate(io.StringIO(text, newline=None), start=1):
        line = line.rstrip("\n")
        if line.strip() and not line.lstrip().startswith("#"):
            yield number, line


def _detect_delimiter(lines: Sequence[str]) -> Optional[str]:
    sample = lines[:200]
    if not sample:
        return None
    if all("\t" in line for line in sample):
        return "\t"
    if all("," in line for line in sample):
        return ","
    if all(len(line.split()) >= 2 for line in sample):
        return " "
    return None


class _Splitter:
    def __init__(self, delimiter: str, limits: ParseLimits) -> None:
        self.delimiter = delimiter
        self.limits = limits

    def __call__(self, line_no: int, line: str) -> List[str]:
        limits = self.limits
        if self.delimiter == " ":
            fields = line.split(None, limits.max_columns)
        else:
            if line.count(self.delimiter) + 1 > limits.max_columns:
                raise _reject(f"line {line_no}: more than {limits.max_columns} columns.")
            if self.delimiter == ",":
                fields = next(csv.reader([line]))
            else:
                fields = line.split("\t")
        if len(fields) > limits.max_columns:
            raise _reject(f"line {line_no}: more than {limits.max_columns} columns.")
        for value in fields:
            if len(value) > limits.max_field_chars:
                raise _reject(
                    f"line {line_no}: a field is longer than {limits.max_field_chars} characters."
                )
        return [_clean(f) for f in fields]


def _has_header(first: Sequence[str], data: Sequence[Sequence[str]]) -> bool:
    """Positive evidence only (see module doc)."""
    if any(_is_header_token(name) for name in first):
        return True
    for index, name in enumerate(first):
        column = [row[index] for row in data[:200] if len(row) > index]
        if not column or not any(_is_number(v) for v in column):
            continue
        if not all(_is_number(v) or v.strip().lower() in _MISSING for v in column):
            continue
        if not _is_number(name) and name.strip().lower() not in _MISSING:
            return True
    return False


@dataclass
class _Column:
    index: int
    name: str
    values: List[str]
    ensembl: float = 0.0
    integer: float = 0.0
    numeric_or_missing: float = 0.0
    symbol: float = 0.0
    unique: float = 0.0


def _profile(index: int, name: str, values: List[str]) -> _Column:
    col = _Column(index, name, values)
    total = len(values) or 1
    col.ensembl = sum(1 for v in values if _ENSEMBL.match(v)) / total
    col.integer = sum(1 for v in values if _INT.match(v)) / total
    col.numeric_or_missing = sum(
        1 for v in values if v.strip().lower() in _MISSING or _is_number(v)
    ) / total
    col.symbol = sum(
        1 for v in values
        if _SYMBOL.match(v) and not _is_number(v) and not _ENSEMBL_ANY.match(v)
    ) / total
    col.unique = len(set(values)) / total
    return col


def _gene_key(raw: str, id_type: str) -> Tuple[Optional[str], bool]:
    """(normalized id, PAR_Y row?); None id = not a valid identifier."""
    if id_type == "ensembl":
        if not _ENSEMBL.match(raw):
            return None, False
        if raw.upper().endswith("_PAR_Y"):
            return None, True
        return raw.split(".", 1)[0].upper(), False
    if id_type == "entrez":
        return (str(int(raw)), False) if _INT.match(raw) else (None, False)
    if raw.startswith("__") or not _SYMBOL.match(raw) or _is_number(raw):
        return None, False  # e.g. HTSeq's __no_feature
    return raw, False


def _header_tier(name: str, id_type: str, has_header: bool) -> int:
    if not has_header:
        return 0
    key = _header_key(name)
    if key in _SPECIFIC_HEADERS[id_type]:
        return 2
    return 1 if key in _GENERIC_HEADERS else 0


def _coverage(col: _Column, id_type: str, mapper: GeneMapper) -> float:
    mapped = 0
    for value in col.values:
        key, _ = _gene_key(value, id_type)
        if key is not None and mapper.map(key, id_type) is not None:
            mapped += 1
    return mapped / (len(col.values) or 1)


@dataclass
class _Candidate:
    column: _Column
    id_type: str
    tier: int
    coverage: float

    @property
    def score(self) -> Tuple[int, float, int]:
        preference = _TYPE_PREFERENCE[self.id_type] if self.tier > 0 else 0
        return (self.tier, round(self.coverage, 2), preference)


def _gene_candidates(
    cols: List[_Column], has_header: bool, mapper: GeneMapper
) -> List[_Candidate]:
    found: List[_Candidate] = []
    for col in cols:
        key = _header_key(col.name)
        if has_header and (key in _OTHER_HEADERS or _TPM_HEADER.search(key)):
            continue  # a value/annotation column (TPM, length, transcript_id(s)…)
        types = []
        if col.symbol >= 0.9 and col.unique >= 0.5:
            types.append("symbol")
        if col.ensembl >= 0.9:
            types.append("ensembl")
        if col.integer >= 0.99 and col.unique >= 0.5 and (
            _header_tier(col.name, "entrez", has_header) > 0 or (not has_header and col.index == 0)
        ):
            types.append("entrez")
        for id_type in types:
            found.append(_Candidate(
                col, id_type, _header_tier(col.name, id_type, has_header),
                _coverage(col, id_type, mapper),
            ))
    found.sort(key=lambda c: c.score, reverse=True)
    return found


def _pick_value_column(
    cols: List[_Column], id_cols: List[_Column], has_header: bool
) -> Tuple[Optional[_Column], Optional[str]]:
    """(chosen, error)."""
    ids = {c.index for c in id_cols}
    if has_header:
        named = [c for c in cols if _TPM_HEADER.search(c.name.lower())]
        if len(named) > 1:
            names = ", ".join(repr(c.name) for c in named)
            return None, f"Ambiguous value column: several TPM columns ({names}); upload one."
        if named:
            return named[0], None
    numeric = [c for c in cols if c.index not in ids and c.numeric_or_missing >= 0.99]
    if len(numeric) == 1:
        return numeric[0], None
    if not numeric:
        return None, "No numeric value column found."
    names = ", ".join(repr(c.name) for c in numeric)
    return None, (
        f"Ambiguous value column: no column is labelled TPM and several are numeric ({names}). "
        "Label the TPM column 'TPM' or upload only the gene and TPM columns."
    )


def parse_expression_file(
    data: bytes,
    filename: str,
    *,
    mapper: GeneMapper,
    max_decompressed_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
    min_genes: int = MIN_GENES,
    min_mapped_genes: int = MIN_MAPPED_GENES,
    limits: ParseLimits = ParseLimits(),
) -> ParsedSample:
    """Parse, validate and normalize; raises ``SampleFileError`` on rejection."""
    _, gz = split_filename(filename)
    if gz or data[:2] == b"\x1f\x8b":
        if data[:2] != b"\x1f\x8b":
            raise _reject("The file is named .gz but is not gzip-compressed.")
        data = decompress(data, max_decompressed_bytes)
    elif len(data) > max_decompressed_bytes:
        raise _reject(f"The file is larger than the {max_decompressed_bytes} byte limit.")
    text = _decode(data)
    del data

    lines = _data_lines(text)
    prefix = list(islice(lines, limits.profile_rows + 1))
    if len(prefix) < 2:
        raise _reject("The file has no data rows.")
    # Detected on the rows after the first: an R-style header (row names
    # omitted) can be a single field.
    delimiter = _detect_delimiter([line for _, line in prefix[1:]])
    if delimiter is None:
        raise _reject("Could not detect the delimiter: use tab- or comma-separated columns.")
    split = _Splitter(delimiter, limits)
    prefix_rows = [(n, split(n, line)) for n, line in prefix]
    first = prefix_rows[0][1]
    has_header = _has_header(first, [row for _, row in prefix_rows[1:]])
    width = len(prefix_rows[1][1])
    fields = {"delimiter": "tab" if delimiter == "\t" else ("comma" if delimiter == "," else "whitespace"),
              "has_header": has_header}
    if has_header:
        header = list(first)
        if len(header) == width - 1:
            header = [""] + header
        profile_rows = prefix_rows[1:]
    else:
        header = [f"column_{i + 1}" for i in range(width)]
        profile_rows = prefix_rows
    header = [name or f"column_{i + 1}" for i, name in enumerate(header)]
    if len(header) != width:
        raise _reject(f"The header has {len(header)} columns but the rows have {width}.", **fields)
    if width < 2:
        raise _reject("Need at least a gene column and a value column.", **fields)

    sample_rows = [row for _, row in profile_rows if len(row) == width]
    cols = [_profile(i, header[i], [row[i] for row in sample_rows]) for i in range(width)]
    candidates = _gene_candidates(cols, has_header, mapper)
    if not candidates:
        raise _reject(
            "No gene identifier column found (expected HGNC symbols, Ensembl gene ids or "
            "Entrez ids).",
            **fields,
        )
    best = candidates[0]
    rivals = [c for c in candidates[1:] if c.score == best.score and c.column is not best.column]
    if rivals:
        names = ", ".join(repr(c.column.name) for c in [best] + rivals)
        raise _reject(
            f"Ambiguous gene column: {names} are equally likely identifier columns. "
            "Name the gene column (e.g. 'gene_name', 'ensembl_gene_id', 'entrez_id') or "
            "upload only the gene and TPM columns.",
            **fields,
        )
    gene_col, id_type = best.column, best.id_type
    fields.update(gene_column=gene_col.name, gene_id_type=id_type)
    value_col, error = _pick_value_column(cols, [c.column for c in candidates], has_header)
    if value_col is None:
        raise _reject(error or "No value column found.", **fields)
    fields["value_column"] = value_col.name

    warnings: List[ValidationWarning] = []
    if has_header and not _TPM_HEADER.search(value_col.name.lower()):
        hint = (
            " — its header suggests another unit"
            if _OTHER_UNIT_HEADER.search(value_col.name.lower()) else ""
        )
        warnings.append(ValidationWarning(
            code="value_column_not_tpm",
            message=f"Value column {value_col.name!r} is not labelled TPM; treated as TPM{hint}.",
        ))

    errors: List[str] = []
    n_errors = 0

    def error_at(message: str) -> None:
        nonlocal n_errors
        n_errors += 1
        if len(errors) < MAX_ERRORS_SHOWN:
            errors.append(message)

    values: Dict[str, float] = {}
    duplicates = skipped = par_y = n_rows = 0
    rest = ((n, split(n, line)) for n, line in lines)
    for line_no, row in chain(profile_rows, rest):
        n_rows += 1
        if n_rows > limits.max_rows:
            raise _reject(f"More than {limits.max_rows} data rows.", **fields)
        if len(row) != width:
            error_at(f"line {line_no}: expected {width} columns, found {len(row)}")
            continue
        raw_id, raw_value = row[gene_col.index], row[value_col.index]
        # The value is validated first: a bad value is an error even on a row
        # whose identifier is then skipped.
        try:
            value = float(raw_value)
        except ValueError:
            value = math.nan
        if raw_value.strip().lower() in _MISSING or not math.isfinite(value):
            error_at(f"line {line_no}: missing or non-numeric value {raw_value!r} for {raw_id!r}")
            continue
        if value < 0:
            error_at(f"line {line_no}: negative value {raw_value} for {raw_id!r}")
            continue
        key, is_par_y = _gene_key(raw_id, id_type)
        if key is None:
            if is_par_y:
                par_y += 1
            else:
                skipped += 1
            continue
        if key in values:
            duplicates += 1
            total_for_key = values[key] + value
            if not math.isfinite(total_for_key):
                error_at(f"line {line_no}: summing duplicate {key!r} overflows")
                continue
            values[key] = total_for_key
        else:
            values[key] = value

    fields.update(n_rows=n_rows, n_genes=len(values), n_duplicate_rows=duplicates,
                  n_skipped_rows=skipped + par_y)
    if n_errors:
        more = f" (and {n_errors - len(errors)} more)" if n_errors > len(errors) else ""
        raise _reject(*(errors[:-1] + [errors[-1] + more]), **fields)
    if len(values) < min_genes:
        raise _reject(
            f"Only {len(values)} distinct genes; at least {min_genes} are required for a "
            "whole-transcriptome sample.",
            **fields,
        )
    try:
        total = math.fsum(values.values())
    except OverflowError:
        total = math.inf
    if not math.isfinite(total):
        raise _reject("The values sum to a non-finite total (overflow).", **fields)

    if duplicates:
        warnings.append(ValidationWarning(
            code="duplicate_genes", count=duplicates,
            message=f"{duplicates} duplicate gene row(s) were summed.",
        ))
    if skipped:
        warnings.append(ValidationWarning(
            code="invalid_gene_ids", count=skipped,
            message=f"{skipped} row(s) without a valid {id_type} identifier were skipped.",
        ))
    if par_y:
        warnings.append(ValidationWarning(
            code="par_y_rows", count=par_y,
            message=f"{par_y} Ensembl _PAR_Y row(s) were skipped (duplicates of chrX genes).",
        ))
    peak = max(values.values())
    fields.update(tpm_sum=total, max_value=peak)
    low, high = TPM_SUM_RANGE
    if not low <= total <= high:
        warnings.append(ValidationWarning(
            code="tpm_sum_out_of_range",
            message=(
                f"Values sum to {total:.4g}, outside {low:.1e}–{high:.1e} expected for TPM; "
                "the column may be FPKM or counts."
            ),
        ))
    if peak < LOG_SCALE_MAX:
        warnings.append(ValidationWarning(
            code="log_scale_suspected",
            message=f"The largest value is {peak:.4g}; the data may be log-transformed (TPM expected).",
        ))

    normalized: Dict[str, float] = {}
    unmapped: List[str] = []
    collapsed = 0
    for key, value in values.items():
        symbol = mapper.map(key, id_type)
        if symbol is None:
            unmapped.append(key)
            continue
        if symbol in normalized:
            collapsed += 1
            normalized[symbol] += value  # finite: bounded by the finite total
        else:
            normalized[symbol] = value
    n_mapped = len(values) - len(unmapped)
    fields.update(
        n_mapped=n_mapped, n_unmapped=len(unmapped),
        unmapped_examples=sorted(unmapped)[:MAX_UNMAPPED_EXAMPLES], gene_mapping=mapper.source,
    )
    if n_mapped < max(1, min_mapped_genes):
        hint = ""
        if id_type == "entrez" and not mapper.available:
            hint = " Entrez ids need a loaded statistics bundle; upload symbols instead."
        raise _reject(
            f"Only {n_mapped} of {len(values)} genes map to an HGNC symbol; at least "
            f"{max(1, min_mapped_genes)} are required.{hint}",
            **fields,
        )
    if not mapper.available:
        warnings.append(ValidationWarning(
            code="gene_mapping_unavailable",
            message=(
                "No statistics bundle is loaded: gene symbols were kept as given, unvalidated."
                if id_type == "symbol" else
                f"No statistics bundle is loaded: {id_type} ids were mapped to current HGNC "
                "symbols without checking them against a bundle."
            ),
        ))
    if unmapped:
        warnings.append(ValidationWarning(
            code="unmapped_genes", count=len(unmapped),
            message=f"{len(unmapped)} gene(s) could not be mapped to an HGNC symbol and were left out.",
        ))
    if collapsed:
        warnings.append(ValidationWarning(
            code="genes_collapsed", count=collapsed,
            message=f"{collapsed} gene(s) mapped to an already-present symbol and were summed.",
        ))

    report = ValidationReport(accepted=True, warnings=warnings, **fields)
    return ParsedSample(report=report, values=values, normalized=normalized, warnings=warnings)
