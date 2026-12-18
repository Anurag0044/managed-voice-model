# Project: managed-voice-mode

## Goal
Build a lightweight, zero-fixed-cost Python FastAPI bridge for **Sarvam Managed Voice Agents (Samvaad)** using a CSV or Excel customer sheet and a plain-text `memory.txt` context file. After each call ends, save newly collected details back into the same spreadsheet.
No database, no React frontend, no pandas.

## File & Schema Rules
1. Customer sheet (`data/customers.csv` or `data/customers.xlsx`):
   - Support BOTH `.csv` (Python stdlib `csv`) and `.xlsx` (`openpyxl`).
   - Required columns (exact order):
     `row_id`, `name`, `phone_number`, `customer_notes`, `call_status`, `attempt_id`, `detected_intent`, `collected_items`, `confirmed`, `callback_or_notes`, `transcript_summary`, `updated_at_ist`
   - `phone_number` must be validated in E.164 format (`+91XXXXXXXXXX`).
   - `call_status` lifecycle: `PENDING` -> `CALLING` -> `COMPLETED` | `NO_ANSWER` | `BUSY` | `FAILED` | `OPT_OUT`.
2. Memory file (`data/memory.txt`):
   - Plain-text business context, intent rules, and product/question guide.
   - Strip excess whitespace, reject empty files, cap injected context at 6,000 chars.
3. Crash audit log (`data/call_log.jsonl`):
   - Append EVERY raw webhook JSON payload to `call_log.jsonl` BEFORE modifying CSV/XLSX.
4. Storage abstraction (`app/file_store.py`):
   - `STORAGE_MODE=local` reads/writes `DATA_DIR` (`data/`).
   - `STORAGE_MODE=gcs` reads/writes Google Cloud Storage bucket `GCS_BUCKET`.
   - Always use atomic writes (write temp file, then replace) and avoid corrupting spreadsheets when multiple webhook calls arrive closely together.

## Sarvam Managed Voice Agents Integration Rules
- Authenticate all Sarvam REST requests with `X-API-Key: <SARVAM_API_KEY>`.
- Always verify live endpoint paths and payload schemas via the `sarvam-voice-agents` MCP server or official docs before writing client code.
- Base URLs:
  - Instant Outbound: `https://apps.sarvam.ai/api/outbounds/v1/orgs/{org_id}/workspaces/{workspace_id}/outbounds`
  - Campaigns & Cohorts: `https://apps.sarvam.ai/api/scheduling`
  - Webhook Configs / Deployments: `https://apps.sarvam.ai/api/app-authoring`
- Concurrency cap: throttle outbound calling to `MAX_CONCURRENT_CALLS=4` (Sarvam Pay-As-You-Go cap: 4 concurrent calls, 20 calls started/min).
- Pass `metadata: {"row_id": "<row_id>"}` inside `webhook_config` so callbacks map back to the exact spreadsheet row.
- Expose `POST /hooks/on-start` to return fresh `customer_name`, `customer_notes`, and `memory_context` loaded from `memory.txt` before the agent speaks.
- Expose `POST /webhook/sarvam`:
  - Check whether the active route delivers signed webhooks (stored `webhook_id` configs on Campaigns/Deployments send `Sarvam-Signature` and `Sarvam-Timestamp`; check via Sarvam docs/MCP whether Instant Outbound supports `webhook_id` or unsigned inline `url`, and if unsigned, also enforce a configurable `WEBHOOK_BEARER_TOKEN` header check).
  - For HMAC verification: read RAW request bytes BEFORE JSON parsing. Compute HMAC-SHA256 using the FULL signing secret (including `whsec_` prefix) over `f"{timestamp}.".encode() + raw_body`. Compare against `Sarvam-Signature` (`sha256=<hex>`) using `hmac.compare_digest`. Reject timestamps older than 300 seconds.
  - Deduplicate repeat webhook deliveries using `attempt_id` + terminal `call_status`.
  - Safely parse BOTH Instant Outbound and Campaign shapes:
    - Variables: `payload.get("output_agent_variables") or payload.get("final_agent_variables") or {}`
    - Status: `payload.get("connectivity_status") or payload.get("status")`
    - Transcript: `payload.get("interaction_transcript") or []` (each turn has `role` and `en_text`)
    - Metadata: `payload.get("metadata") or (payload.get("webhook_config") or {}).get("metadata") or {}`
  - Handle unanswered/busy/failed/NDNC payloads gracefully when variables or transcripts are `null`, saving `failure_reason` in `callback_or_notes`.
  - Convert timestamps to IST (`Asia/Kolkata`, format `YYYY-MM-DD HH:MM IST`) for `updated_at_ist`.

## Lightweight & GCP Free-Tier Constraints
- Keep `requirements.txt` strictly minimal: `fastapi`, `uvicorn`, `httpx`, `openpyxl`, `google-cloud-storage`, `python-dotenv`, `pydantic`, `pytest`. (No `pandas`, no DB ORM.)
- Docker base: `python:3.11-slim` with `.dockerignore` (keep image well under 500 MB for Artifact Registry 0.5 GB free tier).
- GCP deployment region: `us-central1` (required US region for Cloud Storage 5 GB Always Free).
- Cloud Run flags: `--concurrency=1 --max-instances=1 --min-instances=0` (prevents concurrent Excel corruption and keeps idle usage within Cloud Run Always Free quotas).
- Secrets go into GCP Secret Manager (within 6 free active versions) — never hardcoded.

## Security & Git Rules
- Never commit `.env`, API keys, `whsec_` secrets, real customer phone numbers, or `data/call_log.jsonl`.
- Keep all automated tests offline (mock `httpx` and Sarvam payloads so `pytest` spends ₹0 credits).
- Do not place any billing-triggering or irreversible call command in auto-run scripts without prompting me first.