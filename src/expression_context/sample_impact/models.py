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

Gene = Annotated[str, StringConstraints(to_upper=True, pattern=r"^[A-Za-z][A-Za-z0-9.-]{0,63}$")]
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
    caution: Literal["out_of_frame", "antisense"] | None = None
    data_version: Text | None = None
    highest_sensitive_level: Text | None = None
    highest_resistance_level: Text | None = None
    oncogenic: Text | None = None


class Alteration(Model):
    oncokb: Annotation = Field(default_factory=Annotation)


class Mutation(Alteration):
    gene: Gene
    protein_change: (
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_*?.=()+>-]{1,128}$")] | None
    ) = None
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
        return (
            {"23": "X", "24": "Y", "chr23": "X", "chr24": "Y"}.get(value, value)
            if isinstance(value, str)
            else value
        )

    vaf: Fraction | None = None
    chromosome: (
        Annotated[str, StringConstraints(pattern=r"^(chr)?([1-9]|1[0-9]|2[0-2]|X|Y|MT?)$")] | None
    ) = None
    start: Annotated[int, Field(gt=0)] | None = None
    end: Annotated[int, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def coordinates(self):
        if self.end and (not self.start or self.end < self.start):
            raise ValueError("Invalid coordinates")
        return self


CALLS = {-2: "deletion", -1.5: "deletion", -1: "shallow_deletion", 1: "gain", 2: "amplification"}


class CNA(Alteration):
    gene: Gene
    change: Literal["amplification", "deletion", "gain", "shallow_deletion"]
    value: float | None = None

    @model_validator(mode="after")
    def consistent_call(self):
        if self.value is not None and CALLS.get(self.value) != self.change:
            raise ValueError("Contradictory discrete CNA")
        return self


# Do not redact coordinate numbers after chromosome separators.
BARCODE = re.compile(
    r"P-\d+(?:-[A-Z0-9]+)*|TCGA-[A-Z0-9]{2}-[A-Z0-9]{4}(?:-[A-Z0-9]+)*|S_[A-Z]_\d+(?:_[A-Z0-9]+)+|(?<![\w:.-])\d{8}(?![\w.-])",
    re.I,
)


class SV(Alteration):
    gene1: Gene
    gene2: Gene | None = None
    description: Text | None = None
    frame: Literal["in_frame", "out_of_frame", "antisense", "unknown"] = "unknown"
    sv_type: Literal[
        "DELETION", "DUPLICATION", "INSERTION", "INVERSION", "TRANSLOCATION", "UNKNOWN"
    ] = "UNKNOWN"
    fusion: bool = False
    origin: Literal["SOMATIC", "GERMLINE"] = "SOMATIC"

    @model_validator(mode="after")
    def derive_fusion(self):
        self.fusion = self.gene2 is not None and self.gene1 != self.gene2
        if self.description:
            self.description = BARCODE.sub("[redacted]", self.description)
        text = re.sub(r"[-_ ]+", " ", (self.description or "").lower())
        self.frame = "unknown"
        for term in ("antisense", "out of frame", "in frame"):
            if re.search(r"\b" + term + r"\b", text):
                self.frame = term.replace(" ", "_")
                break
        if self.frame in ("out_of_frame", "antisense"):
            self.oncokb.caution = self.frame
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


class CopyNumbers(Section[CNA]):
    covered_genes: list[Gene] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_calls(self):
        if len({c.gene for c in self.findings}) != len(self.findings):
            raise ValueError("Duplicate CNA")
        return self

    def states(self):
        calls = {c.gene: c.change for c in self.findings}
        covered = set(self.covered_genes) | calls.keys()
        return {
            gene: "amplified"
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
    amplification: dict[str, Literal["amplified", "not_amplified", "not_assessed"]] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def derive_states(self):
        self.amplification = self.cnas.states()
        return self
