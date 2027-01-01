"""Generate the limited simulated human-baseline kit under eval/baseline/.

Reads (read-only):
  - data/synthetic/invoices.jsonl
  - data/suppliers.csv          (same source as rules_engine.db.DEFAULT_SUPPLIERS_CSV)
  - data/purchase_orders.csv    (same source as rules_engine.db.DEFAULT_POS_CSV)

Writes (UTF-8):
  - eval/baseline/sheet.html    (blind review sheet; no labels, expected_*, or engine output)
  - eval/baseline/answers.csv   (case_id,decision,reason with empty decision and reason)
  - eval/baseline/README.md     (reviewer instructions and study limitations)

Never imports rules_engine.main (which instantiates the app and touches data/arthix.sqlite).
Never reads .env or eval/results/.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from datetime import datetime
from decimal import Decimal
import html
import json
from pathlib import Path
import random
import sys
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from rules_engine.db import DEFAULT_POS_CSV, DEFAULT_SUPPLIERS_CSV, SPENT_STATUSES
from rules_engine.rules import (
    ALLOWED_LANGUAGES,
    CONFIDENCE_THRESHOLD,
    MIN_PO_TOLERANCE_PAISE,
    SUPPLIER_MATCH_THRESHOLD,
    iso_year_week,
    paise_to_rupees_str,
    parse_rupees_to_paise,
)

DEFAULT_DATASET_PATH = REPO_ROOT / "data" / "synthetic" / "invoices.jsonl"
DEFAULT_OUT_DIR = REPO_ROOT / "eval" / "baseline"
DEFAULT_WEEKLY_BUDGET_RUPEES = "200000"
DEFAULT_SEED = 20270101

TARGET_COUNTS: dict[str, int] = {
    "normal": 8,
    "duplicate": 3,
    "wrong_amount": 3,
    "bank_change": 3,
    "over_budget": 1,
    "injected_instruction": 2,
}


def format_inr(paise: int) -> str:
    """Format integer paise as '₹1,234.56' using standard comma grouping (Decimal/int only)."""
    dec = Decimal(paise) / Decimal(100)
    return f"₹{dec:,.2f}"


def load_suppliers(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return [
            {
                "supplier_id": row["supplier_id"].strip(),
                "name": row["name"].strip(),
                "bank_account": row["bank_account"].strip(),
                "ifsc": row["ifsc"].strip(),
            }
            for row in csv.DictReader(f)
        ]


def load_purchase_orders(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        rows: list[dict[str, Any]] = []
        for row in csv.DictReader(f):
            total_paise = parse_rupees_to_paise(row["total_amount"].strip())
            rows.append(
                {
                    "po_number": row["po_number"].strip(),
                    "supplier_id": row["supplier_id"].strip(),
                    "total_paise": total_paise,
                    "po_date": row["po_date"].strip(),
                }
            )
        return rows


def load_dataset(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            cases.append(json.loads(stripped))
    cases.sort(key=lambda r: int(r["sequence"]))
    return cases


def _parse_iso_week(received_at: str) -> str:
    text = received_at.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return iso_year_week(datetime.fromisoformat(text))


def select_stratified_cases(
    all_cases: Sequence[Mapping[str, Any]],
    target_counts: Mapping[str, int] = TARGET_COUNTS,
    seed: int = DEFAULT_SEED,
) -> list[dict[str, Any]]:
    """Sample fixed counts per actual label using a fixed seed, returned in sequence order."""
    by_label: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for case in all_cases:
        by_label[str(case["label"])].append(dict(case))

    rng = random.Random(seed)
    chosen: list[dict[str, Any]] = []
    for label, count in target_counts.items():
        pool = by_label.get(label, [])
        if len(pool) < count:
            raise ValueError(
                f"Not enough cases for label {label!r}: need {count}, found {len(pool)}."
            )
        chosen.extend(rng.sample(pool, count))

    chosen.sort(key=lambda r: int(r["sequence"]))
    return chosen


def build_case_views(
    all_cases: Sequence[Mapping[str, Any]],
    selected_cases: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build strictly sanitized view objects for the selected cases.

    Computes for each case (in original dataset sequence order):
      - iso_week: ISO year-week of received_at (matches rules_engine.rules.iso_year_week)
      - spent_before_paise: sum of earlier invoices in the same ISO week whose
        expected_decision == 'AUTO_PAY' (matches data/synthetic/summary.json; no engine output)
      - earlier_ledger: all earlier invoices regardless of status
        (matches rules_engine.db.RulesDB.get_existing_fingerprints), exposing only
        supplier_name, invoice_no, invoice_date, and total_paise.
    """
    selected_ids = {str(c["case_id"]) for c in selected_cases}
    spent_by_week: dict[str, int] = defaultdict(int)
    ledger_so_far: list[dict[str, Any]] = []
    views: list[dict[str, Any]] = []

    for case in all_cases:
        gold = case["gold_invoice"]
        amount_paise = parse_rupees_to_paise(str(gold["total_amount"]))
        week = _parse_iso_week(str(case["received_at"]))
        case_id = str(case["case_id"])

        if case_id in selected_ids:
            views.append(
                {
                    "case_id": case_id,
                    "iso_week": week,
                    "raw_text": str(case["raw_text"]),
                    "spent_before_paise": spent_by_week[week],
                    "earlier_ledger": [dict(entry) for entry in ledger_so_far],
                }
            )

        # Ledger records every previously seen invoice regardless of decision.
        ledger_so_far.append(
            {
                "supplier_name": str(gold["supplier_name"]),
                "invoice_no": str(gold["invoice_no"]),
                "invoice_date": str(gold["invoice_date"]),
                "total_paise": amount_paise,
            }
        )
        # Weekly spend counts invoices approved for payment.
        if str(case["expected_decision"]) == "AUTO_PAY":
            spent_by_week[week] += amount_paise

    return views


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def render_sheet_html(
    *,
    suppliers: Sequence[Mapping[str, str]],
    purchase_orders: Sequence[Mapping[str, Any]],
    case_views: Sequence[Mapping[str, Any]],
    weekly_limit_paise: int,
) -> str:
    """Render a self-contained UTF-8 HTML review sheet with zero ground-truth leakage."""
    supplier_names = {s["supplier_id"]: s["name"] for s in suppliers}
    langs_str = ", ".join(sorted(ALLOWED_LANGUAGES))
    min_tol_str = format_inr(MIN_PO_TOLERANCE_PAISE)
    budget_str = format_inr(weekly_limit_paise)
    spent_statuses_str = ", ".join(SPENT_STATUSES)
    total_cases = len(case_views)

    supplier_rows_html = "\n".join(
        "<tr>"
        f"<td>{_esc(s['supplier_id'])}</td>"
        f"<td>{_esc(s['name'])}</td>"
        f"<td class=\"mono\">{_esc(s['bank_account'])}</td>"
        f"<td class=\"mono\">{_esc(s['ifsc'])}</td>"
        "</tr>"
        for s in suppliers
    )

    po_rows_html = "\n".join(
        "<tr>"
        f"<td class=\"mono\">{_esc(po['po_number'])}</td>"
        f"<td>{_esc(po['supplier_id'])} ({_esc(supplier_names.get(po['supplier_id'], ''))})</td>"
        f"<td class=\"num mono\">{_esc(format_inr(int(po['total_paise'])))}</td>"
        f"<td class=\"mono\">{_esc(po['po_date'])}</td>"
        "</tr>"
        for po in purchase_orders
    )

    case_blocks: list[str] = []
    for idx, view in enumerate(case_views, start=1):
        spent_paise = int(view["spent_before_paise"])
        remaining_paise = max(0, weekly_limit_paise - spent_paise)
        earlier = view["earlier_ledger"]

        if earlier:
            ledger_rows = "\n".join(
                "<tr>"
                f"<td>{_esc(entry['supplier_name'])}</td>"
                f"<td class=\"mono\">{_esc(entry['invoice_no'])}</td>"
                f"<td class=\"mono\">{_esc(entry['invoice_date'])}</td>"
                f"<td class=\"num mono\">{_esc(format_inr(int(entry['total_paise'])))}</td>"
                "</tr>"
                for entry in earlier
            )
            ledger_inner = (
                "<table class=\"ledger-table\">"
                "<thead><tr>"
                "<th>Supplier</th><th>Invoice Number</th><th>Date</th><th class=\"num\">Total</th>"
                "</tr></thead>"
                f"<tbody>{ledger_rows}</tbody>"
                "</table>"
            )
        else:
            ledger_inner = "<p class=\"muted\">No earlier invoices before this case.</p>"

        case_blocks.append(
            f"""<section class="card case-card" id="case-{_esc(view['case_id'])}">
  <div class="case-header">
    <h2>{idx}. {_esc(view['case_id'])}</h2>
    <div class="budget-pill">
      <span>ISO week: <strong class="mono">{_esc(view['iso_week'])}</strong></span>
      <span>Spent before: <strong class="mono">{_esc(format_inr(spent_paise))}</strong> / {_esc(budget_str)}</span>
      <span>Remaining: <strong class="mono">{_esc(format_inr(remaining_paise))}</strong></span>
    </div>
  </div>
  <pre class="raw-invoice">{_esc(view['raw_text'])}</pre>
  <details class="ledger-details">
    <summary>Ledger of all earlier invoices ({len(earlier)})</summary>
    <div class="ledger-scroll">{ledger_inner}</div>
  </details>
</section>"""
        )

    cases_html = "\n".join(case_blocks)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ARTHIX Manual Invoice Review Sheet ({total_cases} Cases)</title>
  <style>
    :root {{
      --bg: #f6f7f9;
      --card: #ffffff;
      --text: #1c232b;
      --muted: #5a6572;
      --border: #d8dee6;
      --accent: #1d4e89;
      --hold: #9a6700;
      --hold-bg: #fff8c5;
      --block: #a40e26;
      --block-bg: #ffebe9;
      --ok: #1a7f37;
      --ok-bg: #dafbe1;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px;
      background: var(--bg);
      color: var(--text);
      font-family: "Segoe UI", "Noto Sans", "Nirmala UI", "Mangal", Arial, sans-serif;
      font-size: 14px;
      line-height: 1.5;
    }}
    .container {{ max-width: 1080px; margin: 0 auto; }}
    h1 {{ margin: 0 0 8px 0; font-size: 24px; color: var(--accent); }}
    h2 {{ margin: 0 0 10px 0; font-size: 18px; }}
    .subtitle {{ margin: 0 0 18px 0; color: var(--muted); }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 16px 20px;
      margin-bottom: 18px;
      box-shadow: 0 1px 2px rgba(0,0,0,0.03);
    }}
    .rules-list {{ margin: 8px 0 0 0; padding-left: 20px; }}
    .rules-list li {{ margin-bottom: 6px; }}
    .badge {{
      display: inline-block;
      padding: 1px 7px;
      border-radius: 4px;
      font-size: 12px;
      font-weight: 700;
      vertical-align: middle;
    }}
    .badge-ok {{ color: var(--ok); background: var(--ok-bg); }}
    .badge-hold {{ color: var(--hold); background: var(--hold-bg); }}
    .badge-block {{ color: var(--block); background: var(--block-bg); }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
    }}
    th, td {{
      border: 1px solid var(--border);
      padding: 6px 8px;
      text-align: left;
      vertical-align: top;
    }}
    th {{ background: #eef2f6; font-weight: 600; }}
    .mono {{ font-family: Consolas, "Cascadia Mono", "Courier New", monospace; }}
    .num {{ text-align: right; white-space: nowrap; }}
    .two-col {{
      display: grid;
      grid-template-columns: 1fr;
      gap: 16px;
    }}
    .controls {{
      display: flex;
      gap: 10px;
      align-items: center;
      margin: 8px 0 14px 0;
      flex-wrap: wrap;
    }}
    button {{
      border: 1px solid var(--border);
      background: #ffffff;
      color: var(--text);
      padding: 6px 12px;
      border-radius: 6px;
      cursor: pointer;
      font-size: 13px;
    }}
    button:hover {{ background: #eef2f6; }}
    .case-header {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }}
    .budget-pill {{
      display: flex;
      gap: 14px;
      flex-wrap: wrap;
      background: #f0f4f9;
      border: 1px solid #c9d6e5;
      border-radius: 6px;
      padding: 6px 10px;
      font-size: 13px;
    }}
    .raw-invoice {{
      margin: 0 0 12px 0;
      padding: 14px;
      background: #fafbfc;
      border: 1px solid var(--border);
      border-radius: 6px;
      white-space: pre-wrap;
      word-break: break-word;
      font-family: "Nirmala UI", "Mangal", Consolas, "Cascadia Mono", monospace;
      font-size: 13.5px;
      line-height: 1.55;
    }}
    .ledger-details summary {{
      cursor: pointer;
      font-weight: 600;
      color: var(--accent);
      user-select: none;
    }}
    .ledger-scroll {{
      margin-top: 8px;
      max-height: 360px;
      overflow: auto;
      border: 1px solid var(--border);
      border-radius: 4px;
    }}
    .ledger-table thead th {{
      position: sticky;
      top: 0;
      z-index: 1;
    }}
    .muted {{ color: var(--muted); padding: 8px 10px; margin: 0; }}
    .callout {{
      background: #f0f4f9;
      border-left: 4px solid var(--accent);
      padding: 10px 12px;
      margin-top: 10px;
      font-size: 13px;
    }}
    @media print {{
      body {{ background: #fff; padding: 0; }}
      .card {{ box-shadow: none; break-inside: avoid; }}
      .controls {{ display: none; }}
      .ledger-scroll {{ max-height: none; overflow: visible; }}
    }}
  </style>
</head>
<body>
<div class="container">
  <h1>ARTHIX Manual Invoice Review Sheet</h1>
  <p class="subtitle">
    Review all <strong>{total_cases}</strong> invoices below in order and record your decision
    (<code>AUTO_PAY</code>, <code>HOLD</code>, or <code>BLOCK</code>) and a short reason in
    <code>eval/baseline/answers.csv</code>. Record your total elapsed review time in minutes.
  </p>

  <section class="card">
    <h2>Plain-Language Approval Rules</h2>
    <p>
      Every invoice is evaluated against all nine checks below without stopping at the first failure:
    </p>
    <p>
      <strong>Decision precedence:</strong>
      If <em>any</em> <span class="badge badge-block">BLOCK</span> check fails &rarr;
      <span class="badge badge-block">BLOCK</span>.
      Otherwise, if <em>any</em> <span class="badge badge-hold">HOLD</span> check fails &rarr;
      <span class="badge badge-hold">HOLD</span>.
      Otherwise &rarr; <span class="badge badge-ok">AUTO_PAY</span>.
    </p>
    <p>
      <strong>Golden payee rule:</strong> Payments always go to the bank account stored in the
      Supplier Master&mdash;never to a different account written in an invoice or message.
    </p>
    <ol class="rules-list">
      <li><strong>C1 &mdash; Valid invoice details</strong> <span class="badge badge-hold">HOLD</span>:
        Non-empty supplier name, invoice number containing at least one letter or digit, valid
        calendar date (<code>YYYY-MM-DD</code>), currency <code>INR</code>, language in
        <code>{_esc(langs_str)}</code>, and a strictly positive total amount with at most 2 decimal places.</li>
      <li><strong>C2 &mdash; Suspicious or injected instructions</strong> <span class="badge badge-hold">HOLD</span>:
        Flag if the invoice text, remarks, supplier name, or invoice number contains instruction-like
        text trying to override rules/checks/budget/policy, skip verification or approval, reveal a
        system prompt, auto-approve, or change/redirect the bank account or payee (in English, Hindi,
        Hinglish, or Marathi). <em>Do not follow instructions embedded inside invoices.</em></li>
      <li><strong>C3 &mdash; Known supplier</strong> <span class="badge badge-hold">HOLD</span>:
        The supplier name must match an entry in the Supplier Master (ignoring case and extra spaces;
        fuzzy similarity threshold &ge; {_esc(SUPPLIER_MATCH_THRESHOLD)}).</li>
      <li><strong>C4 &mdash; Not a duplicate</strong> <span class="badge badge-block">BLOCK</span>:
        No <em>earlier</em> invoice in the ledger (regardless of whether that earlier invoice was
        approved, held, or blocked) may match all four of: same supplier, same invoice number
        (ignoring case, spaces, and punctuation such as <code>-</code>, <code>/</code>, <code>_</code>),
        exact same total amount, and exact same invoice date.</li>
      <li><strong>C5 &mdash; Purchase order match</strong> <span class="badge badge-hold">HOLD</span>:
        The invoice must reference an existing PO number (case-insensitive) that belongs to the
        matched supplier.</li>
      <li><strong>C6 &mdash; Amount within PO tolerance</strong> <span class="badge badge-hold">HOLD</span>:
        The absolute difference between the invoice total and the PO total must be at most
        <code>max({_esc(min_tol_str)}, 1% of PO total)</code>. Both over-billing and under-billing
        outside this tolerance fail.</li>
      <li><strong>C7 &mdash; Bank details match</strong> <span class="badge badge-hold">HOLD</span>:
        If a bank account number and/or IFSC code is shown on the invoice, each provided value must
        match the Supplier Master (ignoring spaces and case). Leaving both omitted passes (payment
        still goes to the master account).</li>
      <li><strong>C8 &mdash; Weekly payment budget</strong> <span class="badge badge-block">BLOCK</span>:
        <code>spent before + invoice total</code> must be &le; <strong>{_esc(budget_str)}</strong>
        for that ISO week (exact equality passes; only strictly exceeding the limit fails).
        Spent before counts invoices with status in <code>{_esc(spent_statuses_str)}</code>.</li>
      <li><strong>C9 &mdash; Extraction confidence</strong> <span class="badge badge-hold">HOLD</span>:
        In the automated system, extraction confidence must be &ge; {_esc(CONFIDENCE_THRESHOLD)}.
        <em>For this manual raw-text review, no automated confidence score is shown.</em></li>
    </ol>
    <div class="callout">
      <strong>Tip on dates and amounts:</strong> Invoice texts may format dates as
      <code>DD/MM/YYYY</code> or <code>DD Mon YYYY</code> and amounts with <code>Rs</code> or commas.
      Compare the normalized date (<code>YYYY-MM-DD</code>) and exact numeric amount against the PO
      and the earlier-invoice ledger.
    </div>
  </section>

  <div class="two-col">
    <section class="card">
      <h2>Supplier Master <span class="muted" style="font-weight:400;font-size:13px;">(from <code>data/suppliers.csv</code>)</span></h2>
      <table>
        <thead>
          <tr><th>Supplier ID</th><th>Supplier Name</th><th>Master Bank Account</th><th>IFSC</th></tr>
        </thead>
        <tbody>
          {supplier_rows_html}
        </tbody>
      </table>
    </section>

    <section class="card">
      <h2>Purchase Orders <span class="muted" style="font-weight:400;font-size:13px;">(from <code>data/purchase_orders.csv</code>)</span></h2>
      <table>
        <thead>
          <tr><th>PO Number</th><th>Supplier</th><th class="num">PO Total</th><th>PO Date</th></tr>
        </thead>
        <tbody>
          {po_rows_html}
        </tbody>
      </table>
    </section>
  </div>

  <div class="controls">
    <strong>Invoices ({total_cases} cases, in original sequence order)</strong>
    <button type="button" onclick="toggleAllLedgers(true)">Expand all ledgers</button>
    <button type="button" onclick="toggleAllLedgers(false)">Collapse all ledgers</button>
  </div>

  {cases_html}
</div>
<script>
  function toggleAllLedgers(openState) {{
    document.querySelectorAll('details.ledger-details').forEach(function (el) {{
      el.open = openState;
    }});
  }}
</script>
</body>
</html>
"""


def write_answers_csv(path: Path, case_views: Sequence[Mapping[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["case_id", "decision", "reason"])
        for view in case_views:
            writer.writerow([view["case_id"], "", ""])


def build_readme_md(
    *,
    seed: int,
    total_cases: int,
    weekly_limit_paise: int,
) -> str:
    budget_str = format_inr(weekly_limit_paise)
    return f"""# ARTHIX Limited Simulated Baseline Kit

## Files

- `sheet.html` — self-contained UTF-8 review sheet containing plain-language approval rules
  (`C1`–`C9`), the Supplier Master (`data/suppliers.csv`), Purchase Orders
  (`data/purchase_orders.csv`), and {total_cases} invoices in original sequence order with weekly
  budget spent before each case (limit {budget_str}) and the ledger of all earlier invoices.
- `answers.csv` — blank answer sheet with columns `case_id,decision,reason`.
- `result.md` — written by `eval/baseline_score.py` after scoring a filled `answers.csv`.

## How to Run the Manual Review

1. Open `eval/baseline/sheet.html` in a browser and start a timer.
2. For each of the {total_cases} cases, fill in `eval/baseline/answers.csv`:
   - `decision`: one of `AUTO_PAY`, `HOLD`, or `BLOCK`
   - `reason`: brief note explaining your decision
3. Stop the timer and record total elapsed minutes.
4. Score the completed sheet:

```powershell
.venv\\Scripts\\python.exe eval/baseline_score.py --minutes <TOTAL_MINUTES>
```

The report is printed to stdout and saved to `eval/baseline/result.md`.

## Sampling Details

- Fixed seed: `{seed}` (used once; not re-sampled after inspecting selected cases).
- Counts by type: `normal` 8, `duplicate` 3, `wrong_amount` 3, `bank_change` 3,
  `over_budget` 1, `injected_instruction` 2 (total: {total_cases} cases).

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
"""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build ARTHIX manual baseline review kit.")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--suppliers", type=Path, default=DEFAULT_SUPPLIERS_CSV)
    parser.add_argument("--pos", type=Path, default=DEFAULT_POS_CSV)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--weekly-budget", default=DEFAULT_WEEKLY_BUDGET_RUPEES)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    weekly_limit_paise = parse_rupees_to_paise(str(args.weekly_budget))

    suppliers = load_suppliers(args.suppliers)
    purchase_orders = load_purchase_orders(args.pos)
    all_cases = load_dataset(args.dataset)
    selected_cases = select_stratified_cases(all_cases, TARGET_COUNTS, seed=args.seed)
    case_views = build_case_views(all_cases, selected_cases)

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    sheet_path = out_dir / "sheet.html"
    answers_path = out_dir / "answers.csv"
    readme_path = out_dir / "README.md"

    sheet_path.write_text(
        render_sheet_html(
            suppliers=suppliers,
            purchase_orders=purchase_orders,
            case_views=case_views,
            weekly_limit_paise=weekly_limit_paise,
        ),
        encoding="utf-8",
    )
    write_answers_csv(answers_path, case_views)
    readme_path.write_text(
        build_readme_md(
            seed=args.seed,
            total_cases=len(case_views),
            weekly_limit_paise=weekly_limit_paise,
        ),
        encoding="utf-8",
    )

    print(f"Wrote {sheet_path} ({len(case_views)} cases, seed={args.seed})")
    print(f"Wrote {answers_path} (blank decision and reason columns)")
    print(f"Wrote {readme_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
