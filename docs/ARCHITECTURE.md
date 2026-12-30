# ARTHIX Architecture

> Source of truth: [SRS.md](SRS.md).
> **Golden rule:** LLM extracts, rules decide. The extraction model has no payment tool. The payee is always taken from the supplier master record, regardless of what is written on the invoice.

## 1. High-Level Flow

```mermaid
flowchart LR
    TG["Telegram (Owner Chat)"] --> N8N["n8n Orchestrator"]
    N8N -->|"image / text"| EXT["extraction (:8001)<br/>POST /extract"]
    EXT -->|"structured JSON + confidence"| N8N
    N8N -->|"evaluate payload"| RE["rules_engine (:8000)<br/>POST /evaluate"]
    RE -->|"AUTO_PAY / HOLD / BLOCK"| N8N
    N8N -->|"HOLD buttons: a:/r:<decision_id>"| TG
    TG -->|"owner callback"| N8N
    N8N -->|"approve / reject"| RE
    N8N -->|"POST /pay (APPROVED / OWNER_APPROVED)"| RE
    RE -.->|"reads"| DATA["data/ (suppliers, POs)"]
    RE -.->|"appends"| LOG["Append-only audit log"]
```

## 2. Repository Structure

| Path | Responsibility |
|---|---|
| `extraction/` | Extraction service (`:8001`). Turns invoice images or raw text into structured JSON + confidence score. No payment authority. |
| `rules_engine/` | Deterministic decision & mock payment service (`:8000`). Runs C1–C9, enforces budget/dedup, keeps append-only audit log. |
| `n8n/` | Workflow orchestration (owner-only Telegram chat filtering, button callbacks, user-friendly Hindi/English replies, error fallback). |
| `data/` | Seed master data: 8 fictional suppliers (`suppliers.csv`) and ~30 dev POs. |
| `generator/` | Synthetic data generator (produces ~70 POs and invoice test fixtures later). |
| `contracts/` | API contract v1 schemas shared across services. |
| `eval/` | Verification suite covering acceptance tests AT-01 through AT-18. |
| `docs/` | Specification (`SRS.md`) and architecture overview (`ARCHITECTURE.md`). |

## 3. Rules Engine Pipeline (`:8000`)

All checks run sequentially **without short-circuiting**:

| ID | Check | On Fail |
|---|---|---|
| C1 | Schema and arithmetic validity | `HOLD` |
| C2 | Injection scan (regex, defense-in-depth layer only) | `HOLD` |
| C3 | Supplier present in master (`difflib` ratio ≥ 0.85) | `HOLD` |
| C4 | Duplicate check: `sha256(supplier_id / normalized invoice_no / total_paise / invoice_date)` | `BLOCK` |
| C5 | Matching PO found | `HOLD` |
| C6 | Amount within PO tolerance: `max(₹10, 1%)` | `HOLD` |
| C7 | Bank details match supplier master | `HOLD` |
| C8 | Weekly budget available (ISO week) | `BLOCK` |
| C9 | Extraction confidence ≥ 0.75 | `HOLD` |

- **Decision precedence:** any `BLOCK` → `BLOCK`, else any `HOLD` → `HOLD`, else `AUTO_PAY`.
- **Bilingual reasons:** every decision includes both `reason_en` and `reason_hi`.
- **Owner approval:** re-runs only **C4** and **C8**. Duplicate and weekly-budget blocks cannot be overridden even by the owner.
- **Payee rule:** always the supplier master account. Exception: only when the owner approves a `BANK_DETAILS_CHANGED` or `UNKNOWN_SUPPLIER` hold is the invoice account used once, shown masked (`XXXX1234`).

## 4. API Surface (Contract v1)

**Extraction (`:8001`)**
- `POST /extract` — multipart field `image` or JSON `{"text": "..."}`. Returns `{"invoice": {...}, "confidence": 0.0}` (`language`: `en|hi|mr|mixed`). Returns `422 UNREADABLE` for unreadable inputs, `503` when config/quota is missing.

**Rules Engine (`:8000`)**
- `POST /evaluate` — idempotent on `source_message_id`; unknown fields return `422`; unhandled errors fail closed to `HOLD` (`SYSTEM_ERROR`).
- `POST /owner-decision` — `{"decision_id", "action": "approve|reject"}`. Telegram `callback_data` uses `a:<decision_id>` / `r:<decision_id>` (< 64 bytes).
- `POST /pay` — idempotent mock merchant (`status: "PAID_TEST"`, `mode: "MOCK"`); returns `409` unless status is `APPROVED` or `OWNER_APPROVED`.
- `GET /budget/status` — current ISO-week budget status.
- `GET /log` — append-only audit log (supports plain-language CSV download).
- `GET /report/weekly` — weekly summary report.
- `GET /health` — liveness probe (exempt from API key).
- `POST /reset` — enabled only when `ALLOW_RESET=true`.
- **Auth:** `X-API-Key` checked on all endpoints except `/health`; skipped if `ARTHIX_API_KEY` is unset.

## 5. Key Invariants & Limitations

- **Money:** stored and computed as integer paise internally; serialized as 2-decimal `Decimal` INR in APIs (`1234.56` ↔ `123456`).
- **Fail-closed:** any extraction error, rules-engine outage, or unexpected exception results in **no payment**.
- **Prompt-injection defense:** the real protection is architectural (LLM has no payment tool; payee comes from master). Regex check C2 is only an extra layer and may miss paraphrased instructions (known limitation to document in `README.md`).
- **Acceptance coverage:** `eval/` validates AT-01–AT-18 (normal/duplicate/tolerance/bank-change/unknown-supplier/missing-PO/budget/owner override block/injection/unreadable/non-owner chat/outage/CSV log/Hindi & Marathi invoices).
