"""HTTP API for sample uploads (mounted only when samples are enabled).

Every route requires a curator or admin (``require_curator``). Runs are
visible to their owner and to admins (``can_read_job``); deleting and
downloading follow the same rule. Someone else's run answers 404.
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, Response

from src.auth import AuthenticatedUser, require_curator
from src.expression_context.sample_runs import SAMPLES_STATE_ATTR
from src.expression_context.sample_runs.cancer_types import cancer_type_options
from src.expression_context.sample_runs.models import (
    RUN_ID_PATTERN,
    CancerTypeOption,
    SampleRunDetail,
    SampleRunList,
    SampleRunRecord,
)
from src.expression_context.sample_runs.multipart import (
    BodyTooLarge,
    MultipartError,
    parse_multipart,
    read_body,
)
from src.expression_context.sample_runs.parser import SampleFileError
from src.expression_context.sample_runs.service import (
    SAMPLES_PREFIX,
    InvalidUpload,
    SampleRunService,
    detail_of,
    summary_of,
)
from src.expression_context.sample_runs.storage import StoragePathError
from src.job_store import can_read_job, job_owner
from src.request_origin import parse_origin, public_origin

# Room for the form fields and multipart framing on top of the file itself.
FORM_OVERHEAD_BYTES = 64 * 1024

router = APIRouter(prefix=SAMPLES_PREFIX, tags=["expression-context"])


def get_samples_service(request: Request) -> SampleRunService:
    service = getattr(request.app.state, SAMPLES_STATE_ATTR, None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Sample uploads are not ready.",
        )
    return service


def require_same_origin(request: Request, user: AuthenticatedUser) -> None:
    """Same-origin evidence for cookie-authenticated writes (as
    ``require_same_origin_json`` checks, minus the JSON body requirement:
    an upload is multipart). API keys are exempt."""
    if user.auth_method == "api_key":
        return
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        if fetch_site != "same-origin":
            raise HTTPException(403, "Cross-origin requests are forbidden.")
        return
    expected = public_origin()
    origin = request.headers.get("origin")
    if origin is None:
        referer = request.headers.get("referer") or ""
        try:
            netloc = urlsplit(referer)
            origin = f"{netloc.scheme}://{netloc.netloc}" if netloc.netloc else None
        except ValueError:
            origin = None
    actual = parse_origin(origin) if origin else None
    if expected is None or actual != expected:
        raise HTTPException(403, "Same-origin request evidence required.")


def _readable(record: Optional[SampleRunRecord], user: AuthenticatedUser) -> SampleRunRecord:
    if record is None or not can_read_job(record.owner, user):
        raise HTTPException(status_code=404, detail="Sample run not found.")
    return record


def _check_run_id(run_id: str) -> None:
    if not RUN_ID_PATTERN.match(run_id):
        raise HTTPException(status_code=404, detail="Sample run not found.")


def _too_large(limit: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail=f"The file is larger than the {limit} byte limit.",
    )


@router.get("/cancer-types", response_model=list[CancerTypeOption])
async def list_cancer_types(
    user: AuthenticatedUser = Depends(require_curator),
) -> list[CancerTypeOption]:
    """The TCGA cohort codes an upload's cancer type resolves to."""
    return cancer_type_options()


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SampleRunDetail)
async def upload_sample(
    request: Request,
    user: AuthenticatedUser = Depends(require_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> SampleRunDetail:
    """multipart/form-data: ``file`` (.tsv/.csv/.txt, optionally .gz),
    ``sample_id``, ``cancer_type``, optional ``assay`` and ``notes``."""
    require_same_origin(request, user)
    limit = service.max_upload_bytes
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit + FORM_OVERHEAD_BYTES:
        raise _too_large(limit)
    try:
        body = await read_body(request.stream(), limit + FORM_OVERHEAD_BYTES)
        parts = parse_multipart(body, request.headers.get("content-type", ""))
    except BodyTooLarge as exc:
        raise _too_large(limit) from exc
    except MultipartError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    upload = parts.get("file")
    if upload is None or upload.filename is None:
        raise HTTPException(status_code=422, detail="A 'file' upload is required.")
    if len(upload.content) > limit:
        raise _too_large(limit)

    def field(name: str) -> Optional[str]:
        part = parts.get(name)
        return part.text() if part is not None else None

    try:
        record = await service.upload(
            owner=job_owner(user),
            data=upload.content,
            filename=upload.filename,
            sample_id=field("sample_id") or "",
            cancer_type=field("cancer_type") or "",
            assay=field("assay"),
            notes=field("notes"),
        )
    except InvalidUpload as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SampleFileError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": str(exc), "report": exc.report.model_dump()},
        ) from exc
    return detail_of(record)


@router.get("", response_model=SampleRunList)
async def list_samples(
    limit: int = Query(default=50, ge=1, le=200),
    all: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> SampleRunList:
    """The caller's runs, newest first; admins see everyone's with ``all=true``."""
    owner = None if (user.role == "admin" and all) else job_owner(user)
    records = await service.list(owner, limit=limit)
    return SampleRunList(runs=[summary_of(r) for r in records if can_read_job(r.owner, user)])


@router.get("/{run_id}", response_model=SampleRunDetail)
async def get_sample(
    run_id: str,
    user: AuthenticatedUser = Depends(require_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> SampleRunDetail:
    _check_run_id(run_id)
    return detail_of(_readable(await service.get(run_id), user))


@router.delete("/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sample(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> Response:
    """Owner or admin: removes the row and both stored files."""
    require_same_origin(request, user)
    _check_run_id(run_id)
    _readable(await service.get(run_id), user)
    await service.delete(run_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{run_id}/normalized.tsv.gz")
async def download_normalized(
    run_id: str,
    user: AuthenticatedUser = Depends(require_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> Response:
    """Owner or admin: the normalized ``hugo_symbol<TAB>tpm`` table, gzipped."""
    _check_run_id(run_id)
    record = _readable(await service.get(run_id), user)
    try:
        path = service.storage.resolve(record.normalized_path)
    except StoragePathError as exc:
        raise HTTPException(status_code=404, detail="Sample file not found.") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Sample file not found.")
    filename = f"{record.sample_id}.{record.run_id[:8]}.normalized.tsv.gz"
    return FileResponse(
        path,
        media_type="application/gzip",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
