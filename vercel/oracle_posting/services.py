"""Logic of the three APIs. Stateless: each call gets everything it needs and returns one envelope (envelope.py).

API 1  upload(req)                -> checks (U1, R1, R2), AutoInvoice ZIP, one importBulkData call
API 2  upload_status(requestId)   -> status of the load + Import AutoInvoice jobs; reads only
API 3  references(req)            -> Upload transactions exist? existing references, add the missing ones, verify
"""
import io
import logging
import re
import zipfile
from collections import Counter

from . import envelope as E
from .excel_input import InputError, decode_file, number, read_workbook
from .fbdi import build_zip, zip_name
from .oracle_client import OracleError, is_terminal, ref_key

log = logging.getLogger("oracle_posting")
API_UPLOAD, API_STATUS, API_REFERENCES = "UPLOAD", "UPLOAD_STATUS", "REFERENCES"
MAX_DETAILS = 200


# ================================================================================================== helpers
def context(req, request_id=""):
    return {"sourceRecordId": req.sourceRecordId, "receiptNumber": req.receiptNumber,
            "requestId": request_id or getattr(req, "requestId", "")}


def _missing_fields(req, api, ctx):
    missing = [n for n, v in (("receiptNumber", req.receiptNumber), ("file.contentBase64", req.file.contentBase64))
               if not str(v or "").strip()]
    if missing:
        return E.error(api, "REQUEST_INVALID", f"Missing in the request: {', '.join(missing)}.", ctx,
                       [E.detail(f"'{m}' is required", column=m) for m in missing])
    return None


def _oracle_error(api, e, ctx, request_id=None):
    details = [E.detail(e.detail[:1000])] if e.detail and e.detail != e.message else None
    return E.error(api, e.code, e.message, ctx, details, retryable=e.retryable, request_id=request_id)


def _read(req, settings, api, ctx):
    """(workbook, None) or (None, error envelope)."""
    bad = _missing_fields(req, api, ctx)
    if bad:
        return None, bad
    try:
        return read_workbook(decode_file(req.file.contentBase64), req, settings), None
    except InputError as e:
        return None, E.error(api, e.code, e.message, ctx, e.details[:MAX_DETAILS])


def _find_receipt(client, req, api, ctx):
    """(receipt, None) or (None, error envelope)."""
    receipt = client.find_receipt(req.receiptNumber, req.businessUnit)
    if receipt is None:
        where = f" in business unit {req.businessUnit}" if req.businessUnit else ""
        return None, E.error(api, "RECEIPT_NOT_FOUND", f"Receipt {req.receiptNumber} was not found in Oracle{where}.",
                             ctx)
    if receipt.get("ReversalDate") or str(receipt.get("State") or "").lower() == "reversed":
        return None, E.error(api, "RECEIPT_REVERSED", f"Receipt {req.receiptNumber} is reversed in Oracle.", ctx)
    return receipt, None


def _receipt_summary(receipt, req):
    return {"receiptAmount": number(req.receiptAmount), "oracleReceiptId": str(receipt.get("StandardReceiptId") or ""),
            "oracleReceiptAmount": number(receipt.get("Amount")),
            "oracleUnappliedAmount": number(receipt.get("UnappliedAmount"))}


def _receipt_warnings(receipt, req):
    out = []
    asked, oracle = number(req.receiptAmount), number(receipt.get("Amount"))
    unapplied = number(receipt.get("UnappliedAmount"))
    if asked is not None and oracle is not None and abs(asked - oracle) > 0.005:
        out.append(E.warning("AMOUNT_DIFFERS_ORACLE", f"Receipt amount in the request {asked:,.2f} differs from "
                                                      f"Oracle's {oracle:,.2f}"))
    if oracle is not None and unapplied is not None and unapplied < oracle - 0.005:
        how = "fully" if abs(unapplied) < 0.005 else "partly"
        out.append(E.warning(f"RECEIPT_{how.upper()}_APPLIED", f"Receipt is already {how} applied in Oracle "
                                                               f"(unapplied {unapplied:,.2f} of {oracle:,.2f})"))
    return out


def _receipt_lines(wb, action):
    return [E.line(lineNo=r["row"], sheet="RECEIPT", referenceNumber=r["number"], amount=r["amount"],
                   category=r["category"], region=r["region"], billTo=r["bill_to"], action=action) for r in wb.receipt]


class _Blank(dict):
    def __missing__(self, key):
        return ""


def parameter_list(template, lines, req, receipt):
    """AUTOINVOICE_PARAMETER_LIST with placeholders filled: {business_unit} {batch_source} {transaction_date} and
    {accounting_date} (YYYY-MM-DD) {transaction_date_slash} (YYYY/MM/DD) {receipt_number} {business_unit_id}.
    Internal instance (read from Import AutoInvoice run 14012179, 03-Dec-2026): 24 arguments =
    BU id, source name, default date, 19 x #NULL, Y, #NULL."""
    first = lines[0]
    day, gl = first["trx_date"], first["gl_date"] or first["trx_date"]
    values = _Blank(business_unit=first["business_unit"], batch_source=first["batch_source"],
                    transaction_date=day.strftime("%Y-%m-%d") if day else "",
                    accounting_date=gl.strftime("%Y-%m-%d") if gl else "",
                    transaction_date_slash=day.strftime("%Y/%m/%d") if day else "",
                    receipt_number=req.receiptNumber,
                    business_unit_id=first.get("business_unit_id") or str(receipt.get("BusinessUnitId") or ""))
    return template.format_map(values)


# ================================================================================================== API 1
def upload(req, settings, client):
    api, ctx = API_UPLOAD, context(req)
    wb, err = _read(req, settings, api, ctx)
    if err:
        return err
    if not settings.oracle_configured:
        return E.error(api, "CONFIG_MISSING", "The Oracle connection is not configured on the API server.", ctx)
    try:
        receipt, err = _find_receipt(client, req, api, ctx)
        if err:
            return err
        warnings = wb.warnings + _receipt_warnings(receipt, req)
        lines = wb.upload
        summary = {**_receipt_summary(receipt, req), "totalLines": len(lines),
                   "totalAmount": round(sum(x["amount"] for x in lines), 2), "processedLines": 0, "skippedLines": 0,
                   "rejectedLines": 0}
        if not lines:
            return E.build(api, E.SUCCESS, "NO_UPLOAD_NEEDED", "The Upload sheet has no lines, so nothing is "
                           "imported. Next: add the receipt references.", ctx, E.CALL_REFERENCES, summary,
                           _receipt_lines(wb, "PENDING_REFERENCE"), warnings)

        existing = client.find_transactions([x["number"] for x in lines], req.businessUnit)
        to_send = [x for x in lines if x["number"] not in existing]
        action = "SUBMITTED"
        rows = [E.line(lineNo=x["row"], sheet="UPLOAD", referenceNumber=x["number"], amount=x["amount"],
                       category=x["category"], region=x["region"], billTo=x["bill_to"],
                       action="SKIPPED_EXISTS" if x["number"] in existing else action,
                       message="Already in Oracle" if x["number"] in existing else "")
                for x in lines] + _receipt_lines(wb, "PENDING_REFERENCE")
        summary.update(processedLines=len(to_send), skippedLines=len(lines) - len(to_send))
        if not to_send:
            return E.build(api, E.SUCCESS, "ALREADY_IN_ORACLE", f"All {len(lines)} Upload transactions are already "
                           "in Oracle, so nothing is imported. Next: add the receipt references.", ctx,
                           E.CALL_REFERENCES, summary, rows, warnings)

        # AutoInvoice's ORG_ID is the business unit ID (number), not its name
        bu_ids = {}
        for bu in sorted({x["business_unit"] for x in to_send}):
            bu_ids[bu] = bu if bu.isdigit() else client.business_unit_id(bu)
        unknown = [bu for bu, i in bu_ids.items() if not i]
        if unknown:
            return E.error(api, "BUSINESS_UNIT_NOT_FOUND", f"Business unit {', '.join(unknown)} is not known in Oracle.",
                           ctx, [E.detail(f"Business unit '{x['business_unit']}' not found", x["row"], "Upload",
                                          "Business Unit Name", x["number"], x["amount"])
                                 for x in to_send if x["business_unit"] in unknown][:MAX_DETAILS])
        for x in to_send:
            x["business_unit_id"] = bu_ids[x["business_unit"]]
        zip_bytes, name = build_zip(to_send, settings), zip_name(req.receiptNumber)
        if not settings.import_configured:
            return E.error(api, "IMPORT_NOT_CONFIGURED", "Import AutoInvoice is not configured on the API server "
                           "(job name / parameter list / document account).", ctx)
        params = parameter_list(settings.parameter_list, to_send, req, receipt)
        request_id = client.import_bulk_data(zip_bytes, name, params)
        log.info("upload record=%s receipt=%s lines=%s request=%s", req.sourceRecordId, req.receiptNumber,
                 len(to_send), request_id)
        return E.build(api, E.SUCCESS, "UPLOAD_SUBMITTED", f"{len(to_send)} transaction(s) sent to Oracle (file "
                       f"{name}). Next: check the import status with request ID {request_id}.", ctx,
                       E.CALL_UPLOAD_STATUS, summary, rows, warnings, request_id=request_id)
    except OracleError as e:
        return _oracle_error(api, e, ctx)


# ================================================================================================== API 2
_PROBLEM = re.compile(r"(?i)(already exists|rejected|invalid|is not valid|does not exist|not found|error|failed|"
                      r"\bORA-\d+)")
_ZERO = re.compile(r"(?i)((rejected|errors?|invalid)\D{0,25}\b0\b|\b0\b\D{0,25}(rejected|errors?)|^\s*0 rows?\b)")
# loader / ESS log lines that contain a problem word but are not a problem (seen on request 14012227)
_NOISE = re.compile(r"(?i)^(errortype is: null|errors allowed:|help: https?://)")


def job_messages(client, request_id):
    """Problem lines of the job's log / output files (best effort; the wording depends on Oracle)."""
    out = []
    for file_type in ("log", "out"):
        try:
            data = client.job_files(request_id, file_type)
        except OracleError:
            continue
        if not data:
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                texts = [z.read(n).decode("utf-8", "replace") for n in z.namelist() if not n.endswith("/")]
        except zipfile.BadZipFile:
            texts = [data.decode("utf-8", "replace")]
        for t in texts:
            for raw in t.splitlines():
                s = raw.strip()
                if s and _PROBLEM.search(s) and not _ZERO.search(s) and not _NOISE.search(s) and s not in out:
                    out.append(s[:300])
    return out


def upload_status(request_id, req_ctx, settings, client):
    api = API_STATUS
    ctx = {**req_ctx, "requestId": request_id}
    if not re.fullmatch(r"\d{1,20}", str(request_id or "")):
        return E.error(api, "REQUEST_INVALID", "requestId must be the numeric Oracle request ID returned by "
                       "POST /oracle/upload.", ctx)
    if not settings.oracle_configured:
        return E.error(api, "CONFIG_MISSING", "The Oracle connection is not configured on the API server.", ctx)
    try:
        status = client.job_status(request_id)
        if not status:
            return E.error(api, "JOB_NOT_FOUND", f"Oracle has no job with request ID {request_id} (yet).", ctx,
                           retryable=True)
        if not is_terminal(status):
            return E.build(api, E.IN_PROGRESS, "IMPORT_RUNNING", f"Oracle is still processing the import (status "
                           f"{status}). Ask again in 30-60 seconds.", ctx, E.RETRY_LATER, {"jobStatus": status},
                           retryable=True)
        messages = job_messages(client, request_id)
    except OracleError as e:
        return _oracle_error(api, e, ctx)

    details = [E.detail(m, sheet="UPLOAD") for m in messages[:MAX_DETAILS]]
    if status in ("ERROR", "CANCELLED", "EXPIRED"):
        return E.error(api, "IMPORT_FAILED", f"The Oracle import ended with status {status} (request ID "
                       f"{request_id}).", ctx, details)
    real = [m for m in messages if "already exist" not in m.lower()]
    if status == "WARNING" and real:
        return E.error(api, "IMPORT_REJECTED_LINES", f"Oracle imported with warnings; {len(real)} problem line(s) in "
                       f"the job log (request ID {request_id}). References are not added.", ctx,
                       [E.detail(m, sheet="UPLOAD") for m in real[:MAX_DETAILS]])
    warnings = [E.warning("ORACLE_LOG", m) for m in messages[:50]]
    return E.build(api, E.SUCCESS, "IMPORT_SUCCEEDED", f"Oracle finished the import (status {status}). Next: add "
                   "the receipt references.", ctx, E.CALL_REFERENCES,
                   {"jobStatus": status, "skippedLines": len(messages) - len(real) if messages else 0},
                   warnings=warnings)


# ================================================================================================== API 3
def references(req, settings, client):
    api, ctx = API_REFERENCES, context(req)
    wb, err = _read(req, settings, api, ctx)
    if err:
        return err
    if not settings.oracle_configured:
        return E.error(api, "CONFIG_MISSING", "The Oracle connection is not configured on the API server.", ctx)
    try:
        receipt, err = _find_receipt(client, req, api, ctx)
        if err:
            return err
        receipt_id = receipt.get("StandardReceiptId")

        # R3: every Upload transaction must exist before references point at them
        numbers = [x["number"] for x in wb.upload]
        found = client.find_transactions(numbers, req.businessUnit) if numbers else set()
        missing = [x for x in wb.upload if x["number"] not in found]
        if missing:
            return E.error(api, "UPLOAD_NOT_IN_ORACLE", f"{len(missing)} Upload transaction(s) are not in Oracle; no "
                           "reference was added. Check the import (GET /oracle/upload/{requestId}).", ctx,
                           [E.detail("Not found in Oracle", x["row"], "Upload", "Transaction Number", x["number"],
                                     x["amount"]) for x in missing[:MAX_DETAILS]])

        # R4: what is already on the receipt (a reference typed by hand counts too)
        baseline = Counter(ref_key(x.get("ReferenceNumber"), x.get("ReferenceAmount"))
                           for x in client.list_references(receipt_id))
        free = Counter(baseline)
        plan = []
        for r in wb.receipt:
            k = ref_key(r["number"], r["amount"])
            if free[k] > 0:
                free[k] -= 1
                plan.append((r, "SKIPPED_EXISTS"))
            else:
                plan.append((r, "ADD"))
        to_add = [r for r, a in plan if a == "ADD"]
        sheet_total = round(sum(r["amount"] for r in wb.receipt), 2)
        summary = {**_receipt_summary(receipt, req), "totalLines": len(wb.receipt), "totalAmount": sheet_total}
        warnings = wb.warnings + _receipt_warnings(receipt, req)

        # R5: add the missing ones
        payloads = [{"ReceiptMatchBy": settings.receipt_match_by, "ReferenceNumber": r["number"],
                     "ReferenceAmount": r["amount"]} for r in to_add]
        results = iter(client.create_references(receipt_id, payloads, baseline) if payloads else [])

        rows, rejected = [], []
        for r, a in plan:
            if a == "ADD":
                res = next(results)
                a = "ADDED" if res["ok"] else "REJECTED"
                msg, oid = res["message"], res["id"]
            else:
                msg, oid = "Already on the receipt", ""
            row = E.line(lineNo=r["row"], sheet="RECEIPT", referenceNumber=r["number"], amount=r["amount"],
                         category=r["category"], region=r["region"], billTo=r["bill_to"], action=a, message=msg,
                         oracleId=oid)
            rows.append(row)
            if a == "REJECTED":
                rejected.append(E.detail(msg or "Rejected by Oracle", r["row"], "Receipt", "Reference Value",
                                         r["number"], r["amount"]))

        # R6: read back, count and total of this file's references on the receipt
        after = Counter(ref_key(x.get("ReferenceNumber"), x.get("ReferenceAmount"))
                        for x in client.list_references(receipt_id))
        wanted = Counter(ref_key(r["number"], r["amount"]) for r in wb.receipt)
        present = {k: min(after[k], c) for k, c in wanted.items()}
        count_on = sum(present.values())
        total_on = round(sum((k[1] or 0) * c for k, c in present.items()), 2)
    except OracleError as e:
        if e.code == "ORACLE_WRITE_UNCERTAIN":
            e.message += ". Call POST /oracle/references again: it adds only what is missing."
        return _oracle_error(api, e, ctx)

    added = sum(1 for x in rows if x["action"] == "ADDED")
    skipped = sum(1 for x in rows if x["action"] == "SKIPPED_EXISTS")
    counts = f"{added} added, {skipped} already on the receipt, {len(rejected)} rejected"
    if rejected:
        return E.error(api, "REFERENCES_REJECTED", f"Receipt {req.receiptNumber}: {counts} by Oracle.", ctx,
                       rejected[:MAX_DETAILS])
    if count_on != len(wb.receipt) or abs(total_on - sheet_total) > 0.005:
        short = [E.detail(f"Expected {c}, found {present[k]} on the receipt", sheet="Receipt",
                          referenceNumber=k[0], amount=k[1]) for k, c in wanted.items() if present[k] < c]
        return E.error(api, "VERIFY_MISMATCH", f"After adding: {count_on} of {len(wb.receipt)} references "
                       f"({total_on:,.2f} of {sheet_total:,.2f}) are on receipt {req.receiptNumber}.", ctx,
                       short[:MAX_DETAILS])
    summary.update(processedLines=added, skippedLines=skipped, rejectedLines=0, countOnReceipt=count_on,
                   totalOnReceipt=total_on)
    log.info("references record=%s receipt=%s added=%s skipped=%s", req.sourceRecordId, req.receiptNumber, added,
             skipped)
    return E.build(api, E.SUCCESS, "REFERENCES_ADDED", f"Receipt {req.receiptNumber}: {counts}. All {count_on} "
                   f"references ({total_on:,.2f}) are on the receipt; AutoMatch applies them at its next run.", ctx,
                   E.DONE, summary, rows, warnings)
