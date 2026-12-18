from __future__ import annotations

import sqlite3

import pytest

from conftest import EXPECTED
from invoice_agent.checks import Past
from invoice_agent.db import SCHEMA_V1, SCHEMA_VERSION, SYSTEM_ACTOR, Database, InvalidTransition
from invoice_agent.models import Flag, Invoice, Status


@pytest.fixture
def db():
    with Database(":memory:") as database:
        yield database


def sample(stem="copperleaf_catering_cc-0388") -> Invoice:
    return Invoice.model_validate_json((EXPECTED / f"{stem}.json").read_text("utf-8"))


def test_invoice_round_trips_exactly(db):
    inv = sample()
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    stored = db.get(invoice_id)
    assert stored.invoice == inv
    assert stored.invoice.model_dump(mode="json") == inv.model_dump(mode="json")


def test_money_is_stored_as_exact_text_not_float(db):
    inv = sample()
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    value, kind = db.conn.execute(
        "SELECT total, typeof(total) FROM invoices WHERE id = ?", (invoice_id,)
    ).fetchone()
    assert (value, kind) == ("271.60", "text")


def test_lifecycle_and_audit(db):
    inv = sample()
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    flags = [Flag(code="math_mismatch", message="x")]
    db.record_checks(invoice_id, Status.FLAGGED, flags)

    stored = db.get(invoice_id)
    assert stored.status == Status.FLAGGED and stored.flags == flags
    entries = db.audit_entries(invoice_id)
    assert [e["action"] for e in entries] == ["created", "extracted", "checked"]
    assert entries[-1]["details"] == {"flags": ["math_mismatch"]}


def test_cannot_skip_extraction(db):
    invoice_id = db.add_new("a.pdf", "hash-a")
    with pytest.raises(InvalidTransition):
        db.record_checks(invoice_id, Status.READY, [])
    assert db.get(invoice_id).status == Status.NEW
    assert [e["action"] for e in db.audit_entries(invoice_id)] == ["created"]


@pytest.mark.parametrize("target", [Status.APPROVED, Status.POSTED])
def test_checks_cannot_approve_or_post(db, target):
    inv = sample()
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    with pytest.raises(InvalidTransition):
        db.record_checks(invoice_id, target, [])


def test_only_flagged_or_ready_can_be_approved_or_rejected():
    from invoice_agent.db import ALLOWED_TRANSITIONS

    for source, targets in ALLOWED_TRANSITIONS.items():
        if source in (Status.FLAGGED, Status.READY):
            assert targets == {Status.APPROVED, Status.REJECTED}
        else:
            assert Status.APPROVED not in targets and Status.REJECTED not in targets
        assert (Status.POSTED in targets) == (source == Status.APPROVED)  # posted only if approved


def test_cannot_extract_twice(db):
    inv = sample()
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    with pytest.raises(InvalidTransition):
        db.save_extraction(invoice_id, inv)


def test_same_file_hash_cannot_be_added_twice(db):
    db.add_new("a.pdf", "hash-a")
    with pytest.raises(sqlite3.IntegrityError):
        db.add_new("copy.pdf", "hash-a")


def test_audit_log_is_append_only(db):
    invoice_id = db.add_new("a.pdf", "hash-a")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.conn.execute(
            "UPDATE audit_log SET actor = 'someone' WHERE invoice_id = ?", (invoice_id,)
        )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.conn.execute("DELETE FROM audit_log")


def test_history_excludes_self_and_unextracted(db):
    a = sample("brightpine_supply_inv-1042")
    b = sample("copperleaf_catering_cc-0388")
    id_a = db.add_new(a.source_file, a.source_sha256)
    db.save_extraction(id_a, a)
    id_b = db.add_new(b.source_file, b.source_sha256)
    db.save_extraction(id_b, b)
    db.add_new("pending.pdf", "hash-pending")  # not extracted

    assert db.history(exclude_id=id_b) == [Past(a, Status.EXTRACTED)]
    assert [p.invoice for p in db.history()] == [a, b]


def test_find_and_list(db):
    invoice_id = db.add_new("a.pdf", "hash-a")
    assert db.find_by_sha256("hash-a").id == invoice_id
    assert db.find_by_sha256("nope") is None
    assert [s.id for s in db.list_invoices(Status.NEW)] == [invoice_id]
    assert db.list_invoices(Status.READY) == []


def test_reopening_file_keeps_data(tmp_path):
    path = tmp_path / "sub" / "agent.db"
    with Database(path) as first:
        first.add_new("a.pdf", "hash-a")
    with Database(path) as second:
        assert second.find_by_sha256("hash-a") is not None


def test_unknown_schema_version_is_refused(tmp_path):
    path = tmp_path / "agent.db"
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(RuntimeError, match="schema version"):
        Database(path)


# --- Approve / reject ------------------------------------------------------------


def _checked(db, status=Status.FLAGGED, stem="copperleaf_catering_cc-0388"):
    inv = sample(stem)
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    flags = [Flag(code="math_mismatch", message="x")] if status == Status.FLAGGED else []
    db.record_checks(invoice_id, status, flags)
    return invoice_id


def test_person_can_approve_ready_invoice(db):
    invoice_id = _checked(db, Status.READY)
    db.approve(invoice_id, "Dana", flags_checked=False, note="looks right")
    stored = db.get(invoice_id)
    assert stored.status == Status.APPROVED
    assert (stored.reviewed_by, stored.review_note) == ("Dana", "looks right")
    last = db.audit_entries(invoice_id)[-1]
    assert (last["actor"], last["action"], last["from_status"], last["to_status"]) == (
        "Dana",
        "approved",
        "ready",
        "approved",
    )


def test_flagged_invoice_needs_flags_confirmed(db):
    invoice_id = _checked(db, Status.FLAGGED)
    with pytest.raises(InvalidTransition, match="checked every flag"):
        db.approve(invoice_id, "Dana", flags_checked=False)
    assert db.get(invoice_id).status == Status.FLAGGED
    db.approve(invoice_id, "Dana", flags_checked=True)
    entry = db.audit_entries(invoice_id)[-1]
    assert entry["details"]["flags_checked"] == ["math_mismatch"]


@pytest.mark.parametrize("who", ["", "   ", None, SYSTEM_ACTOR, "INVOICE-AGENT"])
def test_approval_needs_a_named_person(db, who):
    invoice_id = _checked(db, Status.READY)
    with pytest.raises(ValueError, match="name of the person"):
        db.approve(invoice_id, who, flags_checked=True)
    with pytest.raises(ValueError, match="name of the person"):
        db.reject(invoice_id, who, "reason")
    assert db.get(invoice_id).status == Status.READY


def test_reject_needs_a_reason_and_is_final(db):
    invoice_id = _checked(db, Status.FLAGGED)
    with pytest.raises(ValueError, match="reason"):
        db.reject(invoice_id, "Dana", "   ")
    db.reject(invoice_id, "Dana", "Total is wrong; asked vendor for a corrected invoice")
    stored = db.get(invoice_id)
    assert stored.status == Status.REJECTED and stored.review_note.startswith("Total is wrong")
    with pytest.raises(InvalidTransition):
        db.approve(invoice_id, "Dana", flags_checked=True)


def test_cannot_approve_before_checks(db):
    inv = sample()
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    with pytest.raises(InvalidTransition):
        db.approve(invoice_id, "Dana", flags_checked=True)


def test_approve_twice_is_refused(db):
    invoice_id = _checked(db, Status.READY)
    db.approve(invoice_id, "Dana", flags_checked=False)
    with pytest.raises(InvalidTransition):
        db.approve(invoice_id, "Dana", flags_checked=False)


def test_internal_transition_cannot_approve_without_a_person(db):
    invoice_id = _checked(db, Status.READY)
    with pytest.raises(InvalidTransition, match="Only a person"):
        db._transition(invoice_id, Status.APPROVED, SYSTEM_ACTOR, "approved", {})


# --- Migration -------------------------------------------------------------------


def test_version_1_database_is_upgraded_without_losing_data(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V1)
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO invoices (id, source_file, sha256, status, total, created_at, updated_at) "
        "VALUES (7, 'old.pdf', 'hash-old', 'ready', '99.95', 't0', 't1')"
    )
    conn.execute(
        "INSERT INTO audit_log (invoice_id, at, actor, action) VALUES (7, 't0', 'x', 'created')"
    )
    conn.commit()
    conn.close()

    with Database(path) as db:
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        stored = db.get(7)
        assert (stored.source_file, stored.status, stored.updated_at) == (
            "old.pdf",
            Status.READY,
            "t1",
        )
        assert db.conn.execute("SELECT total FROM invoices WHERE id = 7").fetchone()[0] == "99.95"
        assert [e["action"] for e in db.audit_entries(7)] == ["created"]
        db.reject(7, "Dana", "old test")  # the new status works
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.conn.execute("DELETE FROM audit_log")  # triggers survived
        assert db.conn.execute("PRAGMA foreign_key_check").fetchall() == []
