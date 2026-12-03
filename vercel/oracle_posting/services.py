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
from .oracle_client import FAILED, OracleError, is_terminal, ref_key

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
    # empty positions are sent as #NULL, so the setting needs no '#': Vercel's .env import cuts a value at '#'
    # (03-Dec-2026: '...,#NULL,...' arrived as 3 values and Import AutoInvoice 14012270 failed and retried)
    return ",".join(p.strip() or "#NULL" for p in template.format_map(values).split(","))


AUTOINVOICE_ARGUMENTS = 24      # Import AutoInvoice takes 24 values (run 14012179 on the internal instance)


def parameter_problem(settings, params):
    """Text of the problem, or '' when the parameter list fits the job."""
    if settings.job_name.rstrip().endswith("AutoInvoiceImportEss"):
        n = len(params.split(","))
        if n != AUTOINVOICE_ARGUMENTS:
            return (f"AUTOINVOICE_PARAMETER_LIST has {n} values; Import AutoInvoice needs {AUTOINVOICE_ARGUMENTS} "
                    "(leave positions empty instead of writing #NULL: a '#' cuts the value in some settings screens).")
    return ""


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
        problem = parameter_problem(settings, params)
        if problem:
            return E.error(api, "IMPORT_NOT_CONFIGURED", problem, ctx)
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
_NOISE = re.compile(r"(?i)^(errortype is: null|errors allowed:|help: https?://"
                    # Import AutoInvoice log lines that contain 'error' / 'ORA-' but are normal (seen on request 14012309):
                    r"|the process has encountered a sql error\. \(errno=20301\)"   # 'ESS request id ... not found'
                    r"|ora-06512: at \"fusion_ora_ess\."
                    r"|raapem:\s+no errors recorded"
                    r"|\w+_rule\s*=|.*retrieve_tax_validation_errors"      # setup dump / tax step names
                    r"|the procedure arp_rounding\.correct_salesrep_round_amount failed)")
_PICKED = re.compile(r"(?i)(\d+)\s+row\(s\) updated org_id in ra_interface_lines_all")


def autoinvoice_lines_picked(client, request_id):
    """How many interface lines Import AutoInvoice picked up (from its log), or None when the log does not say.
    More than were uploaded = lines of earlier failed loads are still in the interface table."""
    try:
        data = client.job_files(request_id, "log")
    except OracleError:
        return None
    if not data:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            text = "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist() if not n.endswith("/"))
    except zipfile.BadZipFile:
        text = data.decode("utf-8", "replace")
    hits = _PICKED.findall(text)
    return sum(int(h) for h in hits) if hits else None


def job_messages(client, request_id):
    """Problem lines of the job's log / output text files (best effort; the wording depends on Oracle). PDF / binary
    outputs (e.g. an execution report) are skipped."""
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
                texts = [z.read(n).decode("utf-8", "replace") for n in z.namelist()
                         if not n.endswith("/") and not n.lower().endswith((".pdf", ".xlsx", ".zip", ".rtf"))]
        except zipfile.BadZipFile:
            texts = [] if data[:4] == b"%PDF" else [data.decode("utf-8", "replace")]
        for t in texts:
            for raw in t.splitlines():
                s = raw.strip()
                if s and _PROBLEM.search(s) and not _ZERO.search(s) and not _NOISE.search(s) and s not in out:
                    out.append(s[:300])
    return out


def upload_status(request_id, req_ctx, settings, client):
    """Follows the two Oracle jobs of one importBulkData call (reads only):
    1. 'Load Interface File for Import' = requestId (puts the file into the interface table);
    2. 'Import AutoInvoice', which Oracle submits as a SEPARATE request after the load (it creates the transactions).
    SUCCESS / CALL_REFERENCES only when the import job has finished (tested 03-Dec-2026: load 14012266 SUCCEEDED
    while import 14012270 was still WAIT, so the transactions did not exist yet)."""
    api = API_STATUS
    ctx = {**req_ctx, "requestId": request_id}
    if not re.fullmatch(r"\d{1,20}", str(request_id or "")):
        return E.error(api, "REQUEST_INVALID", "requestId must be the numeric Oracle request ID returned by "
                       "POST /oracle/upload.", ctx)
    if not settings.oracle_configured:
        return E.error(api, "CONFIG_MISSING", "The Oracle connection is not configured on the API server.", ctx)

    def waiting(step, text, status):
        return E.build(api, E.IN_PROGRESS, step, text + " Ask again in 30-60 seconds.", ctx, E.RETRY_LATER,
                       {"jobStatus": status}, retryable=True)

    try:
        load = client.job_status(request_id)
        if not load:
            return E.error(api, "JOB_NOT_FOUND", f"Oracle has no job with request ID {request_id} (yet).", ctx,
                           retryable=True)
        if not is_terminal(load):
            return waiting("LOAD_RUNNING", f"Oracle is loading the file (Load Interface File for Import, status {load}).",
                           f"LOAD:{load}")
        load_msgs = job_messages(client, request_id)
        if load in FAILED:
            return E.error(api, "IMPORT_FAILED", f"Loading the file into Oracle ended with status {load} (request ID "
                           f"{request_id}); nothing was imported.", ctx,
                           [E.detail(m, sheet="UPLOAD") for m in load_msgs[:MAX_DETAILS]])
        rejected = [m for m in load_msgs if "already exist" not in m.lower()]
        if load == "WARNING" and rejected:
            return E.error(api, "IMPORT_REJECTED_LINES", f"Oracle rejected rows while loading the file (request ID "
                           f"{request_id}). References are not added.", ctx,
                           [E.detail(m, sheet="UPLOAD") for m in rejected[:MAX_DETAILS]])

        job = client.find_import_job(request_id)
        if job is None:
            return waiting("IMPORT_NOT_STARTED", f"The file is loaded (request ID {request_id}); waiting for Oracle to "
                           "start Import AutoInvoice.", f"LOAD:{load} IMPORT:NOT_STARTED")
        imp_id, imp = job["requestId"], client.job_status(job["requestId"]) or job["state"]
        if not is_terminal(imp) and job.get("retried"):
            why = f" Oracle's message: {job['error']}" if job.get("error") else ""
            return E.build(api, E.IN_PROGRESS, "IMPORT_RETRYING", f"Import AutoInvoice (request ID {imp_id}) ran into an "
                           f"error and Oracle is retrying it (attempt {job.get('attempt') or job['retried'] + 1})."
                           f"{why} Check its log in Scheduled Processes; ask again in 30-60 seconds.", ctx,
                           E.RETRY_LATER, {"jobStatus": f"LOAD:{load} IMPORT:{imp} RETRIED:{job['retried']}"},
                           warnings=[E.warning("IMPORT_RETRYING", f"Import AutoInvoice {imp_id} failed "
                                               f"{job['retried']} time(s) and is being retried by Oracle.{why}")],
                           retryable=True)
        if not is_terminal(imp):
            return waiting("IMPORT_RUNNING", f"Import AutoInvoice (request ID {imp_id}) is {imp} in Oracle.",
                           f"LOAD:{load} IMPORT:{imp}")
        imp_msgs = job_messages(client, imp_id)
        # the execution report tells how many lines were created / rejected (the job itself ends SUCCEEDED even
        # when every line is rejected: import 14012309, 03-Dec-2026)
        report = None if imp in FAILED else client.autoinvoice_report(imp_id)
        if report is None and imp not in FAILED:
            return waiting("IMPORT_REPORT_PENDING", f"Import AutoInvoice (request ID {imp_id}) finished with status "
                           f"{imp}; waiting for its execution report.", f"LOAD:{load} IMPORT:{imp} REPORT:PENDING")
        picked = autoinvoice_lines_picked(client, imp_id)
    except OracleError as e:
        return _oracle_error(api, e, ctx)

    status = f"LOAD:{load} IMPORT:{imp}"
    if imp in FAILED:
        return E.error(api, "IMPORT_FAILED", f"Import AutoInvoice (request ID {imp_id}) ended with status {imp}.", ctx,
                       [E.detail(m, sheet="UPLOAD") for m in imp_msgs[:MAX_DETAILS]])
    real = [m for m in imp_msgs if "already exist" not in m.lower()]
    if imp == "WARNING" and real:
        return E.error(api, "IMPORT_REJECTED_LINES", f"Import AutoInvoice (request ID {imp_id}) finished with "
                       f"warnings; {len(real)} problem line(s) in its log. References are not added.", ctx,
                       [E.detail(m, sheet="UPLOAD") for m in real[:MAX_DETAILS]])
    warnings = [E.warning("ORACLE_LOG", m) for m in (load_msgs + imp_msgs)[:50]]
    if picked is not None:
        warnings.append(E.warning("AUTOINVOICE_LINES", f"Import AutoInvoice {imp_id} picked up {picked} interface line(s). "
                                  "If that is more than you uploaded, rejected lines of earlier loads are still in "
                                  "Oracle's interface table; rejected lines are listed in the job's AutoInvoice "
                                  "Execution Report (Scheduled Processes). Success of the job does not mean every "
                                  "line became a transaction: API 3 checks that."))
    summary = {"jobStatus": status, "skippedLines": len(imp_msgs) - len(real)}
    if report:
        summary.update(totalLines=report["selected"], processedLines=report["processed"],
                       rejectedLines=report["failed"])
        rejected = [E.detail("; ".join(x["errors"]), sheet="UPLOAD", referenceNumber=x["number"], amount=x["amount"])
                    for x in report["lines"]]
        if report["failed"] and not report["processed"]:
            return E.error(api, "IMPORT_REJECTED_LINES", f"Import AutoInvoice (request ID {imp_id}) created nothing: "
                           f"all {report['failed']} line(s) it selected were rejected (execution report "
                           f"{report['requestId']}). Lines of earlier loads still waiting in the interface are "
                           "included; this file's lines are under their transaction numbers.", ctx,
                           rejected[:MAX_DETAILS])
        warnings = [E.warning("LINE_REJECTED", f"{d['referenceNumber']} ({d['amount']}): {d['message']}")
                    for d in rejected[:50]] + warnings
    return E.build(api, E.SUCCESS, "IMPORT_SUCCEEDED", f"Import AutoInvoice (request ID {imp_id}) finished with status "
                   f"{imp}" + (f": {report['processed']} line(s) created, {report['failed']} rejected"
                               if report else "") + ". Next: add the receipt references (API 3 checks that every "
                   "transaction exists).", ctx, E.CALL_REFERENCES, summary, warnings=warnings)


def confirmed_by_import(client, load_request_id, numbers):
    """Numbers that the AutoInvoice import of this upload created but Oracle's REST services cannot show: debit memos
    are returned neither by receivablesInvoices nor by receivablesCreditMemos (tested 03-Dec-2026: DED- / NAC- debit
    memos of import 14012602 and the team's own CACBC DM transactions). Confirmed = the import finished, its execution
    report processed lines, and the number is not among the rejected ones."""
    job = client.find_import_job(load_request_id)
    if not job or job.get("state") not in ("SUCCEEDED", "WARNING"):
        return set()
    report = client.autoinvoice_report(job["requestId"])
    if not report or not report.get("processed"):
        return set()
    rejected = {x["number"] for x in report.get("lines", [])}
    return {n for n in numbers if n not in rejected}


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
        seen = client.lookup_transactions(numbers, req.businessUnit) if numbers else {}
        bu = (req.businessUnit or "").strip().lower()
        found = {n for n, names in seen.items() if not bu or any(b.lower() == bu for b in names)}
        missing = [x for x in wb.upload if x["number"] not in found]
        confirmed = set()
        if missing and str(req.requestId or "").strip().isdigit():
            # debit memos cannot be found through Oracle's REST services: the import report of this upload (the
            # requestId API 1 returned) confirms that they were created
            confirmed = confirmed_by_import(client, req.requestId.strip(), [x["number"] for x in missing])
            missing = [x for x in missing if x["number"] not in confirmed]
        if missing:
            def why(x):
                other = sorted(b for b in seen.get(x["number"], ()) if b)
                if x["number"] in seen:
                    return (f"Exists in Oracle under business unit {', '.join(other) or '(not returned)'}, not under "
                            f"'{req.businessUnit}'")
                return "Not found in Oracle (searched invoices / debit memos and credit memos)"
            wrong_bu = sum(1 for x in missing if x["number"] in seen)
            hint = (f" {wrong_bu} of them exist under another business unit name: check businessUnit in the request."
                    if wrong_bu else
                    " If the import job finished, Oracle probably rejected the lines: open the AutoInvoice Execution "
                    "Report of the Import AutoInvoice job (Scheduled Processes), e.g. closed GL period for the "
                    "Accounting Date, or older rejected lines in the interface table.")
            if not str(req.requestId or "").strip():
                hint += (" Debit memos (e.g. NAC / deduction lines) are not returned by Oracle's REST services: send "
                         "the requestId that API 1 returned, so the import's execution report can confirm them.")
            return E.error(api, "UPLOAD_NOT_IN_ORACLE", f"{len(missing)} Upload transaction(s) are not in Oracle; no "
                           "reference was added. Check the import (GET /oracle/upload/{requestId})." + hint, ctx,
                           [E.detail(why(x), x["row"], "Upload", "Transaction Number", x["number"], x["amount"])
                            for x in missing[:MAX_DETAILS]])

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
        if confirmed:
            warnings.append(E.warning("CONFIRMED_BY_IMPORT_REPORT", f"{len(confirmed)} transaction(s) not returned by "
                                      "Oracle's REST services (debit memos) are confirmed as created by the AutoInvoice "
                                      f"execution report of request {req.requestId}: {', '.join(sorted(confirmed))}"))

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