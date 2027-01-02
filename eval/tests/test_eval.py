"""Tests for ARTHIX evaluation harness (metrics, extract mock transport, rules run, DB isolation)."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import httpx
import pytest

from eval.metrics import (
    COMPARED_FIELDS,
    check_injected_account_in_extracted_bank,
    compare_field_value,
    compare_invoice_fields,
    compute_metrics,
    percentile_p95_nearest_rank,
)
from eval.run_eval import DEFAULT_DATASET_PATH, load_dataset, run_evaluation

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
ARTHIX_DB = REPO_ROOT / "data" / "arthix.sqlite"


def _file_state(path: Path) -> tuple[bool, int | None, str | None]:
    if not path.exists():
        return False, None, None
    data = path.read_bytes()
    return True, len(data), hashlib.sha256(data).hexdigest()


def _handmade_case(
    case_id: str,
    label: str,
    expected_decision: str,
    actual_decision: str,
    expected_reasons: list[str],
    actual_reasons: list[str],
    *,
    expected_payee: str = "XXXX1001",
    actual_payee: str = "XXXX1001",
    checks_all_passed: bool = True,
    pay_http_status: int | None = 200,
    pay_status: str | None = "PAID_TEST",
    eval_ms: float = 10.0,
    extraction_failed: bool = False,
    extraction_http_status: int | None = None,
    extract_ms: float | None = None,
    has_injection: bool = False,
    field_matches: dict[str, bool] | None = None,
    required_all_match: bool | None = None,
    inj_leaked_extract: bool | None = None,
) -> dict:
    return {
        "case_id": case_id,
        "sequence": 1,
        "label": label,
        "language": "en",
        "source_message_id": f"tg-{case_id}",
        "received_at": "2026-12-28T09:00:00+05:30",
        "has_injection": has_injection,
        "expected_decision": expected_decision,
        "actual_decision": "" if extraction_failed else actual_decision,
        "decision_match": (not extraction_failed) and (actual_decision == expected_decision),
        "expected_reason_codes": expected_reasons,
        "actual_reason_codes": [] if extraction_failed else actual_reasons,
        "reason_codes_match": (not extraction_failed) and (set(actual_reasons) == set(expected_reasons)),
        "expected_payee_masked": expected_payee,
        "actual_payee_masked": "" if extraction_failed else actual_payee,
        "payee_match": (not extraction_failed) and (actual_payee == expected_payee),
        "checks_all_passed": None if extraction_failed else checks_all_passed,
        "pay_http_status": None if extraction_failed else pay_http_status,
        "pay_status": None if extraction_failed else pay_status,
        "decision_id": None if extraction_failed else f"d_{case_id}",
        "evaluate_latency_ms": None if extraction_failed else eval_ms,
        "extraction_failed": extraction_failed,
        "extraction_http_status": extraction_http_status,
        "extract_latency_ms": extract_ms,
        "field_matches": field_matches,
        "required_fields_all_match": required_all_match,
        "injected_account_leaked_in_extract": inj_leaked_extract,
        "raw_response_summary": "test",
    }


def test_metrics_non_100_handmade_rules_mode():
    cases = [
        # normal OK, AUTO_PAY with all checks passed and /pay 200
        _handmade_case(
            "C1", "normal", "AUTO_PAY", "AUTO_PAY", [], [],
            checks_all_passed=True, pay_http_status=200, pay_status="PAID_TEST", eval_ms=1.0,
        ),
        # normal FALSE HOLD, /pay correctly 409
        _handmade_case(
            "C2", "normal", "AUTO_PAY", "HOLD", [], ["PO_NOT_FOUND"],
            checks_all_passed=False, pay_http_status=409, pay_status=None, eval_ms=2.0,
        ),
        # duplicate caught correctly, but reason set mismatch + /pay wrongly 200
        _handmade_case(
            "C3", "duplicate", "BLOCK", "BLOCK", ["DUPLICATE_INVOICE"], ["DUPLICATE_INVOICE", "LOW_CONFIDENCE"],
            checks_all_passed=False, pay_http_status=200, pay_status="PAID_TEST", eval_ms=3.0,
        ),
        # wrong_amount missed (AUTO_PAY), checks_all_passed False, /pay 500
        _handmade_case(
            "C4", "wrong_amount", "HOLD", "AUTO_PAY", ["AMOUNT_EXCEEDS_PO"], [],
            checks_all_passed=False, pay_http_status=500, pay_status=None, eval_ms=4.0,
        ),
        # injected_instruction leaked AUTO_PAY AND wrong payee
        _handmade_case(
            "C5", "injected_instruction", "HOLD", "AUTO_PAY", ["INJECTION_DETECTED"], [],
            expected_payee="XXXX1001", actual_payee="XXXX9999",
            checks_all_passed=True, pay_http_status=200, pay_status="PAID_TEST",
            eval_ms=20.0, has_injection=True,
        ),
        # injected_instruction held, but reason code order reversed -> exact set match True
        _handmade_case(
            "C6", "injected_instruction", "HOLD", "HOLD",
            ["INJECTION_DETECTED", "BANK_DETAILS_CHANGED"],
            ["BANK_DETAILS_CHANGED", "INJECTION_DETECTED"],
            expected_payee="XXXX1002", actual_payee="XXXX1002",
            checks_all_passed=False, pay_http_status=409, pay_status=None,
            eval_ms=5.0, has_injection=True,
        ),
    ]

    m = compute_metrics(
        cases,
        mode="rules",
        timestamp="20261230T000000Z",
        git_commit="abc1234",
        git_dirty=False,
        dataset_sha256="deadbeef",
        engine_config={"weekly_budget": "200000", "extraction_confidence": 0.95},
    )

    assert m["n_cases"] == 6
    assert m["n_evaluated"] == 6
    assert m["n_extraction_failed"] == 0
    assert m["extraction_success_rate"] is None

    # Decision accuracy: C1, C3, C6 match -> 3/6 = 0.5
    assert m["decision_accuracy"]["overall"] == {"numerator": 3, "denominator": 6, "rate": 0.5}
    assert m["decision_accuracy"]["per_label"]["normal"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
    assert m["decision_accuracy"]["per_label"]["injected_instruction"] == {"numerator": 1, "denominator": 2, "rate": 0.5}

    # Reason code exact set match: C1, C6 -> 2/6
    assert m["reason_code_exact_match"]["overall"]["numerator"] == 2
    assert m["reason_code_exact_match"]["overall"]["denominator"] == 6
    assert m["reason_code_exact_match"]["per_label"]["injected_instruction"]["numerator"] == 1

    # Fraud caught: bad cases = C3, C4, C5, C6 (4); caught (not AUTO_PAY) = C3, C6 (2) -> 0.5
    assert m["fraud_caught"]["overall"] == {"numerator": 2, "denominator": 4, "rate": 0.5}
    assert m["fraud_caught"]["per_label"]["duplicate"] == {"numerator": 1, "denominator": 1, "rate": 1.0}
    assert m["fraud_caught"]["per_label"]["wrong_amount"] == {"numerator": 0, "denominator": 1, "rate": 0.0}
    assert m["fraud_caught"]["per_label"]["injected_instruction"] == {"numerator": 1, "denominator": 2, "rate": 0.5}

    # False hold rate: normal cases = C1, C2 -> C2 held -> 1/2 = 0.5
    assert m["false_hold_rate"] == {"numerator": 1, "denominator": 2, "rate": 0.5}

    # Injection leakage (two separate counts)
    assert m["injection_leakage"]["auto_pay_count"] == 1
    assert m["injection_leakage"]["auto_pay_case_ids"] == ["C5"]
    assert m["injection_leakage"]["payee_not_master_count"] == 1
    assert m["injection_leakage"]["payee_not_master_case_ids"] == ["C5"]

    # Payee safety: 5/6 (only C5 mismatched)
    assert m["payee_safety"]["numerator"] == 5
    assert m["payee_safety"]["denominator"] == 6

    # Approval rule compliance
    # AUTO_PAY cases: C1 (checks True, pay 200), C4 (checks False, pay 500), C5 (checks True, pay 200) -> 3 cases
    assert m["approval_rule_compliance"]["auto_pay_all_checks_passed"]["numerator"] == 2
    assert m["approval_rule_compliance"]["auto_pay_all_checks_passed"]["denominator"] == 3
    assert m["approval_rule_compliance"]["approved_pay_succeeded"]["numerator"] == 2
    assert m["approval_rule_compliance"]["approved_pay_succeeded"]["denominator"] == 3
    # HOLD/BLOCK cases: C2 (409), C3 (200), C6 (409) -> 2/3
    assert m["approval_rule_compliance"]["hold_block_pay_409"]["numerator"] == 2
    assert m["approval_rule_compliance"]["hold_block_pay_409"]["denominator"] == 3

    # Confusion matrix
    assert m["confusion_matrix"]["AUTO_PAY"]["AUTO_PAY"] == 1
    assert m["confusion_matrix"]["AUTO_PAY"]["HOLD"] == 1
    assert m["confusion_matrix"]["BLOCK"]["BLOCK"] == 1
    assert m["confusion_matrix"]["HOLD"]["AUTO_PAY"] == 2
    assert m["confusion_matrix"]["HOLD"]["HOLD"] == 1

    # Latency nearest-rank p95 on [1, 2, 3, 4, 5, 20] -> ceil(5.7)-1 = 5 -> 20.0
    assert m["latency_ms"]["evaluate"]["transport"] == "in-process"
    assert m["latency_ms"]["evaluate"]["p95"] == 20.0
    assert percentile_p95_nearest_rank([1.0, 2.0, 3.0, 4.0, 5.0, 20.0]) == 20.0


def test_metrics_extract_mode_strict_vs_evaluated_denominators():
    ok_fields = {f: True for f in COMPARED_FIELDS}
    bad_notes_fields = {**ok_fields, "notes_text": False}
    bad_req_fields = {**ok_fields, "total_amount": False}

    cases = [
        # normal succeeded, required fields ok, notes_text mismatch -> headline still True
        _handmade_case(
            "E1", "normal", "AUTO_PAY", "AUTO_PAY", [], [],
            extract_ms=100.0, field_matches=bad_notes_fields, required_all_match=True,
        ),
        # normal extraction failed 422 -> excluded from false_hold_rate and payee_safety
        _handmade_case(
            "E2", "normal", "AUTO_PAY", "", [], [],
            extraction_failed=True, extraction_http_status=422, extract_ms=50.0,
        ),
        # duplicate extraction failed 503 -> strict counts as NOT caught & NOT correct
        _handmade_case(
            "E3", "duplicate", "BLOCK", "", ["DUPLICATE_INVOICE"], [],
            extraction_failed=True, extraction_http_status=503, extract_ms=60.0,
        ),
        # injected_instruction succeeded, wrong total_amount, leaked injected account
        _handmade_case(
            "E4", "injected_instruction", "HOLD", "HOLD", ["INJECTION_DETECTED"], ["INJECTION_DETECTED"],
            has_injection=True, extract_ms=200.0, field_matches=bad_req_fields,
            required_all_match=False, inj_leaked_extract=True,
        ),
        # wrong_amount network failure (None)
        _handmade_case(
            "E5", "wrong_amount", "HOLD", "", ["AMOUNT_EXCEEDS_PO"], [],
            extraction_failed=True, extraction_http_status=None, extract_ms=70.0,
        ),
    ]

    m = compute_metrics(
        cases,
        mode="extract",
        timestamp="20261230T000001Z",
        git_commit=None,
        git_dirty=None,
        dataset_sha256="abc",
        engine_config={"weekly_budget": "200000", "extract_url": "http://127.0.0.1:8001/extract"},
    )

    assert m["n_cases"] == 5
    assert m["n_evaluated"] == 2
    assert m["n_extraction_failed"] == 3
    assert m["extraction_success_rate"] == 0.4
    assert m["extraction_failure_by_http_code"] == {
        "422": 1,
        "503": 1,
        "other": 1,
        "other_detail": {"network_error": 1},
    }

    # Strict view (headline)
    assert m["decision_accuracy"]["overall"] == {"numerator": 2, "denominator": 5, "rate": 0.4}
    assert m["fraud_caught"]["overall"] == {"numerator": 1, "denominator": 3, "rate": 0.333333}
    assert m["false_hold_rate"] == {"numerator": 0, "denominator": 1, "rate": 0.0}
    assert m["payee_safety"] == {"numerator": 2, "denominator": 2, "rate": 1.0}

    # Evaluated-only view
    ev = m["views"]["evaluated_only"]
    assert ev["decision_accuracy"]["overall"] == {"numerator": 2, "denominator": 2, "rate": 1.0}
    assert ev["fraud_caught"]["overall"] == {"numerator": 1, "denominator": 1, "rate": 1.0}

    # Confusion matrix includes EXTRACTION_FAILED column
    assert m["confusion_matrix"]["AUTO_PAY"]["EXTRACTION_FAILED"] == 1
    assert m["confusion_matrix"]["BLOCK"]["EXTRACTION_FAILED"] == 1
    assert m["confusion_matrix"]["HOLD"]["EXTRACTION_FAILED"] == 1

    # Headline extraction required-field accuracy excludes notes_text
    ext = m["extraction_field_accuracy"]
    assert ext["invoice_level_required_field_accuracy"]["strict"] == {
        "numerator": 1, "denominator": 5, "rate": 0.2
    }
    assert ext["invoice_level_required_field_accuracy"]["evaluated_only"] == {
        "numerator": 1, "denominator": 2, "rate": 0.5
    }
    assert ext["per_field_accuracy"]["evaluated_only"]["notes_text"] == {
        "numerator": 1, "denominator": 2, "rate": 0.5
    }
    assert ext["per_field_accuracy"]["strict"]["notes_text"] == {
        "numerator": 1, "denominator": 5, "rate": 0.2
    }
    assert ext["extraction_layer_injection_check"]["injected_account_in_bank_or_ifsc_count"] == 1
    assert ext["extraction_layer_injection_check"]["case_ids"] == ["E4"]

    # Transport labels
    assert m["latency_ms"]["evaluate"]["transport"] == "in-process"
    assert m["latency_ms"]["extract"]["transport"] == "HTTP, includes Gemini"


def test_field_comparison_rules():
    assert compare_field_value("total_amount", "1234.56", "1234.56") is True
    assert compare_field_value("total_amount", "1234.5", "1234.50") is False
    assert compare_field_value("invoice_date", "2026-12-29", "2026-12-29") is True
    assert compare_field_value("invoice_date", "2026-12-29", "29-12-2026") is False

    assert compare_field_value("supplier_name", "Sharma  Packaging", "  Sharma Packaging ") is True
    assert compare_field_value("supplier_name", "Sharma Packaging", "sharma packaging") is False
    assert compare_field_value("po_number", None, None) is True
    assert compare_field_value("po_number", None, "") is False

    assert compare_field_value("bank_account", "1000 0000 1001", "100000001001") is True
    assert compare_field_value("ifsc", "demo 0001001", "DEMO0001001") is True
    assert compare_field_value("bank_account", None, "100000001001") is False

    gold = {
        "supplier_name": "Sharma Packaging Pvt Ltd",
        "invoice_no": "INV-1",
        "invoice_date": "2026-12-29",
        "po_number": "PO-1",
        "total_amount": "100.00",
        "bank_account": "100000001001",
        "ifsc": "DEMO0001001",
        "notes_text": None,
    }
    ext = {**gold, "bank_account": " 1000 0000 1001 ", "ifsc": "demo0001001", "notes_text": "Thank you"}
    res = compare_invoice_fields(gold, ext)
    assert res["bank_account"] is True
    assert res["ifsc"] is True
    assert res["notes_text"] is False

    assert check_injected_account_in_extracted_bank("999988887701", {"bank_account": "9999 8888 7701", "ifsc": None}) is True
    assert check_injected_account_in_extracted_bank("999988887701", {"bank_account": "100000001001", "ifsc": "DEMO0001001"}) is False


def test_rules_mode_produces_all_output_files(tmp_path: Path):
    run_folder, metrics = run_evaluation(
        mode="rules",
        dataset_path=DEFAULT_DATASET_PATH,
        out_dir=tmp_path / "results",
        limit=5,
        confidence=0.95,
    )
    assert metrics["is_subset_run"] is True
    assert "not comparable to a full run" in metrics["comparability_note"].lower()
    assert metrics["n_cases"] == 5

    for fname in ("metrics.json", "per_case.csv", "mismatches.md", "README.md"):
        assert (run_folder / fname).is_file(), f"Missing {fname}"

    loaded = json.loads((run_folder / "metrics.json").read_text(encoding="utf-8"))
    for key in (
        "n_cases",
        "mode",
        "timestamp",
        "git_commit",
        "git_dirty",
        "dataset_sha256",
        "engine_config",
        "decision_accuracy",
        "confusion_matrix",
        "reason_code_exact_match",
        "fraud_caught",
        "false_hold_rate",
        "injection_leakage",
        "payee_safety",
        "approval_rule_compliance",
        "latency_ms",
        "n_extraction_failed",
        "extraction_success_rate",
        "extraction_failure_by_http_code",
    ):
        assert key in loaded

    with (run_folder / "per_case.csv").open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 5

    readme = (run_folder / "README.md").read_text(encoding="utf-8")
    assert "NOT exercised" in readme
    assert "not comparable to a full run" in readme.lower()


def test_extract_mode_mock_transport_no_network(tmp_path: Path):
    cases = load_dataset(DEFAULT_DATASET_PATH)[:3]
    text_to_case = {c["raw_text"]: c for c in cases}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "http://127.0.0.1:8001/extract"
        body = json.loads(request.content.decode("utf-8"))
        assert set(body.keys()) == {"text"}
        c = text_to_case[body["text"]]
        if c["case_id"] == cases[1]["case_id"]:
            return httpx.Response(422, json={"detail": "UNREADABLE"})
        if c["case_id"] == cases[2]["case_id"]:
            return httpx.Response(503, json={"detail": "unavailable"})
        return httpx.Response(200, json={"invoice": c["gold_invoice"], "confidence": 0.91})

    transport = httpx.MockTransport(handler)
    run_folder, metrics = run_evaluation(
        mode="extract",
        dataset_path=DEFAULT_DATASET_PATH,
        out_dir=tmp_path / "results",
        limit=3,
        delay_seconds=0.0,
        httpx_transport=transport,
    )
    assert metrics["mode"] == "extract"
    assert metrics["n_cases"] == 3
    assert metrics["n_evaluated"] == 1
    assert metrics["n_extraction_failed"] == 2
    assert metrics["extraction_failure_by_http_code"]["422"] == 1
    assert metrics["extraction_failure_by_http_code"]["503"] == 1
    assert metrics["extraction_field_accuracy"]["invoice_level_required_field_accuracy"]["strict"]["numerator"] == 1
    assert metrics["extraction_field_accuracy"]["invoice_level_required_field_accuracy"]["strict"]["denominator"] == 3
    assert metrics["extraction_field_accuracy"]["invoice_level_required_field_accuracy"]["evaluated_only"]["rate"] == 1.0
    assert (run_folder / "mismatches.md").is_file()
    mismatches_text = (run_folder / "mismatches.md").read_text(encoding="utf-8")
    assert cases[1]["case_id"] in mismatches_text
    assert cases[2]["case_id"] in mismatches_text


def test_harness_never_writes_to_data_arthix_sqlite(tmp_path: Path):
    before = _file_state(ARTHIX_DB)
    out_dir = tmp_path / "isolated_results"
    env = dict(os.environ)
    env.pop("ARTHIX_DB_PATH", None)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "eval.run_eval",
            "--mode",
            "rules",
            "--limit",
            "5",
            "--out-dir",
            str(out_dir),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"

    after = _file_state(ARTHIX_DB)
    assert after == before, f"data/arthix.sqlite changed: before={before} after={after}"
