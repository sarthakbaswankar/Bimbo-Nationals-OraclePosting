"""Settings of the Oracle posting API.

Read from environment variables. A `.env` file in the project folder fills the ones that are not set, which is
useful for local tests; on Vercel / the compute instance they are real environment variables.
Values marked TO CONFIRM come from the Oracle / functional team (see the plan, section 11).
"""
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"


def load_env_file(path=ENV_FILE):
    """KEY=VALUE lines; variables already set in the environment win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def _text(name, default=""):
    return os.environ.get(name, default).strip()


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _bool(name, default):
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "y")


@dataclass(frozen=True)
class Settings:
    # ---- Oracle connection ---------------------------------------------------------------------------------
    base_url: str
    username: str
    password: str
    api_version: str
    timeout: float
    retries: int
    verify_ssl: bool
    # ---- our API ---------------------------------------------------------------------------------------------
    api_key: str
    # ---- importBulkData / Import AutoInvoice (TO CONFIRM) -----------------------------------------------------
    document_account: str          # UCM account the ZIP is stored in
    job_name: str                  # "<package path>,<job definition>" of Import AutoInvoice
    parameter_list: str            # Import AutoInvoice parameters in Oracle's order; placeholders allowed
    job_options: str               # e.g. InterfaceDetails=<n>,ImportOption=Y,PurgeOption=N,ExtractFileType=ALL
    csv_file_name: str             # CSV name inside the ZIP (AutoInvoice loader)
    # ---- AutoInvoice line defaults (as in the team's working file AutoInvoiceImportTemplate_APR.zip) -----------
    flex_context: str
    conversion_type: str
    conversion_rate: str
    quantity: str
    taxable_flag: str
    line_type: str
    currency: str
    default_business_unit: str
    default_batch_source: str
    default_trx_type_dr: str
    default_trx_type_cr: str
    default_terms_dr: str
    # values that replace what the Upload sheet says (the automation writes its own Parameters-sheet values, which
    # can differ from the Oracle instance's setup); empty = keep the sheet's value
    override_batch_source: str
    override_trx_type_dr: str
    override_trx_type_cr: str
    override_terms_dr: str
    # ---- remittance references -------------------------------------------------------------------------------
    receipt_match_by: str          # stored value of "Receipt Match By" for a transaction number (TO CONFIRM)
    ref_batch_size: int            # 0 = all references of a receipt in one request
    ref_mode: str                  # "batch" (one Oracle batch request per group) or "single" (one call each)
    # ---- look-ups --------------------------------------------------------------------------------------------
    lookup_batch_size: int

    @property
    def oracle_configured(self):
        return bool(self.base_url and self.username and self.password)

    @property
    def import_configured(self):
        return bool(self.job_name and self.parameter_list and self.document_account)


def get_settings():
    load_env_file()
    return Settings(
        base_url=_text("ORACLE_POST_BASE_URL").rstrip("/"),
        username=_text("ORACLE_POST_USERNAME"),
        password=os.environ.get("ORACLE_POST_PASSWORD", ""),
        api_version=_text("ORACLE_POST_API_VERSION", "11.13.18.05"),
        timeout=float(_int("ORACLE_POST_TIMEOUT_SECONDS", 90)),
        retries=_int("ORACLE_POST_RETRIES", 2),
        verify_ssl=_bool("ORACLE_POST_VERIFY_SSL", True),
        api_key=_text("API_KEY"),
        document_account=_text("AUTOINVOICE_DOCUMENT_ACCOUNT", "fin$/receivables$/import$"),
        job_name=_text("AUTOINVOICE_JOB_NAME"),
        parameter_list=_text("AUTOINVOICE_PARAMETER_LIST"),
        job_options=_text("AUTOINVOICE_JOB_OPTIONS", "ImportOption=Y,PurgeOption=N,ExtractFileType=ALL"),
        csv_file_name=_text("AUTOINVOICE_CSV_FILE_NAME", "RaInterfaceLinesAll.csv"),
        flex_context=_text("FBDI_LINE_FLEX_CONTEXT", "LEGACY_IMPORT"),   # team's working file
        conversion_type=_text("FBDI_CONVERSION_TYPE", "User"),
        conversion_rate=_text("FBDI_CONVERSION_RATE", "1"),
        quantity=_text("FBDI_QUANTITY", "1"),
        taxable_flag=_text("FBDI_TAXABLE_FLAG", ""),                      # empty in the team's file
        line_type=_text("FBDI_LINE_TYPE", "LINE"),
        currency=_text("FBDI_CURRENCY", "CAD"),
        default_business_unit=_text("DEFAULT_BUSINESS_UNIT"),
        default_batch_source=_text("DEFAULT_BATCH_SOURCE"),
        default_trx_type_dr=_text("DEFAULT_TRX_TYPE_DR"),
        default_trx_type_cr=_text("DEFAULT_TRX_TYPE_CR"),
        default_terms_dr=_text("DEFAULT_TERMS_DR"),
        override_batch_source=_text("OVERRIDE_BATCH_SOURCE"),
        override_trx_type_dr=_text("OVERRIDE_TRX_TYPE_DR"),
        override_trx_type_cr=_text("OVERRIDE_TRX_TYPE_CR"),
        override_terms_dr=_text("OVERRIDE_TERMS_DR"),
        receipt_match_by=_text("REF_RECEIPT_MATCH_BY", "Transaction Number"),
        ref_batch_size=_int("REF_BATCH_SIZE", 0),
        ref_mode=_text("REF_MODE", "batch").lower(),
        lookup_batch_size=max(1, _int("LOOKUP_BATCH_SIZE", 20)),
    )
