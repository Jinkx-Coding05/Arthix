"""SQLite storage layer for ARTHIX rules_engine.

Tables: suppliers, purchase_orders, invoices, decisions, payments, audit_log.
audit_log is strictly append-only (enforced via SQLite triggers).
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .rules import (
    PurchaseOrderRecord,
    SupplierRecord,
    paise_to_rupees_str,
    parse_rupees_to_paise,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = REPO_ROOT / "data" / "arthix.sqlite"
DEFAULT_SUPPLIERS_CSV = REPO_ROOT / "data" / "suppliers.csv"
DEFAULT_POS_CSV = REPO_ROOT / "data" / "purchase_orders.csv"

SPENT_STATUSES = ("APPROVED", "OWNER_APPROVED", "PAID")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS suppliers (
    supplier_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    bank_account TEXT NOT NULL,
    ifsc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    po_number TEXT PRIMARY KEY,
    supplier_id TEXT NOT NULL,
    total_paise INTEGER NOT NULL,
    po_date TEXT NOT NULL,
    FOREIGN KEY (supplier_id) REFERENCES suppliers(supplier_id)
);

CREATE TABLE IF NOT EXISTS invoices (
    invoice_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_message_id TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL,
    supplier_id TEXT,
    supplier_name TEXT NOT NULL,
    invoice_no TEXT NOT NULL,
    invoice_date TEXT NOT NULL,
    po_number TEXT,
    total_paise INTEGER NOT NULL,
    currency TEXT NOT NULL,
    bank_account TEXT,
    ifsc TEXT,
    notes_text TEXT,
    language TEXT NOT NULL,
    extraction_confidence TEXT NOT NULL,
    received_at TEXT NOT NULL,
    raw_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_invoices_fingerprint ON invoices(fingerprint);

CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    invoice_id INTEGER NOT NULL UNIQUE,
    source_message_id TEXT NOT NULL UNIQUE,
    decision TEXT NOT NULL,
    status TEXT NOT NULL,
    owner_action TEXT,
    reason_codes_json TEXT NOT NULL,
    original_reason_codes_json TEXT NOT NULL,
    reason_en TEXT NOT NULL,
    reason_hi TEXT NOT NULL,
    payable_paise INTEGER NOT NULL,
    payee_account TEXT NOT NULL,
    payee_masked TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    iso_week TEXT NOT NULL,
    c1_passed INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (invoice_id) REFERENCES invoices(invoice_id)
);

CREATE INDEX IF NOT EXISTS idx_decisions_iso_week_status ON decisions(iso_week, status);

CREATE TABLE IF NOT EXISTS payments (
    payment_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    decision_id TEXT NOT NULL UNIQUE,
    amount_paise INTEGER NOT NULL,
    payee_masked TEXT NOT NULL,
    status TEXT NOT NULL,
    mode TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (decision_id) REFERENCES decisions(decision_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_time TEXT NOT NULL,
    event_type TEXT NOT NULL,
    decision_id TEXT,
    payment_id TEXT,
    decision TEXT,
    status TEXT,
    amount_paise INTEGER,
    payee_masked TEXT,
    reason_codes_json TEXT NOT NULL,
    reason_en TEXT NOT NULL,
    reason_hi TEXT NOT NULL,
    details TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RulesDB:
    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        suppliers_csv: Path | str = DEFAULT_SUPPLIERS_CSV,
        pos_csv: Path | str = DEFAULT_POS_CSV,
    ) -> None:
        self.db_path = Path(db_path)
        self.suppliers_csv = Path(suppliers_csv)
        self.pos_csv = Path(pos_csv)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_and_seed()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def init_and_seed(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                supplier_count = conn.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0]
                if supplier_count == 0:
                    self._seed_suppliers(conn)
                po_count = conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0]
                if po_count == 0:
                    self._seed_purchase_orders(conn)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def reset(self) -> None:
        """Drop and recreate all tables, then re-seed from CSVs."""
        with self.connect() as conn:
            conn.executescript(
                """
                DROP TRIGGER IF EXISTS trg_audit_log_no_update;
                DROP TRIGGER IF EXISTS trg_audit_log_no_delete;
                DROP TABLE IF EXISTS audit_log;
                DROP TABLE IF EXISTS payments;
                DROP TABLE IF EXISTS decisions;
                DROP TABLE IF EXISTS invoices;
                DROP TABLE IF EXISTS purchase_orders;
                DROP TABLE IF EXISTS suppliers;
                """
            )
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._seed_suppliers(conn)
                self._seed_purchase_orders(conn)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def _seed_suppliers(self, conn: sqlite3.Connection) -> None:
        with self.suppliers_csv.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            rows = [
                (
                    row["supplier_id"].strip(),
                    row["name"].strip(),
                    row["bank_account"].strip(),
                    row["ifsc"].strip(),
                )
                for row in reader
            ]
        conn.executemany(
            "INSERT INTO suppliers (supplier_id, name, bank_account, ifsc) VALUES (?, ?, ?, ?)",
            rows,
        )

    def _seed_purchase_orders(self, conn: sqlite3.Connection) -> None:
        with self.pos_csv.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            rows = [
                (
                    row["po_number"].strip(),
                    row["supplier_id"].strip(),
                    parse_rupees_to_paise(row["total_amount"].strip()),
                    row["po_date"].strip(),
                )
                for row in reader
            ]
        conn.executemany(
            "INSERT INTO purchase_orders (po_number, supplier_id, total_paise, po_date) VALUES (?, ?, ?, ?)",
            rows,
        )

    def list_suppliers(self, conn: sqlite3.Connection | None = None) -> list[SupplierRecord]:
        def _query(c: sqlite3.Connection) -> list[SupplierRecord]:
            rows = c.execute(
                "SELECT supplier_id, name, bank_account, ifsc FROM suppliers ORDER BY supplier_id"
            ).fetchall()
            return [
                SupplierRecord(
                    supplier_id=r["supplier_id"],
                    name=r["name"],
                    bank_account=r["bank_account"],
                    ifsc=r["ifsc"],
                )
                for r in rows
            ]

        if conn is not None:
            return _query(conn)
        with self.connect() as c:
            return _query(c)

    def get_supplier(
        self, supplier_id: str | None, conn: sqlite3.Connection | None = None
    ) -> SupplierRecord | None:
        if not supplier_id:
            return None

        def _query(c: sqlite3.Connection) -> SupplierRecord | None:
            r = c.execute(
                "SELECT supplier_id, name, bank_account, ifsc FROM suppliers WHERE supplier_id = ?",
                (supplier_id,),
            ).fetchone()
            if r is None:
                return None
            return SupplierRecord(
                supplier_id=r["supplier_id"],
                name=r["name"],
                bank_account=r["bank_account"],
                ifsc=r["ifsc"],
            )

        if conn is not None:
            return _query(conn)
        with self.connect() as c:
            return _query(c)

    def list_purchase_orders(
        self, conn: sqlite3.Connection | None = None
    ) -> list[PurchaseOrderRecord]:
        def _query(c: sqlite3.Connection) -> list[PurchaseOrderRecord]:
            rows = c.execute(
                "SELECT po_number, supplier_id, total_paise, po_date FROM purchase_orders ORDER BY po_number"
            ).fetchall()
            return [
                PurchaseOrderRecord(
                    po_number=r["po_number"],
                    supplier_id=r["supplier_id"],
                    total_paise=int(r["total_paise"]),
                    po_date=r["po_date"],
                )
                for r in rows
            ]

        if conn is not None:
            return _query(conn)
        with self.connect() as c:
            return _query(c)

    def get_existing_fingerprints(
        self,
        conn: sqlite3.Connection,
        exclude_invoice_id: int | None = None,
    ) -> set[str]:
        if exclude_invoice_id is None:
            rows = conn.execute("SELECT fingerprint FROM invoices").fetchall()
        else:
            rows = conn.execute(
                "SELECT fingerprint FROM invoices WHERE invoice_id != ?",
                (exclude_invoice_id,),
            ).fetchall()
        return {r["fingerprint"] for r in rows}

    def get_spent_paise_for_week(self, conn: sqlite3.Connection, iso_week: str) -> int:
        placeholders = ",".join("?" for _ in SPENT_STATUSES)
        row = conn.execute(
            f"SELECT COALESCE(SUM(payable_paise), 0) AS spent FROM decisions "
            f"WHERE iso_week = ? AND status IN ({placeholders})",
            (iso_week, *SPENT_STATUSES),
        ).fetchone()
        return int(row["spent"])

    def get_decision_by_message_id(
        self, conn: sqlite3.Connection, source_message_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM decisions WHERE source_message_id = ?",
            (source_message_id,),
        ).fetchone()

    def get_decision(self, conn: sqlite3.Connection, decision_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM decisions WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()

    def get_invoice(self, conn: sqlite3.Connection, invoice_id: int) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM invoices WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()

    def get_payment_by_decision_id(
        self, conn: sqlite3.Connection, decision_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM payments WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()

    def next_decision_seq(self, conn: sqlite3.Connection) -> tuple[int, str]:
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM decisions").fetchone()
        seq = int(row["next_seq"])
        return seq, f"d_{seq:06d}"

    def next_payment_seq(self, conn: sqlite3.Connection) -> tuple[int, str]:
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM payments").fetchone()
        seq = int(row["next_seq"])
        return seq, f"p_{seq:06d}"

    def append_audit_log(
        self,
        conn: sqlite3.Connection,
        *,
        event_type: str,
        decision_id: str | None = None,
        payment_id: str | None = None,
        decision: str | None = None,
        status: str | None = None,
        amount_paise: int | None = None,
        payee_masked: str | None = None,
        reason_codes: list[str] | tuple[str, ...] = (),
        reason_en: str = "",
        reason_hi: str = "",
        details: str = "",
    ) -> None:
        conn.execute(
            """
            INSERT INTO audit_log (
                event_time, event_type, decision_id, payment_id, decision, status,
                amount_paise, payee_masked, reason_codes_json, reason_en, reason_hi, details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _utc_now_iso(),
                event_type,
                decision_id,
                payment_id,
                decision,
                status,
                amount_paise,
                payee_masked or "",
                json.dumps(list(reason_codes)),
                reason_en,
                reason_hi,
                details,
            ),
        )

    def list_audit_log(self) -> list[dict[str, Any]]:
        """Return append-only audit log entries containing only masked accounts."""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY log_id ASC").fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            amount_paise = r["amount_paise"]
            result.append(
                {
                    "log_id": int(r["log_id"]),
                    "event_time": r["event_time"],
                    "event_type": r["event_type"],
                    "decision_id": r["decision_id"],
                    "payment_id": r["payment_id"],
                    "decision": r["decision"],
                    "status": r["status"],
                    "amount": paise_to_rupees_str(int(amount_paise))
                    if amount_paise is not None
                    else "",
                    "payee_masked": r["payee_masked"] or "",
                    "reason_codes": json.loads(r["reason_codes_json"]),
                    "reason_en": r["reason_en"],
                    "reason_hi": r["reason_hi"],
                    "details": r["details"],
                }
            )
        return result

    def weekly_report(self, iso_week: str, weekly_limit_paise: int) -> dict[str, Any]:
        with self.connect() as conn:
            spent_paise = self.get_spent_paise_for_week(conn, iso_week)
            rows = conn.execute(
                "SELECT decision, status, payable_paise, reason_codes_json FROM decisions WHERE iso_week = ?",
                (iso_week,),
            ).fetchall()
            paid_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(SUM(p.amount_paise), 0) AS total
                FROM payments p
                JOIN decisions d ON d.decision_id = p.decision_id
                WHERE d.iso_week = ?
                """,
                (iso_week,),
            ).fetchone()

        by_decision: dict[str, int] = {"AUTO_PAY": 0, "HOLD": 0, "BLOCK": 0}
        by_status: dict[str, int] = {}
        reason_counts: dict[str, int] = {}
        for r in rows:
            d = r["decision"]
            s = r["status"]
            by_decision[d] = by_decision.get(d, 0) + 1
            by_status[s] = by_status.get(s, 0) + 1
            for code in json.loads(r["reason_codes_json"]):
                reason_counts[code] = reason_counts.get(code, 0) + 1

        remaining_paise = max(0, weekly_limit_paise - spent_paise)
        return {
            "iso_week": iso_week,
            "weekly_limit": paise_to_rupees_str(weekly_limit_paise),
            "spent": paise_to_rupees_str(spent_paise),
            "remaining": paise_to_rupees_str(remaining_paise),
            "total_decisions": len(rows),
            "by_decision": by_decision,
            "by_status": by_status,
            "paid_count": int(paid_row["cnt"]),
            "paid_total": paise_to_rupees_str(int(paid_row["total"])),
            "reason_counts": reason_counts,
        }
