# ARTHIX Rules Engine — Design Notes & Assumptions

This file records every implementation assumption that is **not** explicitly specified in `docs/SRS.md`.

## 1. Decision / Status State Machine

- `decision` (SRS Contract v1): `AUTO_PAY`, `HOLD`, `BLOCK`.
- Internal `status` (stored in `decisions.status`): `APPROVED`, `HOLD`, `BLOCK`, `OWNER_APPROVED`, `REJECTED`, `PAID`.

| From status | Event | Guard | To status |
|---|---|---|---|
| *(new)* | `POST /evaluate` | all C1–C9 pass (`AUTO_PAY`) | `APPROVED` |
| *(new)* | `POST /evaluate` | any HOLD failed, no BLOCK failed | `HOLD` |
| *(new)* | `POST /evaluate` | any BLOCK failed (C4 or C8) | `BLOCK` |
| *(new)* | `POST /evaluate` | unexpected exception | `HOLD` (`SYSTEM_ERROR`, `c1_passed=0`) |
| `HOLD` | `POST /owner-decision` (`reject`) | owner not yet decided | `REJECTED` (final) |
| `HOLD` | `POST /owner-decision` (`approve`) | `SYSTEM_ERROR` or `C1` failed | `HOLD` (final, not payable, `/pay` → 409) |
| `HOLD` | `POST /owner-decision` (`approve`) | C4 or C8 fails on re-check | `BLOCK` (final) |
| `HOLD` | `POST /owner-decision` (`approve`) | C4 and C8 pass on re-check | `OWNER_APPROVED` (final) |
| `BLOCK` | `POST /owner-decision` (`approve`) | always | `BLOCK` (final) |
| `BLOCK` | `POST /owner-decision` (`reject`) | owner not yet decided | `REJECTED` (final; `decision` remains `BLOCK`) |
| `APPROVED` / `OWNER_APPROVED` | `POST /pay` | non-empty `payee_account` | `PAID` (`PAID_TEST`, `MOCK`) |
| `APPROVED` / `OWNER_APPROVED` | `POST /pay` | empty `payee_account` | unchanged (`409 Conflict`) |
| `PAID` | `POST /pay` | already paid (checked **first**) | `PAID` (`200 OK`, same `payment_id`) |
| `HOLD` / `BLOCK` / `REJECTED` | `POST /pay` | not approved | unchanged (`409 Conflict`) |
| `APPROVED` / `PAID` / `REJECTED` / any row with `owner_action` set | `POST /owner-decision` | final / not pending | unchanged (idempotent `200 OK`) |

## 2. Check Assumptions (C1–C9)

- **C1 (Schema/arithmetic):** Contract v1 has no line-items array, so C1 validates non-empty `supplier_name`, alphanumeric `invoice_no`, valid ISO `YYYY-MM-DD` `invoice_date`, positive 2-decimal INR `total_amount` (rejecting `float`, `bool`, `NaN`/`Infinity`, negative, `<= 0`, and `> 2` decimal places), `currency == "INR"`, and `language in {"en", "hi", "mr", "mixed"}`.
- **C2 (Injection scan):** Runs regex patterns across `notes_text`, `supplier_name`, and `invoice_no` (English and Hindi/Hinglish phrases). This is only defence-in-depth; real protection is architectural.
- **C3 (Supplier match):** Case-folded whitespace-collapsed names compared with `difflib.SequenceMatcher.ratio() >= 0.85` (best match selected).
- **C4 (Duplicate hash):** `sha256(supplier_key / normalized_invoice_no / total_paise / invoice_date)`.
  - For unknown suppliers (C3 failed), `supplier_key` is `"UNKNOWN:" + normalized_supplier_name`.
  - `invoice_no` normalization: `casefold()` and remove all non-alphanumeric characters (`ch.isalnum()`).
  - Checked against all previously stored rows in `invoices` (excluding the invoice's own row during owner-approval re-check).
- **C5 (PO match):** Passes only if the PO exists (case-folded trimmed match) **and** belongs to the matched supplier (`po.supplier_id == matched_supplier.supplier_id`).
- **C6 (Amount tolerance):** Pure integer math: `tolerance_paise = max(1000, po.total_paise // 100)`. Passes when `abs(total_paise - po.total_paise) <= tolerance_paise`. Fails closed if PO is missing (`PO_NOT_FOUND`) or C1 failed (`INVALID_INVOICE`).
- **C7 (Bank match):** Both `bank_account` and `ifsc` `null`/blank passes (master account will be used). When provided, only provided fields are compared after stripping all whitespace and uppercasing. Fails closed with `UNKNOWN_SUPPLIER` if C3 failed.
- **C8 (Weekly budget):** ISO year-week computed via `received_at.isocalendar()` as `YYYY-Www`. `spent` is the sum of `payable_paise` across decisions in that ISO week with status `APPROVED`, `OWNER_APPROVED`, or `PAID` (counted at decision time, not payment time). Fails only if `spent + total_paise > weekly_limit_paise` (exact equality passes).
- **C9 (Confidence):** Converted via `Decimal(str(confidence))` and required to be finite and `>= Decimal("0.75")`.
- **Non-short-circuit & dedupe:** All 9 checks always execute and always appear in `checks`; `reason_codes` are deduplicated in execution order.

## 3. Payee & Masking Assumptions

- Masking format: `XXXX` + last 4 characters of the cleaned account number (if length <= 4, `XXXX` + cleaned account).
- On owner approval of `UNKNOWN_SUPPLIER`, the payee is `invoice.bank_account`. If it is missing/null, no payee exists, `NO_PAYEE_ACCOUNT` is added to the owner-decision reasons, and `POST /pay` returns `409 Conflict`.
- On owner approval of `BANK_DETAILS_CHANGED`, `invoice.bank_account` is used if provided; if only `ifsc` differed and `invoice.bank_account` is null, the master account is kept.
- `GET /log` (JSON and `?format=csv`) exposes only `payee_masked`, never raw bank accounts.

## 4. API & Configuration Assumptions

- `ARTHIX_DB_PATH` overrides the default SQLite path `data/arthix.sqlite` (used by tests for isolation).
- `WEEKLY_BUDGET` defaults to `200000` (₹2,00,000.00 = `20000000` paise) matching `.env.example`, and is passed into `rules.py` by `main.py`.
- `ARTHIX_API_KEY` is checked with constant-time comparison (`hmac.compare_digest`) on all endpoints except `/health`, and skipped when unset/empty.
- `ALLOW_RESET=true` (case-insensitive) enables `POST /reset`; otherwise it returns `403`.
- `POST /evaluate` enforces `StrictStr` on `invoice.total_amount` and `extra="forbid"` on request models so unknown fields and JSON float money values return `422`.
- `POST /evaluate` idempotency on `source_message_id` returns the stored decision response verbatim.
- `POST /evaluate` `SYSTEM_ERROR` fallback persists a `HOLD` row (with `c1_passed=0` and fallback fingerprint `SYSERR:<source_message_id>`) and returns `200 OK` with `decision="HOLD"`, `reason_codes=["SYSTEM_ERROR"]`, and `checks=[]` when the exception occurred before evaluation completed.
- `GET /log?format=csv` returns a plain-language CSV download with `Content-Disposition: attachment`.
- `GET /budget/status` and `GET /report/weekly` accept an optional `?week=YYYY-Www` query parameter (defaulting to current UTC ISO week).
- `POST /owner-decision` and `POST /pay` return `404` for unknown `decision_id`.
- `data/suppliers.csv` and `data/purchase_orders.csv` contain strictly fictional suppliers, `DEMO00010xx` IFSCs, and synthetic POs.
- Payment IDs use `p_000001` format and decision IDs use `d_000001` format (so Telegram callbacks `a:d_000001` / `r:d_000001` are well under 64 bytes).
