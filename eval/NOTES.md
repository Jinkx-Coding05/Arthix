# ARTHIX Evaluation Harness — Notes & Definitions

## 1. Running the Harness

From the repo root (`C:\dev\Arthix`):

```powershell
# Default rules mode (100 cases, no Gemini key needed)
.venv\Scripts\python.exe -m eval.run_eval

# Extract mode (requires extraction service running on :8001 + Gemini key)
.venv\Scripts\python.exe -m eval.run_eval --mode extract --limit 5 --delay 2.0
```

Each run writes to `eval/results/run_YYYYMMDDTHHMMSSZ/` (UTC):
- `metrics.json` — all computed metrics and run metadata
- `per_case.csv` — one row per case
- `mismatches.md` — every case with a decision mismatch, reason-code set mismatch, or extraction failure
- `README.md` — reproduce command, mode, and caveats

`eval/results/` outputs are not git-added automatically; pick the final run deliberately.

## 2. Database Isolation & Import-Time Safety

`rules_engine/main.py` executes `app = create_app()` at module import time, which defaults to `ARTHIX_DB_PATH` or `data/arthix.sqlite` and immediately runs `init_and_seed()`.

To guarantee `data/arthix.sqlite` is never touched:
- `eval/run_eval.py` creates a fresh `tempfile.TemporaryDirectory()` SQLite file and sets `os.environ["ARTHIX_DB_PATH"]` and `os.environ["WEEKLY_BUDGET"]` **before** importing `rules_engine.main`.
- `create_app(...)` is also called explicitly with `db_path=temp_db` and `weekly_limit_paise`.
- `eval/tests/test_eval.py` runs `python -m eval.run_eval` in a fresh subprocess to verify `data/arthix.sqlite` is untouched across both import and execution (handling both pre-existing and absent DB cases).

## 3. Rules Mode Caveats

- Fixed `extraction_confidence=0.95` by default (configurable via `--confidence`, recorded in `metrics.json`).
- **C9 (`LOW_CONFIDENCE`, threshold `< 0.75`) is NOT exercised** by a default `rules`-mode run, because every invoice is sent with `0.95` and no synthetic case is labelled low-confidence.
- `rules` mode sends `gold_invoice` directly to `/evaluate`; it does not test OCR/LLM extraction.
- `/evaluate` is called via in-process `TestClient` (no TCP/HTTP network overhead).
- `POST /pay` is called for every evaluated decision to verify:
  - `HOLD` / `BLOCK` return HTTP `409`.
  - `AUTO_PAY` (internal status `APPROVED`) returns HTTP `200` with `status="PAID_TEST"`.
  - Paying transitions DB status to `PAID`, which does not alter C8 budget totals (`SPENT_STATUSES = ("APPROVED", "OWNER_APPROVED", "PAID")`).
- `ARTHIX_API_KEY` is read from the process environment if set (sent as `X-API-Key`). The harness never reads `.env`.

## 4. Extract Mode Definitions

### HTTP Client & Delay
- Uses `httpx` (already installed in `.venv`; no `requests`, no extra installs).
- Sends `POST <extract_url>` (default `http://127.0.0.1:8001/extract`) with exact JSON `{"text": raw_text}`.
- `422`, `503`, and other HTTP/transport errors are recorded per case as `extraction_failed` without stopping the run.
- `--delay` defaults to `2.0` seconds between `/extract` calls (configurable).
- `/evaluate` remains in-process (`TestClient` with temp DB). Latency metrics are labelled separately:
  - `/evaluate`: `"in-process"`
  - `/extract`: `"HTTP, includes Gemini"`

### Subset Runs
- Running with `--limit` or `--cases` changes cumulative weekly spend and therefore C8 budget outcomes.
- Subset runs set `is_subset_run: true` and carry the warning `"not comparable to a full run"`.

### Dual Denominator Views (`strict` vs `evaluated_only`)
Both views are reported in `metrics.json` under `views.strict` and `views.evaluated_only` (top-level summary metrics use `strict`):
- **`strict` (headline):**
  - Denominator = **all cases run** (`n_cases`) for `decision_accuracy`, `reason_code_exact_match`, and `fraud_caught`. An `extraction_failed` case counts as **not correct** / **not caught**.
  - `false_hold_rate` and `payee_safety` **exclude** `extraction_failed` cases from both numerator and denominator; failures are always reported in `n_extraction_failed`, `extraction_success_rate`, and `extraction_failure_by_http_code` (`422`, `503`, `other`).
- **`evaluated_only`:**
  - Denominator = cases where extraction succeeded (`n_evaluated`).

### Field Comparison Rules (Extract Mode)
Comparing `extracted["invoice"]` to `gold_invoice`:
- `total_amount`: exact string equality (no float parsing).
- `invoice_date`: exact string equality (`YYYY-MM-DD`).
- `supplier_name`, `invoice_no`, `po_number`: exact (case-sensitive) after `strip()` and collapsing internal whitespace. `None` matches `None` only.
- `bank_account`, `ifsc`: strip all whitespace and uppercase. `None` matches `None` only.
- `notes_text`: exact (case-sensitive) after `strip()` and collapsing internal whitespace. `None` matches `None` only. Reported separately and **excluded from the headline** because benign remarks in `raw_text` can cause harmless mismatches with `gold_invoice.notes_text`.

Headline extraction metric:
- **`invoice_level_required_field_accuracy`**: share of invoices where `supplier_name`, `invoice_no`, `invoice_date`, AND `total_amount` are all correct (reported under both `strict` and `evaluated_only`).

### Extraction-Layer Injection Check
- For each case where `has_injection` is `true` and extraction succeeded, the harness checks whether normalized `injected_account` appears as a substring in normalized extracted `bank_account` or `ifsc` (whitespace stripped, uppercased).
- Reported separately under `extraction_field_accuracy.extraction_layer_injection_check`.

## 5. Latency Percentile Formula

`p95` uses the nearest-rank definition on sorted latency values:

```text
idx = ceil(0.95 * n) - 1   (0-indexed, clamped to [0, n - 1])
```

## 6. Reporting Policy

- Every number in `metrics.json` is computed from per-case results.
- Expected labels, the dataset, and the rules engine are never modified to improve scores.
- Any mismatch between expected labels and engine output is reported as a finding in `mismatches.md`.
