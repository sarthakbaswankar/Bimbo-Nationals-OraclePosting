"""The three endpoints, as a router that FASTAPI_MAIN can include (app.include_router(router)) plus
install_error_handlers(app), so that a bad request body also gets the standard envelope.

VERCEL TEST DEPLOYMENT (03-Dec-2026, at the user's request): no API key and no dry run. Every call is real:
API 1 sends the AutoInvoice file to Oracle, API 3 adds the references. The body has no dryRun / contentType.

The request body is a normal FastAPI body (PostingRequest): Swagger shows the body box, prefilled with the test
payload (data/example_request.json).

HTTP status: 200 for every handled outcome, including business errors (read `status`); 400 when the body is not
valid JSON / has wrong types; 500 only for an unexpected fault. The body always has the same envelope.
"""
import json
import logging
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import envelope as E
from . import services
from .oracle_client import OracleClient
from .settings import get_settings

log = logging.getLogger("oracle_posting")
router = APIRouter(prefix="/oracle", tags=["Oracle posting"])
EXAMPLE_FILE = Path(__file__).resolve().parent / "data" / "example_request.json"


# ================================================================================================== request
class _NoNulls(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _no_nulls(cls, data):
        """OIC may send null for an empty field: treat it as not sent."""
        return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else data


class FileIn(_NoNulls):
    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)
    fileName: str = Field("", description="Name of the output workbook (for messages only)")
    contentBase64: str = Field("", description="The whole .xlsx file, base64 encoded (required)")


class PostingRequest(_NoNulls):
    """Body of POST /oracle/upload and POST /oracle/references (the same body for both)."""
    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)
    sourceRecordId: str = Field("", description="VBCS record, echoed back for tracing")
    customer: str = Field("", description="METRO, COSTCO, WALMART, LOBLAWS, SOBEYS (information)")
    region: str = ""
    businessUnit: str = Field("", description="Business unit of the receipt and the transactions, e.g. CACBC")
    currency: str = Field("", description="Default for an empty Currency Code, e.g. CAD")
    receiptNumber: str = Field("", description="Oracle receipt number (required)")
    receiptAmount: float | str | None = Field(None, description="Receipt amount; only compared (warning)")
    receiptDate: str = Field("", description="YYYY-MM-DD; default for empty transaction dates")
    submittedBy: str = ""
    requestId: str = Field("", description="Optional on API 3 (tracing only)")
    file: FileIn = FileIn()


def _example():
    try:
        return json.loads(EXAMPLE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"businessUnit": "CACBC", "receiptNumber": "rec0001", "receiptAmount": 1000.0,
                "file": {"fileName": "output.xlsx", "contentBase64": "<the .xlsx file as base64>"}}


_EXAMPLES = {"test": {"summary": "Test customer CACBC_FBDI_CUST, receipt rec0001 (real call: writes to Oracle)",
                      "value": _example()}}
PostingBody = Annotated[PostingRequest, Body(openapi_examples=_EXAMPLES)]


# ================================================================================================== response (docs)
class SummaryOut(BaseModel):
    totalLines: int | None = None
    processedLines: int | None = None
    skippedLines: int | None = None
    rejectedLines: int | None = None
    totalAmount: float | None = None
    receiptAmount: float | None = None
    oracleReceiptId: str | None = None
    oracleReceiptAmount: float | None = None
    oracleUnappliedAmount: float | None = None
    countOnReceipt: int | None = None
    totalOnReceipt: float | None = None
    jobStatus: str | None = None


class LineOut(BaseModel):
    lineNo: int | None = None
    sheet: str = ""
    referenceNumber: str = ""
    amount: float | None = None
    category: str = ""
    region: str = ""
    billTo: str = ""
    action: str = Field("", description="SUBMITTED, SKIPPED_EXISTS, WOULD_SUBMIT, PENDING_REFERENCE, ADDED, "
                                        "REJECTED, WOULD_ADD")
    message: str = ""
    oracleId: str = ""


class DetailOut(BaseModel):
    lineNo: int | None = None
    sheet: str = ""
    column: str = ""
    referenceNumber: str = ""
    amount: float | None = None
    message: str = ""


class WarningOut(BaseModel):
    code: str = ""
    message: str = ""


class PostingResponse(BaseModel):
    """The one response shape of all three APIs. SUCCESS: error fields blank. ERROR: summary values null, lines and
    warnings empty, errorCode / errorMessage / errorDetails filled."""
    status: str = Field(..., description="SUCCESS, ERROR or IN_PROGRESS")
    statusCode: str = Field(..., description="e.g. UPLOAD_SUBMITTED, IMPORT_SUCCEEDED, REFERENCES_ADDED, DRY_RUN")
    message: str
    nextAction: str = Field(..., description="CALL_UPLOAD_STATUS, CALL_REFERENCES, RETRY_LATER, DONE or STOP")
    retryable: bool
    api: str = Field(..., description="UPLOAD, UPLOAD_STATUS or REFERENCES")
    sourceRecordId: str
    receiptNumber: str
    requestId: str
    summary: SummaryOut
    lines: list[LineOut]
    warnings: list[WarningOut]
    errorCode: str
    errorMessage: str
    errorDetails: list[DetailOut]
    timestamp: str


RESPONSES = {
    200: {"model": PostingResponse, "description": "Every handled outcome, including business errors: read `status`"},
    400: {"model": PostingResponse, "description": "Body is not valid JSON or has wrong types (errorCode REQUEST_INVALID)"},
    500: {"model": PostingResponse, "description": "Unexpected fault (errorCode INTERNAL_ERROR)"},
}


# ================================================================================================== plumbing
def provide_settings():
    return get_settings()


def provide_client(settings=Depends(provide_settings)):
    return OracleClient(settings)


def _api_for(path):
    if path.rstrip("/").endswith("/references"):
        return services.API_REFERENCES
    return services.API_STATUS if "/upload/" in path else services.API_UPLOAD


def install_error_handlers(app):
    """Bad bodies on /oracle/... get the standard envelope (HTTP 400) instead of FastAPI's own 422 answer. Other
    paths keep the app's existing handler (FASTAPI_MAIN has its own)."""
    previous = app.exception_handlers.get(RequestValidationError)

    async def handler(request: Request, exc: RequestValidationError):
        if not request.url.path.startswith("/oracle/"):
            if previous:
                return await previous(request, exc)
            from fastapi.exception_handlers import request_validation_exception_handler
            return await request_validation_exception_handler(request, exc)
        errors = exc.errors()
        not_json = any(e.get("type") == "json_invalid" for e in errors)
        message = "The request body is not valid JSON." if not_json else "Some request fields have the wrong type."
        details = [E.detail(str(e.get("msg", "invalid")),
                            column=".".join(str(p) for p in e.get("loc", []) if p != "body")) for e in errors]
        return JSONResponse(E.error(_api_for(request.url.path), "REQUEST_INVALID", message, {}, details), 400)

    app.add_exception_handler(RequestValidationError, handler)


async def _run(api, fn, *args):
    try:
        return JSONResponse(await run_in_threadpool(fn, *args))
    except Exception:  # noqa: BLE001 - last line of defence; the details are in the server log
        log.exception("unexpected fault in %s", api)
        return JSONResponse(E.error(api, "INTERNAL_ERROR", "Unexpected error in the posting API; see the server log.",
                                    {}), status_code=500)


# ================================================================================================== endpoints
@router.post("/upload", summary="API 1: checks, AutoInvoice ZIP, one importBulkData call", responses=RESPONSES,
             response_model=None)
async def post_upload(body: PostingBody, settings=Depends(provide_settings), client=Depends(provide_client)):
    return await _run(services.API_UPLOAD, services.upload, body, settings, client)


@router.get("/upload/{request_id}", summary="API 2: status of Load Interface File + Import AutoInvoice (reads only)",
            responses=RESPONSES, response_model=None)
async def get_upload_status(request_id: str, sourceRecordId: str = "", receiptNumber: str = "",
                            settings=Depends(provide_settings), client=Depends(provide_client)):
    ctx = {"sourceRecordId": sourceRecordId, "receiptNumber": receiptNumber}
    return await _run(services.API_STATUS, services.upload_status, request_id, ctx, settings, client)


@router.post("/references", summary="API 3: add the missing remittance references and verify them",
             responses=RESPONSES, response_model=None)
async def post_references(body: PostingBody, settings=Depends(provide_settings), client=Depends(provide_client)):
    return await _run(services.API_REFERENCES, services.references, body, settings, client)
