"""Workbook-backed RNA subtype, diagnostic lineage, and ADC target annotations."""

import json
import re
from collections import defaultdict
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

_DATA = Path(__file__).with_name("data")
_DMT = Path(__file__).resolve().parents[1] / "dmt_adc_index.json"


class Record(BaseModel):
    model_config = ConfigDict(frozen=True)


class Provenance(Record):
    source: Literal["workbook", "dmt", "curated_supplement", "curated_override"]
    sheet: str | None = None
    row: int | None = None
    detail: str | None = None


class Marker(Record):
    symbol: str
    direction: Literal["high", "low"]
    raw: str
    kind: Literal["gene", "genomic", "non_gene", "gene_family"]


class Subtype(Record):
    name: str
    framework: str
    pmids: tuple[str, ...]
    markers: tuple[Marker, ...]
    adc_targets: tuple[str, ...]
    approved_adcs: tuple[str, ...]
    active_adcs: tuple[str, ...]
    notes: tuple[str, ...]
    raw_markers: str
    raw_targets: str
    provenance: Provenance


class CancerType(Record):
    id: str
    name: str
    tcga_cohorts: tuple[str, ...]
    subtypes: tuple[Subtype, ...]
    pan_targets: tuple[str, ...]
    pan_rows: tuple[Subtype, ...]
    notes: tuple[str, ...]


class ClassMember(Record):
    cancer_type: str
    subtype: str


class CrossCancerClass(Record):
    name: str
    members: tuple[ClassMember, ...]
    defining_genes: tuple[Marker, ...]
    approved_adcs: tuple[str, ...]
    evidence_adcs: tuple[str, ...]
    raw_members: str
    raw_markers: str
    notes: tuple[str, ...]
    provenance: Provenance


class TherapeuticProgram(Record):
    name: str
    target_symbol: str
    raw_target: str
    modality: Literal[
        "adc", "antibody", "bispecific_t_cell_engager", "cell_therapy",
        "radioligand", "small_molecule", "other", "unknown",
    ]
    status: Literal["approved", "late_stage", "clinical_activity", "discontinued", "unknown"]
    indications: tuple[str, ...]
    notes: tuple[str, ...]
    provenance: tuple[Provenance, ...]
    approval_cancers: tuple[str, ...]
    tumor_agnostic: bool
    tumor_agnostic_condition: str | None = None
    status_basis: str | None = None
    approval_mapping_note: str | None = None


class UnresolvedToken(Record):
    provenance: Provenance
    field: str
    raw: str


class NormalizationFragment(UnresolvedToken):
    removed: str


class KnowledgeBase(Record):
    version: Literal[1]
    workbook: str
    workbook_sha256: str
    dmt_adc_index_sha256: str
    cancer_types: tuple[CancerType, ...]
    cross_cancer_classes: tuple[CrossCancerClass, ...]
    adcs: tuple[TherapeuticProgram, ...]
    other_programs: tuple[TherapeuticProgram, ...]
    unresolved_tokens: tuple[UnresolvedToken, ...]
    normalization_fragments: tuple[NormalizationFragment, ...]


class LineageMarker(Record):
    marker: Marker
    provenance: Provenance


class LineageGroup(Record):
    name: str
    subtypes: tuple[str, ...]
    markers: tuple[LineageMarker, ...]


class LineageSupplement(Record):
    cancer_type: str
    class_name: str
    symbols: tuple[str, ...]
    provenance: Provenance


class Actionability(StrEnum):
    APPROVED_THIS_CANCER = "approved_this_cancer"
    APPROVED_OTHER = "approved_other"
    LATE_STAGE = "late_stage"
    CLINICAL_ACTIVITY = "clinical_activity"
    DISCONTINUED_PRECLINICAL = "discontinued_preclinical"
    NO_ADC = "no_adc"


class ADCTarget(Record):
    symbol: str
    tier: Actionability
    provenance: tuple[Provenance, ...]
    adcs: tuple[TherapeuticProgram, ...]
    approval_conditions: tuple[str, ...] = ()
    other_modalities: tuple[TherapeuticProgram, ...] = ()
    subtypes: tuple[str, ...] = ()
    classes: tuple[str, ...] = ()


class ADCTargetPanel(Record):
    pan_targets: tuple[ADCTarget, ...]
    fixed_targets: tuple[ADCTarget, ...]
    subtype_targets: tuple[ADCTarget, ...]
    class_linked_targets: tuple[ADCTarget, ...]
    any_cancer_targets: tuple[ADCTarget, ...]
    other_modalities: tuple[ADCTarget, ...]


class DMTEntry(Record):
    tissue_type: str
    notes: str
    submitted_by: str = Field(default="", alias="from")
    tcga_codes: tuple[str, ...]


class DMTIndex(Record):
    genes: dict[str, tuple[DMTEntry, ...]]


@cache
def load_knowledge() -> KnowledgeBase:
    return KnowledgeBase.model_validate_json(
        (_DATA / "rna_subtypes_adc_targets.v1.json").read_bytes()
    )


@cache
def _supplement() -> tuple[LineageSupplement, ...]:
    return TypeAdapter(tuple[LineageSupplement, ...]).validate_json(
        (_DATA / "lineage_supplement.v1.json").read_bytes()
    )


@cache
def _dmt() -> DMTIndex:
    return DMTIndex.model_validate_json(_DMT.read_bytes())


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


@cache
def _cancer_lookup() -> dict[str, CancerType]:
    aliases = {
        "esophagogastric": ("EG", "gastric", "esophageal"),
        "sarcoma": ("Soft tissue sarcoma",),
        "colorectal": ("CRC",),
        "mature-b-cell": ("Mature B-cell", "Mature B-cell neoplasm"),
    }
    return {
        _key(label): cancer
        for cancer in load_knowledge().cancer_types
        for label in (cancer.id, cancer.name, *cancer.tcga_cohorts, *aliases.get(cancer.id, ()))
    }


def get_cancer_type(name_or_cohort: str) -> CancerType:
    """Resolve a cancer ID, workbook name, short name or TCGA code."""
    return _cancer_lookup()[_key(name_or_cohort)]


def subtype_markers(cancer_type: str, subtype: str) -> tuple[Marker, ...]:
    """Return source markers for a named subtype."""
    cancer = get_cancer_type(cancer_type)
    key = _key(subtype)
    if cancer.id == "bladder" and key == "nelike":
        key = _key("Neuroendocrine-like")
    for record in cancer.subtypes:
        if _key(record.name) == key:
            return record.markers
    raise KeyError(subtype)


def _classes(cancer: CancerType):
    for shared in load_knowledge().cross_cancer_classes:
        names = tuple(member.subtype for member in shared.members if member.cancer_type == cancer.id)
        if names:
            yield shared, names


def lineage_panel(cancer_type: str) -> tuple[LineageGroup, ...]:
    """Group expression markers by shared class, retaining ungrouped local subtypes."""
    return _lineage_panel(get_cancer_type(cancer_type).id)


@cache
def _lineage_panel(cancer_id: str) -> tuple[LineageGroup, ...]:
    cancer = get_cancer_type(cancer_id)
    groups = []
    grouped = set()

    def expression_markers(record: Subtype | CrossCancerClass, markers: tuple[Marker, ...]):
        return [
            LineageMarker(marker=marker, provenance=record.provenance)
            for marker in markers if marker.kind == "gene"
        ]

    for shared, names in _classes(cancer):
        grouped.update(names)
        markers = [
            marker for subtype in cancer.subtypes if subtype.name in names
            for marker in expression_markers(subtype, subtype.markers)
        ]
        markers.extend(expression_markers(shared, shared.defining_genes))
        for entry in _supplement():
            if entry.cancer_type == cancer.id and entry.class_name == shared.name:
                markers.extend(
                    LineageMarker(marker=Marker(symbol=symbol, direction="high", kind="gene",
                                               raw=symbol), provenance=entry.provenance)
                    for symbol in entry.symbols
                )
        groups.append(LineageGroup(name=shared.name, subtypes=names, markers=tuple(markers)))
    for subtype in cancer.subtypes:
        if subtype.name not in grouped:
            groups.append(LineageGroup(
                name=subtype.name, subtypes=(subtype.name,),
                markers=tuple(expression_markers(subtype, subtype.markers)),
            ))
    return tuple(groups)


@cache
def _programs_by_symbol() -> dict[str, tuple[TherapeuticProgram, ...]]:
    index = defaultdict(list)
    kb = load_knowledge()
    for program in (*kb.adcs, *kb.other_programs):
        index[program.target_symbol].append(program)
    return {symbol: tuple(adcs) for symbol, adcs in index.items()}


def _is_solid(cancer: CancerType) -> bool:
    return cancer.id not in {"leukemia", "mature-b-cell"}


def _tier(cancer: CancerType, programs: tuple[TherapeuticProgram, ...]) -> Actionability:
    adcs = tuple(program for program in programs if program.modality == "adc")
    if not adcs:
        return Actionability.NO_ADC
    solid = _is_solid(cancer)
    if any(cancer.id in adc.approval_cancers or (solid and adc.tumor_agnostic) for adc in adcs):
        return Actionability.APPROVED_THIS_CANCER
    statuses = {adc.status for adc in adcs}
    for status, tier in (
        ("approved", Actionability.APPROVED_OTHER),
        ("late_stage", Actionability.LATE_STAGE),
        ("clinical_activity", Actionability.CLINICAL_ACTIVITY),
        ("discontinued", Actionability.DISCONTINUED_PRECLINICAL),
        ("unknown", Actionability.NO_ADC),
    ):
        if status in statuses:
            return tier
    raise ValueError(f"Unmapped ADC statuses: {statuses}")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key in fixed targets: {key}")
        obj[key] = value
    return obj


@cache
def _fixed_target_overrides() -> dict[str, dict[str, str]]:
    # AnalysisConfig also imports Actionability from this module.
    from src.expression_context.sample_analysis.config import DEFAULT_CONFIG

    path = _DATA / f"fixed_targets.v{DEFAULT_CONFIG.version}.json"
    overrides = TypeAdapter(dict[str, dict[str, str]]).validate_python(
        json.loads(path.read_bytes(), object_pairs_hook=_unique_json_object), strict=True
    )
    approved = set((_DATA / "hgnc_approved_symbols.txt").read_text().splitlines())
    cancer_ids = {cancer.id for cancer in load_knowledge().cancer_types}
    for cancer_id, targets in overrides.items():
        if cancer_id not in cancer_ids:
            raise ValueError(f"Unknown cancer ID in fixed targets: {cancer_id}")
        if len(targets) > DEFAULT_CONFIG.max_fixed:
            raise ValueError(f"Fixed targets for {cancer_id} exceed max_fixed ({DEFAULT_CONFIG.max_fixed})")
        for symbol, reason in targets.items():
            if symbol not in approved or not reason.strip():
                raise ValueError(f"Invalid fixed target for {cancer_id}: {symbol}")
    return overrides


def fixed_target_rationale(cancer_id: str, symbol: str) -> str | None:
    return _fixed_target_overrides().get(cancer_id, {}).get(symbol)


def adc_targets(cancer_type: str) -> ADCTargetPanel:
    """Return local, shared-class and all-cancer targets with evidence and tiers."""
    return _adc_targets(get_cancer_type(cancer_type).id)


@cache
def _adc_targets(cancer_id: str) -> ADCTargetPanel:
    cancer = get_cancer_type(cancer_id)
    by_symbol = _programs_by_symbol()
    pan = defaultdict(list)
    local = defaultdict(list)
    shared = defaultdict(list)
    all_sources = defaultdict(list)
    dmt_sources = defaultdict(list)

    def target(
        symbol: str, sources: list[Provenance], *,
        subtypes: tuple[str, ...] = (), classes: tuple[str, ...] = (),
    ) -> ADCTarget:
        programs = by_symbol.get(symbol, ())
        provenance = dict.fromkeys([*sources, *(p for program in programs for p in program.provenance)])
        return ADCTarget(
            symbol=symbol, tier=_tier(cancer, programs), provenance=tuple(provenance),
            adcs=tuple(program for program in programs if program.modality == "adc"),
            approval_conditions=tuple(dict.fromkeys(
                program.tumor_agnostic_condition for program in programs
                if program.modality == "adc" and program.status == "approved"
                and _is_solid(cancer) and program.tumor_agnostic and program.tumor_agnostic_condition
            )),
            other_modalities=tuple(program for program in programs if program.modality != "adc"),
            subtypes=subtypes, classes=classes,
        )

    for entry in load_knowledge().cancer_types:
        for row in (*entry.pan_rows, *entry.subtypes):
            for symbol in row.adc_targets:
                all_sources[symbol].append(row.provenance)
    for program in load_knowledge().adcs:
        if program.modality == "adc":
            all_sources.setdefault(program.target_symbol, [])
    for symbol, rows in _dmt().genes.items():
        for row in rows:
            note = row.notes.casefold()
            if "not an adc" in note or "not for adc" in note or note == "type: ligands":
                continue
            detail = " | ".join(filter(None, (row.tissue_type, row.submitted_by, row.notes)))
            dmt_sources[symbol].append(Provenance(source="dmt", detail=detail))

    for symbol, sources in dmt_sources.items():
        # Gene-only DMT rows retain candidate provenance. A known non-ADC
        # program cannot turn an otherwise unsupported symbol into a candidate.
        if symbol in all_sources or symbol not in by_symbol:
            all_sources[symbol].extend(sources)

    for row in cancer.pan_rows:
        for symbol in row.adc_targets:
            pan[symbol].append(row.provenance)
    for row in cancer.subtypes:
        for symbol in row.adc_targets:
            local[symbol].append(row)

    adcs_by_name = {adc.name: adc for adc in load_knowledge().adcs}
    for group, names in _classes(cancer):
        symbols = dict.fromkeys(
            marker.symbol for marker in group.defining_genes
            if marker.kind == "gene" and marker.symbol in all_sources
        )
        for name in (*group.approved_adcs, *group.evidence_adcs):
            symbols.setdefault(adcs_by_name[name].target_symbol)
        for symbol in symbols:
            shared[symbol].append((group, names))

    pan_targets = tuple(target(symbol, sources) for symbol, sources in pan.items())
    subtype_targets = tuple(
        target(symbol, [row.provenance for row in rows], subtypes=tuple(row.name for row in rows))
        for symbol, rows in local.items()
    )
    fixed = _fixed_target_overrides().get(cancer_id)
    fixed_targets = (
        tuple(target(symbol, [*pan.get(symbol, ()),
                              Provenance(source="curated_override", detail=reason)])
              for symbol, reason in fixed.items())
        if fixed is not None else pan_targets or subtype_targets
    )
    return ADCTargetPanel(
        pan_targets=pan_targets,
        fixed_targets=fixed_targets,
        subtype_targets=subtype_targets,
        class_linked_targets=tuple(
            target(symbol, [group.provenance for group, _ in groups],
                   classes=tuple(group.name for group, _ in groups),
                   subtypes=tuple(dict.fromkeys(name for _, names in groups for name in names)))
            for symbol, groups in shared.items()
        ),
        any_cancer_targets=tuple(
            target(symbol, sources) for symbol, sources in sorted(all_sources.items())
        ),
        other_modalities=tuple(
            target(symbol, dmt_sources.get(symbol, []))
            for symbol in sorted(by_symbol) if symbol not in all_sources
        ),
    )
