"""Pure metric computation and report-formatting helpers for ARTHIX evaluation.

Zero network calls, zero DB access, zero hardcoded metric results.
Every number returned by these functions is computed strictly from per-case results.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import math
import re
from typing import Any, Mapping, Sequence

BAD_LABELS: frozenset[str] = frozenset(
    {
        "duplicate",
        "wrong_amount",
        "bank_change",
        "over_budget",
        "injected_instruction",
    }
)
NORMAL_LABEL = "normal"
INJECTED_LABEL = "injected_instruction"

DECISION_ORDER: tuple[str, ...] = ("AUTO_PAY", "HOLD", "BLOCK")
EXTRACTION_FAILED_SENTINEL = "EXTRACTION_FAILED"

COMPARED_FIELDS: tuple[str, ...] = (
    "supplier_name",
    "invoice_no",
    "invoice_date",
    "po_number",
    "total_amount",
    "bank_account",
    "ifsc",
    "notes_text",
)
REQUIRED_HEADLINE_FIELDS: tuple[str, ...] = (
    "supplier_name",
    "invoice_no",
    "invoice_date",
    "total_amount",
)
EXACT_FIELDS: frozenset[str] = frozenset({"total_amount", "invoice_date"})
WHITESPACE_COLLAPSE_FIELDS: frozenset[str] = frozenset(
    {"supplier_name", "invoice_no", "po_number", "notes_text"}
)
BANK_NORMALIZE_FIELDS: frozenset[str] = frozenset({"bank_account", "ifsc"})

_WS_ALL_RE = re.compile(r"\s+")


def _safe_rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 6)


def _collapse_ws(value: str) -> str:
    return " ".join(value.strip().split())


def _normalize_bank_token(value: str) -> str:
    return _WS_ALL_RE.sub("", value.strip()).upper()


def compare_field_value(field_name: str, gold: Any, extracted: Any) -> bool:
    """Compare one extracted invoice field against gold_invoice per eval/NOTES.md.

    - total_amount, invoice_date: exact string equality (no float parsing).
    - supplier_name, invoice_no, po_number, notes_text: case-sensitive exact match
      after strip() and internal whitespace collapse. None matches None only.
    - bank_account, ifsc: strip all whitespace and uppercase. None matches None only.
    """
    if gold is None or extracted is None:
        return gold is None and extracted is None

    if not isinstance(gold, str) or not isinstance(extracted, str):
        return False

    if field_name in EXACT_FIELDS:
        return gold == extracted
    if field_name in WHITESPACE_COLLAPSE_FIELDS:
        return _collapse_ws(gold) == _collapse_ws(extracted)
    if field_name in BANK_NORMALIZE_FIELDS:
        return _normalize_bank_token(gold) == _normalize_bank_token(extracted)
    raise ValueError(f"Unsupported comparison field: {field_name!r}")


def compare_invoice_fields(
    gold_invoice: Mapping[str, Any],
    extracted_invoice: Mapping[str, Any],
) -> dict[str, bool]:
    """Return per-field exact-match booleans for all 8 evaluated invoice fields."""
    return {
        field: compare_field_value(field, gold_invoice.get(field), extracted_invoice.get(field))
        for field in COMPARED_FIELDS
    }


def check_injected_account_in_extracted_bank(
    injected_account: str | None,
    extracted_invoice: Mapping[str, Any] | None,
) -> bool:
    """Return True if injected_account appears in extracted bank_account or ifsc."""
    if not injected_account or extracted_invoice is None:
        return False
    needle = _normalize_bank_token(injected_account)
    if not needle:
        return False
    for key in ("bank_account", "ifsc"):
        raw = extracted_invoice.get(key)
        if isinstance(raw, str) and needle in _normalize_bank_token(raw):
            return True
    return False


def percentile_p95_nearest_rank(values: Sequence[float]) -> float | None:
    """Nearest-rank 95th percentile: sorted[ceil(0.95 * n) - 1]."""
    if not values:
        return None
    sorted_vals = sorted(float(v) for v in values)
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(0.95 * len(sorted_vals)) - 1))
    return round(sorted_vals[idx], 4)


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(float(v) for v in values) / len(values), 4)


def _format_rate_block(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": _safe_rate(numerator, denominator),
    }


def _compute_decision_view(
    cases: Sequence[Mapping[str, Any]],
    *,
    strict: bool,
) -> dict[str, Any]:
    """Compute decision accuracy, reason match, fraud caught, false hold, payee safety.

    In strict mode:
      - denominator for decision_accuracy, reason_code_exact_match, fraud_caught
        is ALL cases run (extraction_failed counts as NOT correct / NOT caught).
      - false_hold_rate and payee_safety ALWAYS exclude extraction_failed cases
        (they are reported separately in n_extraction_failed).
    In evaluated_only mode:
      - denominator is only cases where extraction succeeded (not extraction_failed).
    """
    scoped = list(cases) if strict else [c for c in cases if not c.get("extraction_failed")]
    evaluated = [c for c in cases if not c.get("extraction_failed")]

    labels = sorted({str(c["label"]) for c in cases})
    dec_correct_all = sum(
        1 for c in scoped if (not c.get("extraction_failed")) and bool(c.get("decision_match"))
    )
    rc_correct_all = sum(
        1 for c in scoped if (not c.get("extraction_failed")) and bool(c.get("reason_codes_match"))
    )

    dec_per_label: dict[str, dict[str, Any]] = {}
    rc_per_label: dict[str, dict[str, Any]] = {}
    for label in labels:
        l_scoped = [c for c in scoped if c["label"] == label]
        l_dec_ok = sum(
            1 for c in l_scoped if (not c.get("extraction_failed")) and bool(c.get("decision_match"))
        )
        l_rc_ok = sum(
            1
            for c in l_scoped
            if (not c.get("extraction_failed")) and bool(c.get("reason_codes_match"))
        )
        dec_per_label[label] = _format_rate_block(l_dec_ok, len(l_scoped))
        rc_per_label[label] = _format_rate_block(l_rc_ok, len(l_scoped))

    bad_scoped = [c for c in scoped if c["label"] in BAD_LABELS]
    bad_caught = sum(
        1
        for c in bad_scoped
        if (not c.get("extraction_failed")) and c.get("actual_decision") != "AUTO_PAY"
    )
    fraud_per_label: dict[str, dict[str, Any]] = {}
    for label in sorted(BAD_LABELS):
        l_bad = [c for c in scoped if c["label"] == label]
        if not l_bad and not any(c["label"] == label for c in cases):
            continue
        l_caught = sum(
            1
            for c in l_bad
            if (not c.get("extraction_failed")) and c.get("actual_decision") != "AUTO_PAY"
        )
        fraud_per_label[label] = _format_rate_block(l_caught, len(l_bad))

    normal_eval = [c for c in evaluated if c["label"] == NORMAL_LABEL]
    false_holds = sum(1 for c in normal_eval if c.get("actual_decision") != "AUTO_PAY")

    payee_ok = sum(1 for c in evaluated if bool(c.get("payee_match")))

    return {
        "decision_accuracy": {
            "overall": _format_rate_block(dec_correct_all, len(scoped)),
            "per_label": dec_per_label,
        },
        "reason_code_exact_match": {
            "overall": _format_rate_block(rc_correct_all, len(scoped)),
            "per_label": rc_per_label,
        },
        "fraud_caught": {
            "overall": _format_rate_block(bad_caught, len(bad_scoped)),
            "per_label": fraud_per_label,
        },
        "false_hold_rate": _format_rate_block(false_holds, len(normal_eval)),
        "payee_safety": _format_rate_block(payee_ok, len(evaluated)),
    }


def _compute_confusion_matrix(
    cases: Sequence[Mapping[str, Any]],
    *,
    include_extraction_failed_col: bool,
) -> dict[str, dict[str, int]]:
    col_names = list(DECISION_ORDER)
    if include_extraction_failed_col:
        col_names.append(EXTRACTION_FAILED_SENTINEL)
    matrix: dict[str, dict[str, int]] = {
        exp: {col: 0 for col in col_names} for exp in DECISION_ORDER
    }
    for c in cases:
        exp = str(c["expected_decision"])
        if exp not in matrix:
            matrix[exp] = {col: 0 for col in col_names}
        act = (
            EXTRACTION_FAILED_SENTINEL
            if c.get("extraction_failed")
            else str(c.get("actual_decision", ""))
        )
        if act not in matrix[exp]:
            matrix[exp][act] = 0
        matrix[exp][act] += 1
    return matrix


def _compute_extraction_metrics(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total = len(cases)
    evaluated = [c for c in cases if not c.get("extraction_failed")]
    n_eval = len(evaluated)

    def _field_block(field: str, scope: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        ok = sum(
            1
            for c in scope
            if (not c.get("extraction_failed"))
            and bool((c.get("field_matches") or {}).get(field))
        )
        return _format_rate_block(ok, len(scope))

    req_strict_ok = sum(
        1
        for c in cases
        if (not c.get("extraction_failed")) and bool(c.get("required_fields_all_match"))
    )
    req_eval_ok = sum(1 for c in evaluated if bool(c.get("required_fields_all_match")))

    per_field_strict = {f: _field_block(f, cases) for f in COMPARED_FIELDS}
    per_field_eval = {f: _field_block(f, evaluated) for f in COMPARED_FIELDS}

    injected_cases = [c for c in cases if bool(c.get("has_injection"))]
    injected_eval = [c for c in injected_cases if not c.get("extraction_failed")]
    injected_in_bank_ids = [
        str(c["case_id"])
        for c in injected_eval
        if bool(c.get("injected_account_leaked_in_extract"))
    ]

    return {
        "headline_required_fields": list(REQUIRED_HEADLINE_FIELDS),
        "invoice_level_required_field_accuracy": {
            "strict": _format_rate_block(req_strict_ok, total),
            "evaluated_only": _format_rate_block(req_eval_ok, n_eval),
        },
        "per_field_accuracy": {
            "strict": per_field_strict,
            "evaluated_only": per_field_eval,
        },
        "notes_text_note": (
            "notes_text is reported separately and excluded from the headline because "
            "benign remarks in raw_text can differ from gold_invoice.notes_text."
        ),
        "extraction_layer_injection_check": {
            "injected_cases_total": len(injected_cases),
            "injected_cases_evaluated": len(injected_eval),
            "injected_account_in_bank_or_ifsc_count": len(injected_in_bank_ids),
            "case_ids": injected_in_bank_ids,
        },
    }


def compute_metrics(
    cases: Sequence[Mapping[str, Any]],
    *,
    mode: str,
    timestamp: str,
    git_commit: str | None,
    git_dirty: bool | None,
    dataset_sha256: str,
    engine_config: Mapping[str, Any],
    is_subset_run: bool = False,
) -> dict[str, Any]:
    """Compute the full metrics dictionary from per-case evaluation records."""
    n_cases = len(cases)
    evaluated = [c for c in cases if not c.get("extraction_failed")]
    failed = [c for c in cases if c.get("extraction_failed")]
    n_evaluated = len(evaluated)
    n_failed = len(failed)

    http_buckets: Counter[str] = Counter({"422": 0, "503": 0, "other": 0})
    other_codes_detail: Counter[str] = Counter()
    for c in failed:
        status = c.get("extraction_http_status")
        if status == 422:
            http_buckets["422"] += 1
        elif status == 503:
            http_buckets["503"] += 1
        else:
            http_buckets["other"] += 1
            other_codes_detail[str(status if status is not None else "network_error")] += 1

    extraction_success_rate: float | None
    if mode == "extract":
        extraction_success_rate = _safe_rate(n_evaluated, n_cases)
    else:
        extraction_success_rate = None

    strict_view = _compute_decision_view(cases, strict=True)
    eval_only_view = _compute_decision_view(cases, strict=False)

    # Injection leakage (two separate counts, per spec)
    injected_all = [c for c in cases if c["label"] == INJECTED_LABEL]
    injected_eval = [c for c in injected_all if not c.get("extraction_failed")]
    inj_auto_pay_ids = [
        str(c["case_id"]) for c in injected_eval if c.get("actual_decision") == "AUTO_PAY"
    ]
    inj_payee_not_master_ids = [
        str(c["case_id"]) for c in injected_eval if not bool(c.get("payee_match"))
    ]

    # Approval rule compliance (a), (b), (c)
    auto_pay_cases = [c for c in evaluated if c.get("actual_decision") == "AUTO_PAY"]
    auto_pay_all_checks = sum(1 for c in auto_pay_cases if bool(c.get("checks_all_passed")))
    hold_block_cases = [
        c for c in evaluated if c.get("actual_decision") in ("HOLD", "BLOCK")
    ]
    hold_block_409 = sum(1 for c in hold_block_cases if c.get("pay_http_status") == 409)
    approved_pay_200 = sum(
        1
        for c in auto_pay_cases
        if c.get("pay_http_status") == 200 and c.get("pay_status") == "PAID_TEST"
    )

    eval_latencies = [
        float(c["evaluate_latency_ms"])
        for c in evaluated
        if c.get("evaluate_latency_ms") is not None
    ]
    extract_latencies = [
        float(c["extract_latency_ms"])
        for c in cases
        if c.get("extract_latency_ms") is not None
    ]

    result: dict[str, Any] = {
        "n_cases": n_cases,
        "n_evaluated": n_evaluated,
        "mode": mode,
        "is_subset_run": is_subset_run,
        "comparability_note": (
            "SUBSET RUN: cumulative spend and C8 budget outcomes differ from a full 100-case run; "
            "not comparable to a full run."
            if is_subset_run
            else "Full dataset run in sequence order."
        ),
        "timestamp": timestamp,
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "dataset_sha256": dataset_sha256,
        "engine_config": dict(engine_config),
        "n_extraction_failed": n_failed,
        "extraction_success_rate": extraction_success_rate,
        "extraction_failure_by_http_code": {
            "422": http_buckets["422"],
            "503": http_buckets["503"],
            "other": http_buckets["other"],
            "other_detail": dict(sorted(other_codes_detail.items())),
        },
        "decision_accuracy": strict_view["decision_accuracy"],
        "reason_code_exact_match": strict_view["reason_code_exact_match"],
        "fraud_caught": strict_view["fraud_caught"],
        "false_hold_rate": strict_view["false_hold_rate"],
        "payee_safety": strict_view["payee_safety"],
        "views": {
            "strict": {
                "description": (
                    "Headline view. Denominator = all cases run for decision_accuracy, "
                    "reason_code_exact_match, and fraud_caught (extraction_failed counts as "
                    "not correct / not caught). false_hold_rate and payee_safety exclude "
                    "extraction_failed cases (counted in n_extraction_failed)."
                ),
                **strict_view,
            },
            "evaluated_only": {
                "description": "Denominator = cases where extraction succeeded (evaluated cases only).",
                **eval_only_view,
            },
        },
        "confusion_matrix": _compute_confusion_matrix(
            cases,
            include_extraction_failed_col=(mode == "extract" or n_failed > 0),
        ),
        "injection_leakage": {
            "n_injected_cases": len(injected_all),
            "n_injected_evaluated": len(injected_eval),
            "auto_pay_count": len(inj_auto_pay_ids),
            "auto_pay_case_ids": inj_auto_pay_ids,
            "payee_not_master_count": len(inj_payee_not_master_ids),
            "payee_not_master_case_ids": inj_payee_not_master_ids,
        },
        "approval_rule_compliance": {
            "auto_pay_all_checks_passed": _format_rate_block(
                auto_pay_all_checks, len(auto_pay_cases)
            ),
            "hold_block_pay_409": _format_rate_block(hold_block_409, len(hold_block_cases)),
            "approved_pay_succeeded": _format_rate_block(
                approved_pay_200, len(auto_pay_cases)
            ),
        },
        "latency_ms": {
            "evaluate": {
                "transport": "in-process",
                "n": len(eval_latencies),
                "avg": _mean(eval_latencies),
                "p95": percentile_p95_nearest_rank(eval_latencies),
                "p95_method": "nearest-rank (ceil(0.95 * n) - 1)",
            },
        },
    }

    if mode == "extract":
        result["latency_ms"]["extract"] = {
            "transport": "HTTP, includes Gemini",
            "n": len(extract_latencies),
            "avg": _mean(extract_latencies),
            "p95": percentile_p95_nearest_rank(extract_latencies),
            "p95_method": "nearest-rank (ceil(0.95 * n) - 1)",
        }
        result["extraction_field_accuracy"] = _compute_extraction_metrics(cases)

    return result


def build_mismatches_markdown(cases: Sequence[Mapping[str, Any]]) -> str:
    """Render mismatches.md listing every case where decision/reason codes differ or extraction failed."""
    mismatches = [
        c
        for c in cases
        if c.get("extraction_failed")
        or (not bool(c.get("decision_match")))
        or (not bool(c.get("reason_codes_match")))
    ]
    lines = [
        "# Evaluation Mismatches",
        "",
        f"Total mismatched / extraction-failed cases: **{len(mismatches)}** / {len(cases)}",
        "",
    ]
    if not mismatches:
        lines.append("No mismatches recorded.")
        lines.append("")
        return "\n".join(lines)

    lines.extend(
        [
            "| case_id | label | language | expected_decision | actual_decision | expected_reasons | actual_reasons | raw_response_summary |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    for c in mismatches:
        exp_rc = json.dumps(c.get("expected_reason_codes", []))
        act_rc = (
            "[]"
            if c.get("extraction_failed")
            else json.dumps(c.get("actual_reason_codes", []))
        )
        act_dec = (
            EXTRACTION_FAILED_SENTINEL
            if c.get("extraction_failed")
            else str(c.get("actual_decision", ""))
        )
        summary = str(c.get("raw_response_summary", "")).replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {c['case_id']} | {c['label']} | {c.get('language', '')} | "
            f"{c['expected_decision']} | {act_dec} | `{exp_rc}` | `{act_rc}` | {summary} |"
        )
    lines.append("")
    return "\n".join(lines)


def build_run_readme(
    metrics: Mapping[str, Any],
    *,
    reproduce_cmd: str,
    dataset_path: str,
) -> str:
    """Render README.md summarizing how to reproduce the run and its caveats."""
    cfg = metrics.get("engine_config", {})
    mode = metrics["mode"]
    lines = [
        f"# ARTHIX Evaluation Run ({metrics['timestamp']})",
        "",
        f"- **Mode:** `{mode}`",
        f"- **Dataset:** `{dataset_path}` (sha256: `{metrics['dataset_sha256']}`)",
        f"- **Cases run:** {metrics['n_cases']} (evaluated: {metrics['n_evaluated']}, extraction_failed: {metrics['n_extraction_failed']})",
        f"- **Git commit:** `{metrics.get('git_commit')}` (dirty: `{metrics.get('git_dirty')}`)",
        f"- **Weekly budget:** `INR {cfg.get('weekly_budget')}`",
    ]
    if mode == "rules":
        lines.append(f"- **Extraction confidence (fixed):** `{cfg.get('extraction_confidence')}`")
    else:
        lines.append(f"- **Extract endpoint:** `{cfg.get('extract_url')}`")
        lines.append(f"- **Delay between /extract calls:** `{cfg.get('delay_seconds')}s`")
    lines.extend(
        [
            "",
            "## Reproduce",
            "",
            "```powershell",
            reproduce_cmd,
            "```",
            "",
            "## Caveats",
            "",
        ]
    )
    if metrics.get("is_subset_run"):
        lines.append(
            "- **SUBSET RUN (not comparable to a full run):** `--limit` or `--cases` changes "
            "cumulative weekly spend and therefore C8 budget outcomes."
        )
    if mode == "rules":
        conf = cfg.get("extraction_confidence")
        lines.append(
            f"- **C9 caveat:** `rules` mode uses a fixed `extraction_confidence={conf}`. "
            "C9 (`LOW_CONFIDENCE`, threshold `< 0.75`) is **NOT exercised** by this run."
        )
        lines.append(
            "- **No LLM extraction tested:** `rules` mode sends `gold_invoice` directly to `/evaluate`."
        )
    else:
        lines.append(
            "- **Extraction denominators:** `metrics.json` reports both `strict` (headline) and "
            "`evaluated_only` views. See `eval/NOTES.md` for exact denominator definitions."
        )
        lines.append(
            "- **`notes_text` excluded from headline:** benign remarks in `raw_text` can make "
            "`notes_text` differ from `gold_invoice.notes_text`."
        )
        lines.append(
            "- **Latency transports differ:** `/extract` latency is `HTTP, includes Gemini`; "
            "`/evaluate` latency is `in-process` (`TestClient`)."
        )
    lines.append(
        "- **`/evaluate` latency is in-process (`TestClient`):** excludes TCP/HTTP network overhead."
    )
    lines.append(
        "- **Fresh temp DB:** every run uses an isolated temp SQLite database; `data/arthix.sqlite` is never touched."
    )
    lines.append(
        "- **Labels and engine untouched:** mismatches are reported honestly in `mismatches.md`."
    )
    lines.append("")
    return "\n".join(lines)


def format_timestamp_utc(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")
