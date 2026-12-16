"""Convert the curated workbook without evaluating formulas or opening external links."""

import argparse
import hashlib
import json
import re
from collections import defaultdict
from functools import cache
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

DATA = Path(__file__).resolve().parents[1] / "src/expression_context/adc_knowledge/data"
WORKBOOK = "rna_subtypes_adc_targets.xlsx"
WORKBOOK_SHA256 = "2d628490bac9af892ac8dd2d9695a07a7501696fe0dc3955ec666469b46e606d"
HGNC = DATA / "hgnc_approved_symbols.txt"
OUTPUT = "rna_subtypes_adc_targets.v1.json"
SHEETS = ("Subtypes x ADCs", "Cross-cancer subtypes", "FDA-approved ADCs")

CANCERS = {
    "Soft tissue sarcoma": ("sarcoma", "SARC"),
    "Peripheral nervous system (neuroblastoma)": ("neuroblastoma", ""),
    "Small cell lung cancer": ("sclc", ""),
    "Non-small cell lung cancer": ("nsclc", "LUAD LUSC"),
    "Melanoma": ("melanoma", "SKCM"),
    "Renal cell carcinoma": ("rcc", "KIRC KIRP KICH"),
    "Mature B-cell neoplasms": ("mature-b-cell", "DLBC"),
    "Leukemia": ("leukemia", "LAML"),
    "Breast cancer": ("breast", "BRCA"),
    "Cervical cancer": ("cervical", "CESC"),
    "Esophagogastric cancer": ("esophagogastric", "STAD ESCA"),
    "Ovarian cancer": ("ovarian", "OV"),
    "Hepatobiliary cancer": ("hepatobiliary", "LIHC CHOL"),
    "Germ cell tumor": ("germ-cell", "TGCT"),
    "Head and neck cancer": ("head-and-neck", "HNSC"),
    "Pancreatic cancer": ("pancreatic", "PAAD"),
    "Glioma": ("glioma", "GBM LGG"),
    "Colorectal cancer": ("colorectal", "COADREAD"),
    "Prostate cancer": ("prostate", "PRAD"),
    "Bladder cancer": ("bladder", "BLCA"),
    "Endometrial cancer": ("endometrial", "UCEC"),
}

# Curated joins from each shared-class row to concrete subtype rows in this snapshot.
CLASS_MEMBERS = {
    2: [11, 12, 104, 111, 8, 91],
    3: [55, 110, 88, 20, 82, 103, 57, 65, 25],
    4: [52, 53, 101, 102, 106, 107, 108, 115],
    5: [54, 64, 108, 116, 97, 76, 75],
    6: [97, 98, 87, 63, 16, 67, 73],
    7: [93, 83, 69, 99, 63, 9, 26, 29, 109, 89, 3],
    8: [5, 6, 14, 17, 21, 24, 66, 96, 61, 62, 113, 114, 77],
    9: [18, 22, 68, 72, 53, 30, 40, 46],
    10: [19, 85, 32, 65],
    11: [28, 30, 4],
}

ALIASES = {
    "LIV-1": "SLC39A6", "CD10": "MME", "GPR56": "ADGRG1", "NG2": "CSPG4",
    "CD228": "MELTF", "B7-H3": "CD276", "TROP2": "TACSTD2", "TROP-2": "TACSTD2",
    "HER2": "ERBB2", "HER3": "ERBB3", "CD30": "TNFRSF8", "BCMA": "TNFRSF17",
    "CD123": "IL3RA", "FR-ALPHA": "FOLR1", "TISSUE FACTOR": "F3", "C-MET": "MET",
    "CLDN18.2": "CLDN18", "CA IX": "CA9", "PCADHERIN": "CDH3", "NECTIN-4": "NECTIN4",
    "PSMA": "FOLH1", "P16": "CDKN2A", "PD-1": "PDCD1", "PD-L2": "PDCD1LG2",
    "B7-H4": "VTCN1", "NRF2": "NFE2L2",
    "LRMP": "IRAG2", "NDUFA4L2": "COXFA4L2", "CGB": "CGB3",
}
MISSING = {"", "—", "na", "n/a"}
CROSS_REF = re.compile(r"^(?:see\b|as\s+[a-z])", re.I)
SYMBOL = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*")
GENOMIC = re.compile(
    r"mutant|mutat|amplif|gain|silencing|\bloss\b|fusions?|deletion|V600E|ploid|"
    r"hypermethylation|\bt\(8;21\)|inv\(16\)|::",
    re.I,
)
GENE_PREFIX = re.compile(
    r"^(?:(?:immune-response genes:|proliferation(?: genes)?|activated:|normal:|"
    r"EMT genes|epithelial|enriched for|aberrant|AR targets plus proliferation|"
    r"AR targets|e\.g\.|(?:KEAP1/NRF2|NRF2/KEAP1|NRF2-ARE) targets)\s+)+",
    re.I,
)


def split_outside_parens(value, delimiters):
    depth = start = 0
    for index, char in enumerate(value):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and char in delimiters:
            yield value[start:index].strip(), char
            start = index + 1
    yield value[start:].strip(), ""


# A trailing event modifier in these workbook clauses applies to the entire list.
GENOMIC_PREFIXES = {
    "ERBB2, EGFR, CCNE1, KRAS, MET, VEGFA amplification": {"ERBB2", "EGFR", "CCNE1", "KRAS", "MET"},
    "CD274, PDCD1LG2, JAK2 (amplified)": {"CD274", "PDCD1LG2"},
}
GENOMIC_CLAUSES = {
    "aberrant CD19 and PAX5 in t(8;21)": ("CD19", "PAX5"),
    "CBFB in inv(16)": ("CBFB",),
    "POLE exonuclease mutation": ("POLE",),
    "endometrial-like tumors with KRAS": ("KRAS",),
}


@cache
def hgnc_symbols():
    return frozenset(
        line for line in HGNC.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )


def parse_markers(value, removed=None):
    """Parse markers and collect unresolved fragments and normalization context."""
    if removed is None:
        removed = []
    markers, unresolved = [], []
    direction = "high"
    genomic_symbols = set().union(*(
        symbols for clause, symbols in GENOMIC_PREFIXES.items() if clause in value
    ))
    if "endometrial-like tumors with KRAS, ARID1A, PTEN mutations" in value:
        genomic_symbols.update(("ARID1A", "PTEN"))
    for raw, separator in split_outside_parens(value, ",;"):
        if raw.lower() not in MISSING and not CROSS_REF.match(raw):
            prefix = re.match(r"^(low|high)\s+", raw, re.I)
            if prefix:
                direction = prefix[1].lower()
            token = raw[prefix.end():] if prefix else raw
            for fragment in re.split(r" and (?=(?:low|high) )", token):
                explicit = re.match(r"(low|high) ", fragment)
                if explicit:
                    direction = explicit[1]
                    fragment = fragment[explicit.end():]
                for symbol, kind in parse_token(fragment, raw, removed):
                    if symbol is None or (kind == "gene" and symbol not in hgnc_symbols()):
                        unresolved.append(raw)
                    else:
                        if symbol in genomic_symbols:
                            kind = "genomic"
                        markers.append(dict(symbol=symbol, direction=direction, raw=raw, kind=kind))
        if separator == ";":
            direction = "high"
    return markers, list(dict.fromkeys(unresolved))


def parse_token(token, raw, removed):
    def strip(pattern, value):
        def record(match):
            removed.append((raw, match[0].strip()))
            return ""
        return re.sub(pattern, record, value)
    if token in GENOMIC_CLAUSES:
        for symbol in GENOMIC_CLAUSES[token]:
            yield symbol, "genomic"
        return
    if token == "EPOR high in ETV6::RUNX1":
        yield "EPOR", "gene"
        yield "ETV6::RUNX1", "genomic"
        return
    if re.match(r"^(?:GD2\b|miR-\d+|snoRNA$)", token, re.I):
        yield token.split()[0], "non_gene"
        return
    if re.fullmatch(r"(?:(?:HOX|UPK|E2F|HOXB|HLA class II|IFNG pathway|AR) "
                    r"(?:genes|targets|cluster|signaling)|HLA class II)", token):
        yield token, "gene_family"
        return
    if aliases := ALIASES.get(token.upper()):
        yield aliases, "gene"
        return
    token = strip(GENE_PREFIX, token)
    token = strip(r" where B cells or TLS$", token)
    token = strip(r" high(?= \(|$)| signaling$", token)
    token = strip(r" luminal-enriched.*$", token)
    kind = "genomic" if GENOMIC.search(token) else "gene"
    # Plain parentheticals describe the leading gene, or supply a known alias.
    leading, opening, parenthetical = token.partition(" (")
    if opening:
        removed.append((raw, "(" + parenthetical))
    if SYMBOL.fullmatch(leading) and leading not in {"HY", "LB", "PR", "EMT", "ARHGAP"}:
        yield ALIASES.get(leading, leading), kind
        return
    # Slash shorthand and compound marker lists have a small, explicit grammar.
    candidate = strip(
        r"\s+(?:co-mutation|mutations?|loss|silencing|amplification|fusions?|deletion|V600E)(?:\s.*)?$",
        leading,
    )
    candidate = strip(r"-mutant enriched$", candidate)
    candidate = candidate.replace("HLA-A/B/C", "HLA-A/HLA-B/HLA-C").replace("IDH1/2", "IDH1/IDH2")
    parts = re.split(r"/| \+ | and | plus proliferation genes ", candidate)
    if all(SYMBOL.fullmatch(part) or part in ALIASES for part in parts):
        for part in parts:
            yield ALIASES.get(part, part), kind
        return
    if re.fullmatch(r"[A-Z0-9-]+::[A-Z0-9-]+ fusions?", token):
        yield token.split()[0], "genomic"
        return
    # Capture explicit examples in descriptive prose while reporting the residual fragment.
    for group in re.findall(r"\((?:e\.g\. )?([A-Z0-9, -]+)\)", token):
        for example in map(str.strip, group.split(",")):
            if SYMBOL.fullmatch(example) and example not in {"HY", "LB", "PR", "MF", "MS"}:
                yield ALIASES.get(example, example), "gene"
    if "miR-375" in token:
        yield "miR-375", "non_gene"
    yield None, None


def read_workbook(path):
    with ZipFile(path) as archive:
        def xml(name):
            info = archive.getinfo(name)
            if info.file_size > 2_000_000:
                raise ValueError(f"Unexpectedly large XLSX member {name}")
            payload = archive.read(info)
            # This snapshot uses UTF-8 XML without DTDs or entity definitions.
            decoded = payload.decode("utf-8")
            if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", decoded, re.I):
                raise ValueError(f"DTD or entity declaration in {name}")
            return ET.fromstring(decoded)

        workbook = xml("xl/workbook.xml")
        sheets = workbook.findall(".//{*}sheet")
        if tuple(sheet.attrib["name"] for sheet in sheets) != SHEETS:
            raise ValueError("Unexpected workbook sheets")
        relationships = {
            item.attrib["Id"]: item.attrib["Target"]
            for item in xml("xl/_rels/workbook.xml.rels")
            if item.attrib["Type"].endswith("/worksheet") and "TargetMode" not in item.attrib
        }
        shared = ["".join(t.text or "" for t in item.findall(".//{*}t"))
                  for item in xml("xl/sharedStrings.xml")]
        result = {}
        for sheet in sheets:
            relationship = next(value for key, value in sheet.attrib.items() if key.endswith("}id"))
            target = relationships[relationship].removeprefix("/xl/")
            if not re.fullmatch(r"worksheets/sheet\d+\.xml", target):
                raise ValueError(f"Unexpected worksheet relationship {target}")
            rows = {}
            for row in xml("xl/" + target).findall(".//{*}row"):
                cells = [""] * 7
                for cell in row:
                    if cell.find("{*}f") is not None:
                        raise ValueError("Unexpected workbook formula")
                    address = cell.attrib["r"]
                    if not re.fullmatch(r"[A-G]\d+", address):
                        raise ValueError(f"Unexpected spreadsheet cell {address}")
                    value = cell.findtext("{*}v", "")
                    if cell.attrib.get("t") == "s":
                        value = shared[int(value)]
                    elif cell.attrib.get("t") == "inlineStr":
                        value = "".join(t.text or "" for t in cell.findall(".//{*}t"))
                    cells[ord(address[0]) - ord("A")] = value
                rows[int(row.attrib["r"])] = cells
            result[sheet.attrib["name"]] = rows
        return result


def provenance(sheet, row):
    return dict(source="workbook", sheet=sheet, row=row)


def present(value):
    return value.strip().lower() not in MISSING


def notes(value):
    return [value] if present(value) else []


# Named programs found outside the approval table. Status describes the program
# in the workbook snapshot, while evidence and outcomes remain attached to rows.
PROGRAMS = {
    "Rovalpituzumab tesirine": ("DLL3", "discontinued",
        "Workbook reports phase 3 failure."),
    "ZL-1310": ("DLL3", "clinical_activity",
        "Workbook reports early clinical activity."),
    "ABBV-706": ("SEZ6", "clinical_activity",
        "Workbook reports early SCLC activity."),
    "Patritumab deruxtecan": ("ERBB3", "clinical_activity",
        "Workbook reports activity in NSCLC and breast cancer."),
    "Tusamitamab ravtansine": ("CEACAM5", "discontinued",
        "Workbook reports a negative phase 3 trial."),
    "Enapotamab vedotin": ("AXL", "discontinued",
        "Workbook reports that development stopped."),
    "Glembatumumab vedotin": ("GPNMB", "discontinued",
        "Workbook says the program was discontinued."),
    "SGN-CD228A": ("MELTF", "clinical_activity",
        "Workbook lists an early-phase program."),
    "BAY 79-4620": ("CA9", "discontinued",
        "Workbook reports minimal phase 1 activity."),
    "LOP628": ("KIT", "discontinued",
        "Workbook reports a halt in phase 1."),
    "Vorsetuzumab mafodotin": ("CD70", "discontinued",
        "Workbook reports limited activity for CD70 ADCs."),
    "SGN-CD70A": ("CD70", "discontinued",
        "Workbook reports limited activity for CD70 ADCs."),
    "AGS-16C3F": ("ENPP3", "discontinued",
        "Workbook reports no superiority to axitinib in phase 2."),
    "Zilovertamab vedotin": ("ROR1", "late_stage",
        "Phase 3 waveLINE-010 (Merck)."),
    "Ladiratuzumab vedotin": ("SLC39A6", "clinical_activity",
        "Workbook reports activity in TNBC."),
    "Disitamab vedotin": ("ERBB2", "clinical_activity",
        "Workbook reports activity and approval in China."),
    "PCA062": ("CDH3", "discontinued",
        "Workbook lists phase 1 only."),
    "Sofituzumab vedotin": ("MUC16", "discontinued",
        "Workbook reports modest phase 1 activity only."),
    "Raludotatug deruxtecan": ("CDH6", "late_stage",
        "Phase 2/3 REJOICE-Ovarian01 (NCT06161025)."),
    "Luveltamab tazevibulin": ("FOLR1", "clinical_activity",
        "Workbook reports ovarian cancer activity."),
    "Rina-S": ("FOLR1", "late_stage",
        "Phase 3 RAINFOL-02 in platinum-resistant ovarian cancer (NCT06619236)."),
    "Anetumab ravtansine": ("MSLN", "discontinued",
        "Workbook reports inactivity or no benefit."),
    "TORL-1-23": ("CLDN6", "clinical_activity",
        "Workbook lists an early-phase program."),
    "MRG003": ("EGFR", "clinical_activity",
        "Workbook reports head and neck cancer activity."),
    "Depatuxizumab mafodotin": ("EGFR", "discontinued",
        "Workbook reports negative phase 3 INTELLANCE-1."),
    "Precemtabart tocentecan": ("CEACAM5", "late_stage",
        "Workbook lists the ongoing phase 3 PROCEADE-CRC-03 trial."),
    "ARR-217": ("CDH17", "clinical_activity",
        "Workbook reports phase 1 responses."),
    "AMT-676": ("CDH17", "clinical_activity",
        "Workbook reports phase 1 responses."),
    "Telisotuzumab adizutecan": ("MET", "late_stage",
        "Phase 3 AndroMETa-CRC (M24-560, NCT07525206). ClinicalTrials.gov lists "
        "AndroMETa-CRC-064 (NCT06614192) as phase 2 dose optimization."),
    "Indusatumab vedotin": ("GUCY2C", "discontinued",
        "Workbook reports modest activity without later-stage evidence."),
    "ARX517": ("FOLH1", "clinical_activity",
        "Workbook reports early clinical activity."),
    "MLN2704": ("FOLH1", "discontinued",
        "Workbook says the program was stopped."),
    "Vandortuzumab vedotin": ("STEAP1", "discontinued",
        "Workbook reports modest PSA responses only."),
}

APPROVAL_CANCERS = {
    6: ["leukemia"], 7: ["mature-b-cell"], 8: ["breast"], 9: ["leukemia"],
    10: ["mature-b-cell"], 11: ["bladder"], 12: ["breast", "nsclc", "esophagogastric"],
    13: ["breast"], 14: ["mature-b-cell"], 15: ["cervical"], 16: ["ovarian"],
    17: ["breast", "nsclc"], 18: ["nsclc"], 19: ["mature-b-cell"], 20: [],
}


def convert(path):
    workbook_bytes = path.read_bytes()
    workbook_digest = hashlib.sha256(workbook_bytes).hexdigest()
    if workbook_digest != WORKBOOK_SHA256:
        raise ValueError(f"Workbook SHA-256 mismatch: {workbook_digest}")
    sheets = read_workbook(BytesIO(workbook_bytes))
    unresolved = []
    normalization_fragments = []
    mentions = defaultdict(list)
    adcs = []
    overrides = json.loads((DATA / "modality_overrides.v1.json").read_text(encoding="utf-8"))
    override_mentions = defaultdict(list)
    dmt_path = DATA.parents[1] / "dmt_adc_index.json"
    dmt_bytes = dmt_path.read_bytes()
    dmt = json.loads(dmt_bytes)

    def collect_override_mentions(cells, source):
        for override in overrides:
            for cell in cells:
                if override["name"].casefold() in cell.casefold():
                    override_mentions[override["name"]].append((source, cell))

    def markers(value, source, field):
        removed = []
        parsed, unknown = parse_markers(value, removed)
        normalization_fragments.extend(
            dict(provenance=source, field=field, raw=raw, removed=fragment)
            for raw, fragment in dict.fromkeys(removed)
        )
        unresolved.extend(dict(provenance=source, field=field, raw=raw) for raw in unknown)
        return parsed

    for row, (name, target, indication, note, *_) in sheets[SHEETS[2]].items():
        if row not in APPROVAL_CANCERS and row not in (23, 24, 25):
            continue
        source = provenance(SHEETS[2], row)
        collect_override_mentions((name, target, indication, note), source)
        parsed = markers(target, source, "target_symbol")
        if len(parsed) != 1 or parsed[0]["kind"] != "gene":
            raise ValueError(f"Expected one ADC target at {source}")
        adcs.append(dict(
            name=name, target_symbol=parsed[0]["symbol"], raw_target=target, modality="adc",
            status="approved" if row in APPROVAL_CANCERS else "late_stage",
            indications=notes(indication), notes=notes(note), provenance=[source],
            tumor_agnostic_condition="HER2 IHC 3+ solid tumors" if row == 12 else None,
            approval_mapping_note=(
                "BPDCN has no cancer type in this workbook taxonomy. The Leukemia mapping "
                "covers AML and B-ALL, so the BPDCN indication is not mapped to it."
                if row == 20 else None
            ),
            approval_cancers=APPROVAL_CANCERS.get(row, []), tumor_agnostic=row == 12,
        ))

    names = [row[0] for index, row in sheets[SHEETS[2]].items()
             if index in APPROVAL_CANCERS or index in (23, 24, 25)]
    search_names = {name: name.partition(" (")[0] for name in (*names, *PROGRAMS)}

    def evidence(value, source):
        if not present(value) or CROSS_REF.match(value.strip()) or value.startswith(("—", "NA")):
            return []
        names = []
        for name, search in search_names.items():
            # Avoid matching trastuzumab deruxtecan inside an ado-prefixed name.
            if re.search(r"(?<![\w-])" + re.escape(search) + r"(?![\w-])", value, re.I):
                names.append(name)
                mentions[name].append((source, value))
        return names

    cancer_types, member_refs = {}, {}
    for row, cells in sheets[SHEETS[0]].items():
        if row == 1:
            continue
        cancer, subtype, genes, targets, approved, active, framework = cells
        cancer_id, cohorts = CANCERS[cancer]
        if cancer_id not in cancer_types:
            cancer_types[cancer_id] = dict(
                id=cancer_id, name=cancer, tcga_cohorts=cohorts.split(),
                subtypes=[], pan_targets=[], pan_rows=[], notes=[],
            )
        entry = cancer_types[cancer_id]
        source = provenance(SHEETS[0], row)
        collect_override_mentions(cells, source)
        parsed_targets = markers(targets, source, "adc_targets")
        parsed_genes = markers(genes, source, "markers")
        target_symbols = list(dict.fromkeys(m["symbol"] for m in parsed_targets if m["kind"] == "gene"))
        record = dict(
            name=subtype, framework=framework if present(framework) else "",
            pmids=re.findall(r"\((\d{7,9})\)", framework), markers=parsed_genes,
            adc_targets=target_symbols, approved_adcs=evidence(approved, source),
            active_adcs=evidence(active, source), notes=notes(approved) + notes(active),
            raw_markers=genes, raw_targets=targets, provenance=source,
        )
        if "not subtype-restricted" in subtype.lower():
            entry["pan_rows"].append(record)
            entry["pan_targets"] = list(dict.fromkeys(entry["pan_targets"] + target_symbols))
        else:
            entry["subtypes"].append(record)
            member_refs[row] = dict(cancer_type=cancer_id, subtype=subtype)

    for cancer in cancer_types.values():
        if not cancer["tcga_cohorts"]:
            cancer["notes"].append("No TCGA cohort mapping.")
        if not cancer["pan_rows"]:
            cancer["notes"].append("No pan-target row in the workbook.")

    classes = []
    for row, (name, raw_members, approved, active, genes, basis, _) in sheets[SHEETS[1]].items():
        if row == 1:
            continue
        source = provenance(SHEETS[1], row)
        collect_override_mentions(sheets[SHEETS[1]][row], source)
        classes.append(dict(
            name=name, members=[member_refs[index] for index in CLASS_MEMBERS[row]],
            defining_genes=markers(genes, source, "defining_genes"),
            approved_adcs=evidence(approved, source), evidence_adcs=evidence(active, source),
            raw_members=raw_members, raw_markers=genes, notes=[basis, *notes(approved), *notes(active)],
            provenance=source,
        ))

    for name, (symbol, status, basis) in PROGRAMS.items():
        if name not in mentions:
            raise ValueError(f"No source row for {name}")
        adcs.append(dict(
            name=name, target_symbol=symbol, raw_target="", modality="adc", status=status,
            status_basis=basis, indications=[],
            notes=list(dict.fromkeys(value for _, value in mentions[name])),
            provenance=[source for source, _ in mentions[name]],
            approval_cancers=[], tumor_agnostic=False,
        ))
    other_programs = []
    for override in overrides:
        name, symbol = override["name"], override["target_symbol"]
        found = override_mentions[name]
        for row in dmt["genes"].get(symbol, []):
            if override.get("dmt_note", name).casefold() in row["notes"].casefold():
                detail = " | ".join(filter(None, (row["tissue_type"], row["from"], row["notes"])))
                found.append((dict(source="dmt", detail=detail), row["notes"]))
        record = dict(
            name=name, target_symbol=symbol, raw_target="", status=override["status"],
            modality=override["modality"], indications=[], approval_cancers=[], tumor_agnostic=False,
            status_basis=override.get("status_basis"),
            notes=list(dict.fromkeys(value for _, value in found)),
            provenance=[*(source for source, _ in found), override["provenance"]],
        )
        (adcs if record["modality"] == "adc" else other_programs).append(record)

    return dict(
        version=1, workbook=path.name, workbook_sha256=workbook_digest,
        dmt_adc_index_sha256=hashlib.sha256(dmt_bytes).hexdigest(),
        cancer_types=list(cancer_types.values()), cross_cancer_classes=classes, adcs=adcs,
        other_programs=other_programs, unresolved_tokens=unresolved,
        normalization_fragments=normalization_fragments,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path, nargs="?", default=DATA / WORKBOOK)
    parser.add_argument("--output", type=Path, default=DATA / OUTPUT)
    args = parser.parse_args()
    result = convert(args.workbook)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
