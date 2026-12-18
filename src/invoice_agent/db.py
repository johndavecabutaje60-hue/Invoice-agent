"""SQLite storage for invoices and the audit log.

* Money is stored as exact decimal text (e.g. "271.60"), never as REAL/float.
* Every status change and its audit entry are written in one transaction.
* The audit log is append-only: the database itself rejects UPDATE and DELETE on it.
* Status changes follow ALLOWED_TRANSITIONS. APPROVED and REJECTED can only be set by
  approve() / reject(), which need a named person. Nothing here sets POSTED yet.
* New databases are created at version 1 and upgraded through MIGRATIONS, so a fresh
  database and an upgraded one always end up the same.

Changing the schema needs the user's OK (see CLAUDE-invoice-agent.md).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from invoice_agent.checks import Past
from invoice_agent.models import Flag, Invoice, Status

SCHEMA_VERSION = 2
SYSTEM_ACTOR = "invoice-agent"

ALLOWED_TRANSITIONS: dict[Status, set[Status]] = {
    Status.NEW: {Status.EXTRACTED},
    Status.EXTRACTED: {Status.FLAGGED, Status.READY},
    Status.FLAGGED: {Status.APPROVED, Status.REJECTED},  # by a person only
    Status.READY: {Status.APPROVED, Status.REJECTED},  # by a person only
    Status.APPROVED: {Status.POSTED},  # only via mark_posted, with a bill id
    Status.REJECTED: set(),  # final
    Status.POSTED: set(),
}
# Statuses only a person may set, through approve() / reject().
PERSON_ONLY = frozenset({Status.APPROVED, Status.REJECTED})

# Columns _transition may update. Column names are never taken from outside this module.
_UPDATABLE = {
    "vendor_name",
    "invoice_number",
    "invoice_date",
    "currency",
    "total",
    "invoice_json",
    "flags_json",
    "error",
    "model",
    "status",
    "updated_at",
    "reviewed_by",
    "reviewed_at",
    "review_note",
    "accounting_bill_id",
}

# Version 1, exactly as first released. Never edit: add a migration instead.
SCHEMA_V1 = """
CREATE TABLE invoices (
    id                 INTEGER PRIMARY KEY,
    source_file        TEXT NOT NULL,
    sha256             TEXT NOT NULL UNIQUE,
    status             TEXT NOT NULL CHECK (status IN
                           ('new', 'extracted', 'flagged', 'ready', 'approved', 'posted')),
    vendor_name        TEXT,
    invoice_number     TEXT,
    invoice_date       TEXT,             -- ISO date
    currency           TEXT,
    total              TEXT,             -- exact decimal text, never REAL
    invoice_json       TEXT,             -- full extracted Invoice; NULL until extracted
    flags_json         TEXT NOT NULL DEFAULT '[]',
    error              TEXT,             -- last extraction error, if any
    model              TEXT,
    accounting_bill_id TEXT UNIQUE,      -- set once posted; never post twice
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX idx_invoices_vendor ON invoices (vendor_name);
CREATE INDEX idx_invoices_status ON invoices (status);

CREATE TABLE audit_log (
    id           INTEGER PRIMARY KEY,
    invoice_id   INTEGER NOT NULL REFERENCES invoices (id),
    at           TEXT NOT NULL,
    actor        TEXT NOT NULL,
    action       TEXT NOT NULL,
    from_status  TEXT,
    to_status    TEXT,
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX idx_audit_invoice ON audit_log (invoice_id);

CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

# Version 2 (approved by the user 2026-12-19): adds the 'rejected' status and who reviewed
# each invoice. SQLite can't change a CHECK constraint in place, so the invoices table is
# rebuilt and its rows copied over unchanged.
MIGRATE_TO_V2 = """
CREATE TABLE invoices_v2 (
    id                 INTEGER PRIMARY KEY,
    source_file        TEXT NOT NULL,
    sha256             TEXT NOT NULL UNIQUE,
    status             TEXT NOT NULL CHECK (status IN
                           ('new', 'extracted', 'flagged', 'ready', 'approved', 'rejected',
                            'posted')),
    vendor_name        TEXT,
    invoice_number     TEXT,
    invoice_date       TEXT,             -- ISO date
    currency           TEXT,
    total              TEXT,             -- exact decimal text, never REAL
    invoice_json       TEXT,             -- full extracted Invoice; NULL until extracted
    flags_json         TEXT NOT NULL DEFAULT '[]',
    error              TEXT,             -- last extraction error, if any
    model              TEXT,
    accounting_bill_id TEXT UNIQUE,      -- set once posted; never post twice
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    reviewed_by        TEXT,             -- the person who approved or rejected it
    reviewed_at        TEXT,
    review_note        TEXT              -- rejection reason, or approval note
);
INSERT INTO invoices_v2 (
    id, source_file, sha256, status, vendor_name, invoice_number, invoice_date, currency,
    total, invoice_json, flags_json, error, model, accounting_bill_id, created_at, updated_at
)
SELECT
    id, source_file, sha256, status, vendor_name, invoice_number, invoice_date, currency,
    total, invoice_json, flags_json, error, model, accounting_bill_id, created_at, updated_at
FROM invoices;
DROP TABLE invoices;
ALTER TABLE invoices_v2 RENAME TO invoices;
CREATE INDEX idx_invoices_vendor ON invoices (vendor_name);
CREATE INDEX idx_invoices_status ON invoices (status);
"""

MIGRATIONS = {1: SCHEMA_V1, 2: MIGRATE_TO_V2}


class InvalidTransition(Exception):
    """A status change that the lifecycle does not allow."""


@dataclass
class StoredInvoice:
    id: int
    source_file: str
    sha256: str
    status: Status
    invoice: Invoice | None
    flags: list[Flag] = field(default_factory=list)
    error: str | None = None
    model: str | None = None
    accounting_bill_id: str | None = None
    created_at: str = ""
    updated_at: str = ""
    reviewed_by: str | None = None
    reviewed_at: str | None = None
    review_note: str | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Database:
    def __init__(self, path: Path | str) -> None:
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._init_schema()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {version}; this code expects {SCHEMA_VERSION}. "
                "Schema migrations need the user's OK."
            )
        for target in range(version + 1, SCHEMA_VERSION + 1):
            self._migrate(target)

    def _migrate(self, target: int) -> None:
        """Apply one migration in a single transaction, with foreign keys paused."""
        self.conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self.conn.executescript(
                f"BEGIN;\n{MIGRATIONS[target]}\nPRAGMA user_version = {target};\nCOMMIT;"
            )
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON")
        problems = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError(f"Migration to version {target} broke references: {problems}")

    # -- writes ----------------------------------------------------------------

    def add_new(self, source_file: str, sha256: str, actor: str = SYSTEM_ACTOR) -> int:
        now = _now()
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO invoices (source_file, sha256, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (source_file, sha256, Status.NEW.value, now, now),
            )
            invoice_id = cur.lastrowid
            self._audit(
                invoice_id, actor, "created", None, Status.NEW, {"source_file": source_file}
            )
        return invoice_id

    def record_extraction_failed(
        self, invoice_id: int, error: str, actor: str = SYSTEM_ACTOR
    ) -> None:
        """The invoice stays NEW, so a later run retries it."""
        with self.conn:
            self.conn.execute(
                "UPDATE invoices SET error = ?, updated_at = ? WHERE id = ?",
                (error, _now(), invoice_id),
            )
            self._audit(invoice_id, actor, "extraction_failed", None, None, {"error": error})

    def save_extraction(self, invoice_id: int, invoice: Invoice, actor: str = SYSTEM_ACTOR) -> None:
        self._transition(
            invoice_id,
            Status.EXTRACTED,
            actor,
            "extracted",
            {"model": invoice.model},
            vendor_name=invoice.vendor_name,
            invoice_number=invoice.invoice_number,
            invoice_date=invoice.invoice_date.isoformat() if invoice.invoice_date else None,
            currency=invoice.currency,
            total=str(invoice.total) if invoice.total is not None else None,
            invoice_json=invoice.model_dump_json(),
            model=invoice.model,
            error=None,
        )

    def record_checks(
        self, invoice_id: int, status: Status, flags: list[Flag], actor: str = SYSTEM_ACTOR
    ) -> None:
        if status not in (Status.FLAGGED, Status.READY):
            raise InvalidTransition(f"Checks can only set flagged or ready, not {status.value}")
        self._transition(
            invoice_id,
            status,
            actor,
            "checked",
            {"flags": [f.code for f in flags]},
            flags_json=json.dumps([f.model_dump() for f in flags]),
        )

    def approve(
        self, invoice_id: int, reviewer: str, *, flags_checked: bool, note: str | None = None
    ) -> None:
        """A person approves the invoice. A flagged invoice needs flags_checked=True."""
        reviewer = _person(reviewer)
        stored = self.get(invoice_id)
        if stored is None:
            raise KeyError(f"No invoice with id {invoice_id}")
        if stored.status == Status.FLAGGED and not flags_checked:
            raise InvalidTransition(
                f"Invoice {invoice_id} is flagged: the reviewer must confirm they checked "
                "every flag before approving"
            )
        self._transition(
            invoice_id,
            Status.APPROVED,
            reviewer,
            "approved",
            {"flags_checked": [f.code for f in stored.flags], "note": note},
            _by_person=True,
            reviewed_by=reviewer,
            reviewed_at=_now(),
            review_note=note or None,
        )

    def reject(self, invoice_id: int, reviewer: str, reason: str) -> None:
        """A person rejects the invoice. Final: it will never be posted."""
        reviewer = _person(reviewer)
        reason = (reason or "").strip()
        if not reason:
            raise ValueError("A reason is required to reject an invoice")
        self._transition(
            invoice_id,
            Status.REJECTED,
            reviewer,
            "rejected",
            {"reason": reason},
            _by_person=True,
            reviewed_by=reviewer,
            reviewed_at=_now(),
            review_note=reason,
        )

    def mark_posted(
        self, invoice_id: int, bill_id: str, *, existing: bool = False, actor: str = SYSTEM_ACTOR
    ) -> None:
        """Record the QuickBooks bill id. An invoice that already has one is never re-posted."""
        if not bill_id:
            raise ValueError("A bill id is required")
        stored = self.get(invoice_id)
        if stored is None:
            raise KeyError(f"No invoice with id {invoice_id}")
        if stored.accounting_bill_id is not None:
            raise InvalidTransition(
                f"Invoice {invoice_id} is already posted as bill {stored.accounting_bill_id}"
            )
        self._transition(
            invoice_id,
            Status.POSTED,
            actor,
            "posted",
            {"bill_id": bill_id, "found_existing_bill": existing},
            accounting_bill_id=bill_id,
            error=None,
        )

    def record_posting_failed(self, invoice_id: int, error: str, actor: str = SYSTEM_ACTOR) -> None:
        """The invoice stays APPROVED, so it can be posted once the problem is fixed."""
        with self.conn:
            self.conn.execute(
                "UPDATE invoices SET error = ?, updated_at = ? WHERE id = ?",
                (error, _now(), invoice_id),
            )
            self._audit(invoice_id, actor, "post_failed", None, None, {"error": error})

    def _transition(
        self,
        invoice_id: int,
        to_status: Status,
        actor: str,
        action: str,
        details: dict[str, Any],
        _by_person: bool = False,
        **columns: Any,
    ) -> None:
        if to_status in PERSON_ONLY and not _by_person:
            raise InvalidTransition(f"Only a person can set {to_status.value}")
        with self.conn:
            row = self.conn.execute(
                "SELECT status FROM invoices WHERE id = ?", (invoice_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"No invoice with id {invoice_id}")
            from_status = Status(row["status"])
            if to_status not in ALLOWED_TRANSITIONS[from_status]:
                raise InvalidTransition(
                    f"Invoice {invoice_id}: {from_status.value} -> {to_status.value} not allowed"
                )
            columns |= {"status": to_status.value, "updated_at": _now()}
            if unknown := set(columns) - _UPDATABLE:
                raise ValueError(f"Not an updatable column: {sorted(unknown)}")
            assignments = ", ".join(f"{name} = ?" for name in columns)
            self.conn.execute(
                f"UPDATE invoices SET {assignments} WHERE id = ?",
                (*columns.values(), invoice_id),
            )
            self._audit(invoice_id, actor, action, from_status, to_status, details)

    def _audit(
        self,
        invoice_id: int,
        actor: str,
        action: str,
        from_status: Status | None,
        to_status: Status | None,
        details: dict[str, Any],
    ) -> None:
        """Only file names, hashes, statuses and flag codes go here: no invoice contents."""
        self.conn.execute(
            "INSERT INTO audit_log "
            "(invoice_id, at, actor, action, from_status, to_status, details_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                invoice_id,
                _now(),
                actor,
                action,
                from_status.value if from_status else None,
                to_status.value if to_status else None,
                json.dumps(details, default=str),
            ),
        )

    # -- reads -----------------------------------------------------------------

    def get(self, invoice_id: int) -> StoredInvoice | None:
        row = self.conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        return _to_stored(row) if row else None

    def find_by_sha256(self, sha256: str) -> StoredInvoice | None:
        row = self.conn.execute("SELECT * FROM invoices WHERE sha256 = ?", (sha256,)).fetchone()
        return _to_stored(row) if row else None

    def list_invoices(self, status: Status | None = None) -> list[StoredInvoice]:
        if status is None:
            rows = self.conn.execute("SELECT * FROM invoices ORDER BY id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM invoices WHERE status = ? ORDER BY id", (status.value,)
            ).fetchall()
        return [_to_stored(r) for r in rows]

    def history(self, exclude_id: int | None = None) -> list[Past]:
        """Every extracted invoice with its status, oldest first, for the history checks."""
        rows = self.conn.execute(
            "SELECT status, invoice_json FROM invoices "
            "WHERE invoice_json IS NOT NULL AND id IS NOT ? ORDER BY id",
            (exclude_id,),
        ).fetchall()
        return [
            Past(Invoice.model_validate_json(r["invoice_json"]), Status(r["status"])) for r in rows
        ]

    def audit_entries(self, invoice_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM audit_log WHERE invoice_id = ? ORDER BY id", (invoice_id,)
        ).fetchall()
        return [dict(r) | {"details": json.loads(r["details_json"])} for r in rows]


def _to_stored(row: sqlite3.Row) -> StoredInvoice:
    return StoredInvoice(
        id=row["id"],
        source_file=row["source_file"],
        sha256=row["sha256"],
        status=Status(row["status"]),
        invoice=Invoice.model_validate_json(row["invoice_json"]) if row["invoice_json"] else None,
        flags=[Flag(**f) for f in json.loads(row["flags_json"])],
        error=row["error"],
        model=row["model"],
        accounting_bill_id=row["accounting_bill_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
        review_note=row["review_note"],
    )


def _person(name: str | None) -> str:
    """A reviewer must be a named person, never the agent itself."""
    name = (name or "").strip()
    if not name or name.casefold() == SYSTEM_ACTOR:
        raise ValueError("Approving or rejecting needs the name of the person doing it")
    return name
