import re
from datetime import datetime
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from .symbols import cdkn2a_reason, cdkn2a_source, resolve, transcript_mismatch

Gene = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Text = Annotated[str, StringConstraints(min_length=1, max_length=2048)]
Fraction = Annotated[float, Field(ge=0, le=1)]
Positive = Annotated[float, Field(ge=0)]
T = TypeVar("T")


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", allow_inf_nan=False, str_strip_whitespace=True, strict=True
    )


class Annotation(Model):
    status: Literal["annotated", "not_annotated", "failed"] = "not_annotated"
    reason: Text | None = None
    caution: Literal["frame_wording_unclear", "out_of_frame", "antisense", "mid_exon"] | None = None
    queried_as_deletion: bool = False
    retryable: bool = False
    data_version: Text | None = None
    highest_sensitive_level: Text | None = None
    highest_resistance_level: Text | None = None
    oncogenic: Text | None = None


class Alteration(Model):
    oncokb: Annotation = Field(default_factory=Annotation)
    gene_id_mismatch: bool = False


class SingleGene(Alteration):
    gene: Gene
    source_gene: Gene | None = None

    @model_validator(mode="after")
    def normalize_gene(self):
        original = self.source_gene or self.gene
        if transcript_mismatch(self.source_gene, self.gene):
            self.gene_id_mismatch = True
            return self
        if isinstance(self, Mutation):
            reason = cdkn2a_reason(original, self.gene)
            if reason == "gene_id_mismatch":
                self.gene_id_mismatch = True
                self.gene = original
                return self
            if reason == "p14arf_reading_frame":
                if cdkn2a_source(original) == "p14arf":
                    self.gene = original
                return self
        self.gene = resolve(self.gene, sequence=isinstance(self, Mutation))
        if original != self.gene:
            self.source_gene = original
        return self


class Mutation(SingleGene):
    protein_change: Annotated[str, StringConstraints(min_length=1, max_length=16384)] | None = None
    origin: Literal["somatic", "germline", "unknown"] = "unknown"
    genome_build: Text | None = None
    consequence: Text

    @field_validator("protein_change", mode="before")
    @classmethod
    def missing_change(cls, value):
        return None if value in ("", "NA") else value

    @field_validator("chromosome", mode="before")
    @classmethod
    def sex_chromosome(cls, value):
        if not isinstance(value, str):
            return value
        if value in ("", "NA", "."):
            return None
        return {
            "23": "X",
            "24": "Y",
            "chr23": "X",
            "chr24": "Y",
            "x": "X",
            "y": "Y",
            "chrx": "chrX",
            "chry": "chrY",
        }.get(value.lower(), value)

    vaf: Fraction | None = None
    chromosome: Text | None = None
    start: Annotated[int, Field(gt=0)] | None = None
    end: Annotated[int, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def coordinates(self):
        if self.end and (not self.start or self.end < self.start):
            raise ValueError("Invalid coordinates")
        return self


CALLS = {
    0: "neutral",
    -2: "deletion",
    -1.5: "deletion",
    -1: "shallow_deletion",
    1: "gain",
    2: "amplification",
}


class CNASource(Model):
    gene: Gene
    change: Literal["amplification", "deletion", "gain", "shallow_deletion", "neutral"]
    value: float | None = None


class CNA(SingleGene):
    change: Literal[
        "amplification",
        "deletion",
        "gain",
        "shallow_deletion",
        "neutral",
        "not_assessed",
        "conflicting",
    ]
    sources: list[CNASource] = Field(default_factory=list)
    value: float | None = None

    @model_validator(mode="after")
    def consistent_call(self):
        if any(transcript_mismatch(s.gene, self.gene) for s in self.sources):
            self.gene_id_mismatch = True
        if self.value is not None and CALLS.get(self.value) != self.change:
            raise ValueError("Contradictory discrete CNA")
        return self


# An unlabelled eight-digit number may be a breakpoint.
BARCODE = re.compile(
    r"\bP(?:-\d+|\d{7,})(?:-[A-Z0-9]+)*|TCGA-[A-Z0-9]{2}-[A-Z0-9]{4}(?:-[A-Z0-9]+)*|S_[A-Z]_\d+(?:_[A-Z0-9]+)+"
    r"|\b(?:MRN|medical record (?:number|no\.?)|patient (?:id|number))\s*[:#=-]?\s*\d{8}\b"
    r"|\bDMP[-_]?\d{7,}\b|\bP_\d{7}(?:_T\d+(?:_[A-Z0-9]+)*)?\b"
    r"|\bxP-\d{7}(?:-[A-Z0-9]+)*\b"
    r"|\bMRNs?\s*(?:is|was|number|no\.?)?\s*[#:]?\s*\d+\b",
    re.I,
)
FRAME_PRIORITY = ("unknown", "in_frame", "mid_exon", "out_of_frame", "antisense")


def frame_wording(description: str | None) -> tuple[set[str], bool]:
    text = re.sub(r"[-_ ]+", " ", (description or "").lower())
    evidence = {
        term
        for term in ("mid_exon", "antisense")
        if re.search(r"\b" + term.replace("_", " ") + r"\b", text)
    }
    if "frame" not in text:
        return evidence, False
    negations = re.findall(r"\b(?:not|no|non|without|never|unlikely|cannot)\b|n't\b", text)
    inside = re.search(r"\bin frame\b", text)
    outside = re.search(r"\bout of (?:reading )?frame\b|\bframe ?shift\b", text)
    if not negations and inside and "out of" not in text and not outside:
        evidence.add("in_frame")
    elif not negations and outside and not inside:
        evidence.add("out_of_frame")
    elif (
        len(negations) == 1
        and text.count("frame") == 1
        and re.search(r"\b(?:not|non) in frame\b", text)
    ):
        evidence.add("out_of_frame")
    else:
        return evidence, True
    return evidence, False


class SV(Alteration):
    gene1: Gene
    gene2: Gene | None = None
    source_gene1: Gene | None = None
    source_gene2: Gene | None = None
    description: Text | None = None
    frame: Literal["in_frame", "out_of_frame", "antisense", "mid_exon", "unknown"] = "unknown"
    frame_conflict: bool = False
    sv_type: Literal[
        "DELETION", "DUPLICATION", "INSERTION", "INVERSION", "TRANSLOCATION", "UNKNOWN"
    ] = "UNKNOWN"
    fusion: bool = False
    origin: Literal["SOMATIC", "GERMLINE"] = "SOMATIC"

    @model_validator(mode="after")
    def derive_fusion(self):
        def partner(gene, source):
            if not gene:
                return None
            if transcript_mismatch(source, gene):
                self.gene_id_mismatch = True
                return gene
            if reason := cdkn2a_reason(source or gene, gene):
                self.gene_id_mismatch |= reason == "gene_id_mismatch"
                if reason == "p14arf_reading_frame" and cdkn2a_source(source or gene) == "gene":
                    return gene
                return source or gene
            return resolve(gene, sequence=True)

        first, second = (
            partner(self.gene1, self.source_gene1),
            partner(self.gene2, self.source_gene2),
        )
        if self.gene1 != first:
            self.source_gene1 = self.source_gene1 or self.gene1
        if self.gene2 != second:
            self.source_gene2 = self.source_gene2 or self.gene2
        self.gene1, self.gene2 = first, second
        self.fusion = self.gene2 is not None and self.gene1 != self.gene2
        if self.description:
            self.description = BARCODE.sub("[redacted]", self.description)
        evidence, unclear = frame_wording(self.description)
        evidence.add(self.frame)
        # Preserve conflicts across serialization, even when the description
        # supplied the higher-priority frame and the original no longer wins.
        self.frame_conflict = self.frame_conflict or len(evidence - {"unknown"}) > 1
        self.frame = max(evidence, key=FRAME_PRIORITY.index)
        if self.frame in ("out_of_frame", "antisense", "mid_exon"):
            self.oncokb.caution = self.frame
        elif unclear:
            self.oncokb.caution = "frame_wording_unclear"
        else:
            self.oncokb.caution = None
        return self


class Section(Model, Generic[T]):
    status: Literal["assessed", "not_assessed"] = "not_assessed"
    findings: list[T] = Field(default_factory=list, max_length=10000)

    @model_validator(mode="after")
    def validate_status(self):
        if self.status == "not_assessed" and self.findings:
            raise ValueError("Unassessed section has findings")
        return self


class Mutations(Section[Mutation]):
    excluded_count: Annotated[int, Field(ge=0)] = 0


def merge_gene(gene: str, calls: list[CNA]) -> CNA:
    """Merge independent source rows without choosing an arbitrary winner."""
    if len(calls) == 1 and not calls[0].sources:
        if calls[0].change == "conflicting":
            raise ValueError("Missing source calls")
        return calls[0]
    sources: list[CNASource] = []
    for call in calls:
        if call.sources:
            sources.extend(call.sources)
            # A JSON row can carry its own source as well as a merged source list.
            if (
                gene != "CDKN2A"
                or not call.source_gene
                or any(s.gene == call.source_gene for s in call.sources)
                or call.change == "conflicting"
            ):
                continue
        if call.change != "conflicting" and call.change != "not_assessed":
            sources.append(
                CNASource(gene=call.source_gene or call.gene, change=call.change, value=call.value)
            )
        else:
            raise ValueError("Missing source calls")
    if any(s.value is not None and CALLS.get(s.value) != s.change for s in sources):
        raise ValueError("Invalid source value")
    sources.sort(key=lambda source: source.gene)
    if len({s.gene for s in sources}) != len(sources):
        raise ValueError("Duplicate CNA source")
    changes = {s.change for s in sources}
    transcript = gene == "CDKN2A" and any(cdkn2a_source(s.gene) != "gene" for s in sources)
    if not transcript and len(changes) > 1:
        changes.discard("neutral")
    change = next(iter(changes)) if len(changes) == 1 else "conflicting"
    values = {s.value for s in sources if s.change == change and s.value is not None}
    value = next(iter(values)) if len(values) == 1 else None
    if len(calls) == 1:
        call = calls[0]
        if call.change != change or call.value != value:
            raise ValueError("Inconsistent CNA summary")
        call.sources = sources
        return call
    return CNA(
        gene=gene,
        change=change,
        value=value,
        sources=sources,
        gene_id_mismatch=any(c.gene_id_mismatch for c in calls),
    )


class CopyNumbers(Section[CNA]):
    covered_genes: list[Gene] = Field(default_factory=list)
    coverage_sources: dict[Gene, Gene] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_calls(self) -> "CopyNumbers":
        grouped: dict[str, list[CNA]] = {}
        seen = set()
        covered = set()
        for symbol in self.covered_genes:
            gene = resolve(symbol)
            covered.add(gene)
            if symbol != gene:
                self.coverage_sources[symbol] = gene
        for call in self.findings:
            source = call.source_gene or call.gene
            if source in seen:
                raise ValueError("Duplicate CNA source")
            seen.add(source)
            if call.change != "not_assessed":
                grouped.setdefault(call.gene, []).append(call)
        if self.findings and not grouped and not covered:
            self.status = "not_assessed"
        merged = []
        for gene, calls in sorted(grouped.items()):
            result = merge_gene(gene, calls)
            if result.change == "neutral":
                if not result.gene_id_mismatch:
                    covered.add(gene)
                for call in calls:
                    if call.source_gene and not call.gene_id_mismatch:
                        self.coverage_sources[call.source_gene] = gene
            else:
                merged.append(result)
        self.covered_genes = sorted(covered)
        self.findings = merged
        return self

    def states(self):
        calls = {c.gene: c.change for c in self.findings if not c.gene_id_mismatch}
        covered = (set(self.covered_genes) | calls.keys()) - {
            c.gene for c in self.findings if c.gene_id_mismatch
        }
        return {
            gene: "conflicting"
            if calls.get(gene) == "conflicting"
            else "amplified"
            if calls.get(gene) == "amplification"
            else "not_amplified"
            if self.status == "assessed" and gene in covered
            else "not_assessed"
            for gene in ("ERBB2", "EGFR", "MET")
        }


class Metric(Model, Generic[T]):
    status: Literal["assessed", "not_assessed"] = "not_assessed"
    value: T | None = None

    @model_validator(mode="after")
    def check_value(self):
        if (self.status == "not_assessed") != (self.value is None):
            raise ValueError("Metric status disagrees with value")
        return self


class ImpactRecord(Model):
    schema_version: Literal[1]
    impact_sample_id: Text
    run_id: str
    oncotree_code: Annotated[str, StringConstraints(pattern=r"^[A-Z0-9_/-]{1,32}$")]
    oncokb_tumor_type: Text | None = None
    assay: Text | None = None
    panel_version: Text | None = None
    pairing: Literal["same_specimen_confirmed", "same_patient_specimen_unconfirmed"]
    confirmed_by: Text
    confirmed_at: datetime
    mutations: Mutations = Field(default_factory=Mutations)
    cnas: CopyNumbers = Field(default_factory=CopyNumbers)
    svs: Section[SV] = Field(default_factory=Section[SV])
    msi: Metric[Text] = Field(default_factory=Metric[Text])
    tmb: Metric[Positive] = Field(default_factory=Metric[Positive])
    tumour_purity: Metric[Fraction] = Field(default_factory=Metric[Fraction])
    coverage_qc: Metric[Text] = Field(default_factory=Metric[Text])
    amplification: dict[
        str, Literal["amplified", "not_amplified", "not_assessed", "conflicting"]
    ] = Field(default_factory=dict)

    @model_validator(mode="after")
    def derive_states(self):
        self.amplification = self.cnas.states()
        return self
