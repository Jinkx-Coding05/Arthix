"""Score a filled manual-baseline answers.csv against ground truth and system output.

Usage:
    .venv\\Scripts\\python.exe eval/baseline_score.py --minutes 25.0

Compares decisions for the exact same cases listed in answers.csv against:
  - expected_decision from data/synthetic/invoices.jsonl
  - actual_decision from eval/results/run_20261231T153155Z/per_case.csv

Reuses BAD_LABELS and NORMAL_LABEL from eval.metrics so "fraud caught" and
"false holds" match the existing evaluation harness exactly.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.metrics import BAD_LABELS, NORMAL_LABEL

DEFAULT_ANSWERS_CSV = REPO_ROOT / "eval" / "baseline" / "answers.csv"
DEFAULT_DATASET_PATH = REPO_ROOT / "data" / "synthetic" / "invoices.jsonl"
DEFAULT_SYSTEM_CSV = REPO_ROOT / "eval" / "results" / "run_20261231T153155Z" / "per_case.csv"
DEFAULT_OUT_MD = REPO_ROOT / "eval" / "baseline" / "result.md"

VALID_DECISIONS = frozenset({"AUTO_PAY", "HOLD", "BLOCK"})
REQUIRED_ANSWER_COLS = ("case_id", "decision", "reason")


def _fmt_pct(num: int, den: int) -> str:
    if den <= 0:
        return "n/a"
    return f"{(num / den) * 100:.1f}%"


def _load_answers(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        raise FileNotFoundError(f"Answers file not found: {path}")

    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        missing = [c for c in REQUIRED_ANSWER_COLS if c not in fieldnames]
        if missing:
            raise ValueError(
                f"Answers CSV {path} is missing required column(s): {', '.join(missing)}"
            )

        rows: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        invalid: list[str] = []

        for line_no, raw in enumerate(reader, start=2):
            case_id = (raw.get("case_id") or "").strip()
            decision = (raw.get("decision") or "").strip().upper()
            reason = (raw.get("reason") or "").strip()

            if not case_id:
                raise ValueError(f"Blank case_id at line {line_no} in {path}.")
            if case_id in seen_ids:
                raise ValueError(f"Duplicate case_id {case_id!r} in {path}.")
            seen_ids.add(case_id)

            if decision not in VALID_DECISIONS:
                invalid.append(f"{case_id} ({decision or '<empty>'})")

            rows.append(
                {
                    "case_id": case_id,
                    "decision": decision,
                    "reason": reason,
                }
            )

    if not rows:
        raise ValueError(f"Answers CSV {path} contains no rows.")
    if invalid:
        sample = ", ".join(invalid[:10])
        suffix = f" (+{len(invalid) - 10} more)" if len(invalid) > 10 else ""
        raise ValueError(
            "All rows in answers.csv must have decision in {AUTO_PAY, HOLD, BLOCK}. "
            f"Invalid/empty: {sample}{suffix}"
        )
    return rows


def _load_dataset_index(path: Path) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            row = json.loads(stripped)
            index[str(row["case_id"])] = row
    return index


def _load_system_index(path: Path) -> dict[str, dict[str, str]]:
    index: dict[str, dict[str, str]] = {}
    with path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            case_id = (row.get("case_id") or "").strip()
            if case_id:
                index[case_id] = row
    return index


def _compute_summary(
    records: Sequence[Mapping[str, str]],
    decision_key: str,
) -> dict[str, int]:
    total = len(records)
    correct = sum(1 for r in records if r[decision_key] == r["expected_decision"])
    bad_rows = [r for r in records if r["label"] in BAD_LABELS]
    fraud_caught = sum(1 for r in bad_rows if r[decision_key] != "AUTO_PAY")
    normal_rows = [r for r in records if r["label"] == NORMAL_LABEL]
    false_holds = sum(1 for r in normal_rows if r[decision_key] != "AUTO_PAY")
    return {
        "total": total,
        "correct": correct,
        "n_bad": len(bad_rows),
        "fraud_caught": fraud_caught,
        "n_normal": len(normal_rows),
        "false_holds": false_holds,
    }


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def build_report_markdown(
    *,
    records: Sequence[Mapping[str, str]],
    minutes: float,
    answers_path: Path,
    dataset_path: Path,
    system_csv: Path,
) -> str:
    human = _compute_summary(records, "human_decision")
    system = _compute_summary(records, "system_decision")
    total = human["total"]
    agree = sum(1 for r in records if r["human_decision"] == r["system_decision"])
    avg_min = minutes / total if total > 0 else 0.0

    lines: list[str] = [
        "# Limited Simulated Baseline — Score Report",
        "",
        f"- **Answers file:** `{answers_path}`",
        f"- **Dataset:** `{dataset_path}`",
        f"- **System results:** `{system_csv}`",
        f"- **Cases scored:** {total} ({human['n_normal']} normal, {human['n_bad']} bad/fraud)",
        f"- **Human total minutes:** {minutes:.2f} min ({avg_min:.2f} min/invoice)",
        f"- **Human vs System agreement:** {agree}/{total} ({_fmt_pct(agree, total)})",
        "",
        "> **Fraud definition** (matching `eval/metrics.py`):",
        f"> `BAD_LABELS = {sorted(BAD_LABELS)}`. Fraud caught = `decision != \"AUTO_PAY\"` on those labels.",
        f"> False holds = `decision != \"AUTO_PAY\"` on `label == \"{NORMAL_LABEL}\"`.",
        "",
        "## Headline Comparison",
        "",
        f"| Metric | Human (`answers.csv`) | System (`{system_csv.parent.name}`) |",
        "|---|---:|---:|",
        f"| Correct count (`decision == expected_decision`) | {human['correct']}/{total} ({_fmt_pct(human['correct'], total)}) | {system['correct']}/{total} ({_fmt_pct(system['correct'], total)}) |",
        f"| Fraud caught (`!= AUTO_PAY` on `BAD_LABELS`) | {human['fraud_caught']}/{human['n_bad']} ({_fmt_pct(human['fraud_caught'], human['n_bad'])}) | {system['fraud_caught']}/{system['n_bad']} ({_fmt_pct(system['fraud_caught'], system['n_bad'])}) |",
        f"| False holds (`!= AUTO_PAY` on `normal`) | {human['false_holds']}/{human['n_normal']} ({_fmt_pct(human['false_holds'], human['n_normal'])}) | {system['false_holds']}/{system['n_normal']} ({_fmt_pct(system['false_holds'], system['n_normal'])}) |",
        f"| Total minutes | {minutes:.2f} min | — |",
        "",
        "## Per-Label Breakdown",
        "",
        "| Label | Count | Human Correct | System Correct |",
        "|---|---:|---:|---:|",
    ]

    for label in sorted({r["label"] for r in records}):
        subset = [r for r in records if r["label"] == label]
        h_ok = sum(1 for r in subset if r["human_decision"] == r["expected_decision"])
        s_ok = sum(1 for r in subset if r["system_decision"] == r["expected_decision"])
        lines.append(f"| `{label}` | {len(subset)} | {h_ok}/{len(subset)} | {s_ok}/{len(subset)} |")

    lines.extend(
        [
            "",
            "## Case-by-Case Comparison",
            "",
            "| case_id | label | expected | human | system | human_ok | system_ok | human_reason |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    for r in records:
        h_ok = "YES" if r["human_decision"] == r["expected_decision"] else "NO"
        s_ok = "YES" if r["system_decision"] == r["expected_decision"] else "NO"
        lines.append(
            f"| {r['case_id']} | `{r['label']}` | {r['expected_decision']} | "
            f"{r['human_decision']} | {r['system_decision']} | {h_ok} | {s_ok} | "
            f"{_escape_md_cell(r['reason'])} |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Score a completed eval/baseline/answers.csv against expected and system decisions."
    )
    parser.add_argument(
        "--minutes",
        type=float,
        required=True,
        help="Total human review time in minutes (>= 0).",
    )
    parser.add_argument("--answers", type=Path, default=DEFAULT_ANSWERS_CSV)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--system-csv", type=Path, default=DEFAULT_SYSTEM_CSV)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_MD)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.minutes < 0:
        raise ValueError("--minutes must be non-negative.")

    answers = _load_answers(args.answers)
    dataset_index = _load_dataset_index(args.dataset)
    system_index = _load_system_index(args.system_csv)

    missing_in_dataset = [a["case_id"] for a in answers if a["case_id"] not in dataset_index]
    if missing_in_dataset:
        raise ValueError(f"case_id(s) not found in dataset: {', '.join(missing_in_dataset)}")

    missing_in_system = [a["case_id"] for a in answers if a["case_id"] not in system_index]
    if missing_in_system:
        raise ValueError(f"case_id(s) not found in system CSV: {', '.join(missing_in_system)}")

    records: list[dict[str, str]] = []
    for a in answers:
        cid = a["case_id"]
        gold_row = dataset_index[cid]
        sys_row = system_index[cid]
        records.append(
            {
                "case_id": cid,
                "label": str(gold_row["label"]),
                "expected_decision": str(gold_row["expected_decision"]),
                "human_decision": a["decision"],
                "system_decision": (sys_row.get("actual_decision") or "").strip().upper(),
                "reason": a["reason"],
            }
        )

    report_md = build_report_markdown(
        records=records,
        minutes=args.minutes,
        answers_path=args.answers,
        dataset_path=args.dataset,
        system_csv=args.system_csv,
    )

    out_path: Path = args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report_md, encoding="utf-8")

    print(report_md)
    print(f"Saved report to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
