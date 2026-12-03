"""Transactional storage for the local infrastructure example."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .plan import Operation, format_receipt_csv, parse_plan


class InfraStore:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "infra.sqlite3"
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS plans (plan_id TEXT PRIMARY KEY, operations_json TEXT NOT NULL)"
            )
            existing = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'services'"
            ).fetchone()
            if existing is None:
                db.execute("CREATE TABLE services (name TEXT PRIMARY KEY)")
                db.execute("INSERT INTO services VALUES ('cache-old')")
            db.execute("""
                CREATE TABLE IF NOT EXISTS receipts (
                    receipt_id TEXT PRIMARY KEY,
                    plan_id TEXT NOT NULL UNIQUE REFERENCES plans(plan_id)
                )
                """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS entries (
                    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
                    kind TEXT NOT NULL CHECK (kind IN ('create', 'charge', 'remove')),
                    service TEXT NOT NULL,
                    credits INTEGER NOT NULL CHECK (credits >= 0),
                    PRIMARY KEY (receipt_id, kind)
                )
                """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def import_plan(self, data: bytes) -> tuple[str, list[Operation]]:
        operations = parse_plan(data)
        plan_id = uuid4().hex
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO plans VALUES (?, ?)", (plan_id, json.dumps(operations)))
        return plan_id, operations

    @staticmethod
    def _read_plan(db: sqlite3.Connection, plan_id: str) -> list[Operation] | None:
        row = db.execute("SELECT operations_json FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def read_plan(self, plan_id: str) -> list[Operation] | None:
        with closing(self._connect()) as db:
            return self._read_plan(db, plan_id)

    def find_service(self, name: str) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT name FROM services WHERE name = ?", (name,)).fetchone()
        return row[0] if row else None

    def apply_plan(self, plan_id: str) -> str | None:
        with closing(self._connect()) as db, db:
            # A concurrent retry sees the committed receipt before changing any services.
            db.execute("BEGIN IMMEDIATE")
            receipt = db.execute("SELECT receipt_id FROM receipts WHERE plan_id = ?", (plan_id,)).fetchone()
            if receipt:
                return receipt[0]
            operations = self._read_plan(db, plan_id)
            if operations is None:
                return None
            create, remove = operations
            services = {row[0] for row in db.execute("SELECT name FROM services")}
            if remove["service"] not in services or create["service"] in services:
                return None
            receipt_id = uuid4().hex
            db.execute("DELETE FROM services WHERE name = ?", (remove["service"],))
            db.execute("INSERT INTO services VALUES (?)", (create["service"],))
            db.execute("INSERT INTO receipts VALUES (?, ?)", (receipt_id, plan_id))
            db.executemany(
                "INSERT INTO entries VALUES (?, ?, ?, ?)",
                [
                    (receipt_id, "create", create["service"], 0),
                    (receipt_id, "charge", create["service"], create["credits"]),
                    (receipt_id, "remove", remove["service"], 0),
                ],
            )
            return receipt_id

    def export_receipt(self, receipt_id: str) -> bytes | None:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT entry.kind, entry.service, COALESCE(charge.credits, entry.credits)
                FROM entries AS entry
                LEFT JOIN entries AS charge ON charge.receipt_id = entry.receipt_id
                    AND charge.kind = 'charge' AND charge.service = entry.service
                WHERE entry.receipt_id = ? AND entry.kind IN ('create', 'remove')
                ORDER BY entry.kind
                """,
                (receipt_id,),
            ).fetchall()
        operations = [
            Operation(kind=kind, service=service, credits=credits) for kind, service, credits in rows
        ]
        return format_receipt_csv(operations) if operations else None
