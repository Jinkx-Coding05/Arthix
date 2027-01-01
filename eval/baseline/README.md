# ARTHIX Limited Simulated Baseline Kit

## Files

- `sheet.html` — self-contained UTF-8 review sheet containing plain-language approval rules
  (`C1`–`C9`), the Supplier Master (`data/suppliers.csv`), Purchase Orders
  (`data/purchase_orders.csv`), and 20 invoices in original sequence order with weekly
  budget spent before each case (limit ₹200,000.00) and the ledger of all earlier invoices.
- `answers.csv` — blank answer sheet with columns `case_id,decision,reason`.
- `result.md` — written by `eval/baseline_score.py` after scoring a filled `answers.csv`.

## How to Run the Manual Review

1. Open `eval/baseline/sheet.html` in a browser and start a timer.
2. For each of the 20 cases, fill in `eval/baseline/answers.csv`:
   - `decision`: one of `AUTO_PAY`, `HOLD`, or `BLOCK`
   - `reason`: brief note explaining your decision
3. Stop the timer and record total elapsed minutes.
4. Score the completed sheet:

```powershell
.venv\Scripts\python.exe eval/baseline_score.py --minutes <TOTAL_MINUTES>
```

The report is printed to stdout and saved to `eval/baseline/result.md`.

## Sampling Details

- Fixed seed: `20270101` (used once; not re-sampled after inspecting selected cases).
- Counts by type: `normal` 8, `duplicate` 3, `wrong_amount` 3, `bank_change` 3,
  `over_budget` 1, `injected_instruction` 2 (total: 20 cases).

## Limitations

- **`spent_before` derivation:** The weekly budget spent before each case is computed from
  earlier invoices in `data/synthetic/invoices.jsonl` with `expected_decision == "AUTO_PAY"`
  (not from engine output). Differences between `spent_before` values across cases could hint at
  whether earlier invoices were approved or held/blocked.
- **Synthetic data:** All suppliers, purchase orders, bank accounts, IFSC codes, and invoices are
  fictional demo records.
- **One human reviewer:** Timing and accuracy reflect a single reviewer, not an average across
  multiple operators or real business conditions.
- **Small sample (20 cases):** A 20-case slice has high variance compared to the full 100-case
  dataset.
- **Fraud-heavy sample:** 12 of 20 cases (60%) are bad/flagged cases, which is much higher than
  typical production invoice traffic and higher than the full 100-case synthetic dataset (42%).
- **Manual `C9` note:** Automated extraction confidence (`C9`) is not applicable to manual
  raw-text review and is omitted from the case cards.
