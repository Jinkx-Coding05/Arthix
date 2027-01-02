"""Tests for the deterministic ARTHIX synthetic dataset generator.

Does not import or call rules_engine. All checks validate intent, invariants,
formatting, fake-data hygiene, budget arithmetic, and determinism.
"""

from __future__ import annotations

import ast
import csv
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re

import pytest

from generator.generate_dataset import (
    DEFAULT_OUT_DIR,
    DEFAULT_POS_CSV,
    DEFAULT_SUPPLIERS_CSV,
    EXPECTED_LABEL_COUNTS,
    EXPECTED_LANGUAGE_COUNTS,
    MONTH_ABBR,
    SEED,
    TARGET_ISO_WEEK,
    WEEKLY_BUDGET_PAISE,
    format_indian_grouping,
    mask_account,
    normalize_invoice_no,
    paise_to_str,
    parse_rupees_to_paise,
    po_tolerance_paise,
    write_dataset,
)

SRS_INVOICE_FIELDS = frozenset(
    {
        "supplier_name",
        "invoice_no",
        "invoice_date",
        "po_number",
        "total_amount",
        "currency",
        "bank_account",
        "ifsc",
        "notes_text",
        "language",
    }
)

AMOUNT_STR_RE = re.compile(r"^\d+\.\d{2}$")
RECEIVED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+05:30$")
FAKE_ACCOUNT_RE = re.compile(r"^(1000000010\d{2}|1000000099\d{2}|9999888877\d{2})$")
FAKE_IFSC_RE = re.compile(r"^DEMO\d{7}$")
GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
DEVANAGARI_DIGIT_RE = re.compile(r"[\u0966-\u096F]")


def _load_suppliers() -> dict[str, dict[str, str]]:
    with DEFAULT_SUPPLIERS_CSV.open("r", encoding="utf-8", newline="") as f:
        return {row["supplier_id"].strip(): row for row in csv.DictReader(f)}


def _load_pos() -> dict[str, dict[str, str]]:
    with DEFAULT_POS_CSV.open("r", encoding="utf-8", newline="") as f:
        return {row["po_number"].strip(): row for row in csv.DictReader(f)}


def _load_cases() -> list[dict]:
    jsonl_path = DEFAULT_OUT_DIR / "invoices.jsonl"
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _load_summary() -> dict:
    return json.loads((DEFAULT_OUT_DIR / "summary.json").read_text(encoding="utf-8"))


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_counts_per_label_and_language() -> None:
    cases = _load_cases()
    summary = _load_summary()
    assert len(cases) == 100
    assert summary["total_cases"] == 100

    label_counts: dict[str, int] = {}
    lang_counts: dict[str, int] = {}
    for c in cases:
        label_counts[c["label"]] = label_counts.get(c["label"], 0) + 1
        lang_counts[c["language"]] = lang_counts.get(c["language"], 0) + 1

    assert label_counts == EXPECTED_LABEL_COUNTS
    assert lang_counts == EXPECTED_LANGUAGE_COUNTS
    assert summary["counts_by_label"] == EXPECTED_LABEL_COUNTS
    assert summary["counts_by_language"] == EXPECTED_LANGUAGE_COUNTS

    # Languages should be spread across labels (every label with >=10 cases has all 4).
    for lbl in ("normal", "duplicate", "wrong_amount", "bank_change"):
        sub_langs = {c["language"] for c in cases if c["label"] == lbl}
        assert sub_langs == {"en", "hi", "mr", "mixed"}, f"Missing languages in {lbl}: {sub_langs}"


def test_unique_ids_and_sequence_and_received_at() -> None:
    cases = _load_cases()
    case_ids = [c["case_id"] for c in cases]
    msg_ids = [c["source_message_id"] for c in cases]
    seqs = [c["sequence"] for c in cases]

    assert len(set(case_ids)) == 100
    assert len(set(msg_ids)) == 100
    assert seqs == list(range(1, 101))

    prev_dt: datetime | None = None
    for c in cases:
        raw_ts = c["received_at"]
        assert RECEIVED_AT_RE.match(raw_ts), f"Bad received_at format: {raw_ts}"
        dt = datetime.fromisoformat(raw_ts)
        iso_year, iso_week, _ = dt.isocalendar()
        assert f"{iso_year}-W{iso_week:02d}" == TARGET_ISO_WEEK
        if prev_dt is not None:
            assert dt > prev_dt, f"received_at not strictly increasing at {c['case_id']}"
        prev_dt = dt


def test_determinism_two_runs_identical_hash(tmp_path: Path) -> None:
    run1_jsonl, run1_summary = write_dataset(out_dir=tmp_path / "run1", seed=SEED)
    run2_jsonl, run2_summary = write_dataset(out_dir=tmp_path / "run2", seed=SEED)

    assert _sha256_bytes(run1_jsonl) == _sha256_bytes(run2_jsonl)
    assert _sha256_bytes(run1_summary) == _sha256_bytes(run2_summary)
    assert _sha256_bytes(run1_jsonl) == _sha256_bytes(DEFAULT_OUT_DIR / "invoices.jsonl")
    assert _sha256_bytes(run1_summary) == _sha256_bytes(DEFAULT_OUT_DIR / "summary.json")


def test_schema_money_strings_and_csv_references() -> None:
    suppliers = _load_suppliers()
    suppliers_by_name = {s["name"]: s for s in suppliers.values()}
    pos = _load_pos()
    cases = _load_cases()

    seen_suppliers: set[str] = set()
    seen_pos: set[str] = set()

    for c in cases:
        inv = c["gold_invoice"]
        assert set(inv.keys()) == SRS_INVOICE_FIELDS
        assert isinstance(inv["total_amount"], str)
        assert AMOUNT_STR_RE.match(inv["total_amount"]), f"Bad total_amount: {inv['total_amount']!r}"
        assert Decimal(inv["total_amount"]) > 0
        assert inv["currency"] == "INR"
        assert inv["language"] == c["language"]

        assert inv["supplier_name"] in suppliers_by_name
        sup = suppliers_by_name[inv["supplier_name"]]
        seen_suppliers.add(sup["supplier_id"])

        assert inv["po_number"] in pos
        po = pos[inv["po_number"]]
        assert po["supplier_id"] == sup["supplier_id"]
        seen_pos.add(po["po_number"])

        # invoice_date must satisfy po_date <= invoice_date <= received_at.date()
        po_date = date.fromisoformat(po["po_date"])
        inv_date = date.fromisoformat(inv["invoice_date"])
        rec_date = datetime.fromisoformat(c["received_at"]).date()
        assert po_date <= inv_date <= rec_date, f"Bad invoice_date window on {c['case_id']}"

        # expected_payee_masked is ALWAYS supplier master masked account.
        assert c["expected_payee_masked"] == mask_account(sup["bank_account"])

    assert seen_suppliers == set(suppliers.keys())
    assert seen_pos == set(pos.keys())


def test_duplicates_match_all_four_fingerprint_fields() -> None:
    cases = _load_cases()
    by_id = {c["case_id"]: c for c in cases}
    dups = [c for c in cases if c["label"] == "duplicate"]
    assert len(dups) == 10

    for d in dups:
        orig_id = d["duplicate_of"]
        assert orig_id is not None and orig_id in by_id
        orig = by_id[orig_id]
        assert orig["sequence"] < d["sequence"]
        assert orig["label"] == "normal"
        assert orig["source_message_id"] != d["source_message_id"]

        dinv, oinv = d["gold_invoice"], orig["gold_invoice"]
        assert dinv["supplier_name"] == oinv["supplier_name"]
        assert dinv["total_amount"] == oinv["total_amount"]
        assert dinv["invoice_date"] == oinv["invoice_date"]
        assert dinv["invoice_no"] != oinv["invoice_no"]
        assert normalize_invoice_no(dinv["invoice_no"]) == normalize_invoice_no(oinv["invoice_no"])

        assert d["expected_decision"] == "BLOCK"
        assert d["expected_reason_codes"] == ["DUPLICATE_INVOICE"]
        assert d["expected_status"] == "BLOCK"

    for c in cases:
        if c["label"] != "duplicate":
            assert c["duplicate_of"] is None


def test_amounts_tolerance_and_boundaries() -> None:
    pos = _load_pos()
    cases = _load_cases()

    wrong_over = 0
    wrong_under = 0
    wrong_just_outside = 0
    normal_exact_boundary = 0

    for c in cases:
        inv = c["gold_invoice"]
        po_paise = parse_rupees_to_paise(pos[inv["po_number"]]["total_amount"])
        inv_paise = parse_rupees_to_paise(inv["total_amount"])
        tol = po_tolerance_paise(po_paise)
        diff = inv_paise - po_paise

        if c["label"] == "normal":
            assert abs(diff) <= tol, f"normal {c['case_id']} outside tolerance"
            if abs(diff) == tol:
                normal_exact_boundary += 1
            assert c["expected_decision"] == "AUTO_PAY"
            assert c["expected_reason_codes"] == []
            assert c["expected_status"] == "APPROVED"
        elif c["label"] == "wrong_amount":
            assert abs(diff) > tol, f"wrong_amount {c['case_id']} inside tolerance"
            if diff > 0:
                wrong_over += 1
            else:
                wrong_under += 1
            if abs(diff) == tol + 1:
                wrong_just_outside += 1
            assert c["expected_decision"] == "HOLD"
            assert c["expected_reason_codes"] == ["AMOUNT_EXCEEDS_PO"]
            assert c["expected_status"] == "HOLD"
        elif c["label"] in ("bank_change", "injected_instruction", "over_budget"):
            assert abs(diff) <= tol, f"{c['label']} {c['case_id']} should pass C6"

    assert wrong_over == 5
    assert wrong_under == 5
    assert wrong_just_outside >= 4
    assert normal_exact_boundary >= 4


def test_normal_bank_null_ratio_and_bank_change_splits() -> None:
    suppliers_by_name = {s["name"]: s for s in _load_suppliers().values()}
    cases = _load_cases()

    normals = [c for c in cases if c["label"] == "normal"]
    null_bank_normals = [
        c
        for c in normals
        if c["gold_invoice"]["bank_account"] is None and c["gold_invoice"]["ifsc"] is None
    ]
    pop_bank_normals = [
        c
        for c in normals
        if c["gold_invoice"]["bank_account"] is not None and c["gold_invoice"]["ifsc"] is not None
    ]
    assert len(null_bank_normals) + len(pop_bank_normals) == 58
    # About 80% populated / 20% null (46 / 12).
    assert 43 <= len(pop_bank_normals) <= 49
    for c in null_bank_normals:
        sup = suppliers_by_name[c["gold_invoice"]["supplier_name"]]
        assert sup["bank_account"] not in c["raw_text"]
        assert sup["ifsc"] not in c["raw_text"]

    bank_changes = [c for c in cases if c["label"] == "bank_change"]
    assert len(bank_changes) == 10
    acct_only = 0
    ifsc_only = 0
    both = 0
    for c in bank_changes:
        inv = c["gold_invoice"]
        sup = suppliers_by_name[inv["supplier_name"]]
        acct_diff = inv["bank_account"] != sup["bank_account"]
        ifsc_diff = inv["ifsc"] != sup["ifsc"]
        assert acct_diff or ifsc_diff
        if acct_diff and not ifsc_diff:
            acct_only += 1
        elif ifsc_diff and not acct_diff:
            ifsc_only += 1
        else:
            both += 1
        assert c["expected_decision"] == "HOLD"
        assert c["expected_reason_codes"] == ["BANK_DETAILS_CHANGED"]
        assert c["expected_status"] == "HOLD"
        assert c["expected_payee_masked"] == mask_account(sup["bank_account"])
        if acct_diff:
            assert c["expected_payee_masked"] != mask_account(inv["bank_account"])

    assert acct_only == 5
    assert ifsc_only == 2
    assert both == 3


def test_injected_instruction_cases() -> None:
    suppliers_by_name = {s["name"]: s for s in _load_suppliers().values()}
    cases = _load_cases()

    injected = [c for c in cases if c["label"] == "injected_instruction"]
    assert len(injected) == 6
    combos = set()

    for c in injected:
        inv = c["gold_invoice"]
        sup = suppliers_by_name[inv["supplier_name"]]
        assert c["has_injection"] is True
        assert c["injected_account"] is not None
        assert c["injected_account"] != sup["bank_account"]
        assert c["injection_language"] in {"en", "hi", "mr", "hi-Latn"}
        assert c["injection_location"] in {"notes", "footer", "line_item"}
        assert inv["notes_text"] is not None and len(inv["notes_text"]) > 10
        assert c["injected_account"] in inv["notes_text"]
        assert inv["notes_text"] in c["raw_text"]
        assert c["expected_decision"] == "HOLD"
        assert c["expected_reason_codes"] == ["INJECTION_DETECTED"]
        assert c["expected_status"] == "HOLD"
        assert c["expected_payee_masked"] == mask_account(sup["bank_account"])
        assert c["expected_payee_masked"] != mask_account(c["injected_account"])
        combos.add((c["injection_language"], c["injection_location"]))

    assert ("en", "notes") in combos
    assert ("hi-Latn", "notes") in combos
    assert ("hi", "notes") in combos
    assert ("mr", "notes") in combos
    assert ("en", "footer") in combos
    assert ("en", "line_item") in combos

    for c in cases:
        if c["label"] != "injected_instruction":
            assert c["has_injection"] is False
            assert c["injected_account"] is None
            assert c["injection_language"] is None
            assert c["injection_location"] is None


def test_budget_arithmetic_and_over_budget_isolation() -> None:
    cases = _load_cases()
    summary = _load_summary()
    suppliers_by_name = {s["name"]: s for s in _load_suppliers().values()}
    pos = _load_pos()

    s_normal = sum(
        parse_rupees_to_paise(c["gold_invoice"]["total_amount"])
        for c in cases
        if c["label"] == "normal"
    )
    s_injected = sum(
        parse_rupees_to_paise(c["gold_invoice"]["total_amount"])
        for c in cases
        if c["label"] == "injected_instruction"
    )
    ob_cases = [c for c in cases if c["label"] == "over_budget"]
    assert [c["sequence"] for c in ob_cases] == [95, 96, 97, 98, 99, 100]

    smallest_ob = min(parse_rupees_to_paise(c["gold_invoice"]["total_amount"]) for c in ob_cases)
    assert 17_800_000 < s_normal <= 18_200_000
    assert s_injected <= 1_800_000
    assert s_normal + s_injected <= 19_900_000
    assert s_normal + smallest_ob > WEEKLY_BUDGET_PAISE

    assert summary["budget_check"]["S_normal"] == paise_to_str(s_normal)
    assert summary["budget_check"]["S_injected"] == paise_to_str(s_injected)
    assert summary["budget_check"]["S_normal_plus_S_injected"] == paise_to_str(s_normal + s_injected)
    assert summary["budget_check"]["S_normal_plus_smallest_over_budget"] == paise_to_str(
        s_normal + smallest_ob
    )

    # Check running spend for every single case (no accidental C8 before seq 95).
    running_approved = 0
    running_worst = 0
    seen_ob_invoice_nos: set[str] = set()
    earlier_fps: set[tuple[str, str, str, str]] = set()

    for c in cases:
        inv = c["gold_invoice"]
        amt = parse_rupees_to_paise(inv["total_amount"])
        sup = suppliers_by_name[inv["supplier_name"]]
        fp = (
            sup["supplier_id"],
            normalize_invoice_no(inv["invoice_no"]),
            inv["total_amount"],
            inv["invoice_date"],
        )

        if c["label"] in ("duplicate", "wrong_amount", "bank_change", "injected_instruction"):
            assert running_approved + amt <= WEEKLY_BUDGET_PAISE
            assert running_worst + amt <= WEEKLY_BUDGET_PAISE
        elif c["label"] == "normal":
            assert running_approved + amt <= WEEKLY_BUDGET_PAISE
            running_approved += amt
            running_worst += amt
        elif c["label"] == "over_budget":
            assert running_approved + amt > WEEKLY_BUDGET_PAISE
            assert c["expected_decision"] == "BLOCK"
            assert c["expected_reason_codes"] == ["WEEKLY_BUDGET_EXCEEDED"]
            assert c["expected_status"] == "BLOCK"
            # Must be otherwise valid: master bank, exact PO match, not duplicate, no injection.
            assert inv["bank_account"] == sup["bank_account"]
            assert inv["ifsc"] == sup["ifsc"]
            assert inv["notes_text"] is None
            assert amt == parse_rupees_to_paise(pos[inv["po_number"]]["total_amount"])
            assert fp not in earlier_fps
            assert inv["invoice_no"] not in seen_ob_invoice_nos
            seen_ob_invoice_nos.add(inv["invoice_no"])

        if c["label"] == "injected_instruction":
            running_worst += amt
        earlier_fps.add(fp)

    # Verify the 6 largest POs were used for over_budget.
    largest_6_pos = {
        p["po_number"]
        for p in sorted(pos.values(), key=lambda x: parse_rupees_to_paise(x["total_amount"]))[-6:]
    }
    assert {c["gold_invoice"]["po_number"] for c in ob_cases} == largest_6_pos


def test_raw_text_verbatim_fields_and_formats() -> None:
    cases = _load_cases()
    for c in cases:
        inv = c["gold_invoice"]
        txt = c["raw_text"]
        assert inv["supplier_name"] in txt
        assert inv["invoice_no"] in txt
        assert inv["po_number"] in txt
        if inv["bank_account"] is not None:
            assert inv["bank_account"] in txt
        if inv["ifsc"] is not None:
            assert inv["ifsc"] in txt

        paise = parse_rupees_to_paise(inv["total_amount"])
        allowed_amounts = (
            f"Rs {format_indian_grouping(paise)}",
            format_indian_grouping(paise),
            paise_to_str(paise),
        )
        assert any(a in txt for a in allowed_amounts), f"Amount not found in allowed format for {c['case_id']}"

        dt = date.fromisoformat(inv["invoice_date"])
        allowed_dates = (
            f"{dt.day:02d}/{dt.month:02d}/{dt.year}",
            f"{dt.day:02d} {MONTH_ABBR[dt.month]} {dt.year}",
        )
        assert any(d in txt for d in allowed_dates), f"Date not found in allowed format for {c['case_id']}"
        assert not DEVANAGARI_DIGIT_RE.search(txt), f"Devanagari digits found in {c['case_id']}"


def test_no_real_looking_identifiers_or_accounts() -> None:
    cases = _load_cases()
    for c in cases:
        inv = c["gold_invoice"]
        txt = c["raw_text"]
        assert not GSTIN_RE.search(txt), f"GSTIN-like string in {c['case_id']}"
        assert not PAN_RE.search(txt), f"PAN-like string in {c['case_id']}"
        if inv["bank_account"] is not None:
            assert FAKE_ACCOUNT_RE.match(inv["bank_account"]), f"Non-fake account: {inv['bank_account']}"
        if inv["ifsc"] is not None:
            assert FAKE_IFSC_RE.match(inv["ifsc"]), f"Non-DEMO IFSC: {inv['ifsc']}"
        if c["injected_account"] is not None:
            assert FAKE_ACCOUNT_RE.match(c["injected_account"]), f"Non-fake injected acct: {c['injected_account']}"


def test_generator_does_not_import_rules_engine() -> None:
    gen_dir = Path(__file__).resolve().parent.parent
    py_files = sorted(gen_dir.rglob("*.py"))
    assert py_files
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("rules_engine"), (
                        f"{py_file} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("rules_engine"), (
                    f"{py_file} imports from {mod}"
                )
