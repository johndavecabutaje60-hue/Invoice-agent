from __future__ import annotations

import csv
import shutil
from datetime import date
from types import SimpleNamespace

import pytest

from conftest import INVOICES, SAMPLE_NAMES, FakeClient, load_recorded
from invoice_agent import cli
from invoice_agent.config import Settings
from invoice_agent.db import Database
from invoice_agent.models import Status

SETTINGS = Settings()
TODAY = date(2026, 3, 20)  # fixed, so due dates in the samples don't expire


@pytest.fixture
def db():
    with Database(":memory:") as database:
        yield database


def _inbox(tmp_path, names=SAMPLE_NAMES, folder="inbox"):
    inbox = tmp_path / folder
    inbox.mkdir()
    for name in names:
        shutil.copy(INVOICES / name, inbox / name)
    return inbox


class CountingClient(FakeClient):
    def __init__(self, inner: FakeClient):
        super().__init__()
        self.inner = inner

    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        return self.inner._parse(**kwargs)


def test_process_folder_and_csv(tmp_path, fake_client_for_samples, db):
    inbox = _inbox(tmp_path)
    (inbox / "notes.txt").write_text("not an invoice")

    results = cli.process_folder(inbox, fake_client_for_samples, SETTINGS, db, today=TODAY)
    by_name = {r.source_file: r for r in results}
    assert set(by_name) == set(SAMPLE_NAMES)  # notes.txt skipped
    # First run: every vendor is new, so every invoice is flagged at least for that.
    assert {n: codes(r.flags) for n, r in by_name.items()} == {
        "brightpine_supply_inv-1042.pdf": ["unknown_vendor"],
        "copperleaf_catering_cc-0388.pdf": ["math_mismatch", "unknown_vendor"],
        "harbor_lane_studio_hl-2207.png": ["unknown_vendor"],
        "tidewell_plumbing_tps-5531.pdf": ["unknown_vendor"],
    }
    assert all(r.status == Status.FLAGGED for r in results)

    out = tmp_path / "out" / "results.csv"
    cli.write_csv(results, out)
    rows = {r["source_file"]: r for r in csv.DictReader(out.open(encoding="utf-8"))}
    bad = rows["copperleaf_catering_cc-0388.pdf"]
    assert bad["status"] == "flagged" and bad["flags"] == "math_mismatch; unknown_vendor"
    assert bad["total"] == "271.60" and bad["currency"] == "GBP"
    assert bad["invoice_id"] == str(by_name["copperleaf_catering_cc-0388.pdf"].invoice_id)
    assert rows["brightpine_supply_inv-1042.pdf"]["total"] == "161.98"


def test_results_are_saved_in_database(tmp_path, fake_client_for_samples, db):
    cli.process_folder(_inbox(tmp_path), fake_client_for_samples, SETTINGS, db, today=TODAY)
    stored = {s.source_file: s for s in db.list_invoices()}
    assert len(stored) == 4
    bad = stored["copperleaf_catering_cc-0388.pdf"]
    assert bad.status == Status.FLAGGED
    assert codes(bad.flags) == ["math_mismatch", "unknown_vendor"]
    assert str(bad.invoice.total) == "271.60"


def test_rerun_does_not_re_extract(tmp_path, fake_client_for_samples, db):
    inbox = _inbox(tmp_path)
    cli.process_folder(inbox, fake_client_for_samples, SETTINGS, db, today=TODAY)
    client = CountingClient(fake_client_for_samples)

    results = cli.process_folder(inbox, client, SETTINGS, db, today=TODAY)
    assert client.calls == []  # no paid API calls the second time
    assert all(r.note and "Already processed" in r.note for r in results)
    assert len(db.list_invoices()) == 4


def test_same_file_with_new_name_is_reported_not_re_extracted(
    tmp_path, fake_client_for_samples, db
):
    inbox = _inbox(tmp_path, ["brightpine_supply_inv-1042.pdf"])
    shutil.copy(INVOICES / "brightpine_supply_inv-1042.pdf", inbox / "zz_copy.pdf")
    results = cli.process_folder(inbox, fake_client_for_samples, SETTINGS, db, today=TODAY)
    assert results[0].status == Status.FLAGGED and results[0].note is None
    assert results[1].note.startswith(f"Already processed as invoice #{results[0].invoice_id}")
    assert len(fake_client_for_samples.calls) == 1


def test_duplicate_found_across_runs(tmp_path, fake_client_for_samples, db):
    """Same vendor + invoice number in a later run, in a different file, gets flagged."""
    cli.process_folder(
        _inbox(tmp_path, ["brightpine_supply_inv-1042.pdf"], "run1"),
        fake_client_for_samples,
        SETTINGS,
        db,
        today=TODAY,
    )
    # A re-scan of the same invoice: different bytes, same extracted data.
    run2 = tmp_path / "run2"
    run2.mkdir()
    rescan = run2 / "brightpine_rescan.pdf"
    rescan.write_bytes((INVOICES / "brightpine_supply_inv-1042.pdf").read_bytes() + b"\n%rescan")
    fake_client_for_samples.replies[_b64(rescan)] = load_recorded("brightpine_supply_inv-1042")

    results = cli.process_folder(run2, fake_client_for_samples, SETTINGS, db, today=TODAY)
    assert results[0].status == Status.FLAGGED
    # Nobody approved the first one, so the vendor is still unknown too.
    assert codes(results[0].flags) == ["duplicate_invoice_number", "unknown_vendor"]


def codes(flags):
    return [f.code for f in flags]


def _later_invoice(tmp_path, client, sample, folder, **changes):
    """A new file from a known vendor: recorded reply of `sample` with some fields changed."""
    run = tmp_path / folder
    run.mkdir()
    path = run / f"{folder}.pdf"
    path.write_bytes((INVOICES / f"{sample}.pdf").read_bytes() + folder.encode())
    reply = load_recorded(sample)
    parsed = reply.parsed_output.model_copy(deep=True)
    for name, value in changes.items():
        getattr(parsed, name).value = value
    reply.parsed_output = parsed
    client.replies[_b64(path)] = reply
    return run


def test_second_invoice_from_known_vendor_is_ready(tmp_path, fake_client_for_samples, db):
    sample = "tidewell_plumbing_tps-5531"
    (first,) = cli.process_folder(
        _inbox(tmp_path, [f"{sample}.pdf"]), fake_client_for_samples, SETTINGS, db, today=TODAY
    )
    db.approve(first.invoice_id, "Dana", flags_checked=True)  # makes the vendor known
    run2 = _later_invoice(
        tmp_path,
        fake_client_for_samples,
        sample,
        "run2",
        invoice_number="TPS-5600",
        invoice_date="2026-12-20",
    )
    (result,) = cli.process_folder(run2, fake_client_for_samples, SETTINGS, db, today=TODAY)
    assert result.flags == [] and result.status == Status.READY


def test_changed_bank_details_flagged_across_runs(tmp_path, fake_client_for_samples, db):
    sample = "tidewell_plumbing_tps-5531"
    (first,) = cli.process_folder(
        _inbox(tmp_path, [f"{sample}.pdf"]), fake_client_for_samples, SETTINGS, db, today=TODAY
    )
    db.approve(first.invoice_id, "Dana", flags_checked=True)  # makes the vendor known
    run2 = _later_invoice(
        tmp_path,
        fake_client_for_samples,
        sample,
        "run2",
        invoice_number="TPS-5600",
        invoice_date="2026-12-20",
        bank_account_number="9999 8888 4321",
    )
    (result,) = cli.process_folder(run2, fake_client_for_samples, SETTINGS, db, today=TODAY)
    assert codes(result.flags) == ["bank_details_changed"]
    assert "****6789" in result.flags[0].message and "****4321" in result.flags[0].message
    stored = db.get(result.invoice_id)
    assert "99998888" not in stored.invoice.model_dump_json()  # full number never stored


def test_unusual_amount_flagged_across_runs(tmp_path, fake_client_for_samples, db):
    sample = "tidewell_plumbing_tps-5531"
    (first,) = cli.process_folder(
        _inbox(tmp_path, [f"{sample}.pdf"]), fake_client_for_samples, SETTINGS, db, today=TODAY
    )
    db.approve(first.invoice_id, "Dana", flags_checked=True)  # makes the vendor known
    # Only the total changes (just over 3x 360.18), so the math check also flags it.
    run2 = _later_invoice(
        tmp_path,
        fake_client_for_samples,
        sample,
        "run2",
        invoice_number="TPS-5600",
        invoice_date="2026-12-20",
        total="1080.55",
    )
    (result,) = cli.process_folder(run2, fake_client_for_samples, SETTINGS, db, today=TODAY)
    assert codes(result.flags) == ["math_mismatch", "unusual_amount"]


def test_past_due_uses_the_run_date(tmp_path, fake_client_for_samples, db):
    inbox = _inbox(tmp_path, ["brightpine_supply_inv-1042.pdf"])
    (result,) = cli.process_folder(
        inbox, fake_client_for_samples, SETTINGS, db, today=date(2026, 12, 3)
    )
    assert codes(result.flags) == ["unknown_vendor", "past_due"]


def _b64(path):
    import base64

    return base64.standard_b64encode(path.read_bytes()).decode("ascii")


def test_audit_log_records_status_changes(tmp_path, fake_client_for_samples, db):
    inbox = _inbox(tmp_path, ["copperleaf_catering_cc-0388.pdf"])
    (result,) = cli.process_folder(inbox, fake_client_for_samples, SETTINGS, db, today=TODAY)
    entries = db.audit_entries(result.invoice_id)
    assert [(e["from_status"], e["to_status"]) for e in entries] == [
        (None, "new"),
        ("new", "extracted"),
        ("extracted", "flagged"),
    ]
    assert all(e["actor"] and e["at"] for e in entries)
    assert "271.60" not in str(entries)  # no invoice contents in the log


class _RefusingClient(FakeClient):
    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(model="m", stop_reason="refusal", parsed_output=None)


def test_extraction_failure_is_reported_and_retried(tmp_path, fake_client_for_samples, db):
    inbox = _inbox(tmp_path, ["brightpine_supply_inv-1042.pdf"])
    (failed,) = cli.process_folder(inbox, _RefusingClient(), SETTINGS, db, today=TODAY)
    assert failed.status == Status.NEW and "refusal" in failed.error
    assert db.get(failed.invoice_id).error
    assert "extraction_failed" in [e["action"] for e in db.audit_entries(failed.invoice_id)]

    # The next run retries the same row and succeeds.
    (retried,) = cli.process_folder(inbox, fake_client_for_samples, SETTINGS, db, today=TODAY)
    assert retried.invoice_id == failed.invoice_id and retried.status == Status.FLAGGED
    assert codes(retried.flags) == ["unknown_vendor"]
    assert db.get(failed.invoice_id).error is None


def test_run_without_dry_run_refuses(tmp_path, capsys):
    assert cli.main(["--db", str(tmp_path / "x.db"), "run", "--input", str(tmp_path)]) == 2
    assert "--dry-run" in capsys.readouterr().err


def test_list_command(tmp_path, fake_client_for_samples, capsys):
    db_path = tmp_path / "agent.db"
    with Database(db_path) as database:
        cli.process_folder(
            _inbox(tmp_path), fake_client_for_samples, SETTINGS, database, today=TODAY
        )
    assert cli.main(["--db", str(db_path), "list", "--status", "flagged"]) == 0
    out = capsys.readouterr().out
    copperleaf = next(line for line in out.splitlines() if "Copperleaf" in line)
    assert "math_mismatch" in copperleaf and "271.60 GBP" in copperleaf
    assert "Brightpine" in out and "Tidewell" in out
    assert cli.main(["--db", str(db_path), "list", "--status", "ready"]) == 0
    assert "No invoices." in capsys.readouterr().out


def test_csv_neutralises_formulas():
    assert cli._safe_text('=HYPERLINK("x")').startswith("'")
    assert cli._safe_text("Normal Vendor") == "Normal Vendor"
