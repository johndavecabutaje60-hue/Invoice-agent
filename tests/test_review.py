from __future__ import annotations

import re
import shutil
from datetime import date

import pytest

from conftest import INVOICES
from invoice_agent import cli
from invoice_agent.config import Settings
from invoice_agent.db import Database
from invoice_agent.models import Status
from invoice_agent.review import create_app

TODAY = date(2026, 3, 20)
COPPERLEAF = "copperleaf_catering_cc-0388.pdf"
HARBOR = "harbor_lane_studio_hl-2207.png"


@pytest.fixture
def setup(tmp_path, fake_client_for_samples):
    """Process all samples into a database, then start the review app on it."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for p in INVOICES.iterdir():
        if p.suffix in {".pdf", ".png"}:
            shutil.copy(p, inbox / p.name)
    db_path = tmp_path / "agent.db"
    with Database(db_path) as db:
        results = cli.process_folder(inbox, fake_client_for_samples, Settings(), db, today=TODAY)
    ids = {r.source_file: r.invoice_id for r in results}
    app = create_app(db_path, inbox, reviewer="Dana")
    app.config["TESTING"] = True
    return app.test_client(), db_path, ids, inbox


def token(client, invoice_id):
    page = client.get(f"/invoice/{invoice_id}").get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)


def status_of(db_path, invoice_id):
    with Database(db_path) as db:
        return db.get(invoice_id)


def test_list_shows_invoices_to_review(setup):
    client, _, _, _ = setup
    page = client.get("/").get_data(as_text=True)
    assert "Copperleaf Catering Ltd" in page and "271.60 GBP" in page
    assert "math_mismatch" in page
    assert "Reviewing as <strong>Dana</strong>" in page


def test_detail_shows_flags_data_and_document(setup):
    client, _, ids, _ = setup
    page = client.get(f"/invoice/{ids[COPPERLEAF]}").get_data(as_text=True)
    assert "math_mismatch" in page and "261.60" in page  # the flag explains the gap
    assert "Sandwich platter" in page
    assert f"/invoice/{ids[COPPERLEAF]}/document" in page
    assert 'name="flags_checked"' in page  # flagged: must confirm flags


def test_document_is_served_by_hash(setup):
    client, _, ids, _ = setup
    resp = client.get(f"/invoice/{ids[HARBOR]}/document")
    assert resp.status_code == 200 and resp.mimetype == "image/png"
    assert resp.data == (INVOICES / HARBOR).read_bytes()


def test_document_is_served_when_folder_is_given_as_relative_path(setup, monkeypatch):
    """`review --docs data/inbox` passes a relative path; Flask must not look in its own folder."""
    _, db_path, ids, inbox = setup
    monkeypatch.chdir(inbox.parent)
    client = create_app(db_path, inbox.relative_to(inbox.parent), reviewer="Dana").test_client()
    for name in (HARBOR, COPPERLEAF):
        resp = client.get(f"/invoice/{ids[name]}/document")
        assert resp.status_code == 200
        assert resp.data == (INVOICES / name).read_bytes()


def test_missing_document_is_reported(setup):
    client, _, ids, inbox = setup
    (inbox / HARBOR).unlink()
    page = client.get(f"/invoice/{ids[HARBOR]}").get_data(as_text=True)
    assert "isn't in" in page
    assert client.get(f"/invoice/{ids[HARBOR]}/document").status_code == 404


def test_approve_flagged_invoice(setup):
    client, db_path, ids, _ = setup
    invoice_id = ids[COPPERLEAF]
    resp = client.post(
        f"/invoice/{invoice_id}/approve",
        data={"csrf_token": token(client, invoice_id), "flags_checked": "yes", "note": "ok'd"},
    )
    assert resp.status_code == 302
    stored = status_of(db_path, invoice_id)
    assert stored.status == Status.APPROVED and stored.reviewed_by == "Dana"


def test_flagged_approval_without_confirming_flags_is_refused(setup):
    client, db_path, ids, _ = setup
    invoice_id = ids[COPPERLEAF]
    resp = client.post(
        f"/invoice/{invoice_id}/approve", data={"csrf_token": token(client, invoice_id)}
    )
    assert resp.status_code == 400 and "checked every flag" in resp.get_data(as_text=True)
    assert status_of(db_path, invoice_id).status == Status.FLAGGED


def test_reject_needs_reason(setup):
    client, db_path, ids, _ = setup
    invoice_id = ids[COPPERLEAF]
    tok = token(client, invoice_id)
    assert client.post(f"/invoice/{invoice_id}/reject", data={"csrf_token": tok}).status_code == 400
    resp = client.post(
        f"/invoice/{invoice_id}/reject", data={"csrf_token": tok, "reason": "Total wrong"}
    )
    assert resp.status_code == 302
    stored = status_of(db_path, invoice_id)
    assert stored.status == Status.REJECTED and stored.review_note == "Total wrong"


def test_post_without_token_is_refused(setup):
    client, db_path, ids, _ = setup
    invoice_id = ids[COPPERLEAF]
    for data in ({}, {"csrf_token": "guess"}):
        resp = client.post(f"/invoice/{invoice_id}/approve", data={**data, "flags_checked": "yes"})
        assert resp.status_code == 400
    assert status_of(db_path, invoice_id).status == Status.FLAGGED


def test_other_host_is_refused(setup):
    client, _, _, _ = setup
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 403


def test_after_decision_goes_to_next_invoice(setup):
    client, _, ids, _ = setup
    first = min(ids.values())
    resp = client.post(
        f"/invoice/{first}/reject", data={"csrf_token": token(client, first), "reason": "x"}
    )
    assert resp.headers["Location"].startswith(f"/invoice/{first + 1}")


def test_reviewed_invoice_has_no_buttons(setup):
    client, _, ids, _ = setup
    invoice_id = ids[HARBOR]
    client.post(
        f"/invoice/{invoice_id}/approve",
        data={"csrf_token": token(client, invoice_id), "flags_checked": "yes"},
    )
    page = client.get(f"/invoice/{invoice_id}").get_data(as_text=True)
    assert "Approved</strong> by Dana" in page
    assert 'name="csrf_token"' not in page


def test_unknown_invoice_is_404(setup):
    client, _, _, _ = setup
    assert client.get("/invoice/999").status_code == 404
    assert client.post("/invoice/999/approve", data={"csrf_token": "x"}).status_code == 400


def test_invoice_text_is_escaped(tmp_path):
    """A vendor name with HTML in it must be shown as text, never run."""
    from invoice_agent.extract import to_invoice
    from invoice_agent.models import InvoiceExtraction

    def t(v):
        return {"value": v, "page": 1 if v else None}

    wire = InvoiceExtraction.model_validate(
        {
            "vendor_name": t("<script>alert(1)</script>Evil Co"),
            "invoice_number": t("X-1"),
            "invoice_date": t("2026-01-01"),
            "due_date": t(None),
            "currency": t("USD"),
            "line_items": [],
            "subtotal": t(None),
            "discount": t(None),
            "tax": t(None),
            "shipping": t(None),
            "total": t("1.00"),
            "bank_account_number": t(None),
            "bank_routing": t(None),
            "suspicious_content": ["<img src=x onerror=alert(1)>"],
        }
    )
    inv = to_invoice(wire, source_file="evil.pdf", sha256="hash-evil", model="m")
    db_path = tmp_path / "agent.db"
    with Database(db_path) as db:
        invoice_id = db.add_new("evil.pdf", "hash-evil")
        db.save_extraction(invoice_id, inv)
        db.record_checks(invoice_id, Status.FLAGGED, [])
    client = create_app(db_path, tmp_path, reviewer="Dana").test_client()
    for url in ("/", f"/invoice/{invoice_id}"):
        resp = client.get(url)
        page = resp.get_data(as_text=True)
        assert "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;" in page
        assert "default-src 'none'" in resp.headers["Content-Security-Policy"]  # no scripts run


def test_posting_result_is_shown(setup):
    client, db_path, ids, _ = setup
    posted, failed = ids[HARBOR], ids[COPPERLEAF]
    with Database(db_path) as db:
        for invoice_id in (posted, failed):
            db.approve(invoice_id, "Dana", flags_checked=True)
        db.mark_posted(posted, "123")
        db.record_posting_failed(failed, "Vendor 'Copperleaf Catering Ltd' isn't in QuickBooks.")
    assert "unpaid bill <strong>123</strong>" in client.get(f"/invoice/{posted}").get_data(
        as_text=True
    )
    page = client.get(f"/invoice/{failed}").get_data(as_text=True)
    assert "Approved, but not posted to QuickBooks" in page and "isn&#39;t in QuickBooks" in page
    assert "Harbor" in client.get("/?status=posted").get_data(as_text=True).replace(
        "HARBOR", "Harbor"
    )
