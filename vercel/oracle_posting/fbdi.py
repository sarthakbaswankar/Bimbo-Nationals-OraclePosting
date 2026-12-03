"""Upload lines -> AutoInvoice FBDI file (RaInterfaceLinesAll.csv) -> ZIP for importBulkData.

Layout: the 371 fields Oracle's AutoInvoice loader reads on the internal instance, in order, by Oracle column name
(data/ra_interface_lines_all_layout.json, taken from the loader log of 03-Dec-2026). The fields are filled the way
the team's working file does it (AutoInvoiceImportTemplate_APR.zip, 200,000+ rows loaded on that instance):
    ORG_ID empty and the business unit by name in BU_NAME (Oracle derives ORG_ID from it; with BU_NAME empty the
    load fails with ORA-01400), dates YYYY-MM-DD, CONVERSION_DATE = transaction date, UNIT_SELLING_PRICE = amount,
    line context LEGACY_IMPORT, and 'END' in the last field.
History: the old UAT template (332 columns, 'Business Unit Identifier' first) put every field one place off
(requests 14012212 / 14012227 rejected: ORA-01400, then ORA-01722 on ORG_ID).
"""
import csv
import io
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path

LAYOUT_FILE = Path(__file__).resolve().parent / "data" / "ra_interface_lines_all_layout.json"
COLUMNS = json.loads(LAYOUT_FILE.read_text(encoding="utf-8"))["columns"]
_INDEX = {c: i for i, c in enumerate(COLUMNS)}
END_MARKER = "END"                                    # last field of every row, as in the team's file

USED = ("BATCH_SOURCE_NAME", "CUST_TRX_TYPE_NAME", "TERM_NAME", "TRX_DATE", "GL_DATE", "TRX_NUMBER",
        "BILL_CUSTOMER_ACCOUNT_NUMBER", "BILL_CUSTOMER_SITE_NUMBER", "LINE_TYPE", "DESCRIPTION", "CURRENCY_CODE",
        "CONVERSION_TYPE", "CONVERSION_DATE", "CONVERSION_RATE", "AMOUNT", "QUANTITY", "UNIT_SELLING_PRICE",
        "INTERFACE_LINE_CONTEXT", "INTERFACE_LINE_ATTRIBUTE1", "TAXABLE_FLAG", "BU_NAME")
_missing = [c for c in USED if c not in _INDEX]
if _missing:                                       # a layout of another release: fail loudly, never shift columns
    raise RuntimeError(f"AutoInvoice layout columns not found: {_missing}")


def _day(d):
    return d.strftime("%Y-%m-%d") if d else ""


def _money(x):
    return f"{x:.2f}"


def csv_row(line, settings):
    row = [""] * len(COLUMNS)
    try:
        quantity = float(settings.quantity or 1) or 1.0
    except ValueError:
        quantity = 1.0
    values = {
        "BATCH_SOURCE_NAME": line["batch_source"],
        "CUST_TRX_TYPE_NAME": line["trx_type"],
        "TERM_NAME": line["terms"],
        "TRX_DATE": _day(line["trx_date"]),
        "GL_DATE": _day(line["gl_date"]),
        "TRX_NUMBER": line["number"],
        "BILL_CUSTOMER_ACCOUNT_NUMBER": line["bill_to"],
        "BILL_CUSTOMER_SITE_NUMBER": line["bill_to_site"],
        "LINE_TYPE": line["line_type"],
        "DESCRIPTION": line["description"],
        "CURRENCY_CODE": line["currency"],
        "CONVERSION_TYPE": settings.conversion_type,
        "CONVERSION_DATE": _day(line["trx_date"]),
        "CONVERSION_RATE": settings.conversion_rate,
        "AMOUNT": _money(line["amount"]),
        "QUANTITY": settings.quantity,
        "UNIT_SELLING_PRICE": _money(line["amount"] / quantity),
        "INTERFACE_LINE_CONTEXT": settings.flex_context,
        "INTERFACE_LINE_ATTRIBUTE1": line["number"],
        "TAXABLE_FLAG": settings.taxable_flag,
        "BU_NAME": line["business_unit"],
    }
    for name, value in values.items():
        row[_INDEX[name]] = value
    row[-1] = END_MARKER
    return row


def build_csv(lines, settings):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    for line in lines:
        writer.writerow(csv_row(line, settings))
    return buf.getvalue()


def build_zip(lines, settings):
    """ZIP bytes holding the one CSV AutoInvoice's loader reads."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(settings.csv_file_name, build_csv(lines, settings).encode("utf-8"))
    return buf.getvalue()


def zip_name(receipt_number, now=None):
    """Unique per run: AutoInvoice_<receipt>_<yyyymmddHHMMSS>.zip"""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(receipt_number or "receipt"))[:30]
    return f"AutoInvoice_{safe}_{(now or datetime.now()):%Y%m%d%H%M%S}.zip"
