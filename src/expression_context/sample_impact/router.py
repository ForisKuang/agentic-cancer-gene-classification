import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.config import settings
from src.job_store import job_owner

from ..sample_runs.models import SampleRunRecord
from ..sample_runs.multipart import BodyTooLarge, MultipartError, parse_multipart, read_body
from ..sample_runs.parser import SampleFileError
from ..sample_runs.router import (
    FORM_OVERHEAD_BYTES,
    NO_STORE,
    AuthenticatedUser,
    _check_run_id,
    _readable,
    get_samples_service,
    require_same_origin,
    require_sample_curator,
)
from ..sample_runs.service import SAMPLES_PREFIX, SampleRunService
from . import storage
from .models import ImpactRecord
from .oncokb import annotate, prepare
from .parser import InvalidImpact, parse


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                response = await handler(request)
            except StarletteHTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": NO_STORE}
                raise
            except storage.StaleWrite:
                raise HTTPException(
                    409,
                    "DNA changed during this request. Refresh before saving again.",
                    headers={"Cache-Control": NO_STORE},
                ) from None
            except FileNotFoundError:
                raise HTTPException(
                    404, "IMPACT record not found.", headers={"Cache-Control": NO_STORE}
                ) from None
            except OSError:
                raise HTTPException(
                    503, "IMPACT storage unavailable.", headers={"Cache-Control": NO_STORE}
                ) from None
            response.headers["Cache-Control"] = NO_STORE
            return response

        return handle


router = APIRouter(prefix=SAMPLES_PREFIX, tags=["expression-context"], route_class=PrivateRoute)
PATH = "/{run_id}/impact"
User = Annotated[AuthenticatedUser, Depends(require_sample_curator)]
Service = Annotated[SampleRunService, Depends(get_samples_service)]


async def authorized(run_id: str, request: Request, user: User, service: Service):
    if request.method != "GET":
        require_same_origin(request, user)
    _check_run_id(run_id)
    return _readable(await service.get(run_id), user)


Run = Annotated[SampleRunRecord, Depends(authorized)]


@router.get(PATH)
async def get_impact(run: Run, service: Service) -> ImpactRecord:
    return await asyncio.to_thread(storage.read, service.storage, run.run_id)


@router.delete(PATH, status_code=204)
async def remove_impact(run: Run, service: Service) -> Response:
    await asyncio.to_thread(storage.remove, service.storage, run.run_id)
    return Response(status_code=204)


@router.put(PATH)
async def attach(request: Request, run: Run, user: User, service: Service) -> ImpactRecord:
    actor = job_owner(user)
    if not actor:
        raise HTTPException(403, "A signed-in curator is required.")
    expected = await asyncio.to_thread(storage.revision, service.storage, run.run_id)
    limit = service.max_upload_bytes
    try:
        body = await read_body(request.stream(), limit + FORM_OVERHEAD_BYTES)
        parts = parse_multipart(body, request.headers.get("content-type", ""))
        if sum(len(p.content) for p in parts.values() if p.filename is not None) > limit:
            raise BodyTooLarge(limit)
        record = await asyncio.to_thread(
            parse,
            parts,
            run,
            actor,
            service.clock(),
            service.max_decompressed_bytes,
            (await service.gene_mapper()).entrez,
        )
    except BodyTooLarge:
        raise HTTPException(413, "IMPACT files exceed the upload limit.") from None
    except (InvalidImpact, MultipartError, SampleFileError) as exc:
        raise HTTPException(422, str(exc)) from None
    except (ValueError, RecursionError, OverflowError):
        raise HTTPException(422, "Invalid IMPACT file or encoding.") from None
    token = settings.oncokb_api_token if request.app.state.impact_oncokb_enabled else None
    prepare(record, token)
    _readable(await service.get(run.run_id), user)
    revision = await asyncio.to_thread(storage.replace, service.storage, record, expected)
    if not token:
        return record
    await annotate(record, token)
    _readable(await service.get(run.run_id), user)
    await asyncio.to_thread(storage.replace, service.storage, record, revision, annotation=True)
    return record
