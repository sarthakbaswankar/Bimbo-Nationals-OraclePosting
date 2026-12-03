"""Upload lines -> AutoInvoice FBDI file (RA_INTERFACE_LINES_ALL CSV) -> ZIP for importBulkData.

The column order is the one of the team's AutoInvoice template (data/ra_interface_lines_all_columns.json, 332
columns, taken from 'AutoInvoiceImportTemplateUAT - Copy.xlsm'). The fixed values (conversion type User, rate 1,
quantity 1, line flexfield context CB_IMPORTED, taxable N) are the ones the team fills in that template.
"""
import csv
import io
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path

COLUMNS_FILE = Path(__file__).resolve().parent / "data" / "ra_interface_lines_all_columns.json"
COLUMNS = json.loads(COLUMNS_FILE.read_text(encoding="utf-8"))["columns"]
# The template's first column "Business Unit Identifier" is a template helper; its Generate CSV leaves it out.
# Oracle's loader starts with ORG_ID = the Business Unit Name (tested 03-Dec-2026, request 14012212: with the
# helper column every field was one place off and the 3 rows were rejected, ORA-01400). Columns that a newer
# release adds at the end (the internal instance reads 371) may be left out.
if COLUMNS and COLUMNS[0].strip() == "Business Unit Identifier":
    COLUMNS = COLUMNS[1:]
_INDEX = {c.lstrip("*").strip(): i for i, c in enumerate(COLUMNS)}

USED = ("Business Unit Name", "Transaction Batch Source Name", "Transaction Type Name", "Payment Terms",
        "Transaction Date", "Accounting Date", "Transaction Number", "Bill-to Customer Account Number",
        "Bill-to Customer Site Number", "Transaction Line Type", "Transaction Line Description", "Currency Code",
        "Currency Conversion Type", "Currency Conversion Rate", "Transaction Line Amount",
        "Transaction Line Quantity", "Line Transactions Flexfield Context", "Line Transactions Flexfield Segment 1",
        "Taxable Flag")
_missing = [c for c in USED if c not in _INDEX]
if _missing:                                       # a template of another release: fail loudly, never shift columns
    raise RuntimeError(f"AutoInvoice template columns not found: {_missing}")


def _day(d):
    return d.strftime("%Y/%m/%d") if d else ""


def csv_row(line, settings):
    row = [""] * len(COLUMNS)
    values = {
        "Business Unit Name": line["business_unit"],
        "Transaction Batch Source Name": line["batch_source"],
        "Transaction Type Name": line["trx_type"],
        "Payment Terms": line["terms"],
        "Transaction Date": _day(line["trx_date"]),
        "Accounting Date": _day(line["gl_date"]),
        "Transaction Number": line["number"],
        "Bill-to Customer Account Number": line["bill_to"],
        "Bill-to Customer Site Number": line["bill_to_site"],
        "Transaction Line Type": line["line_type"],
        "Transaction Line Description": line["description"],
        "Currency Code": line["currency"],
        "Currency Conversion Type": settings.conversion_type,
        "Currency Conversion Rate": settings.conversion_rate,
        "Transaction Line Amount": f"{line['amount']:.2f}",
        "Transaction Line Quantity": settings.quantity,
        "Line Transactions Flexfield Context": settings.flex_context,
        "Line Transactions Flexfield Segment 1": line["number"],
        "Taxable Flag": settings.taxable_flag,
    }
    for name, value in values.items():
        row[_INDEX[name]] = value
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
