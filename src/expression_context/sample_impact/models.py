from datetime import datetime
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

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
    consequence: Text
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


class CNA(Alteration):
    gene: Gene
    change: Literal["amplification", "deletion", "gain", "shallow_deletion"]
    value: float | None = None


class SV(Alteration):
    gene1: Gene
    gene2: Gene
    description: Text
    sv_type: Literal[
        "DELETION", "DUPLICATION", "INSERTION", "INVERSION", "TRANSLOCATION", "UNKNOWN"
    ] = "UNKNOWN"
    fusion: bool = False
    origin: Literal["SOMATIC", "GERMLINE"] = "SOMATIC"


class Section(Model, Generic[T]):
    status: Literal["assessed", "not_assessed"] = "not_assessed"
    findings: list[T] = Field(default_factory=list, max_length=10000)

    @model_validator(mode="after")
    def validate_status(self):
        if self.status == "not_assessed" and self.findings:
            raise ValueError("Unassessed section has findings")
        return self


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
        if self.status == "not_assessed" and self.value is not None:
            raise ValueError("Unassessed metric has a value")
        return self


class ImpactRecord(Model):
    schema_version: Literal[1]
    impact_sample_id: Text
    run_id: str
    oncotree_code: Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{1,32}$")]
    assay: Text | None = None
    panel_version: Text | None = None
    pairing: Literal["same_specimen_confirmed", "same_patient_specimen_unconfirmed"]
    confirmed_by: Text
    confirmed_at: datetime
    mutations: Section[Mutation] = Field(default_factory=Section[Mutation])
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
