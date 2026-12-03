"""One response shape for all three APIs, so OIC maps a single schema.

Rules:
* Every key is always present, with the same type. Text is "" when blank, lists are [], numbers are null.
* status SUCCESS     -> errorCode / errorMessage are "" and errorDetails is [].
* status ERROR       -> summary values are null and lines / warnings are [] (only the error fields are filled).
* status IN_PROGRESS -> Oracle is still working (GET /oracle/upload/{requestId}); errors are blank.
* nextAction tells OIC what to do next: CALL_UPLOAD_STATUS, CALL_REFERENCES, RETRY_LATER, DONE or STOP.
* retryable is true when calling again later may succeed (Oracle busy / unreachable, import still running).
"""
from datetime import datetime, timezone

SUCCESS, ERROR, IN_PROGRESS = "SUCCESS", "ERROR", "IN_PROGRESS"
CALL_UPLOAD_STATUS, CALL_REFERENCES, RETRY_LATER, DONE, STOP = (
    "CALL_UPLOAD_STATUS", "CALL_REFERENCES", "RETRY_LATER", "DONE", "STOP")

SUMMARY_KEYS = (
    "totalLines",            # lines in the sheet this API works on (Upload or Receipt)
    "processedLines",        # submitted to AutoInvoice / references added
    "skippedLines",          # already in Oracle, nothing to do
    "rejectedLines",         # refused by Oracle
    "totalAmount",           # sum of the lines of that sheet
    "receiptAmount",         # amount sent in the request
    "oracleReceiptId",
    "oracleReceiptAmount",
    "oracleUnappliedAmount",
    "countOnReceipt",        # references of this file found on the receipt after the run (API 3)
    "totalOnReceipt",
    "jobStatus",             # Oracle's job status (API 2)
)
LINE_KEYS = ("lineNo", "sheet", "referenceNumber", "amount", "category", "region", "billTo", "action",
             "message", "oracleId")
DETAIL_KEYS = ("lineNo", "sheet", "column", "referenceNumber", "amount", "message")


def blank_summary():
    return {k: None for k in SUMMARY_KEYS}


def line(**values):
    """A row of `lines` (REMIT_ALL / REMIT_REF material): fixed keys."""
    out = {k: "" for k in LINE_KEYS}
    out.update(lineNo=None, amount=None)
    out.update({k: v for k, v in values.items() if k in LINE_KEYS and v is not None})
    return out


def detail(message, lineNo=None, sheet="", column="", referenceNumber="", amount=None):
    """A row of `errorDetails`: fixed keys."""
    return {"lineNo": lineNo, "sheet": sheet or "", "column": column or "", "referenceNumber": referenceNumber or "",
            "amount": amount, "message": message}


def warning(code, message):
    return {"code": code, "message": message}


def build(api, status, status_code, message, ctx, next_action, summary=None, lines=None, warnings=None,
          error_code="", error_message="", error_details=None, retryable=False, request_id=None):
    ctx = ctx or {}
    out = {
        "status": status,
        "statusCode": status_code,
        "message": message,
        "nextAction": next_action,
        "retryable": bool(retryable),
        "api": api,
        "sourceRecordId": ctx.get("sourceRecordId", "") or "",
        "receiptNumber": ctx.get("receiptNumber", "") or "",
        "requestId": str(request_id if request_id is not None else ctx.get("requestId", "") or ""),
        "summary": blank_summary(),
        "lines": [],
        "warnings": [],
        "errorCode": "",
        "errorMessage": "",
        "errorDetails": [],
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if status == ERROR:
        out["errorCode"] = error_code or status_code
        out["errorMessage"] = error_message or message
        out["errorDetails"] = list(error_details or [])
    else:
        merged = blank_summary()
        merged.update({k: v for k, v in (summary or {}).items() if k in SUMMARY_KEYS})
        out["summary"] = merged
        out["lines"] = list(lines or [])
        out["warnings"] = list(warnings or [])
    return out


def error(api, code, message, ctx, details=None, retryable=False, next_action=None, request_id=None):
    return build(api, ERROR, code, message, ctx, next_action or (RETRY_LATER if retryable else STOP),
                 error_code=code, error_message=message, error_details=details, retryable=retryable,
                 request_id=request_id)
