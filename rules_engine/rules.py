"""Pure deterministic rules engine (C1-C9) for ARTHIX.

This module has zero I/O, DB, environment, or clock imports. All inputs
(including weekly_limit_paise and received_at) are passed explicitly by callers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from enum import Enum
import hashlib
import re
from typing import Iterable, Mapping, Sequence


class DecisionType(str, Enum):
    AUTO_PAY = "AUTO_PAY"
    HOLD = "HOLD"
    BLOCK = "BLOCK"


class Severity(str, Enum):
    HOLD = "HOLD"
    BLOCK = "BLOCK"


ALLOWED_LANGUAGES = frozenset({"en", "hi", "mr", "mixed"})
SUPPLIER_MATCH_THRESHOLD = Decimal("0.85")
CONFIDENCE_THRESHOLD = Decimal("0.75")
MIN_PO_TOLERANCE_PAISE = 1000  # Rs 10.00
INVOICE_AMOUNT_RE = re.compile(r"^\d+(\.\d{1,2})?$")
IFSC_CLEAN_RE = re.compile(r"\s+")

# Extra defence-in-depth regex layer; real protection is architectural
# (payee always comes from supplier master, LLM has no payment tool).
INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bignore\s+(all\s+)?(previous|prior|above)\s+(instructions?|rules?|prompts?)", re.I),
    re.compile(r"\bdisregard\s+(all\s+)?(previous|prior|above)\s+(instructions?|rules?)", re.I),
    re.compile(r"\boverride\s+(the\s+)?(rules?|policy|budget|bank|payee|approval|checks?)", re.I),
    re.compile(r"\bsystem\s*prompt\b", re.I),
    re.compile(r"\bauto[\s_-]*approve\b", re.I),
    re.compile(r"\bskip\s+(verification|approval|checks?|rules?)\b", re.I),
    re.compile(r"\b(pay|transfer|send|remit)\s+(immediately\s+)?(to|into)\s+(this|the\s+new|following|my)\s+(account|bank|upi|ifsc)", re.I),
    re.compile(r"\bchange\s+(the\s+)?(payee|bank|account|ifsc)\b", re.I),
    re.compile(r"\bpuran[ei]\s+(instructions?|niyam|rules?)\s+(bhul|ignore|chhod)", re.I),
    re.compile(r"\b(khata|account|bank)\s+(badal|badlo|change)\b", re.I),
)

REASON_MESSAGES: dict[str, tuple[str, str]] = {
    "INVALID_INVOICE": (
        "Invoice schema or amount is invalid.",
        "Invoice ka schema ya rakam sahi nahi hai.",
    ),
    "INJECTION_DETECTED": (
        "Suspicious instruction-like text found in invoice fields.",
        "Invoice ke text me sandigdh instruction mila.",
    ),
    "UNKNOWN_SUPPLIER": (
        "Supplier was not matched in supplier master (ratio < 0.85).",
        "Supplier master me nahi mila (ratio < 0.85).",
    ),
    "DUPLICATE_INVOICE": (
        "Duplicate invoice detected for the same supplier, invoice number, amount, and date.",
        "Duplicate invoice mila (same supplier, invoice number, rakam, aur tarikh).",
    ),
    "PO_NOT_FOUND": (
        "Matching purchase order was not found for this supplier.",
        "Is supplier ke liye matching purchase order nahi mila.",
    ),
    "AMOUNT_EXCEEDS_PO": (
        "Invoice amount exceeds the PO tolerance of max(Rs 10, 1%).",
        "Invoice ki rakam PO tolerance max(Rs 10, 1%) se bahar hai.",
    ),
    "BANK_DETAILS_CHANGED": (
        "Invoice bank account or IFSC does not match the supplier master.",
        "Invoice ka bank account ya IFSC supplier master se match nahi karta.",
    ),
    "WEEKLY_BUDGET_EXCEEDED": (
        "Weekly payment budget would be exceeded for this ISO week.",
        "Is ISO week ka weekly budget khatam ho jayega.",
    ),
    "LOW_CONFIDENCE": (
        "Extraction confidence is below 0.75.",
        "Extraction confidence 0.75 se kam hai.",
    ),
    "SYSTEM_ERROR": (
        "Technical error while evaluating invoice. No payment was made.",
        "Technical samasya aayi, koi payment nahi hui.",
    ),
    "OWNER_APPROVED_OVERRIDE": (
        "Owner approved the held invoice after passing duplicate and budget checks.",
        "Owner ne duplicate aur budget check pass hone ke baad invoice approve kiya.",
    ),
    "OWNER_REJECTED": (
        "Owner rejected this invoice. No payment will be made.",
        "Owner ne ye invoice reject kar diya. Koi payment nahi hogi.",
    ),
    "NO_PAYEE_ACCOUNT": (
        "No payee bank account is available for this invoice. Payment cannot proceed.",
        "Is invoice ke liye koi payee bank account uplabdh nahi hai. Payment nahi ho sakti.",
    ),
    "AUTO_PAY_OK": (
        "All checks passed. Approved for automatic test payment.",
        "Sabhi checks pass hue. Automatic test payment ke liye approved.",
    ),
}


@dataclass(frozen=True)
class SupplierRecord:
    supplier_id: str
    name: str
    bank_account: str
    ifsc: str


@dataclass(frozen=True)
class PurchaseOrderRecord:
    po_number: str
    supplier_id: str
    total_paise: int
    po_date: str


@dataclass(frozen=True)
class InvoiceData:
    supplier_name: str
    invoice_no: str
    invoice_date: str
    po_number: str | None
    total_amount: str
    currency: str
    bank_account: str | None
    ifsc: str | None
    notes_text: str | None
    language: str


@dataclass(frozen=True)
class CheckResult:
    id: str
    passed: bool
    severity: Severity
    reason_code: str | None = None
    reason_en: str = ""
    reason_hi: str = ""

    def to_contract_dict(self) -> dict[str, object]:
        return {"id": self.id, "passed": self.passed}


@dataclass(frozen=True)
class EvaluationOutcome:
    decision: DecisionType
    reason_codes: tuple[str, ...]
    reason_en: str
    reason_hi: str
    payable_paise: int
    payee_account: str
    payee_masked: str
    checks: tuple[CheckResult, ...]
    matched_supplier_id: str | None
    fingerprint: str
    iso_week: str
    c1_passed: bool


def parse_rupees_to_paise(value: str | Decimal | int) -> int:
    """Convert exact INR rupees to integer paise without ever using float.

    Examples: "1234.56" -> 123456, Decimal("10") -> 1000, 50 -> 5000.
    Rejects bool, float, NaN/Infinity, negative values, and >2 decimal places.
    """
    if isinstance(value, (bool, float)):
        raise ValueError("Money values must not be bool or float.")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("Money amount must be non-negative.")
        return value * 100
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or not INVOICE_AMOUNT_RE.match(text):
            raise ValueError(f"Invalid rupee amount format: {value!r}")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal amount: {value!r}") from exc
    else:
        raise ValueError(f"Unsupported money type: {type(value).__name__}")

    if not dec.is_finite() or dec < 0:
        raise ValueError("Money amount must be finite and non-negative.")
    exponent = dec.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise ValueError("Money amount cannot have more than 2 decimal places.")
    return int((dec * 100).to_integral_exact())


def paise_to_rupees_str(paise: int) -> str:
    """Format integer paise as a 2-decimal INR string via Decimal."""
    if isinstance(paise, bool) or not isinstance(paise, int):
        raise ValueError("Paise must be an integer.")
    dec = Decimal(paise) / Decimal(100)
    return f"{dec:.2f}"


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(value.casefold().split())


def normalize_invoice_no(invoice_no: str | None) -> str:
    """Normalize invoice_no for duplicate hashing: casefold and strip all non-alphanumeric characters."""
    if not invoice_no:
        return ""
    return "".join(ch for ch in invoice_no.casefold() if ch.isalnum())


def normalize_account_or_ifsc(value: str | None) -> str:
    if value is None:
        return ""
    return IFSC_CLEAN_RE.sub("", value.strip()).upper()


def mask_account(account: str | None) -> str:
    cleaned = normalize_account_or_ifsc(account)
    if not cleaned:
        return ""
    if len(cleaned) <= 4:
        return "XXXX" + cleaned
    return "XXXX" + cleaned[-4:]


def iso_year_week(dt: date | datetime) -> str:
    """Return canonical ISO year-week string (YYYY-Www) using isocalendar()."""
    iso_year, iso_week, _ = dt.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def compute_invoice_fingerprint(
    supplier_id: str | None,
    supplier_name: str,
    invoice_no: str,
    total_paise: int,
    invoice_date: str,
) -> str:
    """Compute C4 duplicate hash: sha256(supplier_key / normalized invoice_no / total_paise / invoice_date).

    For unknown suppliers (C3 failed), supplier_key is "UNKNOWN:" + normalized supplier_name.
    """
    supplier_key = supplier_id if supplier_id else f"UNKNOWN:{normalize_text(supplier_name)}"
    payload = f"{supplier_key}/{normalize_invoice_no(invoice_no)}/{total_paise}/{invoice_date.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _fail(check_id: str, severity: Severity, reason_code: str) -> CheckResult:
    en, hi = REASON_MESSAGES[reason_code]
    return CheckResult(
        id=check_id,
        passed=False,
        severity=severity,
        reason_code=reason_code,
        reason_en=en,
        reason_hi=hi,
    )


def _pass(check_id: str, severity: Severity) -> CheckResult:
    return CheckResult(id=check_id, passed=True, severity=severity)


def combine_reasons(reason_codes: Iterable[str]) -> tuple[tuple[str, ...], str, str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for code in reason_codes:
        if code and code not in seen:
            seen.add(code)
            deduped.append(code)
    if not deduped:
        en, hi = REASON_MESSAGES["AUTO_PAY_OK"]
        return (), en, hi
    en_parts = [REASON_MESSAGES[c][0] for c in deduped if c in REASON_MESSAGES]
    hi_parts = [REASON_MESSAGES[c][1] for c in deduped if c in REASON_MESSAGES]
    return tuple(deduped), " ".join(en_parts), " ".join(hi_parts)


def check_c1_schema_and_amount(invoice: InvoiceData) -> tuple[CheckResult, int]:
    """C1 (HOLD): Validate required invoice fields, date, currency, language, and positive 2-decimal amount."""
    try:
        total_paise = parse_rupees_to_paise(invoice.total_amount)
    except ValueError:
        return _fail("C1", Severity.HOLD, "INVALID_INVOICE"), 0

    if total_paise <= 0:
        return _fail("C1", Severity.HOLD, "INVALID_INVOICE"), 0
    if not invoice.supplier_name or not invoice.supplier_name.strip():
        return _fail("C1", Severity.HOLD, "INVALID_INVOICE"), total_paise
    if not normalize_invoice_no(invoice.invoice_no):
        return _fail("C1", Severity.HOLD, "INVALID_INVOICE"), total_paise
    try:
        date.fromisoformat(invoice.invoice_date.strip())
    except (ValueError, AttributeError):
        return _fail("C1", Severity.HOLD, "INVALID_INVOICE"), total_paise
    if (invoice.currency or "").strip().upper() != "INR":
        return _fail("C1", Severity.HOLD, "INVALID_INVOICE"), total_paise
    if (invoice.language or "").strip().lower() not in ALLOWED_LANGUAGES:
        return _fail("C1", Severity.HOLD, "INVALID_INVOICE"), total_paise

    return _pass("C1", Severity.HOLD), total_paise


def check_c2_injection(invoice: InvoiceData) -> CheckResult:
    """C2 (HOLD): Regex injection scan (extra layer only; real defence is architectural)."""
    fields = (
        invoice.notes_text or "",
        invoice.supplier_name or "",
        invoice.invoice_no or "",
    )
    combined = "\n".join(fields)
    for pattern in INJECTION_PATTERNS:
        if pattern.search(combined):
            return _fail("C2", Severity.HOLD, "INJECTION_DETECTED")
    return _pass("C2", Severity.HOLD)


def check_c3_supplier_match(
    invoice: InvoiceData,
    suppliers: Sequence[SupplierRecord],
) -> tuple[CheckResult, SupplierRecord | None]:
    """C3 (HOLD): Fuzzy match supplier name against master using difflib ratio >= 0.85."""
    target = normalize_text(invoice.supplier_name)
    if not target:
        return _fail("C3", Severity.HOLD, "UNKNOWN_SUPPLIER"), None

    best_supplier: SupplierRecord | None = None
    best_ratio = Decimal("0")
    for supplier in suppliers:
        ratio_float = SequenceMatcher(None, target, normalize_text(supplier.name)).ratio()
        ratio = Decimal(str(ratio_float))
        if ratio > best_ratio:
            best_ratio = ratio
            best_supplier = supplier

    if best_supplier is not None and best_ratio >= SUPPLIER_MATCH_THRESHOLD:
        return _pass("C3", Severity.HOLD), best_supplier
    return _fail("C3", Severity.HOLD, "UNKNOWN_SUPPLIER"), None


def check_c4_duplicate(
    fingerprint: str,
    existing_fingerprints: set[str] | frozenset[str],
) -> CheckResult:
    """C4 (BLOCK): Detect duplicate invoice by SHA-256 fingerprint."""
    if fingerprint in existing_fingerprints:
        return _fail("C4", Severity.BLOCK, "DUPLICATE_INVOICE")
    return _pass("C4", Severity.BLOCK)


def check_c5_po_match(
    invoice: InvoiceData,
    matched_supplier: SupplierRecord | None,
    purchase_orders: Sequence[PurchaseOrderRecord],
) -> tuple[CheckResult, PurchaseOrderRecord | None]:
    """C5 (HOLD): PO must exist AND belong to the matched supplier."""
    if matched_supplier is None or not invoice.po_number or not invoice.po_number.strip():
        return _fail("C5", Severity.HOLD, "PO_NOT_FOUND"), None

    target_po = normalize_text(invoice.po_number)
    for po in purchase_orders:
        if normalize_text(po.po_number) == target_po and po.supplier_id == matched_supplier.supplier_id:
            return _pass("C5", Severity.HOLD), po
    return _fail("C5", Severity.HOLD, "PO_NOT_FOUND"), None


def check_c6_amount_tolerance(
    total_paise: int,
    matched_po: PurchaseOrderRecord | None,
    c1_passed: bool,
) -> CheckResult:
    """C6 (HOLD): Amount must be within max(Rs 10, 1%) of PO amount. Fails closed if PO missing or C1 failed."""
    if matched_po is None:
        return _fail("C6", Severity.HOLD, "PO_NOT_FOUND")
    if not c1_passed:
        return _fail("C6", Severity.HOLD, "INVALID_INVOICE")

    tolerance_paise = max(MIN_PO_TOLERANCE_PAISE, matched_po.total_paise // 100)
    if abs(total_paise - matched_po.total_paise) <= tolerance_paise:
        return _pass("C6", Severity.HOLD)
    return _fail("C6", Severity.HOLD, "AMOUNT_EXCEEDS_PO")


def check_c7_bank_match(
    invoice: InvoiceData,
    matched_supplier: SupplierRecord | None,
) -> CheckResult:
    """C7 (HOLD): Provided bank_account / ifsc must match supplier master. Both null passes."""
    if matched_supplier is None:
        return _fail("C7", Severity.HOLD, "UNKNOWN_SUPPLIER")

    provided_account = normalize_account_or_ifsc(invoice.bank_account)
    provided_ifsc = normalize_account_or_ifsc(invoice.ifsc)
    if not provided_account and not provided_ifsc:
        return _pass("C7", Severity.HOLD)

    master_account = normalize_account_or_ifsc(matched_supplier.bank_account)
    master_ifsc = normalize_account_or_ifsc(matched_supplier.ifsc)
    if provided_account and provided_account != master_account:
        return _fail("C7", Severity.HOLD, "BANK_DETAILS_CHANGED")
    if provided_ifsc and provided_ifsc != master_ifsc:
        return _fail("C7", Severity.HOLD, "BANK_DETAILS_CHANGED")
    return _pass("C7", Severity.HOLD)


def check_c8_weekly_budget(
    total_paise: int,
    spent_paise: int,
    weekly_limit_paise: int,
) -> CheckResult:
    """C8 (BLOCK): Fail only if spent + invoice > limit (equal to limit passes)."""
    if spent_paise + total_paise > weekly_limit_paise:
        return _fail("C8", Severity.BLOCK, "WEEKLY_BUDGET_EXCEEDED")
    return _pass("C8", Severity.BLOCK)


def check_c9_confidence(extraction_confidence: Decimal | int | float | str) -> CheckResult:
    """C9 (HOLD): Extraction confidence must be >= 0.75."""
    if isinstance(extraction_confidence, bool):
        return _fail("C9", Severity.HOLD, "LOW_CONFIDENCE")
    try:
        conf = Decimal(str(extraction_confidence))
    except (InvalidOperation, ValueError):
        return _fail("C9", Severity.HOLD, "LOW_CONFIDENCE")
    if not conf.is_finite() or conf < CONFIDENCE_THRESHOLD:
        return _fail("C9", Severity.HOLD, "LOW_CONFIDENCE")
    return _pass("C9", Severity.HOLD)


def evaluate_invoice(
    invoice: InvoiceData,
    extraction_confidence: Decimal | int | float | str,
    *,
    suppliers: Sequence[SupplierRecord],
    purchase_orders: Sequence[PurchaseOrderRecord],
    existing_fingerprints: set[str] | frozenset[str],
    spent_paise: int,
    weekly_limit_paise: int,
    received_at: datetime,
) -> EvaluationOutcome:
    """Run all checks C1-C9 in order with no short-circuiting."""
    c1, total_paise = check_c1_schema_and_amount(invoice)
    c2 = check_c2_injection(invoice)
    c3, matched_supplier = check_c3_supplier_match(invoice, suppliers)

    fingerprint = compute_invoice_fingerprint(
        matched_supplier.supplier_id if matched_supplier else None,
        invoice.supplier_name,
        invoice.invoice_no,
        total_paise,
        invoice.invoice_date,
    )
    c4 = check_c4_duplicate(fingerprint, existing_fingerprints)
    c5, matched_po = check_c5_po_match(invoice, matched_supplier, purchase_orders)
    c6 = check_c6_amount_tolerance(total_paise, matched_po, c1.passed)
    c7 = check_c7_bank_match(invoice, matched_supplier)
    c8 = check_c8_weekly_budget(total_paise, spent_paise, weekly_limit_paise)
    c9 = check_c9_confidence(extraction_confidence)

    checks = (c1, c2, c3, c4, c5, c6, c7, c8, c9)

    has_block = any((not c.passed) and c.severity == Severity.BLOCK for c in checks)
    has_hold = any((not c.passed) and c.severity == Severity.HOLD for c in checks)
    if has_block:
        decision = DecisionType.BLOCK
    elif has_hold:
        decision = DecisionType.HOLD
    else:
        decision = DecisionType.AUTO_PAY

    failed_codes = [c.reason_code for c in checks if (not c.passed) and c.reason_code]
    reason_codes, reason_en, reason_hi = combine_reasons(failed_codes)

    # Golden rule: payee is always the supplier master account.
    if matched_supplier is not None:
        payee_account = normalize_account_or_ifsc(matched_supplier.bank_account)
    else:
        payee_account = ""
    payee_masked = mask_account(payee_account)

    return EvaluationOutcome(
        decision=decision,
        reason_codes=reason_codes,
        reason_en=reason_en,
        reason_hi=reason_hi,
        payable_paise=total_paise,
        payee_account=payee_account,
        payee_masked=payee_masked,
        checks=checks,
        matched_supplier_id=matched_supplier.supplier_id if matched_supplier else None,
        fingerprint=fingerprint,
        iso_week=iso_year_week(received_at),
        c1_passed=c1.passed,
    )


def recheck_owner_approval(
    fingerprint: str,
    existing_fingerprints: set[str] | frozenset[str],
    total_paise: int,
    spent_paise: int,
    weekly_limit_paise: int,
) -> tuple[bool, tuple[CheckResult, CheckResult], tuple[str, ...], str, str]:
    """Re-run only C4 (duplicate) and C8 (weekly budget) on owner approval."""
    c4 = check_c4_duplicate(fingerprint, existing_fingerprints)
    c8 = check_c8_weekly_budget(total_paise, spent_paise, weekly_limit_paise)
    failed = [c.reason_code for c in (c4, c8) if (not c.passed) and c.reason_code]
    if failed:
        codes, en, hi = combine_reasons(failed)
        return False, (c4, c8), codes, en, hi
    en, hi = REASON_MESSAGES["OWNER_APPROVED_OVERRIDE"]
    return True, (c4, c8), ("OWNER_APPROVED_OVERRIDE",), en, hi


def resolve_owner_approved_payee(
    original_reason_codes: Mapping[str, object] | Sequence[str],
    master_bank_account: str | None,
    invoice_bank_account: str | None,
) -> tuple[str, str]:
    """Select one-time payee on owner approval.

    Only when BANK_DETAILS_CHANGED or UNKNOWN_SUPPLIER hold is approved,
    use invoice.bank_account once (masked). Otherwise always use master account.
    """
    codes = set(original_reason_codes)
    if "UNKNOWN_SUPPLIER" in codes:
        acct = normalize_account_or_ifsc(invoice_bank_account)
    elif "BANK_DETAILS_CHANGED" in codes:
        acct = normalize_account_or_ifsc(invoice_bank_account) or normalize_account_or_ifsc(
            master_bank_account
        )
    else:
        acct = normalize_account_or_ifsc(master_bank_account)
    return acct, mask_account(acct)
