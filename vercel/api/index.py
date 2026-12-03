"""Vercel entry point of the Oracle posting API (test deployment).

Endpoints: POST /oracle/upload, GET /oracle/upload/{requestId}, POST /oracle/references, GET /health.
Settings come from the Vercel project's environment variables (see README_VERCEL.md); no .env is deployed.
The `oracle_posting` package next to this folder is a copy made by tools/build_vercel.py; do not edit it here.
"""
import os
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

from oracle_posting.router import install_error_handlers, router  # noqa: E402
from oracle_posting.settings import get_settings  # noqa: E402

app = FastAPI(
    title="Bimbo National Customers - Oracle posting API (test)",
    version="0.1.0",
    description="API 1 POST /oracle/upload (AutoInvoice import), API 2 GET /oracle/upload/{requestId} (import "
                "status), API 3 POST /oracle/references (remittance references). One response shape for all.",
)


class VercelPathMiddleware:
    """vercel.json rewrites every request to /api/index and passes the original path in __vpath; this puts the
    original path back (same as FASTAPI_MAIN)."""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            query = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
            vpath = next((v for k, v in query if k == "__vpath"), None)
            if vpath is not None or scope["path"].startswith("/api/index"):
                scope = dict(scope)
                scope["query_string"] = urlencode([(k, v) for k, v in query if k != "__vpath"]).encode("latin-1")
                if scope["path"].startswith("/api/index"):
                    path = "/" + (vpath or "").lstrip("/")
                    scope["path"], scope["raw_path"] = path, path.encode("utf-8")
        await self.app(scope, receive, send)


app.add_middleware(VercelPathMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key"],
)
app.include_router(router)
install_error_handlers(app)


@app.get("/")
def info():
    s = get_settings()
    return {"service": "Oracle posting API (test)",
            "endpoints": ["POST /oracle/upload", "GET /oracle/upload/{requestId}", "POST /oracle/references",
                          "GET /health", "GET /docs"],
            "oracleConfigured": s.oracle_configured, "importConfigured": s.import_configured,
            "apiKeyRequired": bool(s.api_key)}


@app.get("/health")
def health():
    s = get_settings()
    return {"status": "ok", "oracleConfigured": s.oracle_configured, "importConfigured": s.import_configured,
            "apiKeyRequired": bool(s.api_key)}
