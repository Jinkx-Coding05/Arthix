"""FastAPI service for ARTHIX deterministic rules engine (:8000)."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import hmac
import io
import json
import os
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, StrictStr, field_validator

from .db import (
    DEFAULT_DB_PATH,
    DEFAULT_POS_CSV,
    DEFAULT_SUPPLIERS_CSV,
    RulesDB,
    _utc_now_iso,
)
from .rules import (
    DecisionType,
    InvoiceData,
    REASON_MESSAGES,
    evaluate_invoice,
    iso_year_week,
    paise_to_rupees_str,
    parse_rupees_to_paise,
    recheck_owner_approval,
    resolve_owner_approved_payee,
)

DEFAULT_WEEKLY_BUDGET_RUPEES = "200000"


class InvoicePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supplier_name: str
    invoice_no: str
    invoice_date: str
    po_number: str | None = None
    total_amount: StrictStr
    currency: str
    bank_account: str | None = None
    ifsc: str | None = None
    notes_text: str | None = None
    language: str


class EvaluateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_message_id: str
    received_at: str
    invoice: InvoicePayload
    extraction_confidence: float | int | str

    @field_validator("received_at")
    @classmethod
    def _validate_received_at(cls, value: str) -> str:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        datetime.fromisoformat(text)
        return value


class CheckItem(BaseModel):
    id: str
    passed: bool


class EvaluateResponse(BaseModel):
    decision_id: str
    decision: str
    reason_codes: list[str]
    reason_en: str
    reason_hi: str
    payable_amount: str
    payee_masked: str
    checks: list[CheckItem]


class OwnerDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: str
    action: Literal["approve", "reject"]


class OwnerDecisionResponse(BaseModel):
    decision_id: str
    decision: str
    status: str
    reason_codes: list[str]
    reason_en: str
    reason_hi: str
    payable_amount: str
    payee_masked: str


class PayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: str


class PayResponse(BaseModel):
    payment_id: str
    status: str
    mode: str


def _parse_received_at(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _get_weekly_limit_paise(app: FastAPI) -> int:
    override = getattr(app.state, "weekly_limit_paise", None)
    if override is not None:
        return int(override)
    raw = os.environ.get("WEEKLY_BUDGET", DEFAULT_WEEKLY_BUDGET_RUPEES).strip()
    if not raw:
        raw = DEFAULT_WEEKLY_BUDGET_RUPEES
    return parse_rupees_to_paise(raw)


def _require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    expected = os.environ.get("ARTHIX_API_KEY", "")
    if not expected:
        return
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


def _row_to_evaluate_response(row) -> EvaluateResponse:
    return EvaluateResponse(
        decision_id=row["decision_id"],
        decision=row["decision"],
        reason_codes=json.loads(row["reason_codes_json"]),
        reason_en=row["reason_en"],
        reason_hi=row["reason_hi"],
        payable_amount=paise_to_rupees_str(int(row["payable_paise"])),
        payee_masked=row["payee_masked"],
        checks=[CheckItem(**c) for c in json.loads(row["checks_json"])],
    )


def _row_to_owner_response(row) -> OwnerDecisionResponse:
    return OwnerDecisionResponse(
        decision_id=row["decision_id"],
        decision=row["decision"],
        status=row["status"],
        reason_codes=json.loads(row["reason_codes_json"]),
        reason_en=row["reason_en"],
        reason_hi=row["reason_hi"],
        payable_amount=paise_to_rupees_str(int(row["payable_paise"])),
        payee_masked=row["payee_masked"],
    )


def create_app(
    *,
    db_path: Path | str | None = None,
    suppliers_csv: Path | str = DEFAULT_SUPPLIERS_CSV,
    pos_csv: Path | str = DEFAULT_POS_CSV,
    weekly_limit_paise: int | None = None,
) -> FastAPI:
    app = FastAPI(title="ARTHIX Rules Engine", version="1.0.0")
    resolved_db = Path(db_path) if db_path is not None else Path(
        os.environ.get("ARTHIX_DB_PATH", str(DEFAULT_DB_PATH))
    )
    app.state.db = RulesDB(resolved_db, suppliers_csv=suppliers_csv, pos_csv=pos_csv)
    app.state.weekly_limit_paise = weekly_limit_paise

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/evaluate",
        response_model=EvaluateResponse,
        dependencies=[Depends(_require_api_key)],
    )
    def evaluate(payload: EvaluateRequest) -> EvaluateResponse:
        db: RulesDB = app.state.db
        try:
            weekly_limit = _get_weekly_limit_paise(app)
            received_dt = _parse_received_at(payload.received_at)
            invoice_data = InvoiceData(
                supplier_name=payload.invoice.supplier_name,
                invoice_no=payload.invoice.invoice_no,
                invoice_date=payload.invoice.invoice_date,
                po_number=payload.invoice.po_number,
                total_amount=payload.invoice.total_amount,
                currency=payload.invoice.currency,
                bank_account=payload.invoice.bank_account,
                ifsc=payload.invoice.ifsc,
                notes_text=payload.invoice.notes_text,
                language=payload.invoice.language,
            )

            with db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing = db.get_decision_by_message_id(conn, payload.source_message_id)
                    if existing is not None:
                        conn.execute("COMMIT;")
                        return _row_to_evaluate_response(existing)

                    suppliers = db.list_suppliers(conn)
                    purchase_orders = db.list_purchase_orders(conn)
                    existing_fps = db.get_existing_fingerprints(conn)
                    target_week = iso_year_week(received_dt)
                    spent_paise = db.get_spent_paise_for_week(conn, target_week)

                    outcome = evaluate_invoice(
                        invoice_data,
                        payload.extraction_confidence,
                        suppliers=suppliers,
                        purchase_orders=purchase_orders,
                        existing_fingerprints=existing_fps,
                        spent_paise=spent_paise,
                        weekly_limit_paise=weekly_limit,
                        received_at=received_dt,
                    )

                    status = (
                        "APPROVED"
                        if outcome.decision == DecisionType.AUTO_PAY
                        else outcome.decision.value
                    )
                    now_iso = _utc_now_iso()
                    cur = conn.execute(
                        """
                        INSERT INTO invoices (
                            source_message_id, fingerprint, supplier_id, supplier_name,
                            invoice_no, invoice_date, po_number, total_paise, currency,
                            bank_account, ifsc, notes_text, language, extraction_confidence,
                            received_at, raw_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            payload.source_message_id,
                            outcome.fingerprint,
                            outcome.matched_supplier_id,
                            invoice_data.supplier_name,
                            invoice_data.invoice_no,
                            invoice_data.invoice_date,
                            invoice_data.po_number,
                            outcome.payable_paise,
                            invoice_data.currency,
                            invoice_data.bank_account,
                            invoice_data.ifsc,
                            invoice_data.notes_text,
                            invoice_data.language,
                            str(payload.extraction_confidence),
                            payload.received_at,
                            json.dumps(payload.model_dump()),
                        ),
                    )
                    invoice_id = int(cur.lastrowid)
                    seq, decision_id = db.next_decision_seq(conn)
                    checks_payload = [c.to_contract_dict() for c in outcome.checks]
                    reason_codes_list = list(outcome.reason_codes)

                    conn.execute(
                        """
                        INSERT INTO decisions (
                            decision_id, seq, invoice_id, source_message_id, decision, status,
                            owner_action, reason_codes_json, original_reason_codes_json,
                            reason_en, reason_hi, payable_paise, payee_account, payee_masked,
                            checks_json, iso_week, c1_passed, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            decision_id,
                            seq,
                            invoice_id,
                            payload.source_message_id,
                            outcome.decision.value,
                            status,
                            json.dumps(reason_codes_list),
                            json.dumps(reason_codes_list),
                            outcome.reason_en,
                            outcome.reason_hi,
                            outcome.payable_paise,
                            outcome.payee_account,
                            outcome.payee_masked,
                            json.dumps(checks_payload),
                            outcome.iso_week,
                            1 if outcome.c1_passed else 0,
                            now_iso,
                            now_iso,
                        ),
                    )

                    db.append_audit_log(
                        conn,
                        event_type="EVALUATE",
                        decision_id=decision_id,
                        decision=outcome.decision.value,
                        status=status,
                        amount_paise=outcome.payable_paise,
                        payee_masked=outcome.payee_masked,
                        reason_codes=reason_codes_list,
                        reason_en=outcome.reason_en,
                        reason_hi=outcome.reason_hi,
                        details=f"Evaluated {payload.source_message_id} ({outcome.iso_week})",
                    )
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

            return EvaluateResponse(
                decision_id=decision_id,
                decision=outcome.decision.value,
                reason_codes=reason_codes_list,
                reason_en=outcome.reason_en,
                reason_hi=outcome.reason_hi,
                payable_amount=paise_to_rupees_str(outcome.payable_paise),
                payee_masked=outcome.payee_masked,
                checks=[CheckItem(**c) for c in checks_payload],
            )
        except Exception as exc:
            err_en, err_hi = REASON_MESSAGES["SYSTEM_ERROR"]
            decision_id = "d_syserr"
            try:
                now_iso = _utc_now_iso()
                received_dt = _parse_received_at(payload.received_at)
                target_week = iso_year_week(received_dt)
                with db.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        existing = db.get_decision_by_message_id(conn, payload.source_message_id)
                        if existing is not None:
                            conn.execute("COMMIT;")
                            return _row_to_evaluate_response(existing)
                        cur = conn.execute(
                            """
                            INSERT INTO invoices (
                                source_message_id, fingerprint, supplier_id, supplier_name,
                                invoice_no, invoice_date, po_number, total_paise, currency,
                                bank_account, ifsc, notes_text, language, extraction_confidence,
                                received_at, raw_json
                            ) VALUES (?, ?, NULL, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                payload.source_message_id,
                                f"SYSERR:{payload.source_message_id}",
                                payload.invoice.supplier_name,
                                payload.invoice.invoice_no,
                                payload.invoice.invoice_date,
                                payload.invoice.po_number,
                                payload.invoice.currency,
                                payload.invoice.bank_account,
                                payload.invoice.ifsc,
                                payload.invoice.notes_text,
                                payload.invoice.language,
                                str(payload.extraction_confidence),
                                payload.received_at,
                                json.dumps(payload.model_dump()),
                            ),
                        )
                        invoice_id = int(cur.lastrowid)
                        seq, decision_id = db.next_decision_seq(conn)
                        conn.execute(
                            """
                            INSERT INTO decisions (
                                decision_id, seq, invoice_id, source_message_id, decision, status,
                                owner_action, reason_codes_json, original_reason_codes_json,
                                reason_en, reason_hi, payable_paise, payee_account, payee_masked,
                                checks_json, iso_week, c1_passed, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, 'HOLD', 'HOLD', NULL, ?, ?, ?, ?, 0, '', '', '[]', ?, 0, ?, ?)
                            """,
                            (
                                decision_id,
                                seq,
                                invoice_id,
                                payload.source_message_id,
                                json.dumps(["SYSTEM_ERROR"]),
                                json.dumps(["SYSTEM_ERROR"]),
                                err_en,
                                err_hi,
                                target_week,
                                now_iso,
                                now_iso,
                            ),
                        )
                        db.append_audit_log(
                            conn,
                            event_type="SYSTEM_ERROR",
                            decision_id=decision_id,
                            decision="HOLD",
                            status="HOLD",
                            amount_paise=0,
                            payee_masked="",
                            reason_codes=["SYSTEM_ERROR"],
                            reason_en=err_en,
                            reason_hi=err_hi,
                            details=type(exc).__name__,
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
            except Exception:
                pass

            return EvaluateResponse(
                decision_id=decision_id,
                decision="HOLD",
                reason_codes=["SYSTEM_ERROR"],
                reason_en=err_en,
                reason_hi=err_hi,
                payable_amount="0.00",
                payee_masked="",
                checks=[],
            )

    @app.post(
        "/owner-decision",
        response_model=OwnerDecisionResponse,
        dependencies=[Depends(_require_api_key)],
    )
    def owner_decision(payload: OwnerDecisionRequest) -> OwnerDecisionResponse:
        db: RulesDB = app.state.db
        weekly_limit = _get_weekly_limit_paise(app)

        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                dec = db.get_decision(conn, payload.decision_id)
                if dec is None:
                    conn.execute("ROLLBACK;")
                    raise HTTPException(status_code=404, detail="Decision not found")

                # Owner decisions are final; also APPROVED/PAID/REJECTED never transition back.
                if dec["owner_action"] is not None or dec["status"] in ("APPROVED", "PAID", "REJECTED"):
                    conn.execute("COMMIT;")
                    return _row_to_owner_response(dec)

                now_iso = _utc_now_iso()
                orig_codes: list[str] = json.loads(dec["original_reason_codes_json"])
                current_decision: str = dec["decision"]
                current_status: str = dec["status"]
                payable_paise = int(dec["payable_paise"])
                payee_account: str = dec["payee_account"]
                payee_masked: str = dec["payee_masked"]

                if payload.action == "reject":
                    new_decision = current_decision
                    new_status = "REJECTED"
                    new_codes = ["OWNER_REJECTED"]
                    new_en, new_hi = REASON_MESSAGES["OWNER_REJECTED"]
                else:
                    # Approve on a BLOCK decision always stays BLOCK.
                    if current_status == "BLOCK" or current_decision == "BLOCK":
                        new_decision = "BLOCK"
                        new_status = "BLOCK"
                        new_codes = json.loads(dec["reason_codes_json"])
                        new_en = dec["reason_en"]
                        new_hi = dec["reason_hi"]
                    # SYSTEM_ERROR holds and C1 failures cannot be made payable by owner approve.
                    elif "SYSTEM_ERROR" in orig_codes or int(dec["c1_passed"]) == 0:
                        new_decision = "HOLD"
                        new_status = "HOLD"
                        new_codes = json.loads(dec["reason_codes_json"])
                        new_en = dec["reason_en"]
                        new_hi = dec["reason_hi"]
                    else:
                        inv = db.get_invoice(conn, int(dec["invoice_id"]))
                        existing_fps = db.get_existing_fingerprints(
                            conn, exclude_invoice_id=int(dec["invoice_id"])
                        )
                        spent_paise = db.get_spent_paise_for_week(conn, dec["iso_week"])
                        ok, _, rc_tuple, new_en, new_hi = recheck_owner_approval(
                            inv["fingerprint"],
                            existing_fps,
                            payable_paise,
                            spent_paise,
                            weekly_limit,
                        )
                        if not ok:
                            new_decision = "BLOCK"
                            new_status = "BLOCK"
                            new_codes = list(rc_tuple)
                        else:
                            supplier = db.get_supplier(inv["supplier_id"], conn)
                            payee_account, payee_masked = resolve_owner_approved_payee(
                                orig_codes,
                                supplier.bank_account if supplier else None,
                                inv["bank_account"],
                            )
                            new_decision = current_decision
                            new_status = "OWNER_APPROVED"
                            new_codes = list(rc_tuple)
                            if not payee_account:
                                no_en, no_hi = REASON_MESSAGES["NO_PAYEE_ACCOUNT"]
                                new_codes.append("NO_PAYEE_ACCOUNT")
                                new_en = f"{new_en} {no_en}"
                                new_hi = f"{new_hi} {no_hi}"

                conn.execute(
                    """
                    UPDATE decisions
                    SET decision = ?, status = ?, owner_action = ?,
                        reason_codes_json = ?, reason_en = ?, reason_hi = ?,
                        payee_account = ?, payee_masked = ?, updated_at = ?
                    WHERE decision_id = ?
                    """,
                    (
                        new_decision,
                        new_status,
                        payload.action,
                        json.dumps(new_codes),
                        new_en,
                        new_hi,
                        payee_account,
                        payee_masked,
                        now_iso,
                        payload.decision_id,
                    ),
                )
                db.append_audit_log(
                    conn,
                    event_type="OWNER_DECISION",
                    decision_id=payload.decision_id,
                    decision=new_decision,
                    status=new_status,
                    amount_paise=payable_paise,
                    payee_masked=payee_masked,
                    reason_codes=new_codes,
                    reason_en=new_en,
                    reason_hi=new_hi,
                    details=f"Owner action: {payload.action}",
                )
                updated = db.get_decision(conn, payload.decision_id)
                conn.execute("COMMIT;")
                return _row_to_owner_response(updated)
            except HTTPException:
                raise
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    @app.post(
        "/pay",
        response_model=PayResponse,
        dependencies=[Depends(_require_api_key)],
    )
    def pay(payload: PayRequest) -> PayResponse:
        db: RulesDB = app.state.db
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                dec = db.get_decision(conn, payload.decision_id)
                if dec is None:
                    conn.execute("ROLLBACK;")
                    raise HTTPException(status_code=404, detail="Decision not found")

                # 1. Check "already paid" first -> idempotent 200.
                existing_payment = db.get_payment_by_decision_id(conn, payload.decision_id)
                if existing_payment is not None:
                    conn.execute("COMMIT;")
                    return PayResponse(
                        payment_id=existing_payment["payment_id"],
                        status=existing_payment["status"],
                        mode=existing_payment["mode"],
                    )

                # 2. Must be APPROVED or OWNER_APPROVED, otherwise 409.
                if dec["status"] not in ("APPROVED", "OWNER_APPROVED"):
                    conn.execute("ROLLBACK;")
                    raise HTTPException(
                        status_code=409,
                        detail=f"Decision is not approved for payment (status={dec['status']}).",
                    )

                # 3. Must have a payee bank account (e.g., UNKNOWN_SUPPLIER without invoice bank_account).
                if not dec["payee_account"]:
                    conn.execute("ROLLBACK;")
                    raise HTTPException(
                        status_code=409,
                        detail="No payee bank account available for this invoice. Cannot pay.",
                    )

                now_iso = _utc_now_iso()
                seq, payment_id = db.next_payment_seq(conn)
                amount_paise = int(dec["payable_paise"])
                payee_masked = dec["payee_masked"]

                conn.execute(
                    """
                    INSERT INTO payments (
                        payment_id, seq, decision_id, amount_paise, payee_masked, status, mode, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'PAID_TEST', 'MOCK', ?)
                    """,
                    (payment_id, seq, payload.decision_id, amount_paise, payee_masked, now_iso),
                )
                conn.execute(
                    "UPDATE decisions SET status = 'PAID', updated_at = ? WHERE decision_id = ?",
                    (now_iso, payload.decision_id),
                )
                db.append_audit_log(
                    conn,
                    event_type="PAYMENT",
                    decision_id=payload.decision_id,
                    payment_id=payment_id,
                    decision=dec["decision"],
                    status="PAID",
                    amount_paise=amount_paise,
                    payee_masked=payee_masked,
                    reason_codes=["PAID_TEST"],
                    reason_en="Mock test payment recorded.",
                    reason_hi="Mock test payment darj hui.",
                    details="mode=MOCK",
                )
                conn.execute("COMMIT;")
                return PayResponse(payment_id=payment_id, status="PAID_TEST", mode="MOCK")
            except HTTPException:
                raise
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    @app.get("/budget/status", dependencies=[Depends(_require_api_key)])
    def budget_status(week: str | None = Query(default=None)) -> dict[str, str]:
        db: RulesDB = app.state.db
        weekly_limit = _get_weekly_limit_paise(app)
        iso_week = week or iso_year_week(datetime.now(timezone.utc))
        with db.connect() as conn:
            spent_paise = db.get_spent_paise_for_week(conn, iso_week)
        remaining_paise = max(0, weekly_limit - spent_paise)
        return {
            "iso_week": iso_week,
            "limit": paise_to_rupees_str(weekly_limit),
            "spent": paise_to_rupees_str(spent_paise),
            "remaining": paise_to_rupees_str(remaining_paise),
        }

    @app.get("/log", dependencies=[Depends(_require_api_key)], response_model=None)
    def get_log(format: str = Query(default="json")):
        db: RulesDB = app.state.db
        entries = db.list_audit_log()
        if format.lower() == "csv":
            buf = io.StringIO()
            fieldnames = [
                "log_id",
                "event_time",
                "event_type",
                "decision_id",
                "payment_id",
                "decision",
                "status",
                "amount",
                "payee_masked",
                "reason_codes",
                "reason_en",
                "reason_hi",
                "details",
            ]
            writer = csv.DictWriter(buf, fieldnames=fieldnames)
            writer.writeheader()
            for row in entries:
                writer.writerow(
                    {
                        **row,
                        "reason_codes": ";".join(row["reason_codes"]),
                    }
                )
            return PlainTextResponse(
                content=buf.getvalue(),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="arthix_audit_log.csv"'},
            )
        return {"entries": entries}

    @app.get("/report/weekly", dependencies=[Depends(_require_api_key)])
    def report_weekly(week: str | None = Query(default=None)):
        db: RulesDB = app.state.db
        weekly_limit = _get_weekly_limit_paise(app)
        iso_week = week or iso_year_week(datetime.now(timezone.utc))
        return db.weekly_report(iso_week, weekly_limit)

    @app.post("/reset", dependencies=[Depends(_require_api_key)])
    def reset() -> dict[str, str]:
        if os.environ.get("ALLOW_RESET", "").lower() != "true":
            raise HTTPException(
                status_code=403,
                detail="Reset is disabled unless ALLOW_RESET=true.",
            )
        app.state.db.reset()
        return {"status": "reset_complete"}

    return app


app = create_app()
