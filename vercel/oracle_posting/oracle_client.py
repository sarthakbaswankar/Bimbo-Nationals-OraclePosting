"""Calls to Oracle Fusion used by the three APIs.

Writes (only two): importBulkData (API 1) and creating remittance references (API 3).
Reads: job status / logs, receipt, transactions, existing references.

Safety rules:
* A write is never repeated after a timeout or a 5xx (Oracle may have done it already); only HTTP 429 / 503
  (Oracle refused it before doing anything) are retried. Reads are retried on any transient error.
* Tested on the internal instance (03-Dec-2026): standardReceipts answers HTTP 500 when `fields` is used, so
  receipts are read without it.
"""
import base64
import gzip
import io
import json
import xml.etree.ElementTree as ET
import zipfile
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

BATCH_CONTENT_TYPE = "application/vnd.oracle.adf.batch+json"
PAGE = 500
TERMINAL = {"SUCCEEDED", "WARNING", "ERROR", "CANCELLED", "EXPIRED", "FINISHED", "COMPLETED", "ERROR_MANUAL_RECOVERY"}
FAILED = {"ERROR", "CANCELLED", "EXPIRED", "ERROR_MANUAL_RECOVERY"}


class OracleError(Exception):
    def __init__(self, code, message, retryable=False, http_status=None, detail=""):
        super().__init__(message)
        self.code, self.message, self.retryable, self.http_status, self.detail = (
            code, message, retryable, http_status, detail)


def _text(raw):
    """Body bytes -> text. Oracle sends some answers (its error messages, tested 03-Dec-2026) gzip-compressed."""
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw.decode("utf-8", "replace")


def _lit(value):
    return "'" + str(value).replace("'", "''") + "'"


def oracle_message(body):
    """The readable part of an Oracle error body (JSON detail / title, or the text without tags)."""
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            for key in ("detail", "title", "o:errorDetails", "message"):
                v = data.get(key)
                if isinstance(v, list) and v:
                    v = v[0].get("detail") if isinstance(v[0], dict) else v[0]
                if v:
                    return str(v)[:400]
    except ValueError:
        pass
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body or "")).strip()[:400]


class OracleClient:
    def __init__(self, settings):
        self.s = settings
        token = base64.b64encode(f"{settings.username}:{settings.password}".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}", "Accept": "application/json"}
        self._ctx = None if settings.verify_ssl else ssl._create_unverified_context()  # noqa: S323 (opt-in)
        self.calls = 0

    # ------------------------------------------------------------------------------------------------ transport
    @property
    def root(self):
        return f"{self.s.base_url}/fscmRestApi/resources/{self.s.api_version}"

    def _send(self, method, url, payload=None, content_type="application/json"):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = dict(self._headers)
        if data is not None:
            headers["Content-Type"] = content_type
        write = method != "GET"
        for attempt in range(self.s.retries + 1):
            self.calls += 1
            last = attempt >= self.s.retries
            try:
                req = urllib.request.Request(url, data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=self.s.timeout, context=self._ctx) as r:
                    body = _text(r.read())
                    return json.loads(body) if body.strip() else {}
            except urllib.error.HTTPError as e:
                body = _text(e.read())
                if e.code in (401, 403):
                    raise OracleError("ORACLE_AUTH_FAILED", f"Oracle refused the integration user (HTTP {e.code}).",
                                      False, e.code, oracle_message(body)) from None
                transient = e.code in (429, 503) or (not write and e.code in (500, 502, 504))
                if transient and not last:
                    time.sleep(2 ** attempt)
                    continue
                raise OracleError("ORACLE_HTTP_ERROR", f"Oracle answered HTTP {e.code}: {oracle_message(body)}",
                                  e.code in (429, 500, 502, 503, 504), e.code, body[:2000]) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, socket.timeout) as e:
                if not write and not last:
                    time.sleep(2 ** attempt)
                    continue
                what = "did not answer in time" if isinstance(e, (TimeoutError, socket.timeout)) else "is unreachable"
                raise OracleError("ORACLE_UNREACHABLE" if not write else "ORACLE_WRITE_UNCERTAIN",
                                  f"Oracle {what} ({getattr(e, 'reason', e)})"
                                  + ("" if not write else "; the request may or may not have been processed"),
                                  True) from None
        raise OracleError("ORACLE_UNREACHABLE", "Oracle did not answer.", True)

    def _get(self, path, params):
        url = f"{self.root}/{path}?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        return self._send("GET", url)

    def _items(self, path, params):
        """All pages of a collection."""
        items, offset = [], 0
        while True:
            page = self._get(path, {**params, "limit": str(PAGE), "offset": str(offset), "onlyData": "true"})
            items += page.get("items", [])
            if not page.get("hasMore"):
                return items
            offset += PAGE

    # ------------------------------------------------------------------------------------------- importBulkData
    def import_bulk_data(self, zip_bytes, file_name, parameter_list):
        payload = {
            "OperationName": "importBulkData",
            "DocumentContent": base64.b64encode(zip_bytes).decode("ascii"),
            "ContentType": "zip",
            "FileName": file_name,
            "DocumentAccount": self.s.document_account,
            "JobName": self.s.job_name,
            "ParameterList": parameter_list,
            "CallbackURL": "#NULL",
            "NotificationCode": "10",
            "JobOptions": self.s.job_options,
        }
        answer = self._send("POST", f"{self.root}/erpintegrations", payload)
        request_id = str(answer.get("ReqstId") or "").strip()
        if not request_id or request_id in ("-1", "0"):
            raise OracleError("IMPORT_NOT_SUBMITTED", "Oracle accepted the call but returned no request ID.",
                              False, detail=json.dumps({k: v for k, v in answer.items() if k != "DocumentContent"}))
        return request_id

    def job_status(self, request_id):
        items = self._get("erpintegrations", {"finder": f"ESSJobStatusRF;requestId={request_id}",
                                              "onlyData": "true"}).get("items", [])
        return str(items[0].get("RequestStatus") or "").upper() if items else ""

    def job_files(self, request_id, file_type="log"):
        """ZIP (bytes) with the log / output files of the job; b"" when Oracle has none."""
        items = self._get("erpintegrations", {"finder": f"ESSJobExecutionDetailsRF;requestId={request_id},"
                                                        f"fileType={file_type}", "onlyData": "true"}).get("items", [])
        content = items[0].get("DocumentContent") if items else None
        return base64.b64decode(content) if content else b""

    _ESS_FIELDS = "jobDefinitionId,jobDisplayName,state,submitter,executionAttempt,retriedCount,errorWarningMessage"

    def submitter_of(self, request_id):
        """User who submitted a scheduler request ('' when Oracle does not say)."""
        try:
            item = self._send("GET", f"{self.s.base_url}/ess/rest/scheduler/v1/requests/{int(request_id)}"
                                     "?fields=submitter")
        except OracleError:
            return ""
        return str(item.get("submitter") or "")

    def find_job_after(self, start_id, matches, scan=40, submitter=None):
        """First scheduler request after `start_id`, submitted by `submitter` (default: the user who submitted
        `start_id`, else our integration user), for which matches(item) is true, or None. The follow-up jobs of a
        load run under the load's user, which is not always the user calling now (03-Dec-2026: load 14012661 by
        priyanshi.aggarwal2, checked as abhishek.sahu2). Looks in the newest 200 requests first; when they no longer
        reach back that far (a busy instance, or asked much later), reads the next `scan` request IDs one by one."""
        start = int(start_id)
        me = (submitter or self.submitter_of(start) or self.s.username).lower()
        ess = f"{self.s.base_url}/ess/rest/scheduler/v1/requests"
        mine = lambda i: str(i.get("submitter", "")).lower() == me and matches(i)  # noqa: E731
        items = self._send("GET", ess + "?" + urllib.parse.urlencode(
            {"fields": self._ESS_FIELDS, "limit": "200", "orderBy": "requestId:desc"})).get("items", [])
        hits = [i for i in items if start < int(i.get("requestId", 0)) and mine(i)]
        oldest = min((int(i.get("requestId", 0)) for i in items), default=start + 1)
        if oldest <= start + 1:                       # the list covers everything after start
            return min(hits, key=lambda i: int(i["requestId"])) if hits else None
        # the list starts later than start: an earlier match may be outside it (03-Dec-2026: load 14012306 ->
        # import 14012309 was outside the list, a later run 14012405 inside it), so read the IDs after start first
        for rid in range(start + 1, min(start + 1 + scan, oldest)):
            try:
                item = self._send("GET", f"{ess}/{rid}?fields={self._ESS_FIELDS}")
            except OracleError:
                continue
            item.setdefault("requestId", rid)
            if mine(item):
                return item
        return min(hits, key=lambda i: int(i["requestId"])) if hits else None

    def find_import_job(self, load_request_id):
        """The Import AutoInvoice request that importBulkData started after the load `load_request_id`, as
        {'requestId', 'state', 'attempt', 'retried', 'error'}, or None while Oracle has not submitted it yet.
        Oracle does not link the two (tested 03-Dec-2026: load 14012266 -> import 14012270 has parentRequest 0 and
        getESSExecutionDetails lists only the load's own children), so it is the first request of the import job,
        submitted by our integration user, after the load."""
        job = (self.s.job_name.split(",")[-1] or "AutoInvoiceImportEss").strip()
        first = self.find_job_after(load_request_id,
                                    lambda i: str(i.get("jobDefinitionId", "")).rstrip("/").endswith(job))
        if first is None:
            return None
        # retriedCount > 0: the job ran, ended in an error and Oracle runs it again ('Retrying' in Scheduled
        # Processes; seen on import 14012270, 03-Dec-2026)
        return {"requestId": str(first["requestId"]), "state": str(first.get("state") or "").upper(),
                "attempt": int(first.get("executionAttempt") or 0), "retried": int(first.get("retriedCount") or 0),
                "error": str(first.get("errorWarningMessage") or "")}

    def autoinvoice_report(self, import_request_id):
        """Counts and rejected lines of the 'Import AutoInvoice: Execution Report' that follows the import, or
        None while the report is not there / not finished. Import AutoInvoice itself ends SUCCEEDED even when it
        rejects every line (03-Dec-2026, import 14012309: 36 selected, 0 processed, 36 failed); the report says so.
        -> {'requestId', 'selected', 'processed', 'failed', 'lines': [{'number', 'amount', 'errors': [..]}]}"""
        rep = self.find_job_after(import_request_id,
                                  lambda i: "execution report" in str(i.get("jobDisplayName", "")).lower()
                                  or "ExecutionReport" in str(i.get("jobDefinitionId", "")))
        if rep is None or str(rep.get("state", "")).upper() not in TERMINAL:
            return None
        data = self.job_files(str(rep["requestId"]), "out")
        xml_text = b""
        if data:
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    xml_text = next((z.read(n) for n in z.namelist() if n.lower().endswith(".xml")), b"")
            except zipfile.BadZipFile:
                xml_text = data
        return parse_autoinvoice_report(xml_text, str(rep["requestId"]))

    # ------------------------------------------------------------------------------------------------ look-ups
    def find_receipt(self, receipt_number, business_unit=""):
        items = self._items("standardReceipts", {"q": f"ReceiptNumber={_lit(receipt_number)}"})
        if business_unit:
            items = [x for x in items if str(x.get("BusinessUnit") or "").strip().lower() == business_unit.lower()]
        if len(items) > 1:
            raise OracleError("RECEIPT_NOT_UNIQUE", f"{len(items)} receipts have the number {receipt_number}"
                              + (f" in {business_unit}" if business_unit else "") + "; send the business unit.")
        return items[0] if items else None

    def business_unit_id(self, name):
        """Business unit name -> its ID (AutoInvoice's ORG_ID must be the number; tested 03-Dec-2026, ORA-01722 with
        the name). '' when Oracle does not know the name."""
        items = self._get("finBusinessUnitsLOV", {"q": f"BusinessUnitName={_lit(name)}", "onlyData": "true",
                                                  "limit": "5"}).get("items", [])
        exact = [x for x in items if str(x.get("BusinessUnitName", "")).strip().lower() == str(name).strip().lower()]
        return str(exact[0]["BusinessUnitId"]) if exact else ""

    def lookup_transactions(self, numbers, business_unit=""):
        """{number: set of business unit names} for the `numbers` that exist in Oracle as invoices / debit memos or
        credit memos, in ANY business unit (business_unit is accepted for the caller's convenience; the caller
        compares the names). Used by API 3 to tell 'not in Oracle' from 'under another business unit'.
        (Rebuilt 03-Dec-2026 after the user's version in the vercel copy was overwritten; same contract.)"""
        wanted = list(dict.fromkeys(str(n) for n in numbers if str(n).strip()))
        seen = {}

        def one(resource, number):
            # one number per request: the internal instance applies only the FIRST condition of an 'A OR B OR C'
            # q filter (03-Dec-2026: 5 existing invoices, 1 returned), so batched OR searches miss transactions
            q = f"TransactionNumber = {_lit(number)}"
            try:
                items = self._items(resource, {"q": q, "fields": "TransactionNumber,BusinessUnit"})
            except OracleError as e:
                if e.http_status != 500:
                    raise
                items = self._items(resource, {"q": q})              # some instances refuse `fields`
            return [it for it in items if str(it.get("TransactionNumber")) == number]

        with ThreadPoolExecutor(max_workers=5) as pool:
            for resource in ("receivablesInvoices", "receivablesCreditMemos"):
                todo = [n for n in wanted if n not in seen]
                for items in pool.map(lambda n, r=resource: one(r, n), todo):
                    for it in items:
                        seen.setdefault(str(it.get("TransactionNumber")), set()).add(
                            str(it.get("BusinessUnit") or "").strip())
        return seen

    def find_transactions(self, numbers, business_unit=""):
        """Subset of `numbers` that exist in Oracle as invoices / debit memos or as credit memos (in that business
        unit when one is given)."""
        bu = (business_unit or "").strip().lower()
        return {n for n, bus in self.lookup_transactions(numbers).items()
                if not bu or any(b.lower() == bu for b in bus)}

    def list_references(self, receipt_id):
        return self._items(f"standardReceipts/{receipt_id}/child/remittanceReferences", {})

    # ------------------------------------------------------------------------------------- adding references
    def create_references(self, receipt_id, refs, baseline=None):
        """refs: [{ReceiptMatchBy, ReferenceNumber, ReferenceAmount}] -> [{ok, id, message}] in the same order.
        baseline: Counter of ref_key() of the references that were on the receipt before this call.
        Batch mode sends one Oracle batch request per group. If Oracle refuses a group (e.g. one bad line makes
        the whole batch fail), the receipt is read again: lines Oracle saved anyway are not sent twice, the
        others are sent one at a time, so only the bad line fails."""
        results = [None] * len(refs)
        size = self.s.ref_batch_size if self.s.ref_batch_size > 0 else max(1, len(refs))
        path = f"standardReceipts/{receipt_id}/child/remittanceReferences"
        batch_ok = self.s.ref_mode == "batch"
        baseline = Counter(baseline or {})
        for start in range(0, len(refs), size):
            idx = list(range(start, min(start + size, len(refs))))
            if batch_ok and len(idx) > 1:
                parts = [{"id": f"p{i}", "path": f"/{path}", "operation": "create", "payload": refs[i]} for i in idx]
                failed = False
                try:
                    answer = self._send("POST", f"{self.root}/", {"parts": parts}, BATCH_CONTENT_TYPE)
                    by_id = {p.get("id"): p for p in answer.get("parts", [])}
                    for i in idx:
                        payload = (by_id.get(f"p{i}") or {}).get("payload") or {}
                        rid = payload.get("RemittanceReferenceId")
                        results[i] = ({"ok": True, "id": str(rid), "message": ""} if rid is not None else None)
                    if all(results[i] is not None for i in idx):
                        continue
                    failed = True
                except OracleError as e:
                    if e.code in ("ORACLE_AUTH_FAILED", "ORACLE_WRITE_UNCERTAIN") or e.http_status in (429, 503):
                        raise
                    if e.http_status in (404, 405, 415):              # batch requests not available here
                        batch_ok = False
                    failed = True
                idx = [i for i in idx if results[i] is None]
                if failed and idx:
                    # what is on the receipt now beyond what was there before + what this call already confirmed
                    confirmed = Counter(ref_key(refs[i]["ReferenceNumber"], refs[i]["ReferenceAmount"])
                                        for i, r in enumerate(results) if r and r["ok"])
                    now = Counter(ref_key(x.get("ReferenceNumber"), x.get("ReferenceAmount"))
                                  for x in self.list_references(receipt_id))
                    surplus = now - baseline - confirmed
                    rest = []
                    for i in idx:
                        k = ref_key(refs[i]["ReferenceNumber"], refs[i]["ReferenceAmount"])
                        if surplus[k] > 0:
                            surplus[k] -= 1
                            results[i] = {"ok": True, "id": "", "message": "saved by Oracle before the batch failed"}
                        else:
                            rest.append(i)
                    idx = rest
            for i in idx:
                try:
                    created = self._send("POST", f"{self.root}/{path}", refs[i])
                    results[i] = {"ok": True, "id": str(created.get("RemittanceReferenceId") or ""), "message": ""}
                except OracleError as e:
                    if e.code in ("ORACLE_AUTH_FAILED", "ORACLE_WRITE_UNCERTAIN") or e.http_status in (429, 503):
                        raise
                    results[i] = {"ok": False, "id": "", "message": e.message}
        return results


def is_terminal(status):
    return str(status or "").upper() in TERMINAL


def parse_autoinvoice_report(xml_bytes, request_id=""):
    """AutoInvoice Execution Report (BI Publisher XML) -> counts + rejected lines. Tags as seen on the internal
    instance (report 14012312): P_RAIL_COUNT_SEL / _PROC / _FAILED, and per interface line INTERFACE_LINE_ID,
    DESCRIPTION (= our transaction number), AMOUNT, ERROR_TEXT."""
    out = {"requestId": request_id, "selected": 0, "processed": 0, "failed": 0, "lines": []}
    if not xml_bytes:
        return out
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return out
    tag = lambda e: e.tag.split("}")[-1]  # noqa: E731
    for e in root.iter():
        t = (e.text or "").strip()
        for key, name in (("selected", "P_RAIL_COUNT_SEL"), ("processed", "P_RAIL_COUNT_PROC"),
                          ("failed", "P_RAIL_COUNT_FAILED")):
            if tag(e) == name and t.lstrip("-").isdigit():
                out[key] = int(t)
    seen = set()
    for e in root.iter():
        kids = {tag(k): (k.text or "").strip() for k in e}
        if "INTERFACE_LINE_ID" not in kids or kids["INTERFACE_LINE_ID"] in seen:
            continue
        errors = list(dict.fromkeys((x.text or "").strip() for x in e.iter() if tag(x) == "ERROR_TEXT"
                                    and (x.text or "").strip()))
        if errors:
            seen.add(kids["INTERFACE_LINE_ID"])
            try:
                amount = round(float(kids.get("AMOUNT", "")), 2)
            except ValueError:
                amount = None
            out["lines"].append({"number": kids.get("DESCRIPTION", ""), "amount": amount, "errors": errors})
    return out


def ref_key(number, amount):
    """Key of a remittance reference: number (an all-digit number without its leading zeros, so 025533536318 and
    25533536318 are the same invoice; text upper case) + amount to the cent."""
    n = str(number or "").strip().upper()
    if n.isdigit():
        n = n.lstrip("0") or "0"
    try:
        a = round(float(amount), 2)
    except (TypeError, ValueError):
        a = None
    return n, a
