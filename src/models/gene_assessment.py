"""Producer-agnostic gene assessment record (one JSON object per gene).

An *assessment* is a rule-based verdict about one gene published by an
external triage tool (first producer: OncoTagger) so other tools can reuse it
instead of redoing retrieval and classification. The format is specified in
docs/gene-assessment-format.md; the JSON Schema in
docs/schemas/gene-assessment.schema.json is generated from these models
(tests/test_gene_assessment_schema.py keeps the two in step).

Design rules encoded here:
- Only RULE-BASED decisions (bucket, cancer_relevant, actionable, levels) are
  consumable. Anything an LLM decided from background knowledge goes in
  ``flagged_calls`` with ``uses_background_knowledge`` and is never consumed.
- Every decision carries the typed evidence IDs it rests on.
- Provenance is mandatory: a record that cannot say which run, code, model,
  prompts, config, blinding and literature cutoff produced it is rejected.
- Nothing about ACGC lives here; any producer can emit this format.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "gene-assessment/1"

EvidenceType = Literal["pmid", "nct", "fda", "cdx", "url"]
Bucket = Literal["I", "II", "III", "IV"]
LevelCategory = Literal["sensitivity", "resistance", "diagnostic", "prognostic", "functional"]
BlindingMode = Literal["all_curated_blinded", "oncokb_blinded", "unblinded"]
# Explicit marker for a provenance value the producer's export does not record
# (docs/gene-assessment-format.md#unknown-provenance). Never a guess: a field
# is either the real value or exactly this string.
UNKNOWN = "unknown"
Unknown = Literal["unknown"]

# Highest-first ladder per category (OncoKB-style labels as OncoTagger emits them).
LEVEL_LADDERS: Dict[str, List[str]] = {
    "sensitivity": ["1", "2", "3A", "3B", "4"],
    "resistance": ["R1", "R2"],
    "diagnostic": ["Dx1", "Dx2", "Dx3"],
    "prognostic": ["Px1", "Px2", "Px3"],
    "functional": ["F1", "F2", "F3"],
}

_ID_REGEX = {
    "pmid": r"[1-9][0-9]{0,9}",
    "nct": r"NCT[0-9]{8}",
    "url": r"https?://\S+",
}
_ID_PATTERNS = {kind: re.compile(regex) for kind, regex in _ID_REGEX.items()}
_PMID_ITEMS = {"type": "string", "pattern": f"^{_ID_REGEX['pmid']}$"}


def _if_then(prop: str, const: Any, then: dict) -> dict:
    return {"if": {"properties": {prop: {"const": const}}, "required": [prop]}, "then": then}
_ASSESSMENT_ID = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EvidenceId(_Strict):
    """One typed identifier a decision rests on."""

    model_config = ConfigDict(
        json_schema_extra={
            "allOf": [
                _if_then("type", kind, {"properties": {"id": {"pattern": f"^{regex}$"}}})
                for kind, regex in _ID_REGEX.items()
            ]
        }
    )

    type: EvidenceType = Field(
        description=(
            "pmid: PubMed ID (digits only). nct: ClinicalTrials.gov ID (NCT + 8 digits). "
            "fda: an FDA drug label or FDA table entry (producer-stable ID such as a set ID, "
            "application number, or 'pgx:<drug>'). cdx: an FDA companion-diagnostic listing. "
            "url: any other web source (absolute http(s) URL)."
        )
    )
    id: str = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def _id_matches_type(self):
        pattern = _ID_PATTERNS.get(self.type)
        if pattern is not None and not pattern.fullmatch(self.id):
            raise ValueError(f"{self.type} id {self.id!r} is malformed")
        return self


class GeneIdentity(_Strict):
    hgnc_id: Optional[str] = Field(
        default=None,
        pattern=r"^HGNC:[0-9]+$",
        description="HGNC ID (HGNC:1097). Consumers match on this first; null only for non-HGNC loci.",
    )
    symbol: str = Field(min_length=1, max_length=64, description="Approved symbol at assessment time.")
    aliases_searched: List[str] = Field(
        default_factory=list,
        description="Aliases / previous symbols the producer actually used in retrieval queries.",
    )


class Provenance(_Strict):
    producer: str = Field(
        min_length=1, max_length=64, description="Tool that produced the record, e.g. 'oncotagger'."
    )
    run_id: str = Field(min_length=1, max_length=128)
    produced_at: Union[datetime, Unknown] = Field(
        description="When this record was produced (ISO 8601 with timezone), or 'unknown'."
    )
    code_version: str = Field(
        min_length=1,
        max_length=128,
        description="Producer code version: git commit SHA or release tag, or 'unknown'.",
    )
    model: str = Field(min_length=1, max_length=128, description="LLM used for fact extraction.")
    prompt_versions: Union[Annotated[Dict[str, str], Field(min_length=1)], Unknown] = Field(
        description="Prompt name -> version or content hash, for every prompt that ran, or 'unknown'.",
    )
    config_version: str = Field(
        min_length=1,
        max_length=128,
        description="Hash or tag of the effective rule/threshold config, or 'unknown'.",
    )
    blinding_mode: Union[BlindingMode, Unknown] = Field(
        description=(
            "Which curated cancer-gene resources were hidden from the producer's LLM and rules, "
            "or 'unknown'. Consumers may refuse anything but all_curated_blinded."
        )
    )
    literature_cutoff_date: Union[date, Unknown] = Field(
        description="Latest publication / search date the retrieval covered (YYYY-MM-DD), or 'unknown'."
    )
    pmids_considered: List[str] = Field(
        default_factory=list,
        description="Every PMID the producer read for this gene, supporting or not.",
        json_schema_extra={"items": _PMID_ITEMS},
    )

    @field_validator("produced_at")
    @classmethod
    def _tz_aware(cls, value: Union[datetime, str]) -> Union[datetime, str]:
        if isinstance(value, datetime) and value.tzinfo is None:
            raise ValueError("produced_at must include a timezone offset")
        return value

    def unknown_fields(self) -> List[str]:
        """Provenance fields the producer recorded as 'unknown'."""
        names = ("produced_at", "code_version", "prompt_versions", "config_version",
                 "blinding_mode", "literature_cutoff_date")
        return [name for name in names if getattr(self, name) == UNKNOWN]

    @field_validator("pmids_considered")
    @classmethod
    def _numeric_pmids(cls, values: List[str]) -> List[str]:
        bad = [v for v in values if not _ID_PATTERNS["pmid"].fullmatch(v)]
        if bad:
            raise ValueError(f"pmids_considered has malformed PMIDs: {bad[:5]}")
        return values


class BucketDecision(_Strict):
    value: Bucket = Field(
        description=(
            "I: drug target with phase >=2 trial evidence or an FDA label/CDx. II: biomarker with >=1 "
            "clinical trial or >=5 large observational studies. III: functional/model evidence or >=2 "
            "relevant cancer abstracts. IV: none of the above."
        )
    )
    rule: str = Field(min_length=1, max_length=500, description="The rule that set the bucket, as text.")
    rule_id: Optional[str] = Field(default=None, max_length=128, description="Stable rule identifier.")
    subtypes: List[str] = Field(default_factory=list, description="Producer subtypes (informational).")
    supporting_ids: List[EvidenceId] = Field(default_factory=list)


class ActionabilityDecision(_Strict):
    value: Optional[bool] = Field(
        description=(
            "Explicit rule-based actionability. Required key: null means the producer did not "
            "decide it, never 'false'."
        )
    )
    rule: str = Field(min_length=1, max_length=500)
    supporting_ids: List[EvidenceId] = Field(default_factory=list)


class LevelDecision(_Strict):
    """The highest level in one category for one cancer type (or gene-wide: cancer_type null)."""

    model_config = ConfigDict(
        json_schema_extra={
            "allOf": [
                _if_then("category", category, {"properties": {"level": {"enum": ladder}}})
                for category, ladder in LEVEL_LADDERS.items()
            ]
        }
    )

    cancer_type: Optional[str] = Field(
        min_length=1,
        max_length=128,
        description=(
            "Code in `cancer_type_vocabulary`, or null for a gene-wide level that the producer "
            "does not tie to a cancer type. Required key."
        ),
    )
    category: LevelCategory
    level: str
    rule: Optional[str] = Field(default=None, max_length=500)
    supporting_ids: List[EvidenceId] = Field(min_length=1)

    @model_validator(mode="after")
    def _level_in_ladder(self):
        if self.level not in LEVEL_LADDERS[self.category]:
            raise ValueError(
                f"level {self.level!r} is not a {self.category} level ({LEVEL_LADDERS[self.category]})"
            )
        return self


class RuleDecisions(_Strict):
    """Decisions assigned by fixed rules from extracted facts. The only consumable verdicts."""

    model_config = ConfigDict(
        json_schema_extra={
            "if": {"properties": {"bucket": {"properties": {"value": {"const": "IV"}}}}},
            "then": {"properties": {"cancer_relevant": {"const": False}}},
            "else": {"properties": {"cancer_relevant": {"const": True}}},
        }
    )

    bucket: BucketDecision
    cancer_relevant: bool = Field(description="Must equal bucket != IV.")
    actionable: ActionabilityDecision
    cancer_type_vocabulary: str = Field(
        default="oncotree_level1", max_length=64, description="Vocabulary of LevelDecision.cancer_type."
    )
    levels: List[LevelDecision] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self):
        if self.cancer_relevant != (self.bucket.value != "IV"):
            raise ValueError("cancer_relevant must equal (bucket != 'IV')")
        seen = set()
        for level in self.levels:
            key = (level.cancer_type, level.category)
            if key in seen:
                raise ValueError(
                    f"levels lists {level.category} for {level.cancer_type} twice; "
                    "give only the highest level per category per cancer type"
                )
            seen.add(key)
        return self


class FlaggedCall(_Strict):
    """A producer call kept for transparency but excluded from consumption."""

    name: str = Field(min_length=1, max_length=128, description="e.g. 'tag:oncogene', 'arbiter:final_tag'.")
    value: Any = None
    reason: Literal["uses_background_knowledge"] = "uses_background_knowledge"
    consumed: Literal[False] = Field(
        default=False, description="Always false: consumers must never use these values."
    )


class FieldChange(_Strict):
    field: str = Field(min_length=1, max_length=256, description="Dotted path, e.g. 'decisions.bucket.value'.")
    previous: Any = None
    current: Any = None


class ChangeTracking(_Strict):
    model_config = ConfigDict(
        json_schema_extra={
            "if": {"properties": {"previous_assessment_id": {"type": "null"}}},
            "then": {
                "properties": {
                    "new_pmids_since_previous": {"maxItems": 0},
                    "changes": {"maxItems": 0},
                }
            },
        }
    )

    previous_assessment_id: Optional[str] = Field(default=None, pattern=_ASSESSMENT_ID)
    new_pmids_since_previous: List[str] = Field(
        default_factory=list, json_schema_extra={"items": _PMID_ITEMS}
    )
    changes: List[FieldChange] = Field(default_factory=list)

    @field_validator("new_pmids_since_previous")
    @classmethod
    def _numeric_new_pmids(cls, values: List[str]) -> List[str]:
        bad = [v for v in values if not _ID_PATTERNS["pmid"].fullmatch(v)]
        if bad:
            raise ValueError(f"new_pmids_since_previous has malformed PMIDs: {bad[:5]}")
        return values

    @model_validator(mode="after")
    def _first_assessment_has_no_diff(self):
        if self.previous_assessment_id is None and (self.new_pmids_since_previous or self.changes):
            raise ValueError("changes / new_pmids_since_previous need a previous_assessment_id")
        return self


class GeneAssessment(_Strict):
    """One rule-based assessment of one gene by one producer run."""

    schema_version: Literal["gene-assessment/1"] = SCHEMA_VERSION
    assessment_id: str = Field(
        pattern=_ASSESSMENT_ID,
        description="Globally unique, immutable ID: a new run or any changed field means a new ID.",
    )
    synthetic: bool = Field(
        default=False, description="True for test fixtures; consumers must never load these in production."
    )
    gene: GeneIdentity
    provenance: Provenance
    decisions: RuleDecisions
    flagged_calls: List[FlaggedCall] = Field(default_factory=list)
    change: ChangeTracking = Field(default_factory=ChangeTracking)

    @model_validator(mode="after")
    def _no_self_reference(self):
        if self.change.previous_assessment_id == self.assessment_id:
            raise ValueError("previous_assessment_id cannot be this assessment's own ID")
        return self

    def supporting_ids(self) -> List[EvidenceId]:
        """Every evidence ID behind a rule-based decision, decision order, deduplicated.

        Order: bucket, actionability, then levels from the highest rank down, so a
        consumer that caps how many it reads keeps the evidence for the strongest
        decisions.
        """
        ordered: List[EvidenceId] = list(self.decisions.bucket.supporting_ids)
        ordered += self.decisions.actionable.supporting_ids

        def level_rank(level: LevelDecision) -> int:
            return LEVEL_LADDERS[level.category].index(level.level)

        for level in sorted(self.decisions.levels, key=level_rank):
            ordered += level.supporting_ids
        return list(dict.fromkeys(ordered))

    def supporting_pmids(self) -> List[str]:
        return [ev.id for ev in self.supporting_ids() if ev.type == "pmid"]


def gene_assessment_json_schema() -> dict:
    """JSON Schema (draft 2020-12) for one GeneAssessment record."""
    schema = GeneAssessment.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = "https://github.com/oncokb/agentic-cancer-gene-classification/docs/schemas/gene-assessment.schema.json"
    return schema
