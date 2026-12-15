"""Select one sample before converting cBioPortal records. Never echo cell values."""

import json
import re
from datetime import datetime

from pydantic import ValidationError

from ..sample_runs.models import SAMPLE_ID_PATTERN, SampleRunRecord
from ..sample_runs.multipart import FormPart
from ..sample_runs.parser import ParseLimits, _records, decompress
from .models import CNA, SV, ImpactRecord, Mutation

LIMITS = ParseLimits(max_columns=8192)
CALLS = {"-2": "deletion", "-1": "shallow_deletion", "1": "gain", "2": "amplification"}
PREFIX = re.compile(r"^(P-?[0-9]+|TCGA-[A-Z0-9]{2}-[A-Z0-9]{4})(?:[-_.]|$)", re.I)


class InvalidImpact(ValueError):
    pass


def _integer(raw):
    if raw in (None, "", "NA"):
        return None
    if not re.fullmatch("[0-9]{1,12}", raw):
        raise ValueError
    return int(raw)


def _mutation(row):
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
    return Mutation(
        gene=row["Hugo_Symbol"],
        protein_change=row.get("HGVSp_Short") or None,
        consequence=row["Variant_Classification"],
        vaf=float(vaf) if vaf is not None else None,
        chromosome=row.get("Chromosome") or None,
        start=_integer(row.get("Start_Position")),
        end=_integer(row.get("End_Position")),
    )


def _sv(row):
    kind = row.get("Class", "").upper()
    description = row.get("Event_Info") or row.get("Annotation") or kind
    return SV(
        gene1=row["Site1_Hugo_Symbol"],
        gene2=row["Site2_Hugo_Symbol"],
        description=description,
        origin=row["SV_Status"].upper(),
        fusion=description.strip().lower() == "fusion",
        sv_type=kind
        if kind in {"DELETION", "INSERTION", "INVERSION", "TRANSLOCATION", "DUPLICATION"}
        else "UNKNOWN",
    )


def _table(kind, text, sample):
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
    findings = []
    covered = set()
    seen = set()
    matched = False
    for n, (line, cells) in enumerate(rows, 1):
        if n > LIMITS.max_rows or len(cells) != len(header):
            raise InvalidImpact(f"{kind} line {line}: row limit or incorrect field count.")
        row = dict(zip(header, cells))
        if not matrix and row[selector] != sample:
            continue
        matched = True
        try:
            if kind == "maf":
                findings.append(_mutation(row))
            elif kind == "sv":
                findings.append(_sv(row))
            else:
                gene = row["Hugo_Symbol"].upper()
                if not re.fullmatch("[A-Z][A-Z0-9.-]{0,63}", gene) or gene in seen:
                    raise ValueError
                seen.add(gene)
                value = row[sample if matrix else "Value"]
                if value == "NA":
                    continue
                covered.add(gene)
                if value != "0":
                    findings.append(CNA(gene=gene, change=CALLS[value], value=int(value)))
            if len(findings) > 10000:
                raise ValueError
        except (ValueError, KeyError, OverflowError):
            raise InvalidImpact(
                f"{kind} line {line}: invalid or missing alteration fields, duplicate gene or too many findings."
            ) from None
    if not matched:
        raise InvalidImpact(f"{kind}: no matching sample rows.")
    section = {"status": "assessed", "findings": findings}
    if kind == "cna":
        section.update(
            covered_genes=sorted(covered), status="assessed" if covered else "not_assessed"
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
    parts: dict[str, FormPart], run: SampleRunRecord, actor: str, now: datetime, budget: int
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
            doc[{"maf": "mutations", "cna": "cnas", "sv": "svs"}[kind]] = _table(kind, text, sample)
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

    # A shifted column can put a sample barcode in a syntactically valid
    # gene or protein field. Refuse it before any annotation request.
    identifiers = {run.run_id.upper(), run.sample_id.upper(), sample.upper(), actor.upper()}

    def check_identifier(value: str):
        if value.upper() in identifiers or PREFIX.match(value):
            raise InvalidImpact("An alteration or tumour code contains an identifier.")

    check_identifier(record.oncotree_code)
    for mutation in record.mutations.findings:
        check_identifier(mutation.gene)
        if mutation.protein_change:
            check_identifier(mutation.protein_change.removeprefix("p."))
    for call in record.cnas.findings:
        check_identifier(call.gene)
    for variant in record.svs.findings:
        check_identifier(variant.gene1)
        check_identifier(variant.gene2)
    return record
