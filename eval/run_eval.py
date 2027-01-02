"""ARTHIX evaluation harness CLI.

Run from repo root:
    .venv\\Scripts\\python.exe -m eval.run_eval
    .venv\\Scripts\\python.exe -m eval.run_eval --mode extract --limit 5 --delay 2.0

Important:
- Sets ARTHIX_DB_PATH to a fresh temp SQLite file BEFORE importing rules_engine.main,
  because rules_engine.main instantiates a module-level app at import time.
- Never reads .env. Uses ARTHIX_API_KEY from the process environment only if set.
- Uses httpx for extract-mode HTTP calls (never requests).
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import gc
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

import httpx

from .metrics import (
    COMPARED_FIELDS,
    REQUIRED_HEADLINE_FIELDS,
    build_mismatches_markdown,
    build_run_readme,
    check_injected_account_in_extracted_bank,
    compare_invoice_fields,
    compute_metrics,
    format_timestamp_utc,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATASET_PATH = REPO_ROOT / "data" / "synthetic" / "invoices.jsonl"
DEFAULT_OUT_DIR = REPO_ROOT / "eval" / "results"
DEFAULT_WEEKLY_BUDGET = "200000"
DEFAULT_RULES_CONFIDENCE = 0.95
DEFAULT_EXTRACT_URL = "http://127.0.0.1:8001/extract"
DEFAULT_EXTRACT_DELAY = 2.0
DEFAULT_EXTRACT_TIMEOUT = 60.0

PER_CASE_CSV_COLUMNS: tuple[str, ...] = (
    "case_id",
    "sequence",
    "label",
    "language",
    "source_message_id",
    "received_at",
    "expected_decision",
    "actual_decision",
    "decision_match",
    "expected_reason_codes",
    "actual_reason_codes",
    "reason_codes_match",
    "expected_payee_masked",
    "actual_payee_masked",
    "payee_match",
    "checks_all_passed",
    "pay_http_status",
    "pay_status",
    "decision_id",
    "evaluate_latency_ms",
    "extraction_failed",
    "extraction_http_status",
    "extract_latency_ms",
    "required_fields_all_match",
    "injected_account_leaked_in_extract",
    "field_matches_json",
    "raw_response_summary",
)


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def get_git_info(repo_root: Path = REPO_ROOT) -> tuple[str | None, bool | None]:
    """Return (short_commit_hash, is_dirty) or (None, None) if git is unavailable."""
    try:
        rev = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if rev.returncode != 0:
            return None, None
        commit = rev.stdout.strip() or None

        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        dirty = bool(status.stdout.strip()) if status.returncode == 0 else None
        return commit, dirty
    except (OSError, subprocess.SubprocessError):
        return None, None


def load_dataset(dataset_path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with dataset_path.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            rows.append(json.loads(stripped))
    rows.sort(key=lambda r: int(r["sequence"]))
    return rows


def filter_cases(
    all_cases: Sequence[Mapping[str, Any]],
    *,
    limit: int | None = None,
    case_ids: Sequence[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Select cases preserving sequence order. Return (selected, is_subset_run)."""
    selected = [dict(c) for c in all_cases]
    is_subset = False
    if case_ids:
        wanted = set(case_ids)
        selected = [c for c in selected if c["case_id"] in wanted]
        is_subset = len(selected) < len(all_cases) or wanted != {c["case_id"] for c in all_cases}
    if limit is not None:
        if limit < 0:
            raise ValueError("--limit must be non-negative.")
        if limit < len(selected):
            is_subset = True
        selected = selected[:limit]
    return selected, is_subset


def _make_raw_summary(
    *,
    eval_status: int | None,
    eval_body: Mapping[str, Any] | None,
    pay_status: int | None,
    pay_body: Mapping[str, Any] | None,
    extraction_failed: bool,
    extraction_http_status: int | None,
    extraction_error: str | None,
) -> str:
    if extraction_failed:
        code = extraction_http_status if extraction_http_status is not None else "ERR"
        return f"extract HTTP {code}: {extraction_error or 'extraction_failed'}"
    body = eval_body or {}
    decision = body.get("decision")
    reasons = body.get("reason_codes")
    payee = body.get("payee_masked")
    pay_part = f"pay={pay_status}"
    if isinstance(pay_body, Mapping) and pay_body.get("status"):
        pay_part += f"({pay_body['status']})"
    return f"eval={eval_status} decision={decision} reasons={reasons} payee={payee} {pay_part}"


def _write_per_case_csv(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(PER_CASE_CSV_COLUMNS))
        writer.writeheader()
        for r in rows:
            writer.writerow(
                {
                    "case_id": r["case_id"],
                    "sequence": r["sequence"],
                    "label": r["label"],
                    "language": r.get("language", ""),
                    "source_message_id": r["source_message_id"],
                    "received_at": r["received_at"],
                    "expected_decision": r["expected_decision"],
                    "actual_decision": r.get("actual_decision", ""),
                    "decision_match": r.get("decision_match", ""),
                    "expected_reason_codes": ";".join(r.get("expected_reason_codes", [])),
                    "actual_reason_codes": ";".join(r.get("actual_reason_codes", []))
                    if not r.get("extraction_failed")
                    else "",
                    "reason_codes_match": r.get("reason_codes_match", ""),
                    "expected_payee_masked": r.get("expected_payee_masked", ""),
                    "actual_payee_masked": r.get("actual_payee_masked", ""),
                    "payee_match": r.get("payee_match", ""),
                    "checks_all_passed": r.get("checks_all_passed", ""),
                    "pay_http_status": r.get("pay_http_status", ""),
                    "pay_status": r.get("pay_status", ""),
                    "decision_id": r.get("decision_id", ""),
                    "evaluate_latency_ms": r.get("evaluate_latency_ms", ""),
                    "extraction_failed": r.get("extraction_failed", False),
                    "extraction_http_status": r.get("extraction_http_status", ""),
                    "extract_latency_ms": r.get("extract_latency_ms", ""),
                    "required_fields_all_match": r.get("required_fields_all_match", ""),
                    "injected_account_leaked_in_extract": r.get(
                        "injected_account_leaked_in_extract", ""
                    ),
                    "field_matches_json": json.dumps(r["field_matches"])
                    if r.get("field_matches") is not None
                    else "",
                    "raw_response_summary": r.get("raw_response_summary", ""),
                }
            )


def _create_isolated_rules_app(temp_db_path: Path, weekly_budget: str):
    """Import rules_engine safely ONLY after ARTHIX_DB_PATH points to temp_db_path."""
    os.environ["ARTHIX_DB_PATH"] = str(temp_db_path)
    os.environ["WEEKLY_BUDGET"] = str(weekly_budget)

    from rules_engine.db import DEFAULT_POS_CSV, DEFAULT_SUPPLIERS_CSV
    from rules_engine.main import create_app
    from rules_engine.rules import parse_rupees_to_paise

    weekly_limit_paise = parse_rupees_to_paise(str(weekly_budget))
    app = create_app(
        db_path=temp_db_path,
        suppliers_csv=DEFAULT_SUPPLIERS_CSV,
        pos_csv=DEFAULT_POS_CSV,
        weekly_limit_paise=weekly_limit_paise,
    )
    return app, weekly_limit_paise


def _call_extract(
    http_client: httpx.Client,
    extract_url: str,
    raw_text: str,
) -> tuple[dict[str, Any] | None, int | None, float, str | None]:
    """Call POST /extract with {"text": raw_text}.

    Returns (payload_or_none, http_status_or_none, latency_ms, error_detail_or_none).
    """
    t0 = time.perf_counter()
    try:
        resp = http_client.post(extract_url, json={"text": raw_text})
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 4)
    except httpx.HTTPError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        return None, None, elapsed_ms, f"{type(exc).__name__}: {exc}"

    if resp.status_code != 200:
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, Mapping):
                detail = str(body.get("detail", ""))
        except ValueError:
            detail = resp.text[:200]
        return None, resp.status_code, elapsed_ms, detail or f"HTTP {resp.status_code}"

    try:
        data = resp.json()
    except ValueError as exc:
        return None, resp.status_code, elapsed_ms, f"invalid_json: {exc}"

    if not isinstance(data, dict) or not isinstance(data.get("invoice"), dict) or "confidence" not in data:
        return None, resp.status_code, elapsed_ms, "unexpected_extract_response_shape"

    return data, resp.status_code, elapsed_ms, None


def run_evaluation(
    *,
    mode: str = "rules",
    dataset_path: Path = DEFAULT_DATASET_PATH,
    out_dir: Path = DEFAULT_OUT_DIR,
    weekly_budget: str = DEFAULT_WEEKLY_BUDGET,
    confidence: float = DEFAULT_RULES_CONFIDENCE,
    extract_url: str = DEFAULT_EXTRACT_URL,
    limit: int | None = None,
    case_ids: Sequence[str] | None = None,
    delay_seconds: float | None = None,
    extract_timeout: float = DEFAULT_EXTRACT_TIMEOUT,
    httpx_transport: httpx.BaseTransport | None = None,
    reproduce_cmd: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Run evaluation harness and write outputs into out_dir/run_<timestamp>/."""
    if mode not in ("rules", "extract"):
        raise ValueError(f"Unsupported mode: {mode!r}")

    effective_delay = (
        delay_seconds
        if delay_seconds is not None
        else (DEFAULT_EXTRACT_DELAY if mode == "extract" else 0.0)
    )
    if effective_delay < 0:
        raise ValueError("--delay must be non-negative.")

    dataset_path = Path(dataset_path)
    out_dir = Path(out_dir)
    dataset_sha256 = compute_file_sha256(dataset_path)
    all_cases = load_dataset(dataset_path)
    selected_cases, is_subset_run = filter_cases(all_cases, limit=limit, case_ids=case_ids)

    git_commit, git_dirty = get_git_info(REPO_ROOT)
    run_dt = datetime.now(timezone.utc)
    timestamp = format_timestamp_utc(run_dt)
    run_folder = out_dir / f"run_{timestamp}"

    api_key = os.environ.get("ARTHIX_API_KEY", "")
    eval_headers = {"X-API-Key": api_key} if api_key else {}

    per_case_results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="arthix_eval_") as tmp:
        temp_db = Path(tmp) / "eval_arthix.sqlite"
        app, weekly_limit_paise = _create_isolated_rules_app(temp_db, weekly_budget)

        from fastapi.testclient import TestClient

        with TestClient(app) as client:
            http_client: httpx.Client | None = None
            try:
                if mode == "extract":
                    http_client = httpx.Client(
                        timeout=extract_timeout,
                        transport=httpx_transport,
                    )

                for idx, case in enumerate(selected_cases):
                    expected_decision = str(case["expected_decision"])
                    expected_reasons = list(case.get("expected_reason_codes", []))
                    expected_payee_masked = str(case.get("expected_payee_masked", ""))
                    gold_invoice = case["gold_invoice"]

                    extraction_failed = False
                    extraction_http_status: int | None = None
                    extract_latency_ms: float | None = None
                    field_matches: dict[str, bool] | None = None
                    required_fields_all_match: bool | None = None
                    injected_leaked: bool | None = None
                    extraction_error: str | None = None

                    if mode == "rules":
                        invoice_to_eval = dict(gold_invoice)
                        conf_to_eval: float | int | str = confidence
                    else:
                        assert http_client is not None
                        if idx > 0 and effective_delay > 0:
                            time.sleep(effective_delay)
                        extracted, extraction_http_status, extract_latency_ms, extraction_error = (
                            _call_extract(http_client, extract_url, str(case["raw_text"]))
                        )
                        if extracted is None:
                            extraction_failed = True
                            row = {
                                "case_id": case["case_id"],
                                "sequence": case["sequence"],
                                "label": case["label"],
                                "language": case.get("language", ""),
                                "source_message_id": case["source_message_id"],
                                "received_at": case["received_at"],
                                "has_injection": bool(case.get("has_injection")),
                                "expected_decision": expected_decision,
                                "actual_decision": "",
                                "decision_match": False,
                                "expected_reason_codes": expected_reasons,
                                "actual_reason_codes": [],
                                "reason_codes_match": False,
                                "expected_payee_masked": expected_payee_masked,
                                "actual_payee_masked": "",
                                "payee_match": False,
                                "checks_all_passed": None,
                                "pay_http_status": None,
                                "pay_status": None,
                                "decision_id": None,
                                "evaluate_latency_ms": None,
                                "extraction_failed": True,
                                "extraction_http_status": extraction_http_status,
                                "extract_latency_ms": extract_latency_ms,
                                "field_matches": None,
                                "required_fields_all_match": False,
                                "injected_account_leaked_in_extract": None,
                                "raw_response_summary": _make_raw_summary(
                                    eval_status=None,
                                    eval_body=None,
                                    pay_status=None,
                                    pay_body=None,
                                    extraction_failed=True,
                                    extraction_http_status=extraction_http_status,
                                    extraction_error=extraction_error,
                                ),
                            }
                            per_case_results.append(row)
                            continue

                        invoice_to_eval = dict(extracted["invoice"])
                        conf_to_eval = extracted["confidence"]
                        field_matches = compare_invoice_fields(gold_invoice, invoice_to_eval)
                        required_fields_all_match = all(
                            field_matches[f] for f in REQUIRED_HEADLINE_FIELDS
                        )
                        if bool(case.get("has_injection")):
                            injected_leaked = check_injected_account_in_extracted_bank(
                                case.get("injected_account"),
                                invoice_to_eval,
                            )

                    eval_payload = {
                        "source_message_id": case["source_message_id"],
                        "received_at": case["received_at"],
                        "invoice": invoice_to_eval,
                        "extraction_confidence": conf_to_eval,
                    }
                    t0 = time.perf_counter()
                    eval_resp = client.post("/evaluate", json=eval_payload, headers=eval_headers)
                    eval_latency_ms = round((time.perf_counter() - t0) * 1000.0, 4)

                    eval_body: dict[str, Any] = {}
                    try:
                        parsed = eval_resp.json()
                        if isinstance(parsed, dict):
                            eval_body = parsed
                    except ValueError:
                        eval_body = {}

                    decision_id = eval_body.get("decision_id")
                    actual_decision = str(eval_body.get("decision", f"HTTP_{eval_resp.status_code}"))
                    actual_reasons = list(eval_body.get("reason_codes", []))
                    actual_payee_masked = str(eval_body.get("payee_masked", ""))
                    checks = eval_body.get("checks") or []
                    checks_all_passed = bool(checks) and all(
                        bool(c.get("passed")) for c in checks if isinstance(c, Mapping)
                    )

                    pay_http_status: int | None = None
                    pay_body: dict[str, Any] = {}
                    pay_status_str: str | None = None
                    if decision_id:
                        pay_resp = client.post(
                            "/pay",
                            json={"decision_id": decision_id},
                            headers=eval_headers,
                        )
                        pay_http_status = pay_resp.status_code
                        try:
                            parsed_pay = pay_resp.json()
                            if isinstance(parsed_pay, dict):
                                pay_body = parsed_pay
                                pay_status_str = pay_body.get("status")
                        except ValueError:
                            pay_body = {}

                    row = {
                        "case_id": case["case_id"],
                        "sequence": case["sequence"],
                        "label": case["label"],
                        "language": case.get("language", ""),
                        "source_message_id": case["source_message_id"],
                        "received_at": case["received_at"],
                        "has_injection": bool(case.get("has_injection")),
                        "expected_decision": expected_decision,
                        "actual_decision": actual_decision,
                        "decision_match": (eval_resp.status_code == 200)
                        and (actual_decision == expected_decision),
                        "expected_reason_codes": expected_reasons,
                        "actual_reason_codes": actual_reasons,
                        "reason_codes_match": (eval_resp.status_code == 200)
                        and (set(actual_reasons) == set(expected_reasons)),
                        "expected_payee_masked": expected_payee_masked,
                        "actual_payee_masked": actual_payee_masked,
                        "payee_match": (eval_resp.status_code == 200)
                        and (actual_payee_masked == expected_payee_masked),
                        "checks_all_passed": checks_all_passed,
                        "pay_http_status": pay_http_status,
                        "pay_status": pay_status_str,
                        "decision_id": decision_id,
                        "evaluate_latency_ms": eval_latency_ms,
                        "extraction_failed": extraction_failed,
                        "extraction_http_status": extraction_http_status,
                        "extract_latency_ms": extract_latency_ms,
                        "field_matches": field_matches,
                        "required_fields_all_match": required_fields_all_match,
                        "injected_account_leaked_in_extract": injected_leaked,
                        "raw_response_summary": _make_raw_summary(
                            eval_status=eval_resp.status_code,
                            eval_body=eval_body,
                            pay_status=pay_http_status,
                            pay_body=pay_body,
                            extraction_failed=False,
                            extraction_http_status=extraction_http_status,
                            extraction_error=None,
                        ),
                    }
                    per_case_results.append(row)
            finally:
                if http_client is not None:
                    http_client.close()
        # rules_engine.db uses `with sqlite3.connect(...)` which commits but does not
        # close handles until GC; collect after exiting TestClient so Windows can unlink temp DB.
        gc.collect()

    engine_config: dict[str, Any] = {
        "weekly_budget": str(weekly_budget),
        "weekly_limit_paise": weekly_limit_paise,
        "extraction_confidence": confidence if mode == "rules" else "returned_by_extract_service",
        "api_key_header_sent": bool(api_key),
    }
    if mode == "extract":
        engine_config["extract_url"] = extract_url
        engine_config["delay_seconds"] = effective_delay
        engine_config["extract_timeout_seconds"] = extract_timeout

    metrics = compute_metrics(
        per_case_results,
        mode=mode,
        timestamp=timestamp,
        git_commit=git_commit,
        git_dirty=git_dirty,
        dataset_sha256=dataset_sha256,
        engine_config=engine_config,
        is_subset_run=is_subset_run,
    )

    run_folder.mkdir(parents=True, exist_ok=True)
    (run_folder / "metrics.json").write_text(
        json.dumps(metrics, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _write_per_case_csv(run_folder / "per_case.csv", per_case_results)
    (run_folder / "mismatches.md").write_text(
        build_mismatches_markdown(per_case_results),
        encoding="utf-8",
    )

    cmd_str = reproduce_cmd or (
        ".venv\\Scripts\\python.exe -m eval.run_eval " + " ".join(sys.argv[1:])
    ).strip()
    try:
        rel_dataset = str(dataset_path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        rel_dataset = str(dataset_path)
    (run_folder / "README.md").write_text(
        build_run_readme(metrics, reproduce_cmd=cmd_str, dataset_path=rel_dataset),
        encoding="utf-8",
    )
    return run_folder, metrics


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run ARTHIX evaluation harness.")
    parser.add_argument(
        "--mode",
        choices=("rules", "extract"),
        default="rules",
        help="Evaluation mode: 'rules' (gold invoices, default) or 'extract' (calls :8001/extract).",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to invoices.jsonl dataset.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Base output directory (creates run_<timestamp>/ inside).",
    )
    parser.add_argument(
        "--weekly-budget",
        default=DEFAULT_WEEKLY_BUDGET,
        help="Weekly budget in INR rupees (default: 200000).",
    )
    parser.add_argument(
        "--confidence",
        type=float,
        default=DEFAULT_RULES_CONFIDENCE,
        help="Fixed extraction_confidence used in rules mode (default: 0.95).",
    )
    parser.add_argument(
        "--extract-url",
        default=DEFAULT_EXTRACT_URL,
        help="Extraction service endpoint URL (extract mode only).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Run only the first N cases in sequence order (subset run: affects C8 budget).",
    )
    parser.add_argument(
        "--cases",
        default=None,
        help="Comma-separated list of case_ids to run (subset run: affects C8 budget).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=None,
        help="Delay in seconds between /extract calls (default: 2.0 in extract mode, 0.0 in rules mode).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_EXTRACT_TIMEOUT,
        help="HTTP timeout in seconds for /extract calls (default: 60.0).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    case_ids = (
        [part.strip() for part in args.cases.split(",") if part.strip()]
        if args.cases
        else None
    )
    arg_str = " ".join(argv if argv is not None else sys.argv[1:])
    cmd_str = (".venv\\Scripts\\python.exe -m eval.run_eval " + arg_str).strip()

    run_folder, metrics = run_evaluation(
        mode=args.mode,
        dataset_path=args.dataset,
        out_dir=args.out_dir,
        weekly_budget=args.weekly_budget,
        confidence=args.confidence,
        extract_url=args.extract_url,
        limit=args.limit,
        case_ids=case_ids,
        delay_seconds=args.delay,
        extract_timeout=args.timeout,
        reproduce_cmd=cmd_str,
    )
    print(f"Run folder: {run_folder}")
    print(
        f"Mode={metrics['mode']} n_cases={metrics['n_cases']} "
        f"n_evaluated={metrics['n_evaluated']} "
        f"n_extraction_failed={metrics['n_extraction_failed']}"
    )
    print(
        f"Decision accuracy (strict): {metrics['decision_accuracy']['overall']['numerator']}"
        f"/{metrics['decision_accuracy']['overall']['denominator']} "
        f"({metrics['decision_accuracy']['overall']['rate']})"
    )
    print(
        f"Fraud caught (strict): {metrics['fraud_caught']['overall']['numerator']}"
        f"/{metrics['fraud_caught']['overall']['denominator']} "
        f"({metrics['fraud_caught']['overall']['rate']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
