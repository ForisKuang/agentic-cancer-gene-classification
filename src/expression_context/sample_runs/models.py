"""Pydantic models and records for uploaded sample runs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

# The analysis status. Pending deletion is a separate marker
# (SampleRunRecord.deletion_requested_at), never a status.
SampleRunStatus = Literal["uploaded", "analyzing", "done", "failed"]
SAMPLE_RUN_STATUSES = ("uploaded", "analyzing", "done", "failed")

GeneIdType = Literal["symbol", "ensembl", "entrez"]

# e.g. P-0000000-T01-TG1; letters, digits, '.', '_' and '-'.
SAMPLE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
# uuid4().hex
RUN_ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")


class ValidationWarning(BaseModel):
    code: str
    message: str
    count: Optional[int] = None


class ValidationReport(BaseModel):
    """What the parser found in an uploaded file. ``accepted`` is false when
    any ``errors`` were found; the run is then not stored."""

    accepted: bool
    errors: List[str] = Field(default_factory=list)
    warnings: List[ValidationWarning] = Field(default_factory=list)
    delimiter: Optional[str] = None
    has_header: Optional[bool] = None
    gene_column: Optional[str] = None
    gene_id_type: Optional[GeneIdType] = None
    value_column: Optional[str] = None
    # "detected", or "override" when gene_column / value_column were given.
    columns_from: Optional[Literal["detected", "override"]] = None
    n_rows: int = 0
    n_genes: int = 0
    n_duplicate_rows: int = 0
    n_skipped_rows: int = 0
    n_mapped: int = 0
    n_unmapped: int = 0
    unmapped_examples: List[str] = Field(default_factory=list)
    gene_mapping: Optional[str] = None
    tpm_sum: Optional[float] = None
    max_value: Optional[float] = None


class CancerTypeOption(BaseModel):
    code: str
    name: str


@dataclass
class SampleRunRecord:
    run_id: str
    owner: Optional[str]
    sample_id: str
    cancer_type_raw: str
    cancer_type_resolved: str
    gene_id_type: str
    value_column: str
    n_genes: int
    n_unmapped: int
    warnings: List[Dict[str, Any]]
    report: Dict[str, Any]
    status: str
    original_filename: str
    original_path: str
    normalized_path: str
    sha256: str
    normalized_sha256: str
    size_bytes: int
    created_at: datetime
    updated_at: datetime
    assay: Optional[str] = None
    notes: Optional[str] = None
    # Set when a DELETE or the retention purge starts; the run is then hidden
    # from list/detail/download and its row is removed only once its files
    # are confirmed gone (retried hourly until then).
    deletion_requested_at: Optional[datetime] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def pending_deletion(self) -> bool:
        return self.deletion_requested_at is not None


class SampleRunSummary(BaseModel):
    run_id: str
    owner: Optional[str]
    sample_id: str
    cancer_type_raw: str
    cancer_type_resolved: str
    cancer_type_name: Optional[str] = None
    assay: Optional[str] = None
    gene_id_type: str
    n_genes: int
    n_unmapped: int
    n_warnings: int
    status: SampleRunStatus
    original_filename: str
    created_at: datetime
    updated_at: datetime


class SampleRunDetail(SampleRunSummary):
    notes: Optional[str] = None
    value_column: str
    sha256: str
    normalized_sha256: str
    size_bytes: int
    warnings: List[ValidationWarning] = Field(default_factory=list)
    report: ValidationReport
    download_url: str


class SampleRunList(BaseModel):
    runs: List[SampleRunSummary]
