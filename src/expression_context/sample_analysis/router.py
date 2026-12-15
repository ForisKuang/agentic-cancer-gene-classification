"""Read and re-run a sample run's analysis.

Same rules as the sample routes: a signed-in curator or admin, someone else's
(or a deleted) run answers 404, writes need same-origin evidence, no-store.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel

from src.auth import AuthenticatedUser
from src.expression_context.sample_analysis.runner import SampleAnalysisRunner
from src.expression_context.sample_runs.models import SampleRunStatus
from src.expression_context.sample_runs.router import (
    NO_STORE,
    _check_run_id,
    _readable,
    get_samples_service,
    require_same_origin,
    require_sample_curator,
)
from src.expression_context.sample_runs.service import SAMPLES_PREFIX, SampleRunService

router = APIRouter(prefix=SAMPLES_PREFIX, tags=["expression-context"])


class AnalysisReason(BaseModel):
    code: str
    message: str


class AnalysisResponse(BaseModel):
    run_id: str
    status: SampleRunStatus
    # Why there is no result (yet); null exactly when there is one.
    reason: Optional[AnalysisReason] = None
    # models.AnalysisResult as stored; check its schema_version.
    result: Optional[Dict[str, Any]] = None


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code, {"code": code, "message": message},
                         headers={"Cache-Control": NO_STORE})


def get_runner(service: SampleRunService = Depends(get_samples_service)) -> SampleAnalysisRunner:
    if service.analysis is None:
        raise _error(503, "analysis_unavailable", "Sample analysis is not available.")
    return service.analysis


async def _respond(run_id: str, runner: SampleAnalysisRunner) -> AnalysisResponse:
    found = await runner.read(run_id)
    if found is None:  # deleted since the caller was authorized
        raise HTTPException(status_code=404, detail="Sample run not found.")
    run_status, result, reason = found
    return AnalysisResponse(
        run_id=run_id, status=run_status, result=result,
        reason=AnalysisReason(code=reason[0], message=reason[1]) if reason else None,
    )


@router.get("/{run_id}/analysis", response_model=AnalysisResponse)
async def get_analysis(
    run_id: str,
    response: Response,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
    runner: SampleAnalysisRunner = Depends(get_runner),
) -> AnalysisResponse:
    _check_run_id(run_id)
    _readable(await service.get(run_id), user)
    response.headers["Cache-Control"] = NO_STORE
    return await _respond(run_id, runner)


@router.post("/{run_id}/analysis", status_code=status.HTTP_202_ACCEPTED,
             response_model=AnalysisResponse)
async def rerun_analysis(
    run_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
    runner: SampleAnalysisRunner = Depends(get_runner),
) -> AnalysisResponse:
    """Analyze again with the current reference, knowledge base and config.
    503 without a reference, 409 while an analysis is running."""
    require_same_origin(request, user)
    _check_run_id(run_id)
    _readable(await service.get(run_id), user)
    if runner.reference.unavailable_reason is not None:
        raise _error(503, "reference_unavailable", runner.reference.unavailable_reason)
    queued = await runner.rerun(run_id)
    _readable(await service.get(run_id), user)  # deleted meanwhile -> 404
    if not queued:
        raise _error(409, "analyzing", "The analysis is already running.")
    response.headers["Cache-Control"] = NO_STORE
    return await _respond(run_id, runner)
