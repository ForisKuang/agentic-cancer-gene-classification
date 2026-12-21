"""Curator override API: read, save, revert, and audit curated overrides.

Subjects are a gene annotation (`gene`, keyed like gene_annotations by gene
and tumor type), an exact fusion-pair evidence result (`fusion`, keyed by
'GENEA::GENEB' and tumor type), or a fusion-partner precedent lookup
(`fusion_partner`, keyed by the partner gene and the tumor type the lookup was
scoped to; '' for an all-tumor-types search). Reads need any login; writes need the curator
or admin role (require_curator). See src/pipeline/curation.py for how
overrides are applied wherever results are served.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Dict, List, Literal, Optional, Tuple, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.auth import AuthenticatedUser, require_auth, require_curator
from src.models.schema import (
    CuratedOverride,
    CurationHistoryEntry,
    FusionCurationPayload,
    GeneAnnotation,
    GeneCurationPayload,
    LiteratureRecord,
)
from src.observability import record_user_action
from src.pipeline import literature
from src.pipeline.curation import (
    FUSION,
    FUSION_PARTNER,
    GENE,
    CurationPayload,
    fusion_evidence_pmids,
    gene_evidence_pmids,
    normalize_subject_key,
    normalize_tumor_type,
    parse_payload,
    payload_fields,
    payload_pmids,
    unchanged_sections,
)
from src.pipeline.curation_store import (
    CurationReplaceRejected,
    CurationStorageContention,
    CurationVersionConflict,
    ReplaceCheck,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/curation", tags=["curation"])

T = TypeVar("T")

SubjectTypeParam = Literal["gene", "fusion", "fusion_partner"]

# Upper bound on the PubMed call that snapshots fusion evidence on save; a
# cache miss would otherwise run a full fusion retrieval inside the request.
_FUSION_SNAPSHOT_TIMEOUT_SECONDS = 20.0


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class CurationSaveRequest(BaseModel):
    """Body of PUT /v1/curation/{subject_type}/{subject_key}."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(
        default=0,
        ge=0,
        description="Version the curator edited (from GET); 0 when creating. 409 when stale.",
    )
    payload: Dict[str, Any] = Field(
        ...,
        description=(
            "GeneCurationPayload for genes, FusionCurationPayload for fusions, "
            "FusionPartnerCurationPayload for fusion partners. Omitted/null sections keep the "
            "pipeline value."
        ),
    )
    note: Optional[str] = Field(default=None, max_length=2000, description="Optional note kept in history.")
    removed_pmids: List[str] = Field(
        default_factory=list,
        max_length=500,
        description=(
            "fusion_partner only: PMIDs the curator deliberately removed. A save that drops a PMID the "
            "override it replaces references is rejected (422) unless the PMID is listed here (checked in "
            "the save transaction), so a save built from a filtered follow-up view can't silently lose "
            "saved evidence."
        ),
    )


class CurationResponse(BaseModel):
    subject_type: SubjectTypeParam
    subject_key: str
    tumor_type: str
    version: int = Field(description="Current override version; 0 when there is no override.")
    override: Optional[CuratedOverride] = None


class CurationSaveResponse(CurationResponse):
    kept_retracted_pmids: List[str] = Field(
        description=(
            "PMIDs now retracted that the saved override still lists, in sections this save left as stored. "
            "Served results leave them out, so `override` must not be shown as is when there are any."
        ),
    )


class CurationHistoryResponse(BaseModel):
    subject_type: SubjectTypeParam
    subject_key: str
    tumor_type: str
    entries: List[CurationHistoryEntry] = Field(default_factory=list, description="Newest first.")


class CurationRevertResponse(BaseModel):
    subject_type: SubjectTypeParam
    subject_key: str
    tumor_type: str
    reverted_version: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _subject(subject_type: str, subject_key: str, tumor_type: Optional[str]) -> Tuple[str, str]:
    try:
        return normalize_subject_key(subject_type, subject_key), normalize_tumor_type(tumor_type)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


_STORE_UNAVAILABLE = "Curation storage is unavailable; please retry."


async def _store_call(awaitable: Awaitable[T]) -> T:
    """Await a curation store call; storage errors become 503 (never a silent
    'no override'). Version conflicts and replace-check rejections propagate
    for the caller to map to 409/422."""
    try:
        return await awaitable
    except (CurationVersionConflict, CurationReplaceRejected):
        raise
    except CurationStorageContention as exc:
        logger.warning("Curation write gave up on lock contention: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="Curation storage contention; please retry.",
            headers={"Retry-After": "1"},
        ) from exc
    except Exception as exc:
        logger.error("Curation store call failed", exc_info=True)
        raise HTTPException(status_code=503, detail=_STORE_UNAVAILABLE) from exc


def _store(http_request: Request) -> Any:
    store = getattr(http_request.app.state, "run_store", None)
    if store is None or not hasattr(store, "get_curated_overrides"):
        raise HTTPException(status_code=503, detail=_STORE_UNAVAILABLE)
    return store


async def _fetch_pubmed(pmids: List[str]) -> Dict[str, LiteratureRecord]:
    try:
        records = await literature._efetch(pmids, literature._get_ncbi_client(), filter_retracted=False)
    except Exception as exc:
        logger.exception("PubMed validation failed for curated PMIDs")
        raise HTTPException(status_code=503, detail="PubMed is unavailable; please retry.") from exc
    return {record.pmid: record for record in records}


def _invalid_pmids(
    pmids: List[str], records: Dict[str, LiteratureRecord], changed_pmids: List[str]
) -> List[Dict[str, str]]:
    """The PMIDs a save can't use. A retracted one counts only when a section the
    save adds or changes lists it (`changed_pmids`)."""
    invalid = []
    for pmid in pmids:
        record = records.get(pmid)
        if record is not None and literature._is_retracted_publication(record):
            if pmid in changed_pmids:
                invalid.append({"pmid": pmid, "reason": "retracted"})
        elif record is None or not record.abstract.strip():
            # efetch drops records without an abstract, so the two look alike.
            invalid.append({"pmid": pmid, "reason": "not_found_or_no_abstract"})
    return invalid


def _fill_from_pubmed(
    payload: CurationPayload,
    records: Dict[str, LiteratureRecord],
    subject_key: str,
) -> None:
    """Overwrite PubMed-derived fields server-side, whatever the client sent."""
    for card in payload.evidence_cards or []:
        record = records[card.pmid]
        card.title = record.title
        card.journal = record.journal
        card.publication_types = list(record.publication_types)
        card.is_preprint = literature.is_preprint_publication(record.publication_types)
        card.abstract = record.abstract
    if isinstance(payload, FusionCurationPayload):
        for card in payload.evidence_cards or []:
            card.fusion = subject_key
            card.matched_via_alias = False
            card.alias_matches = []
    elif isinstance(payload, GeneCurationPayload) and payload.therapeutic_precedent:
        for precedent in payload.therapeutic_precedent.precedents:
            record = records[precedent.pmid]
            precedent.title = record.title
            precedent.abstract = record.abstract


async def _pipeline_pmids_snapshot(
    store: Any, subject_type: str, subject_key: str, tumor_type: str
) -> Optional[List[str]]:
    """The pipeline's current evidence PMIDs (None when unknown)."""
    try:
        if subject_type == GENE:
            cached = await store.get_gene_annotation(subject_key, tumor_type=tumor_type)
            if cached is None:
                return None
            return gene_evidence_pmids(GeneAnnotation(**cached["annotation"]))
        if subject_type == FUSION:
            lookup = literature.retrieve_fusion_evidence(subject_key, tumor_type=tumor_type or None)
        else:
            # The same search the subject is keyed by: tumor-scoped, or all tumor types for ''.
            lookup = literature.retrieve_fusion_partner_evidence(
                subject_key, tumor_type=tumor_type or None, agnostic=not tumor_type
            )
        result = await asyncio.wait_for(lookup, timeout=_FUSION_SNAPSHOT_TIMEOUT_SECONDS)
        return fusion_evidence_pmids(result)
    except Exception:
        logger.warning("Could not snapshot pipeline PMIDs for %s %s", subject_type, subject_key, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/{subject_type}/{subject_key}", response_model=CurationResponse)
async def get_curation(
    http_request: Request,
    subject_type: SubjectTypeParam = Path(..., description="`gene`, `fusion` or `fusion_partner`."),
    subject_key: str = Path(..., description="Gene symbol (gene, fusion_partner), or fusion as `GENEA::GENEB`."),
    tumor_type: Optional[str] = Query(default=None, description="Tumor type context; omit for none."),
    current_user: AuthenticatedUser = Depends(require_auth),
) -> CurationResponse:
    """The current curator override for a subject, if any."""
    key, tt = _subject(subject_type, subject_key, tumor_type)
    override = await _store_call(_store(http_request).get_curated_override(subject_type, key, tt))
    return CurationResponse(
        subject_type=subject_type,
        subject_key=key,
        tumor_type=tt,
        version=override.version if override else 0,
        override=override,
    )


def _removal_guard(removed_pmids: List[str], pmids: List[str]) -> ReplaceCheck:
    """fusion_partner replace_check: reject a save that drops a PMID the replaced
    override references unless it is listed in removed_pmids.

    Follow-up partner lookups hide previously shown PMIDs, so a payload built
    from that view would otherwise replace the complete stored list with a
    filtered one. The store runs this inside the save transaction against the
    row it actually replaces (after the version check), so no concurrent save
    can slip in between the check and the write."""
    acknowledged = set(removed_pmids)
    kept = set(pmids)

    def check(stored_payload: Optional[Dict[str, Any]]) -> None:
        if not stored_payload:
            return
        try:
            stored = payload_pmids(parse_payload(FUSION_PARTNER, stored_payload))
        except ValidationError:
            # Unreadable stored content: refuse rather than replace it blind.
            raise CurationReplaceRejected({"message": "The saved partner precedent could not be read; reload and retry."})
        missing = [pmid for pmid in stored if pmid not in kept and pmid not in acknowledged]
        if missing:
            raise CurationReplaceRejected({
                "message": (
                    "This save would remove saved partner-precedent PMIDs that were not explicitly removed "
                    "(was it built from a filtered follow-up view?). Reload the full precedent list, or list "
                    "them in removed_pmids to remove them."
                ),
                "unacknowledged_removed_pmids": missing,
            })

    return check


@router.put("/{subject_type}/{subject_key}", response_model=CurationSaveResponse)
async def save_curation(
    request: CurationSaveRequest,
    http_request: Request,
    subject_type: SubjectTypeParam = Path(...),
    subject_key: str = Path(...),
    tumor_type: Optional[str] = Query(default=None),
    current_user: AuthenticatedUser = Depends(require_curator),
) -> CurationSaveResponse:
    """Save a curator override. PMIDs must exist in PubMed with an abstract and
    not be retracted (422 lists offenders); 409 when expected_version is stale.

    Sections identical to the stored override's are kept exactly as stored, and
    a paper retracted since doesn't block the save when only they list it; the
    response names such papers in `kept_retracted_pmids`."""
    key, tt = _subject(subject_type, subject_key, tumor_type)
    store = _store(http_request)
    try:
        payload = parse_payload(subject_type, request.payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422, detail=exc.errors(include_url=False, include_context=False)
        ) from exc
    sections = payload_fields(payload)
    if not sections:
        raise HTTPException(
            status_code=422, detail="Override sets no sections; use DELETE to revert to pipeline output."
        )

    pmids = payload_pmids(payload)
    records = await _fetch_pubmed(pmids) if pmids else {}
    stored = await _store_call(store.get_curated_override(subject_type, key, tt))
    unchanged = unchanged_sections(subject_type, payload, stored.payload if stored else None)
    changed_pmids = payload_pmids(payload.model_copy(update=dict.fromkeys(unchanged)))
    invalid = _invalid_pmids(pmids, records, changed_pmids)
    if invalid:
        raise HTTPException(
            status_code=422,
            detail={"message": "Some PMIDs cannot be used as curated evidence.", "invalid_pmids": invalid},
        )
    _fill_from_pubmed(payload, records, key)
    values = payload.model_dump(mode="json", exclude_none=True)
    values.update({name: stored.payload[name] for name in unchanged})

    snapshot = await _pipeline_pmids_snapshot(store, subject_type, key, tt)
    try:
        # Sections are kept only from the version being replaced. Versions are never
        # reused, so when this passes, the store's own check of expected_version, in
        # the save transaction, guarantees that `stored` is the row it replaces.
        if unchanged and stored.version != request.expected_version:
            raise CurationVersionConflict(stored.version)
        override = await _store_call(
            store.save_curated_override(
                subject_type=subject_type,
                subject_key=key,
                tumor_type=tt,
                payload=values,
                curator_email=current_user.email,
                expected_version=request.expected_version,
                pipeline_pmids_snapshot=snapshot,
                note=request.note,
                replace_check=_removal_guard(request.removed_pmids, pmids) if subject_type == FUSION_PARTNER else None,
            )
        )
    except CurationReplaceRejected as exc:
        raise HTTPException(status_code=422, detail=exc.detail) from exc
    except CurationVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "This override was changed by someone else; reload and reapply your edits.",
                "current_version": exc.current_version,
            },
        ) from exc

    record_user_action(
        current_user.email,
        action="curation_save",
        details={
            "subject_type": subject_type,
            "subject_key": key,
            "tumor_type": tt,
            "version": override.version,
            "sections": ",".join(sections),
            "pmids_count": len(pmids),
        },
    )
    return CurationSaveResponse(
        subject_type=subject_type,
        subject_key=key,
        tumor_type=tt,
        version=override.version,
        override=override,
        kept_retracted_pmids=[pmid for pmid in pmids if literature._is_retracted_publication(records[pmid])],
    )


@router.delete("/{subject_type}/{subject_key}", response_model=CurationRevertResponse)
async def revert_curation(
    http_request: Request,
    subject_type: SubjectTypeParam = Path(...),
    subject_key: str = Path(...),
    tumor_type: Optional[str] = Query(default=None),
    expected_version: Optional[int] = Query(default=None, ge=1, description="409 when stale, if given."),
    note: Optional[str] = Query(default=None, max_length=2000),
    current_user: AuthenticatedUser = Depends(require_curator),
) -> CurationRevertResponse:
    """Revert a subject to pipeline output; the revert is recorded in history."""
    key, tt = _subject(subject_type, subject_key, tumor_type)
    store = _store(http_request)
    try:
        reverted = await _store_call(
            store.delete_curated_override(
                subject_type=subject_type,
                subject_key=key,
                tumor_type=tt,
                curator_email=current_user.email,
                expected_version=expected_version,
                note=note,
            )
        )
    except CurationVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": "This override was changed by someone else.", "current_version": exc.current_version},
        ) from exc
    if reverted is None:
        raise HTTPException(status_code=404, detail="No curated override to revert.")
    record_user_action(
        current_user.email,
        action="curation_revert",
        details={"subject_type": subject_type, "subject_key": key, "tumor_type": tt, "version": reverted},
    )
    return CurationRevertResponse(
        subject_type=subject_type, subject_key=key, tumor_type=tt, reverted_version=reverted
    )


@router.get("/{subject_type}/{subject_key}/history", response_model=CurationHistoryResponse)
async def get_curation_history(
    http_request: Request,
    subject_type: SubjectTypeParam = Path(...),
    subject_key: str = Path(...),
    tumor_type: Optional[str] = Query(default=None),
    current_user: AuthenticatedUser = Depends(require_auth),
) -> CurationHistoryResponse:
    """Every save and revert for a subject, newest first."""
    key, tt = _subject(subject_type, subject_key, tumor_type)
    entries = await _store_call(_store(http_request).list_curation_history(subject_type, key, tt))
    return CurationHistoryResponse(subject_type=subject_type, subject_key=key, tumor_type=tt, entries=entries)

