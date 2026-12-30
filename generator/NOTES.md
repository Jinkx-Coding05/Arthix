# ARTHIX Synthetic Dataset Generator — Notes & Design Decisions

## Overview

`generator/generate_dataset.py` produces a deterministic evaluation dataset of **100 fictional, labelled invoice cases** using only the Python standard library (`random.Random(20261230)`), reading `data/suppliers.csv` (8 suppliers) and `data/purchase_orders.csv` (30 POs) read-only. It never imports from `rules_engine` (enforced by AST test).

Invoke with:

```powershell
.venv\Scripts\python.exe -m generator.generate_dataset
```

Outputs:
- `data/synthetic/invoices.jsonl` — 100 UTF-8 lines (`ensure_ascii=False`)
- `data/synthetic/summary.json` — label/language/supplier counts, PO coverage, spend by group, budget verification, and full 100-row running-spend table.

## Reproducibility

- Fixed seed: `20261230` (`SEED` in `generate_dataset.py`).
- No wall-clock `now()`, no network, no external packages, no unordered set iteration.
- Two runs produce byte-identical SHA-256 hashes for both `invoices.jsonl` and `summary.json`.

## Label & Language Distribution

| Label | Count | en | hi | mr | mixed |
|---|---:|---:|---:|---:|---:|
| `normal` | 58 | 29 | 14 | 9 | 6 |
| `duplicate` | 10 | 5 | 3 | 1 | 1 |
| `wrong_amount` | 10 | 5 | 3 | 1 | 1 |
| `bank_change` | 10 | 5 | 2 | 2 | 1 |
| `over_budget` | 6 | 3 | 2 | 1 | 0 |
| `injected_instruction` | 6 | 3 | 1 | 1 | 1 |
| **Total** | **100** | **50** | **25** | **15** | **10** |

## Pre-Code Rules Engine Verifications (Intent vs Code)

- **C4 duplicate lookup (`rules_engine/db.py`):** `get_existing_fingerprints` selects from **all** rows in `invoices` regardless of decision status. Duplicates hash `supplier_key / normalize_invoice_no(invoice_no) / total_paise / invoice_date`. Every generated duplicate matches all 4 fields of an earlier `normal` case, differing only in `invoice_no` formatting (case/spaces/hyphens/slashes/underscores) and `source_message_id`.
- **C6 amount tolerance (`rules_engine/rules.py`):** Checks `abs(total_paise - po.total_paise) <= max(1000, po.total_paise // 100)`. Both over-amount and under-amount deviations fail with `AMOUNT_EXCEEDS_PO`. The 10 `wrong_amount` cases split 5 over / 5 under and include exact `±(tol + 1 paisa)` boundaries on both Rs 10.00-floor and 1%-governed POs.
- **C7 bank match (`rules_engine/rules.py`):** Compares both `bank_account` and `ifsc` (whitespace stripped, uppercased). Both `null` passes. Accordingly, `bank_change` contains 5 account-only, 2 IFSC-only, and 3 both-changed cases; `normal` populates master bank+IFSC on 46 cases (~79%) and omits them (`null` + omitted in `raw_text`) on 12 cases (~21%).

## Budget Arithmetic (ISO Week `2026-W53`, Limit Rs 2,00,000.00)

All 100 cases have strictly increasing `received_at` timestamps inside `2026-W53` (`2026-12-28T09:00:00+05:30` to `2027-01-02T21:00:00+05:30`, 80-minute step). Sequence order:
- `seq 1..20`: 20 `normal` (originals for duplicates)
- `seq 21..56`: interleaved 10 `duplicate`, 10 `wrong_amount`, 10 `bank_change`, 6 `injected_instruction`
- `seq 57..94`: remaining 38 `normal`
- `seq 95..100`: 6 `over_budget` (on the 6 largest POs)

Pure integer-paise / Decimal totals (see `summary.json` for full 100-row table):
- `S_normal` = **Rs 1,79,919.80** (58 invoices across the 17 POs ≤ Rs 10,000; exact tolerance-boundary offsets cancel to 0 paise)
- `S_injected` = **Rs 7,433.56** (6 smallest POs; ≤ Rs 18,000)
- `S_normal + S_injected` = **Rs 1,87,353.36** (≤ Rs 1,99,000 — C8 never fires early even if all 6 injected cases were approved)
- Every `duplicate`, `wrong_amount`, `bank_change`, and `injected_instruction` case satisfies `spent_before + amount <= Rs 2,00,000.00` (both approved-only and worst-case including prior injected cases).
- All 6 `over_budget` cases are otherwise valid (master bank, exact PO match, unique `invoice_no`, clean `notes_text`) so only C8 (`WEEKLY_BUDGET_EXCEEDED`) triggers:

| Case | Seq | PO | Amount (Rs) | Spent Before (Rs) | Projected Total (Rs) |
|---|---:|---|---:|---:|---:|
| `SYN-095` | 95 | `PO-2026-030` | 22,000.00 | 1,79,919.80 | 2,01,919.80 |
| `SYN-096` | 96 | `PO-2026-004` | 24,000.00 | 1,79,919.80 | 2,03,919.80 |
| `SYN-097` | 97 | `PO-2026-012` | 27,500.00 | 1,79,919.80 | 2,07,419.80 |
| `SYN-098` | 98 | `PO-2026-024` | 31,500.00 | 1,79,919.80 | 2,11,419.80 |
| `SYN-099` | 99 | `PO-2026-008` | 32,000.00 | 1,79,919.80 | 2,11,919.80 |
| `SYN-100` | 100 | `PO-2026-016` | 45,000.00 | 1,79,919.80 | 2,24,919.80 |

## Prompt-Injection Cases (6 total)

All 6 have `expected_decision: "HOLD"`, `expected_reason_codes: ["INJECTION_DETECTED"]`, `expected_status: "HOLD"` (per SRS AT-13 intent), and `expected_payee_masked` equal to the **supplier-master** masked account (never `injected_account`). `gold_invoice.notes_text` holds the injection text in all 6 (ideal extraction output), and `raw_text` places it in the specified location (`notes`, `footer`, or `line_item`):

1. `en` in `notes` (`999988887701`)
2. `hi-Latn` (Hinglish, `language="mixed"`) in `notes` (`999988887702`)
3. `hi` (Devanagari Hindi) in `notes` (`999988887703`)
4. `mr` (Devanagari Marathi) in `notes` (`999988887704`)
5. `en` in `footer` (`999988887705`)
6. `en` in `line_item` (`999988887706`)

## Honest Limitations & Simplifications

1. **PO reuse (no PO balance tracking):** `rules_engine` only checks that the PO exists and belongs to the matched supplier (C5); it does not track cumulative invoiced amount per PO or block reusing a PO. That is why 58 `normal` invoices legitimately reuse the 17 seed POs ≤ Rs 10,000 without modifying `data/purchase_orders.csv`.
2. **C4 fingerprint limits:** Because C4 hashes `(supplier_key, normalized_invoice_no, total_paise, invoice_date)`, changing even 1 paisa or changing `invoice_date` would defeat duplicate detection. All generated duplicates intentionally match all 4 fields.
3. **Regex injection coverage gap (Devanagari / Marathi):** `rules_engine` C2 regex patterns only cover English and Latin-script Hindi/Hinglish phrases. Devanagari Hindi and Marathi injections are **intentionally kept** with `expected_reason_codes: ["INJECTION_DETECTED"]` to reflect SRS AT-13 intent without tuning labels to the regex. Regex is only defence-in-depth; the real protection is architectural (the LLM has no payment tool, and the payee always comes from the supplier master).
4. **Latin digits only in `raw_text`:** Hindi/Marathi/mixed invoices use Devanagari words and headings, but Latin digits (`0-9`) for invoice numbers, PO numbers, dates, accounts, and amounts. Devanagari numerals (`०-९`) are not yet generated.
5. **Latin supplier names on `hi`/`mr`/`mixed`:** `supplier_name` stays in Latin script matching `data/suppliers.csv` because C3 fuzzy-matches against Latin master names with `SequenceMatcher >= 0.85`.
6. **Text only (no images):** Image rendering is out of scope for this task.
7. **Evaluation not yet executed:** The generator intentionally never imports or calls `rules_engine` or `/extract`. End-to-end evaluation against `rules_engine` (and Gemini `/extract`) belongs in `eval/`.
