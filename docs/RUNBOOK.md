# ARTHIX RUNBOOK (rules engine)

Run from repo root with .venv active:

    python -m uvicorn rules_engine.main:app --host 0.0.0.0 --port 8000

The server does NOT read .env. Set env vars in the same PowerShell first:

    $env:ARTHIX_API_KEY = "same-value-as-n8n-header-auth"
    $env:WEEKLY_BUDGET = "200000"

Without ARTHIX_API_KEY the API key check is skipped. /health never needs a key.

Notes for n8n:
- total_amount must be a JSON string, e.g. "1234.56" (a number gives 422).
- After POST /owner-decision, call /pay only when the response status is OWNER_APPROVED.
- Replaying /evaluate with the same source_message_id returns the same decision (no second payment).
- Data lives in data/arthix.sqlite (gitignored). Delete it while the server is stopped to start fresh.
- On a repeated owner click, /owner-decision returns status PAID. Do not send a second "Paid" message (/pay is idempotent anyway).
