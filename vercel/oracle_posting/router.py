"""The three endpoints, as a router that FASTAPI_MAIN can include unchanged (app.include_router(router)).

HTTP status: 200 for every handled outcome, including business errors (read `status`); 400 when the body is not
valid JSON / not the expected shape; 401 for a wrong X-API-Key; 500 only for an unexpected fault. The body always
has the same envelope (envelope.py).
"""
import logging

from fastapi import APIRouter, Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from . import envelope as E
from . import services
from .oracle_client import OracleClient
from .settings import get_settings

log = logging.getLogger("oracle_posting")
router = APIRouter(prefix="/oracle", tags=["Oracle posting"])


class FileIn(BaseModel):
    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)
    fileName: str = ""
    contentType: str = ""
    contentBase64: str = ""

    @model_validator(mode="before")
    @classmethod
    def _no_nulls(cls, data):
        return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else data


class PostingRequest(BaseModel):
    """Body of POST /oracle/upload and POST /oracle/references (the same body for both)."""
    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)
    sourceRecordId: str = ""
    customer: str = ""
    region: str = ""
    businessUnit: str = ""
    currency: str = ""
    receiptNumber: str = ""
    receiptAmount: str = ""
    receiptDate: str = ""
    submittedBy: str = ""
    requestId: str = ""
    dryRun: bool = False
    file: FileIn = FileIn()

    @model_validator(mode="before")
    @classmethod
    def _no_nulls(cls, data):
        """OIC may send null for an empty field: treat it as not sent."""
        return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else data


def provide_settings():
    return get_settings()


def provide_client(settings=Depends(provide_settings)):
    return OracleClient(settings)


def _unauthorized(api, key, settings):
    if settings.api_key and key != settings.api_key:
        return JSONResponse(E.error(api, "UNAUTHORIZED", "Missing or wrong X-API-Key header.", {}), status_code=401)
    return None


async def _body(request, api):
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 - any unreadable body
        return None, JSONResponse(E.error(api, "REQUEST_INVALID", "The request body is not valid JSON.", {}), 400)
    if not isinstance(data, dict):
        return None, JSONResponse(E.error(api, "REQUEST_INVALID", "The request body must be a JSON object.", {}), 400)
    try:
        return PostingRequest.model_validate(data), None
    except ValidationError as e:
        details = [E.detail(err.get("msg", "invalid"), column=".".join(str(p) for p in err.get("loc", [])))
                   for err in e.errors()]
        return None, JSONResponse(E.error(api, "REQUEST_INVALID", "Some request fields have the wrong type.", {},
                                          details), 400)


async def _run(api, fn, *args):
    try:
        return JSONResponse(await run_in_threadpool(fn, *args))
    except Exception:  # noqa: BLE001 - last line of defence; the details are in the server log
        log.exception("unexpected fault in %s", api)
        return JSONResponse(E.error(api, "INTERNAL_ERROR", "Unexpected error in the posting API; see the server log.",
                                    {}), status_code=500)


@router.post("/upload", summary="API 1: checks, AutoInvoice ZIP, one importBulkData call")
async def post_upload(request: Request, x_api_key: str | None = Header(None),
                      settings=Depends(provide_settings), client=Depends(provide_client)):
    denied = _unauthorized(services.API_UPLOAD, x_api_key, settings)
    if denied:
        return denied
    req, bad = await _body(request, services.API_UPLOAD)
    if bad:
        return bad
    return await _run(services.API_UPLOAD, services.upload, req, settings, client)


@router.get("/upload/{request_id}", summary="API 2: status of Load Interface File + Import AutoInvoice (reads only)")
async def get_upload_status(request_id: str, sourceRecordId: str = "", receiptNumber: str = "",
                            x_api_key: str | None = Header(None), settings=Depends(provide_settings),
                            client=Depends(provide_client)):
    denied = _unauthorized(services.API_STATUS, x_api_key, settings)
    if denied:
        return denied
    ctx = {"sourceRecordId": sourceRecordId, "receiptNumber": receiptNumber}
    return await _run(services.API_STATUS, services.upload_status, request_id, ctx, settings, client)


@router.post("/references", summary="API 3: add the missing remittance references and verify them")
async def post_references(request: Request, x_api_key: str | None = Header(None),
                          settings=Depends(provide_settings), client=Depends(provide_client)):
    denied = _unauthorized(services.API_REFERENCES, x_api_key, settings)
    if denied:
        return denied
    req, bad = await _body(request, services.API_REFERENCES)
    if bad:
        return bad
    return await _run(services.API_REFERENCES, services.references, req, settings, client)
