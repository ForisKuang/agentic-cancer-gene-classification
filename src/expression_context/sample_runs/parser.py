"""Parse and validate one sample's gene-level expression file.

Accepted: ``.tsv`` / ``.csv`` / ``.txt``, optionally gzip-compressed (``.gz``).
Lines starting with ``#`` and blank lines are ignored.

- **Delimiter**: tab, comma, or runs of whitespace, whichever every sampled
  line after the first uses (tab first).
- **Header**: the first row is a header when it has fewer numeric fields than
  the second row. Without one, columns are named ``column_1``… A header one
  field shorter than the data rows (R row names) gets an empty first name.
- **Gene column**: HGNC symbol, Ensembl gene id (version and ``_PAR_Y`` rows
  handled) or Entrez id, detected from the values; a symbol column wins over
  Ensembl, Ensembl over Entrez. Entrez needs an integer column whose header
  says so (``entrez*``, ``gene_id``, ``id``…) or, without a header, the first.
- **Value column**: the one column whose header contains the token ``tpm``;
  otherwise the single remaining numeric column. Several candidates → rejected
  as ambiguous.
- **Values**: numeric, finite, non-negative; anything else rejects the file.
  Duplicate genes are summed (warning). Fewer than ``min_genes`` distinct genes
  → rejected. A TPM sum outside 0.5e6–1.5e6 (FPKM or counts?) and a maximum
  under 30 (log scale?) are warnings.

Normalization maps every gene to its canonical symbol with a ``GeneMapper``
(genes mapping to the same symbol are summed); unmapped genes are counted and
left out of the normalized table.
"""

from __future__ import annotations

import csv
import math
import re
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from src.expression_context.sample_runs.gene_map import GeneMapper
from src.expression_context.sample_runs.models import ValidationReport, ValidationWarning

MIN_GENES = 10_000
TPM_SUM_RANGE = (0.5e6, 1.5e6)
LOG_SCALE_MAX = 30.0
ALLOWED_SUFFIXES = (".tsv", ".csv", ".txt")
MAX_ERRORS_SHOWN = 10
MAX_UNMAPPED_EXAMPLES = 10

_ENSEMBL = re.compile(r"ENSG\d{6,}(\.\d+)?(_PAR_Y)?\Z", re.IGNORECASE)
_ENSEMBL_ANY = re.compile(r"ENS[A-Z]*[GTP]\d{6,}", re.IGNORECASE)
_INT = re.compile(r"\d{1,12}\Z")
_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-/@:]{0,63}\Z")
_TPM_HEADER = re.compile(r"(?<![a-z])tpm(?![a-z])")
_OTHER_UNIT_HEADER = re.compile(r"fpkm|rpkm|count|reads|cpm")
_MISSING = {"", "na", "nan", "n/a", "null", "none", "-", "inf", "-inf", "+inf", "infinity"}
_SYMBOL_HEADERS = (
    "hugo_symbol", "gene_symbol", "gene_name", "symbol", "genename", "external_gene_name",
    "hgnc_symbol", "gene", "name",
)
_ENTREZ_HEADERS = ("entrez_gene_id", "entrez_id", "entrez", "entrezid", "gene_id", "geneid", "id")
_SAMPLE_LINES = 200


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


def decompress(data: bytes, max_bytes: int) -> bytes:
    """Gunzip (all members), refusing output larger than ``max_bytes``."""
    out = bytearray()
    remaining = data
    try:
        while remaining:
            inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
            chunk = remaining
            while chunk:
                out += inflater.decompress(chunk, max_bytes + 1 - len(out))
                if len(out) > max_bytes:
                    raise _reject(
                        f"The decompressed file is larger than the {max_bytes} byte limit."
                    )
                chunk = inflater.unconsumed_tail
            out += inflater.flush()
            if not inflater.eof:
                raise _reject("The gzip file is truncated.")
            remaining = inflater.unused_data
    except zlib.error as exc:
        raise _reject(f"The file is not valid gzip data ({exc}).") from exc
    if len(out) > max_bytes:
        raise _reject(f"The decompressed file is larger than the {max_bytes} byte limit.")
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


def _detect_delimiter(lines: Sequence[str]) -> Optional[str]:
    sample = lines[:_SAMPLE_LINES]
    if all("\t" in line for line in sample):
        return "\t"
    if all("," in line for line in sample):
        return ","
    if all(len(line.split()) >= 2 for line in sample):
        return " "
    return None


def _split(lines: Sequence[str], delimiter: str) -> List[List[str]]:
    if delimiter == ",":
        return [[_clean(f) for f in row] for row in csv.reader(lines)]
    if delimiter == "\t":
        return [[_clean(f) for f in line.split("\t")] for line in lines]
    return [[_clean(f) for f in line.split()] for line in lines]


@dataclass
class _Column:
    index: int
    name: str
    ensembl: float = 0.0
    integer: float = 0.0
    numeric_or_missing: float = 0.0
    symbol: float = 0.0
    unique: float = 0.0


def _profile(index: int, name: str, values: Sequence[str]) -> _Column:
    col = _Column(index, name)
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


def _header_rank(name: str, preferred: Sequence[str]) -> int:
    key = name.strip().lower().replace(" ", "_").replace(".", "_")
    return preferred.index(key) if key in preferred else len(preferred)


def _pick_gene_column(
    cols: List[_Column], has_header: bool
) -> Tuple[Optional[_Column], Optional[str], List[_Column]]:
    """(chosen, id type, every identifier-like column)."""
    symbols = [c for c in cols if c.symbol >= 0.9 and c.unique >= 0.5]
    ensembls = [c for c in cols if c.ensembl >= 0.9]
    entrez = [
        c for c in cols
        if c.integer >= 0.99 and c.unique >= 0.5
        and (
            (has_header and (
                "entrez" in c.name.lower() or _header_rank(c.name, _ENTREZ_HEADERS) < len(_ENTREZ_HEADERS)
            ))
            or (not has_header and c.index == 0)
        )
    ]
    id_cols = symbols + ensembls + entrez
    if symbols:
        chosen = sorted(symbols, key=lambda c: (_header_rank(c.name, _SYMBOL_HEADERS), c.index))[0]
        return chosen, "symbol", id_cols
    if ensembls:
        return ensembls[0], "ensembl", id_cols
    if entrez:
        chosen = sorted(entrez, key=lambda c: ("entrez" not in c.name.lower(), c.index))[0]
        return chosen, "entrez", id_cols
    return None, None, id_cols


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


def _gene_key(raw: str, id_type: str) -> Tuple[Optional[str], bool]:
    """(normalized id, PAR_Y row?); None id = not a valid identifier."""
    if id_type == "ensembl":
        match = _ENSEMBL.match(raw)
        if not match:
            return None, False
        if raw.upper().endswith("_PAR_Y"):
            return None, True
        return raw.split(".", 1)[0].upper(), False
    if id_type == "entrez":
        return (str(int(raw)), False) if _INT.match(raw) else (None, False)
    if raw.startswith("__") or not _SYMBOL.match(raw) or _is_number(raw):
        return None, False  # e.g. HTSeq's __no_feature
    return raw, False


def parse_expression_file(
    data: bytes,
    filename: str,
    *,
    mapper: GeneMapper,
    max_decompressed_bytes: int = 256 * 1024 * 1024,
    min_genes: int = MIN_GENES,
) -> ParsedSample:
    """Parse, validate and normalize; raises ``SampleFileError`` on rejection."""
    _, gz = split_filename(filename)
    if gz or data[:2] == b"\x1f\x8b":
        if data[:2] != b"\x1f\x8b":
            raise _reject("The file is named .gz but is not gzip-compressed.")
        data = decompress(data, max_decompressed_bytes)
    text = _decode(data)
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if len(lines) < 2:
        raise _reject("The file has no data rows.")

    # Detected on the rows after the first: an R-style header (row names
    # omitted) can be a single field.
    delimiter = _detect_delimiter(lines[1:])
    if delimiter is None:
        raise _reject("Could not detect the delimiter: use tab- or comma-separated columns.")
    rows = _split(lines, delimiter)
    first, second = rows[0], rows[1]
    has_header = sum(map(_is_number, first)) < sum(map(_is_number, second))
    width = len(second)
    if has_header:
        header = list(first)
        if len(header) == width - 1:
            header = [""] + header
        data_rows = rows[1:]
    else:
        header = [f"column_{i + 1}" for i in range(width)]
        data_rows = rows
    header = [name or f"column_{i + 1}" for i, name in enumerate(header)]
    fields = {"delimiter": "tab" if delimiter == "\t" else ("comma" if delimiter == "," else "whitespace"),
              "has_header": has_header}
    if len(header) != width:
        raise _reject(
            f"The header has {len(header)} columns but the rows have {width}.", **fields
        )
    if width < 2:
        raise _reject("Need at least a gene column and a value column.", **fields)
    bad_width = [i for i, row in enumerate(data_rows) if len(row) != width]
    if bad_width:
        line_no = bad_width[0] + (2 if has_header else 1)
        raise _reject(
            f"{len(bad_width)} row(s) do not have {width} columns (first: data line {line_no}).",
            **fields,
        )

    cols = [_profile(i, header[i], [row[i] for row in data_rows]) for i in range(width)]
    gene_col, id_type, id_cols = _pick_gene_column(cols, has_header)
    if gene_col is None or id_type is None:
        raise _reject(
            "No gene identifier column found (expected HGNC symbols, Ensembl gene ids or "
            "Entrez ids).",
            **fields,
        )
    fields.update(gene_column=gene_col.name, gene_id_type=id_type)
    value_col, error = _pick_value_column(cols, id_cols, has_header)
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
    values: Dict[str, float] = {}
    duplicates = skipped = par_y = 0
    for offset, row in enumerate(data_rows):
        line_no = offset + (2 if has_header else 1)
        key, is_par_y = _gene_key(row[gene_col.index], id_type)
        if key is None:
            if is_par_y:
                par_y += 1
            else:
                skipped += 1
            continue
        raw_value = row[value_col.index]
        try:
            value = float(raw_value)
        except ValueError:
            value = math.nan
        problem = None
        if raw_value.strip().lower() in _MISSING or not math.isfinite(value):
            problem = f"data line {line_no}: missing or non-numeric value {raw_value!r} for {key}"
        elif value < 0:
            problem = f"data line {line_no}: negative value {raw_value} for {key}"
        if problem:
            n_errors += 1
            if len(errors) < MAX_ERRORS_SHOWN:
                errors.append(problem)
            continue
        if key in values:
            duplicates += 1
            values[key] += value
        else:
            values[key] = value

    fields.update(n_rows=len(data_rows), n_genes=len(values), n_duplicate_rows=duplicates,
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
    total = math.fsum(values.values())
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
            normalized[symbol] += value
        else:
            normalized[symbol] = value
    if not mapper.available:
        if id_type == "symbol":
            warnings.append(ValidationWarning(
                code="gene_mapping_unavailable",
                message="No statistics bundle is loaded: gene symbols were kept as given, unvalidated.",
            ))
        else:
            warnings.append(ValidationWarning(
                code="gene_mapping_unavailable",
                message=f"No statistics bundle is loaded: {id_type} ids could not be mapped to symbols.",
            ))
    elif id_type == "ensembl" and not mapper.ensembl:
        warnings.append(ValidationWarning(
            code="ensembl_mapping_unavailable",
            message=(
                "No Ensembl → HGNC mapping is available here; add a gene symbol column "
                "(e.g. gene_name) next to the Ensembl ids to normalize this sample."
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

    report = ValidationReport(
        accepted=True,
        warnings=warnings,
        n_mapped=len(values) - len(unmapped),
        n_unmapped=len(unmapped),
        unmapped_examples=sorted(unmapped)[:MAX_UNMAPPED_EXAMPLES],
        gene_mapping=mapper.source,
        **fields,
    )
    return ParsedSample(report=report, values=values, normalized=normalized, warnings=warnings)
