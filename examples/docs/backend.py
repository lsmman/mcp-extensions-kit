import csv
import io
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

_HOLDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_UNITS = re.compile(r"[0-9]+")
_MAX_UNITS = 2**63 - 1


def _parse_allocation(data: bytes) -> list[tuple[str, int]]:
    rows: list[tuple[str, int]] = []
    holders: set[str] = set()
    total = 0
    try:
        reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        if next(reader, None) != ["holder_id", "units"]:
            raise ValueError("Invalid allocation header")
        for row in reader:
            if len(row) != 2:
                raise ValueError("Invalid allocation row")
            holder_id, raw_units = row
            if not _HOLDER_ID.fullmatch(holder_id) or holder_id in holders:
                raise ValueError("Invalid allocation holder ID")
            digits = raw_units.lstrip("0")
            if not _UNITS.fullmatch(raw_units) or not digits or len(digits) > len(str(_MAX_UNITS)):
                raise ValueError("Invalid allocation units")
            units = int(digits)
            total += units
            if total > _MAX_UNITS:
                raise ValueError("Invalid allocation total")
            holders.add(holder_id)
            rows.append((holder_id, units))
    except (UnicodeDecodeError, csv.Error):
        raise ValueError("Invalid allocation CSV") from None
    if not rows:
        raise ValueError("Invalid allocation: no rows")
    return rows


class AllocationBackend:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "docs.sqlite3"
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS documents (
                    document_id TEXT PRIMARY KEY,
                    rows_json TEXT NOT NULL
                )
                """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS statements (
                    statement_id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL UNIQUE REFERENCES documents(document_id)
                )
                """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS allocations (
                    statement_id TEXT NOT NULL REFERENCES statements(statement_id),
                    holder_id TEXT NOT NULL,
                    issued_units INTEGER NOT NULL CHECK (issued_units > 0),
                    PRIMARY KEY (statement_id, holder_id)
                )
                """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def import_allocation(self, data: bytes) -> tuple[str, int]:
        rows = _parse_allocation(data)
        document_id = uuid4().hex
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO documents VALUES (?, ?)", (document_id, json.dumps(rows)))
        return document_id, len(rows)

    @staticmethod
    def _read_allocation(db: sqlite3.Connection, document_id: str) -> list[tuple[str, int]]:
        row = db.execute("SELECT rows_json FROM documents WHERE document_id = ?", (document_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown document")
        return [(holder_id, units) for holder_id, units in json.loads(row[0])]

    def read_allocation(self, document_id: str) -> list[tuple[str, int]]:
        with closing(self._connect()) as db:
            return self._read_allocation(db, document_id)

    def issue_allocation(self, document_id: str) -> str:
        with closing(self._connect()) as db, db:
            # Serialize the lookup and write so a simultaneous retry finds the committed statement.
            db.execute("BEGIN IMMEDIATE")
            statement = db.execute(
                "SELECT statement_id FROM statements WHERE document_id = ?", (document_id,)
            ).fetchone()
            if statement is not None:
                return statement[0]
            rows = self._read_allocation(db, document_id)
            statement_id = uuid4().hex
            db.execute("INSERT INTO statements VALUES (?, ?)", (statement_id, document_id))
            db.executemany(
                "INSERT INTO allocations VALUES (?, ?, ?)",
                [(statement_id, holder_id, units) for holder_id, units in rows],
            )
        return statement_id

    def export_statement(self, statement_id: str) -> bytes:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT holder_id, issued_units FROM allocations WHERE statement_id = ? ORDER BY rowid",
                (statement_id,),
            ).fetchall()
        if not rows:
            raise ValueError("Unknown statement")
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["holder_id", "issued_units"])
        writer.writerows(rows)
        return buffer.getvalue().encode("utf-8")
