"""Reads the Upload and Receipt sheets of the automation's output workbook.

Minimal validation (plan, section 6): the run stops only when Oracle could not accept the data at all
(file unreadable, sheet or key column missing, transaction number too long / repeated, amount unreadable,
mandatory AutoInvoice value missing even after defaults). Everything else is corrected (and reported as a
warning) or only reported. Other sheets are not read.
"""
import base64
import binascii
import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import openpyxl

from .envelope import detail, warning

MAX_TRX_NUMBER = 20                      # Oracle transaction number length
UPLOAD_KEYS = ("Transaction Number", "Transaction Line Amount")
RECEIPT_KEYS = ("Reference Value", "Reference Amount")
HEADER_SCAN_ROWS = 10


class InputError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, list(details or [])


@dataclass
class Workbook:
    upload: list = field(default_factory=list)         # dicts, one per Upload line (normalised)
    receipt: list = field(default_factory=list)        # dicts, one per Receipt line (normalised)
    receipt_number_sheet: str = ""
    receipt_amount_sheet: float = None
    receipt_date_sheet: date = None
    warnings: list = field(default_factory=list)


# ------------------------------------------------------------------------------------------------- value helpers
def text(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, date):
        return v.isoformat()
    return str(v).replace("\xa0", " ").strip()


def number(v):
    """Amount -> float rounded to 2, or None. Accepts '1,234.50', '$12', '(45.10)' (negative)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 2) if v == v else None
    s = str(v).replace("\xa0", "").replace(",", "").replace("$", "").replace(" ", "").strip()
    if not s:
        return None
    negative = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        x = float(s)
    except ValueError:
        return None
    return round(-x if negative else x, 2)


def to_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 20000 < v < 80000:     # Excel serial date
        return date(1899, 12, 30) + timedelta(days=int(v))
    s = text(v)
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y", "%d-%b-%Y",
                "%d-%b-%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def decode_file(content_base64):
    if not content_base64 or not str(content_base64).strip():
        raise InputError("FILE_MISSING", "The request has no file (file.contentBase64 is empty).")
    s = str(content_base64).strip()
    if s.startswith("data:") and "," in s:                    # data URL from a browser
        s = s.split(",", 1)[1]
    try:
        data = base64.b64decode(s)
    except (binascii.Error, ValueError):
        raise InputError("FILE_NOT_BASE64", "file.contentBase64 is not valid base64.") from None
    if not data.startswith(b"PK"):
        raise InputError("FILE_NOT_XLSX", "The file is not an Excel .xlsx workbook.")
    return data


# ------------------------------------------------------------------------------------------------- sheet reading
def _sheet(wb, name):
    return next((ws for ws in wb.worksheets if ws.title.strip().lower() == name.lower()), None)


def _table(ws, keys, sheet_name):
    """(header names, [(excel row number, {header: value})]) for the first row holding the key columns."""
    rows = ws.iter_rows(values_only=True)
    header, header_row, first = None, 0, None
    for i, row in enumerate(rows, 1):
        names = [text(v) for v in row]
        first = first or names
        if all(k in names for k in keys):
            header, header_row = names, i
            break
        if i >= HEADER_SCAN_ROWS:
            break
    if header is None:
        present = set(first or [])
        missing = [k for k in keys if k not in present]
        raise InputError("COLUMN_MISSING", f"The {sheet_name} sheet has no column {', '.join(missing)}.",
                         [detail(f"Column '{k}' not found", sheet=sheet_name, column=k) for k in missing])
    out = []
    for i, row in enumerate(rows, header_row + 1):
        if row is None or all(v is None or text(v) == "" for v in row):
            continue
        out.append((i, {h: v for h, v in zip(header, row) if h}))
    return header, out


class _Notes:
    """Corrections grouped per sheet and column, so 500 identical fixes give one warning."""

    def __init__(self):
        self.rows = defaultdict(list)

    def add(self, sheet, column, row, what):
        self.rows[(sheet, column, what)].append(row)

    def warnings(self):
        out = []
        for (sheet, column, what), rows in self.rows.items():
            shown = ", ".join(str(r) for r in rows[:10]) + (f" (+{len(rows) - 10} more)" if len(rows) > 10 else "")
            out.append(warning("CORRECTED", f"{sheet} '{column}': {what} on {len(rows)} row(s): {shown}"))
        return out


# ------------------------------------------------------------------------------------------------- the two sheets
def _upload_lines(rows, req, settings, receipt_date, notes, problems):
    out = []
    for r, rec in rows:
        num = text(rec.get("Transaction Number"))
        raw_amt = rec.get("Transaction Line Amount")
        amount = number(raw_amt)
        if not num and amount is None:
            continue
        if amount is None:
            problems.append(detail("Amount is empty or not a number", r, "Upload", "Transaction Line Amount", num))
            continue
        if not isinstance(raw_amt, (int, float)):
            notes.add("Upload", "Transaction Line Amount", r, "text converted to a number")
        if not num:
            problems.append(detail("Transaction Number is empty", r, "Upload", "Transaction Number", "", amount))
            continue
        debit = amount > 0

        def pick(column, fallback, why, override=""):
            value = text(rec.get(column))
            if override:
                if value != override:
                    notes.add("Upload", column, r, f"'{value}' replaced by the server setting '{override}'")
                return override
            if value:
                return value
            if fallback:
                notes.add("Upload", column, r, f"empty, set to '{fallback}' ({why})")
            return fallback

        trx_date = to_date(rec.get("Transaction Date"))
        if trx_date is None:
            trx_date = receipt_date
            if trx_date:
                notes.add("Upload", "Transaction Date", r, f"empty or unreadable, set to {trx_date:%Y-%m-%d}")
        gl_date = to_date(rec.get("Accounting Date")) or trx_date
        bill_to = text(rec.get("Bill-to Customer Account Number"))
        line = {
            "row": r,
            "number": num,
            "amount": amount,
            "business_unit": pick("Business Unit Name", req.businessUnit or settings.default_business_unit,
                                  "from the request"),
            "batch_source": pick("Transaction Batch Source Name", settings.default_batch_source, "default",
                                 settings.override_batch_source),
            "trx_type": pick("Transaction Type Name",
                             settings.default_trx_type_dr if debit else settings.default_trx_type_cr,
                             "from the amount sign",
                             settings.override_trx_type_dr if debit else settings.override_trx_type_cr),
            "terms": pick("Payment Terms", settings.default_terms_dr if debit else "", "debit line default",
                          settings.override_terms_dr if debit else ""),
            "trx_date": trx_date,
            "gl_date": gl_date,
            "bill_to": bill_to,
            "bill_to_site": pick("Bill-to Customer Site Number", bill_to, "same as the account"),
            "line_type": pick("Transaction Line Type", settings.line_type, "default"),
            "description": pick("Transaction Line Description", num, "the transaction number"),
            "currency": pick("Currency Code", req.currency or settings.currency, "from the request / default"),
            "category": text(rec.get("Category")),
            "region": text(rec.get("Region")),
            "nac_group": text(rec.get("NAC Group")),
            "source": text(rec.get("Source Invoice")),
        }
        mandatory = {"Business Unit Name": line["business_unit"], "Transaction Batch Source Name": line["batch_source"],
                     "Transaction Type Name": line["trx_type"], "Transaction Date": line["trx_date"],
                     "Bill-to Customer Account Number": line["bill_to"], "Currency Code": line["currency"]}
        for column, value in mandatory.items():
            if not value:
                problems.append(detail(f"{column} is empty and has no default", r, "Upload", column, num, amount))
        if len(num) > MAX_TRX_NUMBER:
            problems.append(detail(f"Transaction Number longer than {MAX_TRX_NUMBER} characters", r, "Upload",
                                   "Transaction Number", num, amount))
        out.append(line)
    seen = defaultdict(list)
    for ln in out:
        seen[ln["number"]].append(ln)
    for num, same in seen.items():
        if len(same) > 1:
            for ln in same:
                problems.append(detail(f"Transaction Number appears {len(same)} times on the Upload sheet",
                                       ln["row"], "Upload", "Transaction Number", num, ln["amount"]))
    return out


def _receipt_lines(rows, notes, problems):
    out = []
    for r, rec in rows:
        num = text(rec.get("Reference Value"))
        raw_amt = rec.get("Reference Amount")
        amount = number(raw_amt)
        if not num and amount is None:
            continue
        if not num:
            problems.append(detail("Reference Value is empty", r, "Receipt", "Reference Value", "", amount))
            continue
        if amount is None:
            problems.append(detail("Reference Amount is empty or not a number", r, "Receipt", "Reference Amount", num))
            continue
        if not isinstance(raw_amt, (int, float)):
            notes.add("Receipt", "Reference Amount", r, "text converted to a number")
        out.append({"row": r, "number": num, "amount": amount, "match_by": text(rec.get("Reference Type")),
                    "category": text(rec.get("Category")), "region": text(rec.get("Region")),
                    "bill_to": text(rec.get("Bill-to of Document")), "note": text(rec.get("Note"))})
    return out


def read_workbook(data, req, settings):
    """bytes of the .xlsx + the request -> Workbook, or InputError."""
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - any reason the workbook cannot be opened
        raise InputError("FILE_UNREADABLE", f"The Excel file cannot be opened: {exc}") from None
    try:
        up_ws, rc_ws = _sheet(wb, "Upload"), _sheet(wb, "Receipt")
        missing = [n for n, ws in (("Upload", up_ws), ("Receipt", rc_ws)) if ws is None]
        if missing:
            raise InputError("SHEET_MISSING", f"The workbook has no {' and no '.join(missing)} sheet.",
                             [detail(f"Sheet '{n}' not found", sheet=n) for n in missing])
        _, up_rows = _table(up_ws, UPLOAD_KEYS, "Upload")
        _, rc_rows = _table(rc_ws, RECEIPT_KEYS, "Receipt")
    finally:
        wb.close()

    out = Workbook()
    for _, rec in rc_rows:                                      # receipt header: first filled value
        out.receipt_number_sheet = out.receipt_number_sheet or text(rec.get("Receipt Number"))
        if out.receipt_amount_sheet is None:
            out.receipt_amount_sheet = number(rec.get("Receipt Amount"))
        out.receipt_date_sheet = out.receipt_date_sheet or to_date(rec.get("Receipt Date"))
    receipt_date = to_date(req.receiptDate) or out.receipt_date_sheet

    notes, problems = _Notes(), []
    out.upload = _upload_lines(up_rows, req, settings, receipt_date, notes, problems)
    out.receipt = _receipt_lines(rc_rows, notes, problems)
    if problems:
        raise InputError("DATA_NOT_USABLE",
                         f"{len(problems)} value(s) in the Upload / Receipt sheets cannot be sent to Oracle.",
                         problems)
    out.warnings = notes.warnings() + _info_warnings(out, req)
    return out


def _info_warnings(wb, req):
    """Differences worth showing; they never stop the run."""
    out = []
    refs = round(sum(x["amount"] for x in wb.receipt), 2)
    req_amt = number(req.receiptAmount)
    if req_amt is not None and wb.receipt_amount_sheet is not None and abs(req_amt - wb.receipt_amount_sheet) > 0.005:
        out.append(warning("AMOUNT_DIFFERS", f"Receipt amount in the request {req_amt:,.2f} differs from the "
                                             f"Receipt sheet {wb.receipt_amount_sheet:,.2f}"))
    target = req_amt if req_amt is not None else wb.receipt_amount_sheet
    if target is not None and abs(refs - target) > 0.005:
        out.append(warning("REFERENCES_DIFFER", f"Receipt sheet references total {refs:,.2f}; receipt amount "
                                                f"{target:,.2f} (the difference may be write-offs)"))
    groups = defaultdict(float)
    for ln in wb.upload:
        if ln["nac_group"]:
            groups[ln["nac_group"]] += ln["amount"]
    for g, total in groups.items():
        if abs(total) > 0.005:
            out.append(warning("NAC_GROUP_NOT_ZERO", f"Upload NAC group {g} sums to {total:,.2f}, not 0"))
    return out
