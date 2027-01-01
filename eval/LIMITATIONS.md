# ARTHIX Evaluation Limitations

## Summary

- **Synthetic data only:** invoices, suppliers, and POs are fictional; images are rendered and the `photo` variant is simulated with Pillow — not real-world accuracy figures (`data/synthetic/summary.json`, `data/images/README.md`).
- **Regex injection misses:** `C2` missed `SYN-035` (Hindi) and `SYN-039` (Marathi) in both 100-case runs, allowing `AUTO_PAY` to the real supplier (`eval/results/run_20261230T162628Z/mismatches.md`, `eval/results/run_20261231T153155Z/mismatches.md`).
- **Image `bank_account` misreads & 1 failure:** `bank_account` accuracy was `36/48` (11 dropped-zero misreads + 1 `ReadError` failure, cause unknown) (`eval/results_images/run_20270101T154642Z/metrics.json`, `eval/results_images/run_20270101T154642Z/mismatches.md`).
- **503 failures vs later 0 failures:** an earlier 100-case extract run without HTTP 503 retry had `24/100` `503` failures; we do **not** claim the retry caused the later `0/100` failures (`eval/results/run_20261231T150302Z/metrics.json`, `eval/results/run_20261231T153155Z/metrics.json`).
- **Payee rule qualification:** at `/evaluate` time the payee comes from the supplier master, but an owner-approved hold can pay `invoice.bank_account` once (`resolve_owner_approved_payee` in `rules_engine/rules.py`).
- **Rules-engine check limits:** `C4` (duplicate), `C5`/`C6` (PO), and `C8` (budget) have structural gaps verified in `rules_engine/rules.py` and `rules_engine/db.py`.
- **Manual baseline pending:** `eval/baseline/answers.csv` is still empty and no `eval/baseline/result.md` exists (`eval/baseline/README.md`).

---

## Evaluation Run Snapshot

| Run | Source File | Key Figures | Config / Notes |
|---|---|---|---|
| Rules-only (100 cases) | `eval/results/run_20261230T162628Z/metrics.json` | Decision `98/100`, fraud caught `40/42`, false holds `0/58`, payee safety `100/100` | `git_commit`: `f88f6ac` (`dirty: true`); fixed `extraction_confidence = 0.95` (`C9` not exercised) |
| Text extract, earlier (100 cases) | `eval/results/run_20261231T150302Z/metrics.json` | `76/100` evaluated, `24/100` HTTP `503` failures | `git_commit`: `78ee42f` (`dirty: true`); `delay_seconds: 4.5`, `timeout: 60.0` (no 503 retry) |
| Text extract, later (100 cases) | `eval/results/run_20261231T153155Z/metrics.json` | `100/100` evaluated (`0` failures), required-field `100/100`, `notes_text` `30/100`, decision `98/100`, fraud caught `40/42`, false holds `0/58`, payee safety `100/100` | `git_commit`: `46327f5` (`dirty: true`); `delay_seconds: 5.0`, `timeout: 200.0`; model name not recorded |
| Image extract (48 images) | `eval/results_images/run_20270101T154642Z/metrics.json` | `47/48` succeeded (`1` failed), required-field `47/48` (`clean: 23/24`, `photo: 24/24`), `bank_account` `36/48` (`clean: 15/24`, `photo: 21/24`), `notes_text` `16/48`, injection leak `0/12` | `git_commit`: `908861b` (`dirty: true`); `model_name`: `gemini-3.5-flash-lite` (`user-provided`); extraction only |

## Image Run Details (`eval/results_images/run_20270101T154642Z/`)

- **Dropped-zero `bank_account` misreads (11 images):** every `bank_account` mismatch dropped one zero from the 7-zero run in the 12-digit synthetic account numbers (for example, `'100000001006'` → `'10000001006'`) (`eval/results_images/run_20270101T154642Z/mismatches.md`). By language, strict `bank_account` accuracy was `hi: 5/12`, `en: 10/12`, `mixed: 10/12`, `mr: 11/12` (`metrics.json`).
  - **Inferred from code, not tested:** because image extraction was not sent to `/evaluate`, a misread `bank_account` would be expected to trigger `C7` (`BANK_DETAILS_CHANGED`, `HOLD`) when the supplier is matched (`rules_engine/rules.py`).
- **One extraction failure (cause unknown):** `SYN-076_clean.jpg` (`hi`, `clean`) failed with `ReadError: [WinError 10053] An established connection was aborted by the software in your host machine` (`mismatches.md`). Counted in the strict denominator; root cause is unknown.
- **Caching caveat:** validated HTTP `200` image responses are cached on disk by default (`extraction/extractor.py`), and the API does not expose cache hits (`metrics.json`). `SYN-035_clean.jpg` (`3.6984 ms`) and `SYN-035_photo.jpg` (`4.1601 ms`) in `per_case.csv` are consistent with cache hits, so `http_wall_clock_latency_ms` must not be presented as model latency.

## Earlier 503 Failures (No Causal Claim)

- `eval/results/run_20261231T150302Z/metrics.json` (`git_commit: 78ee42f`, `delay_seconds: 4.5`, `extract_timeout_seconds: 60.0`) recorded `24` HTTP `503` failures out of `100`.
- `eval/results/run_20261231T153155Z/metrics.json` (`git_commit: 46327f5`, `delay_seconds: 5.0`, `extract_timeout_seconds: 200.0`) recorded `0` failures out of `100`.
- Bounded HTTP `503` retry was added at commit `46327f5`, but delay, timeout, and run time also changed, and the metrics files do not record how many retries fired. We therefore **do not claim** that retry caused the drop to `0` failures.

## Rules-Engine Check Limits (Verified from Code)

- **Duplicate check (`C4`, `rules_engine/rules.py`, `rules_engine/db.py`):** hashes `sha256(supplier_key / normalize_invoice_no(invoice_no) / total_paise / invoice_date)`. A 1-paisa difference, a different `invoice_date`, or an unmatched supplier (`"UNKNOWN:" + normalized name`) yields a different hash and bypasses `C4`. `get_existing_fingerprints` checks **all** stored `invoices` rows regardless of decision status (including `HOLD`, `BLOCK`, and `REJECTED`).
- **Weekly budget (`C8`, `rules_engine/rules.py`, `rules_engine/db.py`, `rules_engine/main.py`):** ISO week comes from `received_at.isocalendar()`, not `invoice_date`. Spend sums `payable_paise` for `status IN ("APPROVED", "OWNER_APPROVED", "PAID")` (counted at decision time, not payment time); pending `HOLD` invoices are not reserved until owner approval. Fails only when `spent_paise + total_paise > weekly_limit_paise` (default `200000` INR).
- **PO checks (`C5` & `C6`, `rules_engine/rules.py`):** `C5` verifies only PO existence and supplier ownership — no cumulative balance tracking, no open/closed status, and no block on reusing the same PO across multiple invoices. `C6` allows `abs(total_paise - matched_po.total_paise) <= max(1000, matched_po.total_paise // 100)`. `C1` has no line-item arithmetic check.
- **Other gaps:** `C7` passes if both `bank_account` and `ifsc` are blank/null; `C3` uses `difflib.SequenceMatcher` with threshold `0.85`; `C2` uses 10 English/Latin-script Hindi regexes only (see [INJECTION_REPORT.md](INJECTION_REPORT.md)); `C9` (`< 0.75`) was not exercised in `run_20261230T162628Z`.

## Other Evaluation Caveats

- **Manual baseline pending:** `eval/baseline/answers.csv` has 0 filled rows (20 blank rows) and no `eval/baseline/result.md`. Note also the `spent_before` hint limitation documented in `eval/baseline/README.md`.
- **`/evaluate` latency:** measured in-process via `TestClient` (excludes TCP/HTTP overhead) (`eval/results/run_20261230T162628Z/README.md`, `eval/results/run_20261231T153155Z/README.md`).
- **`notes_text` excluded from headline:** benign remarks and footer text can differ from `gold_invoice.notes_text` (`eval/NOTES.md`, `eval/results_images/run_20270101T154642Z/mismatches.md`).

## Phone photo spot check
- 4 phone photos of synthetic invoices shown on a laptop screen (SYN-018, 023, 025, 026) were sent to /extract by hand. invoice_no, invoice_date, po_number, total_amount, bank_account and ifsc matched the gold values in 4/4 (manual comparison, not a saved eval run). Printed bills were not tested; 4 photos are too few to estimate accuracy.
