"""Parse and validate one sample's gene-level expression file.

Accepted: ``.tsv`` / ``.csv`` / ``.txt``, optionally gzip-compressed (``.gz``).
Blank records and comments are ignored, except that the final leading
comment can supply a TPM-labelled header.

- **Limits**: gzip is inflated in bounded chunks up to the expanded-size cap
  (by default the upload limit). Records are read by a quote-aware reader
  (``csv`` fed through a per-record character budget, so an unterminated
  quote can't swallow the file) and then validated and aggregated one at a
  time, with caps on record length, columns (counted on *parsed* fields, so
  commas inside quotes don't count), field length and rows (``ParseLimits``).
  Malformed or oversized records are rejected with a validation report. Only
  the first ``profile_rows`` records are kept in memory, to detect the layout.
- **Delimiter**: tab, then comma (both quote-aware: quoted fields may hold the
  delimiter or newlines), then runs of whitespace — whichever splits every
  sampled record after the first into at least two fields.
- **Columns, then header**: the gene and value columns are inferred from the
  records after the first. The first record is then a header only if it
  matches a recognized header layout — its value cell is not a number and
  either the gene cell or the value cell is a recognized header name
  (``gene``, ``gene_id``, ``Hugo_Symbol``, ``TPM``, ``FPKM``…), or the gene cell
  is not a valid identifier at all — or if it is one field short (R row
  names). Otherwise it is data and its value is validated like any row (so
  ``TP53,oops`` and ``TP53,NaN`` are rejected, and ``TPM1`` is a gene).
- **Gene column**: candidates are HGNC symbol, Ensembl gene id or Entrez id
  columns (shape from the values), ranked by (1) a recognized identifier
  header — type-specific (``hugo_symbol``, ``ensembl_gene_id``, ``entrez_id``…)
  above generic (``gene``, ``gene_id``, ``id``…) above none — then (2) mapping
  coverage, then (3) symbol > Ensembl > Entrez among recognized headers. A tie
  this leaves is rejected as ambiguous.
- **Value column**: among numeric columns that are not identifier columns,
  the one whose header has the token ``tpm`` (``TPM``, ``TPM_1``, not
  ``TPM1``); otherwise the single one. Several candidates → rejected.
- **Values** are validated before the identifier is looked at: numeric,
  finite, non-negative, or the file is rejected. Rows whose identifier is not
  valid for the column's type are then skipped (warning). Duplicate genes are
  summed (warning); every sum, and the total, must stay finite. Fewer than
  ``min_genes`` distinct genes, or fewer than ``min_mapped_genes`` distinct
  HGNC symbols after normalization, → rejected. A TPM sum outside
  0.5e6–1.5e6 (FPKM or counts?) and a maximum under 30 (log scale?) are
  warnings.
- **Schema**: the selected column labels are stored (``value_column`` is
  ``VARCHAR(255)``), so labels longer than ``MAX_LABEL_CHARS`` are rejected.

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
from dataclasses import dataclass, field, replace
from itertools import chain, islice
from typing import Dict, Iterator, List, Optional, Sequence, Tuple, Union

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
# Stored column labels must fit expression_context_sample_runs.value_column.
MAX_LABEL_CHARS = 255
MAX_COLUMN_SPEC_CHARS = 255
DELIMITER_SAMPLE_CHARS = 256 * 1024
DELIMITER_SAMPLE_RECORDS = 200


@dataclass(frozen=True)
class ParseLimits:
    max_columns: int = 64
    # RSEM's transcript_id(s) column lists every transcript of a gene.
    max_field_chars: int = 16_384
    # One logical record (quoted newlines included); bounds what an
    # unterminated quote can swallow.
    max_record_chars: int = 1024 * 1024
    max_rows: int = 1_000_000
    # Records kept in memory to detect the layout (delimiter, columns, header).
    profile_rows: int = 5_000


_ENSEMBL = re.compile(r"ENSG\d{6,}(\.\d+)?(_PAR_Y)?\Z", re.IGNORECASE)
_ENSEMBL_ANY = re.compile(r"ENS[A-Z]*[GTP]\d{6,}", re.IGNORECASE)
_INT = re.compile(r"\d{1,12}\Z")
_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-/@:]{0,63}\Z")
# A whole token: "TPM", "tpm_1", "sample.TPM" — but not the gene "TPM1".
_TPM_HEADER = re.compile(r"(?<![a-z0-9])tpm(?![a-z0-9])")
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
                pending: Union[bytes, memoryview] = chunk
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


def _is_id_header(name: str) -> bool:
    key = _header_key(name)
    return key in _GENERIC_HEADERS or any(key in names for names in _SPECIFIC_HEADERS.values())


def _is_value_header(name: str) -> bool:
    key = _header_key(name)
    return key in _OTHER_HEADERS or bool(_TPM_HEADER.search(key)) or bool(
        _OTHER_UNIT_HEADER.search(key)
    )


# ------------------------------------------------------------------ records


class _RecordTooLong(Exception):
    def __init__(self, line: int) -> None:
        super().__init__(line)
        self.line = line


class _BudgetedLines:
    """Physical lines (endings kept, for ``csv``) with a per-record budget."""

    def __init__(self, text: str, max_chars: int) -> None:
        self._lines = iter(io.StringIO(text, newline=""))
        self._max = max_chars
        self.used = 0
        self.line_no = 0
        self.first_line = ""

    def __iter__(self) -> "_BudgetedLines":
        return self

    def __next__(self) -> str:
        line = next(self._lines)
        self.line_no += 1
        if not self.used:
            self.first_line = line
        self.used += len(line)
        if self.used > self._max:
            raise _RecordTooLong(self.line_no)
        return line

    def reset(self) -> None:
        self.used = 0


Record = Tuple[int, List[str]]  # (first physical line, cleaned fields)


def _records(
    text: str, delimiter: str, limits: ParseLimits, *, strict: bool = True,
    leading_comment: Optional[List[str]] = None,
) -> Iterator[Record]:
    """Logical records, bounded and validated against ``limits``; malformed
    or oversized records raise ``SampleFileError``."""
    lines = _BudgetedLines(text, limits.max_record_chars)
    if delimiter == " ":
        source: Iterator[List[str]] = (
            line.split(None, limits.max_columns) for line in lines
        )
    else:
        # strict: a quote right after a closing quote, or an unterminated
        # quote at the end of the file, is an error (not silently accepted).
        source = csv.reader(lines, delimiter=delimiter, quotechar='"', doublequote=True,
                            strict=strict)
    while True:
        start = lines.line_no + 1
        try:
            raw = next(source)
        except StopIteration:
            return
        except _RecordTooLong as exc:
            raise _reject(
                f"line {start}: a record is longer than {limits.max_record_chars} characters "
                f"(by line {exc.line}; an unterminated quote?)."
            ) from None
        except csv.Error as exc:
            raise _reject(f"line {start}: malformed record ({exc}).") from None
        finally:
            lines.reset()
        if not raw or all(not value.strip() for value in raw):
            continue
        if raw[0].lstrip().startswith("#"):
            if leading_comment is not None:
                leading_comment[:] = [lines.first_line.lstrip().removeprefix("#").lstrip()]
            continue
        if len(raw) > limits.max_columns:
            raise _reject(f"line {start}: more than {limits.max_columns} columns.")
        for value in raw:
            if len(value) > limits.max_field_chars:
                raise _reject(
                    f"line {start}: a field is longer than {limits.max_field_chars} characters."
                )
        leading_comment = None
        yield start, [_clean(value) for value in raw]


def _commented_header(
    comment: Sequence[str], delimiter: str, limits: ParseLimits, width: int
) -> Optional[List[str]]:
    if not comment:
        return None
    try:
        record = next(_records(comment[0], delimiter, limits), None)
    except SampleFileError:
        return None  # ordinary comments do not have to follow the table format
    if record is None:
        return None
    _, names = record
    if len(names) != width or not any(_is_id_header(name) for name in names):
        return None
    return names if any(_TPM_HEADER.search(name.lower()) for name in names) else None


def _detect_delimiter(text: str, limits: ParseLimits) -> Optional[str]:
    """The first delimiter that splits every sampled record after the first
    into at least two fields (quote-aware for tab and comma)."""
    # Only record widths matter here; the column and field caps are enforced
    # by the full parse (with the chosen delimiter), so they are relaxed over
    # this bounded sample.
    limits = replace(limits, max_columns=DELIMITER_SAMPLE_CHARS,
                     max_field_chars=limits.max_record_chars)
    truncated = len(text) > DELIMITER_SAMPLE_CHARS
    sample = text[:DELIMITER_SAMPLE_CHARS]
    if truncated:
        sample = sample[: sample.rfind("\n") + 1] or sample
    for delimiter in ("\t", ",", " "):
        records: List[Record] = []
        try:
            records.extend(islice(_records(sample, delimiter, limits, strict=False),
                                  DELIMITER_SAMPLE_RECORDS))
        except SampleFileError:
            # A record cut off by the sample (or a real problem the full
            # parse will report) ends the sample.
            pass
        rest = records[1:]
        if truncated and len(rest) > 1:
            rest = rest[:-1]  # possibly cut off
        if rest and all(len(row) >= 2 for _, row in rest):
            return delimiter
    return None


# ------------------------------------------------------------------ columns


@dataclass
class _Column:
    index: int
    values: List[str]
    ensembl: float = 0.0
    integer: float = 0.0
    numeric_or_missing: float = 0.0
    symbol: float = 0.0
    unique: float = 0.0


def _profile(index: int, values: List[str]) -> _Column:
    col = _Column(index, values)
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


def _header_tier(name: Optional[str], id_type: str) -> int:
    if name is None:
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


@dataclass
class _Layout:
    gene: _Column
    id_type: str
    value: _Column


def _label(names: Optional[Sequence[str]], index: int) -> str:
    return names[index] if names is not None and names[index] else f"column_{index + 1}"


def _id_types(col: _Column, name: Optional[str], headerless: bool) -> List[str]:
    """Identifier types a column's values have the shape of."""
    types = []
    if col.symbol >= 0.9 and col.unique >= 0.5:
        types.append("symbol")
    if col.ensembl >= 0.9:
        types.append("ensembl")
    if col.integer >= 0.99 and col.unique >= 0.5 and (
        _header_tier(name, "entrez") > 0 or (headerless and col.index == 0)
    ):
        types.append("entrez")
    return types


def _gene_candidates(
    cols: List[_Column], names: Optional[Sequence[str]], mapper: GeneMapper,
    exclude: Optional[int] = None,
) -> List[_Candidate]:
    found: List[_Candidate] = []
    for col in cols:
        if col.index == exclude:
            continue
        name = names[col.index] if names is not None else None
        for id_type in _id_types(col, name, names is None):
            found.append(_Candidate(col, id_type, _header_tier(name, id_type),
                                    _coverage(col, id_type, mapper)))
    found.sort(key=lambda c: c.score, reverse=True)
    return found


def _best_gene(
    candidates: List[_Candidate], names: Optional[Sequence[str]]
) -> Union[_Candidate, str]:
    if not candidates:
        return ("No gene identifier column found (expected HGNC symbols, Ensembl gene ids or "
                "Entrez ids).")
    best = candidates[0]
    rivals = [c for c in candidates[1:] if c.score == best.score and c.column is not best.column]
    if rivals:
        labels = ", ".join(repr(_label(names, c.column.index)) for c in [best] + rivals)
        return (f"Ambiguous gene column: {labels} are equally likely identifier columns. "
                "Name the gene column (e.g. 'gene_name', 'ensembl_gene_id', 'entrez_id'), "
                "upload only the gene and TPM columns, or choose the gene column on upload.")
    return best


def _override_gene_type(col: _Column, mapper: GeneMapper) -> Optional[str]:
    """The identifier type of a column the user named as the gene column."""
    shapes = []
    if col.symbol >= 0.9:
        shapes.append("symbol")
    if col.ensembl >= 0.9:
        shapes.append("ensembl")
    if col.integer >= 0.99:
        shapes.append("entrez")
    if not shapes:
        return None
    return max(shapes, key=lambda t: (_coverage(col, t, mapper), _TYPE_PREFERENCE[t]))


_COLUMN_NUMBER = re.compile(r"[0-9]+")  # ASCII only: not '²', '٣', …


def _column_number(spec: str, width: int, what: str) -> Tuple[Optional[int], Optional[str]]:
    """(0-based index, error) for a 1-based column-number override; (None,
    None) when ``spec`` is not a number (then it is a header name)."""
    if not _COLUMN_NUMBER.fullmatch(spec):
        return None, None
    index = int(spec) - 1
    if not 0 <= index < width:
        return None, f"{what} {spec} is out of range: the file has {width} columns."
    return index, None


def _column_name(spec: str, names: Optional[Sequence[str]], what: str) -> Tuple[Optional[int], Optional[str]]:
    """(0-based index, error) for a header-name override. A name resolves only
    against a row 1 that is a header on its own evidence (rule B): naming a
    column never makes a data row a header."""
    if names is None:
        return None, (f"{what} {spec!r} names a header column, but the first row is not a "
                      "header (it was read as data); choose the column by its 1-based number, "
                      "or label the columns, e.g. 'gene' and 'TPM'.")
    exact = [i for i, name in enumerate(names) if name == spec]
    folded = [i for i, name in enumerate(names) if name.lower() == spec.lower()]
    matches = exact or folded
    if len(matches) != 1:
        found = "no" if not matches else "several"
        return None, f"{what} {spec!r}: {found} header column has that name."
    return matches[0], None


def _select_layout(
    cols: List[_Column],
    names: Optional[Sequence[str]],
    mapper: GeneMapper,
    gene_index: Optional[int] = None,
    value_index: Optional[int] = None,
    *,
    commented_names: Optional[Sequence[str]] = None,
) -> Union[_Layout, str]:
    """The gene and value columns (rule A), or why none can be chosen.
    ``names`` are the header labels (None: no header row); explicit indexes
    (user overrides) apply subject to the TPM label rule."""
    # 1. The value column: an explicit TPM label, resolved first in every case
    #    and before any look at the values, so a TPM column with bad values is
    #    still *the* value column (and fails validation). An override only
    #    chooses among columns when no column is labelled TPM.
    tpm_names = names if names is not None else commented_names
    if tpm_names is not None:
        tpm = [i for i, name in enumerate(tpm_names) if name and _TPM_HEADER.search(name.lower())]
        if len(tpm) > 1:
            labels = ", ".join(repr(tpm_names[i]) for i in tpm)
            return f"Ambiguous value column: several TPM columns ({labels}); upload one."
        if tpm:
            if value_index is not None and value_index != tpm[0]:
                return (f"Value column override {_label(tpm_names, value_index)!r} conflicts with "
                        f"the TPM-labelled column {tpm_names[tpm[0]]!r}: a file with a TPM column "
                        "must use it (fix its values, or upload only the column you mean).")
            value_index = tpm[0]
    if gene_index is not None and gene_index == value_index:
        return "The gene column and the value column must be different columns."
    # 2. The gene column: an override, else the best-ranked candidate.
    if gene_index is not None:
        id_type = _override_gene_type(cols[gene_index], mapper)
        if id_type is None:
            return (f"Gene column {_label(names, gene_index)!r} does not hold HGNC symbols, "
                    "Ensembl gene ids or Entrez ids.")
        gene, candidates = cols[gene_index], []
    else:
        candidates = _gene_candidates(cols, names, mapper, exclude=value_index)
        best = _best_gene(candidates, names)
        if isinstance(best, str):
            return best
        gene, id_type = best.column, best.id_type
    # 3. Otherwise the single numeric, non-identifier column.
    if value_index is None:
        id_indexes = {c.column.index for c in candidates} | {gene.index}
        numeric = [c for c in cols if c.index not in id_indexes and c.numeric_or_missing >= 0.99]
        if not numeric:
            return "No numeric value column found."
        if len(numeric) > 1:
            labels = ", ".join(repr(_label(names, c.index)) for c in numeric)
            return (f"Ambiguous value column: no column is labelled TPM and several are numeric "
                    f"({labels}). Label the TPM column 'TPM', upload only the gene and TPM "
                    "columns, or choose the value column on upload.")
        value_index = numeric[0].index
    if value_index == gene.index:
        return "The gene column and the value column must be different columns."
    return _Layout(gene, id_type, cols[value_index])


_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9 _.\-()/#%:+]*\Z")


def _known_anywhere(raw: str, mapper: GeneMapper) -> bool:
    """Whether ``raw`` is a known gene id of any type."""
    for id_type in ("symbol", "ensembl", "entrez"):
        key, _ = _gene_key(raw, id_type)
        if key is not None and mapper.is_known(key, id_type):
            return True
    return False


def _row1_is_header(
    first: Sequence[str], gene_index: Optional[int], r_style: bool, mapper: GeneMapper
) -> bool:
    """Rule B: affirmative evidence only.

    (a) a recognized gene-column or TPM label; or
    (b) every field is a non-numeric label (starts with a letter) and the
        field over the inferred gene column — every field, for an R-style
        row, or when the gene column can't be inferred — is not a known gene,
        Ensembl or Entrez id.
    """
    if any(_is_id_header(name) or _TPM_HEADER.search(name.lower()) for name in first):
        return True
    if not all(not _is_number(name) and _LABEL.match(name) for name in first):
        return False
    if r_style or gene_index is None:
        probe = list(first)
    else:
        probe = [first[gene_index]]
    return not any(_known_anywhere(name, mapper) for name in probe)


# ------------------------------------------------------------------ parsing


def parse_expression_file(
    data: bytes,
    filename: str,
    *,
    mapper: GeneMapper,
    max_decompressed_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
    min_genes: int = MIN_GENES,
    min_mapped_genes: int = MIN_MAPPED_GENES,
    limits: ParseLimits = ParseLimits(),
    gene_column: Optional[str] = None,
    value_column: Optional[str] = None,
) -> ParsedSample:
    """Parse, validate and normalize; raises ``SampleFileError`` on rejection.
    ``gene_column`` / ``value_column`` (a header name or a 1-based index)
    override the detected columns subject to the TPM label rule."""
    _, gz = split_filename(filename)
    if gz or data[:2] == b"\x1f\x8b":
        if data[:2] != b"\x1f\x8b":
            raise _reject("The file is named .gz but is not gzip-compressed.")
        data = decompress(data, max_decompressed_bytes)
    elif len(data) > max_decompressed_bytes:
        raise _reject(f"The file is larger than the {max_decompressed_bytes} byte limit.")
    text = _decode(data)
    del data

    delimiter = _detect_delimiter(text, limits)
    if delimiter is None:
        # Distinguish "nothing there" from "no delimiter".
        try:
            seen = list(islice(_records(text, "\t", limits, strict=False), 2))
        except SampleFileError:
            seen = [(0, []), (0, [])]
        if len(seen) < 2:
            raise _reject("The file has no data rows.")
        raise _reject("Could not detect the delimiter: use tab- or comma-separated columns.")
    fields = {"delimiter": {"\t": "tab", ",": "comma"}.get(delimiter, "whitespace")}
    leading_comment: List[str] = []
    records = _records(text, delimiter, limits, leading_comment=leading_comment)
    try:
        prefix = list(islice(records, limits.profile_rows + 1))
    except SampleFileError as exc:
        raise _reject(*exc.report.errors, **fields) from None
    if len(prefix) < 2:
        raise _reject("The file has no data rows.", **fields)

    first_line, first = prefix[0]
    width = len(prefix[1][1])
    if width < 2:
        raise _reject("Need at least a gene column and a value column.", **fields)
    sample_rows = [row for _, row in prefix[1:] if len(row) == width]
    cols = [_profile(i, [row[i] for row in sample_rows]) for i in range(width)]

    # The first record as header labels, if it fits (R-style: one short).
    r_style = len(first) == width - 1
    if len(first) == width:
        candidate_names: Optional[List[str]] = list(first)
    elif r_style:
        candidate_names = [""] + list(first)
    else:
        candidate_names = None

    # Overrides (validated). Column numbers resolve now; header names only
    # once rule B has decided, on its own evidence, that row 1 is a header.
    override: Dict[str, Optional[int]] = {"gene": None, "value": None}
    by_name: Dict[str, Tuple[str, str]] = {}
    for key, spec, what in (("gene", gene_column, "Gene column"),
                            ("value", value_column, "Value column")):
        spec = (spec or "").strip()
        if not spec:
            continue
        if len(spec) > MAX_COLUMN_SPEC_CHARS:
            raise _reject(f"{key}_column is longer than {MAX_COLUMN_SPEC_CHARS} characters.", **fields)
        if spec.lstrip("+-").isdigit() and not _COLUMN_NUMBER.fullmatch(spec):
            raise _reject(f"{what} must use an unsigned ASCII column number or a header name.", **fields)
        index, problem = _column_number(spec, width, what)
        if problem:
            raise _reject(problem, **fields)
        if index is None:
            by_name[key] = (spec, what)
        override[key] = index
    fields["columns_from"] = "override" if (by_name or any(
        v is not None for v in override.values())) else "detected"

    # Rule B: decide whether the first record is a header before consulting comments.
    if candidate_names is None:
        has_header = False
    else:
        inferred_gene = override["gene"]
        if inferred_gene is None:
            shape_best = _best_gene(
                _gene_candidates(cols, None, mapper, exclude=override["value"]), None
            )
            inferred_gene = shape_best.column.index if isinstance(shape_best, _Candidate) else None
        has_header = _row1_is_header(first, inferred_gene, r_style, mapper)
    commented_names = None if has_header else _commented_header(leading_comment, delimiter, limits, width)
    names_for_layout = candidate_names if has_header else commented_names
    fields["has_header"] = names_for_layout is not None
    for key, (spec, what) in by_name.items():
        index, problem = _column_name(spec, names_for_layout, what)
        if problem:
            raise _reject(problem, **fields)
        if key == "gene" and has_header and not _row1_is_header(first, index, r_style, mapper):
            fields["has_header"] = False
            raise _reject(
                f"Gene column {spec!r} identifies a gene in the first row, so that row is data. "
                "Choose the column by its 1-based number or add a header.", **fields
            )
        override[key] = index

    # Rule A: the columns, under that decision.
    layout = _select_layout(
        cols, candidate_names if has_header else None, mapper, override["gene"], override["value"],
        commented_names=commented_names,
    )
    if not isinstance(layout, _Layout):
        raise _reject(layout, **fields)
    names = [
        name or f"column_{i + 1}"
        for i, name in enumerate(names_for_layout or [""] * width)
    ]
    data_prefix = prefix[1:] if has_header else prefix
    gene_col, id_type, value_col = layout.gene, layout.id_type, layout.value
    gene_name, value_name = names[gene_col.index], names[value_col.index]
    fields.update(gene_column=gene_name[:MAX_LABEL_CHARS], gene_id_type=id_type,
                  value_column=value_name[:MAX_LABEL_CHARS])
    for label, name in (("gene", gene_name), ("value", value_name)):
        if len(name) > MAX_LABEL_CHARS:
            raise _reject(
                f"The {label} column header is longer than {MAX_LABEL_CHARS} characters.", **fields
            )

    warnings: List[ValidationWarning] = []
    if names_for_layout is not None and not _TPM_HEADER.search(value_name.lower()):
        hint = (
            " — its header suggests another unit"
            if _OTHER_UNIT_HEADER.search(value_name.lower()) else ""
        )
        warnings.append(ValidationWarning(
            code="value_column_not_tpm",
            message=f"Value column {value_name!r} is not labelled TPM; treated as TPM{hint}.",
        ))

    errors: List[str] = []
    n_errors = 0

    def error_at(line_no: int, message: str) -> None:
        nonlocal n_errors
        n_errors += 1
        if len(errors) < MAX_ERRORS_SHOWN:
            if line_no == first_line and names_for_layout is None:
                message += (" (line 1 was read as data; if it is a header, name its columns, "
                            "e.g. 'gene' and 'TPM')")
            errors.append(f"line {line_no}: {message}")

    values: Dict[str, float] = {}
    duplicates = skipped = par_y = n_rows = 0
    try:
        for line_no, row in chain(data_prefix, records):
            n_rows += 1
            if n_rows > limits.max_rows:
                raise _reject(f"More than {limits.max_rows} data rows.", **fields)
            if len(row) != width:
                error_at(line_no, f"expected {width} columns, found {len(row)}")
                continue
            raw_id, raw_value = row[gene_col.index], row[value_col.index]
            # The value is validated first: a bad value is an error even on a
            # row whose identifier is then skipped.
            try:
                value = float(raw_value)
            except ValueError:
                value = math.nan
            if raw_value.strip().lower() in _MISSING or not math.isfinite(value):
                error_at(line_no, f"missing or non-numeric value {raw_value!r} for {raw_id!r}")
                continue
            if value < 0:
                error_at(line_no, f"negative value {raw_value} for {raw_id!r}")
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
                    error_at(line_no, f"summing duplicate {key!r} overflows")
                    continue
                values[key] = total_for_key
            else:
                values[key] = value
    except SampleFileError as exc:
        if exc.report.n_rows or exc.report.gene_id_type:
            raise
        raise _reject(*exc.report.errors, **fields) from None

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
    floor = max(1, min_mapped_genes)
    if len(normalized) < floor:
        hint = ""
        if id_type == "entrez" and not mapper.available:
            hint = " Entrez ids need a loaded statistics bundle; upload symbols instead."
        raise _reject(
            f"Only {len(normalized)} distinct HGNC symbols from {len(values)} genes "
            f"({n_mapped} mapped); at least {floor} are required.{hint}",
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
