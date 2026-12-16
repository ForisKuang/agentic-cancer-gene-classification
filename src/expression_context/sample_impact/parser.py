"""Select one sample before converting cBioPortal records. Never echo cell values."""

import json
import re
from datetime import datetime

from pydantic import ValidationError

from ..sample_runs.models import SAMPLE_ID_PATTERN, SampleRunRecord
from ..sample_runs.multipart import FormPart
from ..sample_runs.parser import ParseLimits, _records, decompress
from .models import CALLS, CNA, SV, ImpactRecord, Mutation, merge_gene
from .symbols import GENES, canonical, cdkn2a_reason, cdkn2a_source, resolve, transcript_mismatch

LIMITS = ParseLimits(max_columns=50000)
PREFIX = re.compile(r"^(P-?[0-9]+|TCGA-[A-Z0-9]{2}-[A-Z0-9]{4})(?:[-_.]|$)", re.I)


class InvalidImpact(ValueError):
    pass


def _integer(raw):
    if raw in (None, "", "NA"):
        return None
    if not re.fullmatch("[0-9]{1,12}", raw):
        raise ValueError
    return int(raw)


def _symbol(row, entrez, line, prefix="", *, mutation=False):
    raw = row.get(prefix + "Hugo_Symbol", "")
    number = row.get(prefix + "Entrez_Gene_Id")
    mapped = entrez.get(number) if number and number not in ("NA", "0") else None
    sequence = mutation or bool(prefix)
    if number == "1029":
        mapped = "CDKN2A"
    if sequence and raw and mapped == "CDKN2A" and (reason := cdkn2a_reason(raw, mapped)):
        if reason == "p14arf_reading_frame" and cdkn2a_source(raw) == "gene":
            return mapped, raw, False
        return raw, None, reason == "gene_id_mismatch"
    if raw and raw.upper() not in ("NA", "UNKNOWN"):
        gene = resolve(raw, sequence=sequence, mapped=mapped)
        mismatch = transcript_mismatch(raw, mapped) or bool(
            raw.upper() in GENES and mapped and canonical(mapped) != gene
        )
        return gene, raw if gene != raw else None, mismatch
    if mapped:
        return canonical(mapped), None, False
    if number and number not in ("NA", "0"):
        raise InvalidImpact(f"line {line}: Entrez ID cannot be resolved in the active bundle.")
    return None, None, False


def _mutation(row, resolved, status):
    gene, source, mismatch = resolved
    alt, ref, depth = (_integer(row.get(k)) for k in ("t_alt_count", "t_ref_count", "t_depth"))
    vaf = row.get("VAF") or row.get("vaf")
    if vaf in ("NA", ""):
        vaf = None
    if alt is not None:
        total = depth if depth is not None else alt + ref if ref is not None else None
        if total is not None:
            if alt > total:
                raise ValueError
            if total and vaf is None:
                vaf = alt / total
    change = row.get("HGVSp_Short")
    if gene == "TERT" and row["Variant_Classification"] == "5'Flank" and change in (None, "", "NA"):
        change = "Promoter"
    return Mutation(
        gene=gene,
        source_gene=source,
        gene_id_mismatch=mismatch,
        origin=status if status in {"somatic", "germline"} else "unknown",
        genome_build=row.get("NCBI_Build") or None,
        protein_change=change or None,
        consequence=row["Variant_Classification"],
        vaf=float(vaf) if vaf is not None else None,
        chromosome=row.get("Chromosome") or None,
        start=_integer(row.get("Start_Position")),
        end=_integer(row.get("End_Position")),
    )


def _sv(row, first, second):
    kind = row.get("Class", "").upper()

    if not first[0]:
        first, second = second, first
    return SV(
        gene1=first[0],
        source_gene1=first[1],
        gene2=second[0],
        source_gene2=second[1],
        gene_id_mismatch=first[2] or second[2],
        description=row.get("Event_Info") or None,
        origin=row["SV_Status"].upper(),
        sv_type=kind
        if kind in {"DELETION", "INSERTION", "INVERSION", "TRANSLOCATION", "DUPLICATION"}
        else "UNKNOWN",
    )


def _table(kind, text, sample, entrez):
    rows = _records(text, "\t", LIMITS)
    line, header = next(rows, (1, []))
    if not header or "" in header or len(set(header)) != len(header):
        raise InvalidImpact(f"{kind} line {line}: missing or duplicate header.")
    matrix = kind == "cna" and not {"Sample_Id", "Value"} <= set(header)
    selector = "Tumor_Sample_Barcode" if kind == "maf" else "Sample_Id"
    if matrix:
        if sample not in header or sample in {"Hugo_Symbol", "Entrez_Gene_Id"}:
            raise InvalidImpact(f"CNA line {line}: no matching sample column.")
    elif selector not in header:
        raise InvalidImpact(f"{kind} line {line}: missing sample column.")
    # Only materialize the selected column and identifiers in wide matrices.
    indices = (
        {
            key: header.index(key)
            for key in ("Hugo_Symbol", "Entrez_Gene_Id", sample)
            if key in header
        }
        if matrix
        else {}
    )
    excluded = 0
    findings = []
    covered = set()
    # Keep zero rows compact even in genome-wide matrices. Materialize
    # neutral calls only where they must be reconciled with an alteration.
    zeros = {}
    altered = {}
    seen = set()
    matched = False
    for n, (line, cells) in enumerate(rows, 1):
        if n > LIMITS.max_rows or len(cells) != len(header):
            raise InvalidImpact(f"{kind} line {line}: row limit or incorrect field count.")
        row = {key: cells[i] for key, i in indices.items()} if matrix else dict(zip(header, cells))
        if not matrix and row[selector] != sample:
            continue
        matched = True
        try:
            if kind == "maf":
                status = row.get("Mutation_Status", "").casefold()
                if status in {"wildtype", "loh", "none"}:
                    excluded += 1
                    continue
                findings.append(_mutation(row, _symbol(row, entrez, line, mutation=True), status))
            elif kind == "sv":
                findings.append(
                    _sv(
                        row,
                        _symbol(row, entrez, line, "Site1_"),
                        _symbol(row, entrez, line, "Site2_"),
                    )
                )
            else:
                gene, source, mismatch = _symbol(row, entrez, line)
                literal = source or gene
                if not gene or len(literal) > 256 or literal in seen:
                    raise ValueError
                seen.add(literal)
                value = row[sample if matrix else "Value"]
                if value == "NA":
                    continue
                if not mismatch:
                    covered.add(gene)
                if value == "0":
                    zeros.setdefault(gene, []).append((source, mismatch))
                else:
                    if value not in ("-2", "-1.5", "-1", "1", "2"):
                        raise ValueError
                    call = CNA(
                        gene=gene,
                        source_gene=source,
                        gene_id_mismatch=mismatch,
                        change=CALLS[float(value)],
                        value=float(value),
                    )
                    altered.setdefault(gene, []).append(call)
                    if len(altered) > 10000:
                        raise ValueError
            if len(findings) > 10000:
                raise ValueError
        except InvalidImpact:
            raise
        except (ValueError, KeyError, OverflowError):
            raise InvalidImpact(
                f"{kind} line {line}: invalid or missing alteration fields, duplicate gene or too many findings."
            ) from None
    if not matched:
        raise InvalidImpact(f"{kind}: no matching sample rows.")
    section = {"status": "assessed", "findings": findings}
    if kind == "maf":
        section["excluded_count"] = excluded
    if kind == "cna":
        for gene, calls in altered.items():
            for source, mismatch in zeros.pop(gene, []):
                calls.append(
                    CNA(
                        gene=gene,
                        source_gene=source,
                        gene_id_mismatch=mismatch,
                        change="neutral",
                        value=0,
                    )
                )
            findings.append(merge_gene(gene, calls))
        section.update(
            coverage_sources={
                source: gene
                for gene, rows in zeros.items()
                for source, mismatch in rows
                if source and not mismatch
            },
            covered_genes=sorted(covered),
            status="assessed" if covered or findings else "not_assessed",
        )
    return section


def _unique(items):
    if len(dict(items)) != len(items):
        raise InvalidImpact("Duplicate JSON field.")
    return dict(items)


def _location(text, path):
    """Walk only the failing JSON path, skipping siblings with the stdlib decoder."""
    decoder = json.JSONDecoder()
    pos = 0

    def skip():
        nonlocal pos
        while pos < len(text) and text[pos] in " \r\t\n,:":
            pos += 1

    skip()
    for key in path:
        if pos >= len(text) or text[pos] not in "[{":
            break
        obj = text[pos] == "{"
        pos += 1
        skip()
        index = 0
        while text[pos] not in "]}":
            if obj:
                name, pos = decoder.raw_decode(text, pos)
                skip()
            else:
                name = index
            if name == key:
                break
            _, pos = decoder.raw_decode(text, pos)
            skip()
            index += 1
        else:
            break
    return 1 + text.count("\n", 0, pos)


def parse(
    parts: dict[str, FormPart],
    run: SampleRunRecord,
    actor: str,
    now: datetime,
    budget: int,
    entrez: dict[str, str],
) -> ImpactRecord:
    def field(key):
        return parts[key].content.decode().strip() if key in parts else ""

    sample = field("impact_sample_id")
    if not SAMPLE_ID_PATTERN.fullmatch(sample):
        raise InvalidImpact("Enter a valid IMPACT sample ID.")
    left, right = PREFIX.match(run.sample_id), PREFIX.match(sample)
    if left and right and left[1].upper().replace("-", "") != right[1].upper().replace("-", ""):
        raise InvalidImpact("Patient prefixes disagree.")
    files = {k: p for k, p in parts.items() if p.filename}
    if (
        not files
        or files.keys() - {"json", "maf", "cna", "sv"}
        or ("json" in files and len(files) > 1)
    ):
        raise InvalidImpact("Choose one JSON file or cBioPortal files.")
    doc: dict[str, object] = {"schema_version": 1}
    source = ""
    for kind, part in files.items():
        data = part.content
        if data.startswith(b"\x1f\x8b") or (part.filename or "").lower().endswith(".gz"):
            data = decompress(data, budget)
        budget -= len(data)
        if budget < 0:
            raise InvalidImpact("Expanded files exceed the size limit.")
        text = data.decode("utf-8-sig")
        if kind == "json":
            source = text
            try:
                doc = json.loads(text, object_pairs_hook=_unique)
            except json.JSONDecodeError as exc:
                raise InvalidImpact(f"Invalid JSON at line {exc.lineno}.") from None
            if (
                not isinstance(doc, dict)
                or type(doc.get("schema_version")) is not int
                or doc.get("impact_sample_id") != sample
            ):
                raise InvalidImpact("Expected versioned JSON for the entered sample.")
        else:
            doc[{"maf": "mutations", "cna": "cnas", "sv": "svs"}[kind]] = _table(
                kind, text, sample, entrez
            )
    metadata = dict(
        impact_sample_id=sample,
        run_id=run.run_id,
        oncotree_code=field("oncotree_code").upper(),
        pairing=field("pairing"),
    )
    for key in ("assay", "panel_version"):
        if field(key):
            metadata[key] = field(key)
    for key, value in metadata.items():
        if doc.get(key, value) != value:
            raise InvalidImpact("JSON metadata disagrees with the form or run.")
    doc.update(metadata, confirmed_by=actor, confirmed_at=now)
    try:
        record = ImpactRecord.model_validate(doc)
    except ValidationError as exc:
        path = exc.errors(include_input=False)[0]["loc"]
        where = f" at line {_location(source, path)}" if source else ""
        raise InvalidImpact(
            f"Invalid IMPACT fields{where}. Check pairing, tumour code and section values."
        ) from None

    return record
