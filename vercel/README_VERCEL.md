# Deploying the Oracle posting API on Vercel (testing)

> **03-Dec-2026 change (this folder only):** no API key (no Authorize button) and no `dryRun` / `contentType` in the body. **Every call is real**: API 1 sends the AutoInvoice file to Oracle, API 3 adds the references on the receipt. Anyone with the URL can call it, so use it only for the test and add protection before real use.

*03-Dec-2026. For whoever deploys the test API.* Production later runs on the compute instance; this folder is only for testing.

## What this folder holds

| Path | What |
|---|---|
| `api/index.py` | Vercel entry point: the three APIs + `/`, `/health`, `/docs` |
| `oracle_posting/` | **Copy** of the package from the folder above. Never edit it here: change `../oracle_posting`, then run `python tools/build_vercel.py` from the folder above |
| `vercel.json` | Every path goes to the one function (`__vpath` trick, same as FASTAPI_MAIN). The package files, including the AutoInvoice column list, are bundled. 60 s limit per call |
| `requirements.txt` | fastapi, openpyxl |
| `.vercelignore` | Keeps `.env`, caches and editor files out of the deployment |

No secrets are in this folder. The Oracle login is set in Vercel (step 2).

## 1. Deploy

**Option A: GitHub (as for FASTAPI_MAIN - Vercel).**
1. Put the **contents** of this `vercel` folder at the **root** of a new GitHub repository. Drag the files and folders themselves, not the `vercel` folder: `api/`, `oracle_posting/`, `vercel.json`, `requirements.txt`, `.vercelignore`.
2. In Vercel: **Add New → Project → Import** the repository. Framework preset: **Other**. Root directory: `/`.
3. Add the environment variables (step 2) **before** the first deploy, or redeploy after adding them.

**Option B: Vercel CLI.** From this folder: `vercel` (preview) or `vercel --prod`. When asked for the root directory, keep `./`.

## 2. Environment variables (Vercel → Project → Settings → Environment Variables)

| Name | Value | Note |
|---|---|---|
| `ORACLE_POST_BASE_URL` | `https://fa-epxp-test-saasfaprod1.fa.ocs.oraclecloud.com` | Internal test instance |
| `ORACLE_POST_USERNAME` | the test user | As given on 03-Dec |
| `ORACLE_POST_PASSWORD` | its password | Mark as **Sensitive** |
| `API_KEY` | — | **Not used any more** (03-Dec: the API key was removed from this test deployment at the user's request). Can be deleted in Vercel |
| `REF_RECEIPT_MATCH_BY` | `Transaction Number` | Confirmed on the internal instance |
| `OVERRIDE_BATCH_SOURCE`, `OVERRIDE_TRX_TYPE_DR`, `OVERRIDE_TRX_TYPE_CR`, `OVERRIDE_TERMS_DR` | empty for the test file | Only for real automation outputs, whose Upload sheet carries the Parameters-sheet names. Internal instance: `CACBC IMPORTED`, `CACBC INV`, `CACBC CM`, `30 Net` |
| `AUTOINVOICE_JOB_NAME`, `AUTOINVOICE_PARAMETER_LIST` | — | Leave empty until the Oracle team confirms them. Until then API 1 answers `IMPORT_NOT_CONFIGURED` for a real import, which is **safe**: nothing is sent. Dry runs work without them |
| `CORS_ORIGINS` | `*` (default) | Only needed when a browser app calls the API directly |

## 3. Check the deployment
1. `GET https://<project>.vercel.app/health` should show `oracleConfigured: true` (and `apiKeyRequired: true`).
2. `https://<project>.vercel.app/docs` opens Swagger.
3. Postman: import `../payloads/Oracle_Posting_API.postman_collection.json`. Set the collection variables `baseUrl` = `https://<project>.vercel.app` and `apiKey` = your `API_KEY`.

## 4. Test order (test customer CACBC_FBDI_CUST, receipt rec0001)

| # | Request | Expected |
|---|---|---|
| 1 | API 1, upload (DRY RUN) | `SUCCESS DRY_RUN`, 3 Upload lines `WOULD_SUBMIT`, receipt rec0001 found (1,000.00 unapplied) |
| 2 | API 3, references (DRY RUN) | `ERROR UPLOAD_NOT_IN_ORACLE`: correct, the 3 transactions are not imported yet |
| 3 | API 1, upload (REAL) | `SUCCESS UPLOAD_SUBMITTED` + `requestId` (Postman stores it). **Writes to Oracle.** Needs `AUTOINVOICE_*` set |
| 4 | API 2, upload status | `IN_PROGRESS` → repeat every 30–60 s → `SUCCESS IMPORT_SUCCEEDED` (or `ERROR` with Oracle's messages) |
| 5 | API 3, references (REAL) | `SUCCESS REFERENCES_ADDED`: 2 references (CACBC_FBDI_CUST 100.00, NAC-FBDI-031201 900.00) on rec0001. **Writes to Oracle** |
| 6 | API 3 again | `SUCCESS`, 0 added, 2 already on the receipt (nothing doubled) |

To test the import again with new transaction numbers, create new data first: `..\TEST_ENV\.venv\Scripts\python.exe tools\make_test_data.py --suffix 031202`, from the folder above. Note that rec0001's references (step 5) can't be deleted through the API.

## Limits on Vercel
- **Request body up to 4.5 MB.** The test file is ~21 KB; real outputs are ~0.3–2.7 MB as base64.
- **60 s per call** (`maxDuration`). API 3 with ~1,300 references must finish within it; `REF_MODE=batch` keeps it to a few Oracle calls. On the compute instance there is no such limit.
