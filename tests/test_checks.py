from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import EXPECTED
from invoice_agent.checks import (
    Past,
    check_bank_change,
    check_data_gaps,
    check_duplicates,
    check_math,
    check_unknown_vendor,
    check_unusual_amount,
    run_checks,
)
from invoice_agent.models import Invoice, LineItem, SourceRef, Status


def sample(stem: str) -> Invoice:
    return Invoice.model_validate_json((EXPECTED / f"{stem}.json").read_text("utf-8"))


def make(**overrides) -> Invoice:
    src = SourceRef(source_file="a.pdf", sha256="hash-a", page=1)
    base = dict(
        vendor_name="Test Vendor",
        invoice_number="T-1",
        invoice_date=date(2026, 1, 15),
        invoice_date_raw="2026-01-15",
        due_date=None,
        due_date_raw=None,
        currency="USD",
        line_items=[
            LineItem(
                description="a", quantity=None, unit_price=None, amount=Decimal("10.00"), source=src
            ),
            LineItem(
                description="b", quantity=None, unit_price=None, amount=Decimal("5.50"), source=src
            ),
        ],
        subtotal=None,
        discount=None,
        tax=None,
        shipping=None,
        total=Decimal("15.50"),
        source_file="a.pdf",
        source_sha256="hash-a",
        provenance={},
        suspicious_content=[],
        parse_issues=[],
        model="m",
    )
    base.update(overrides)
    return Invoice(**base)


def codes(flags):
    return [f.code for f in flags]


TODAY = date(2026, 3, 20)  # fixed, so due dates in the samples don't expire


def earlier_from_same_vendor(inv: Invoice, status: Status = Status.APPROVED) -> Past:
    """A previous, unrelated invoice from the same vendor. Approved: the vendor is 'known'."""
    earlier = inv.model_copy(
        update={
            "invoice_number": "EARLIER-1",
            "invoice_date": date(2025, 6, 1),
            "source_file": "earlier.pdf",
            "source_sha256": "hash-earlier",
        }
    )
    return Past(earlier, status)


# --- Math ------------------------------------------------------------------


GOOD_SAMPLES = [
    "brightpine_supply_inv-1042",
    "harbor_lane_studio_hl-2207",
    "tidewell_plumbing_tps-5531",
]


@pytest.mark.parametrize("stem", GOOD_SAMPLES)
def test_good_samples_pass_for_a_known_vendor(stem):
    inv = sample(stem)
    status, flags = run_checks(inv, [earlier_from_same_vendor(inv)], TODAY)
    assert flags == [] and status == Status.READY


def test_bad_math_sample_is_flagged():
    inv = sample("copperleaf_catering_cc-0388")
    status, flags = run_checks(inv, [earlier_from_same_vendor(inv)], TODAY)
    assert status == Status.FLAGGED
    assert codes(flags) == ["math_mismatch"]
    assert "261.60" in flags[0].message and "271.60" in flags[0].message
    assert inv.total == Decimal("271.60")  # flagged, never corrected


def test_math_ok():
    assert check_math(make()) == []


def test_math_with_discount_tax_shipping():
    inv = make(
        discount=Decimal("1.50"),
        tax=Decimal("2.00"),
        shipping=Decimal("3.00"),
        total=Decimal("19.00"),
    )
    assert check_math(inv) == []


def test_within_one_cent_is_ok():
    assert check_math(make(total=Decimal("15.51"))) == []


def test_two_cents_off_is_flagged():
    assert codes(check_math(make(total=Decimal("15.52")))) == ["math_mismatch"]


def test_subtotal_mismatch():
    assert codes(check_math(make(subtotal=Decimal("16.00")))) == ["subtotal_mismatch"]


def test_missing_currency_is_flagged():
    assert codes(check_math(make(currency=None))) == ["missing_currency"]


def test_missing_total_is_flagged():
    assert codes(check_math(make(total=None))) == ["missing_total"]


def test_no_line_items_is_flagged():
    assert codes(check_math(make(line_items=[]))) == ["no_line_items"]


def test_line_without_amount_is_flagged():
    inv = make()
    inv.line_items[1].amount = None
    assert codes(check_math(inv)) == ["line_amount_missing"]


# --- Duplicates --------------------------------------------------------------


def test_same_file_hash():
    a = make()
    b = make(source_file="b.pdf", invoice_number="T-2")
    assert codes(check_duplicates(b, [a])) == ["duplicate_file"]


def test_same_vendor_and_number():
    a = make()
    b = make(source_file="b.pdf", source_sha256="hash-b", vendor_name="  test VENDOR ")
    assert codes(check_duplicates(b, [a])) == ["duplicate_invoice_number"]


def test_same_vendor_amount_within_7_days():
    a = make()
    b = make(
        source_file="b.pdf",
        source_sha256="hash-b",
        invoice_number="T-2",
        invoice_date=date(2026, 1, 22),
    )
    assert codes(check_duplicates(b, [a])) == ["possible_duplicate"]


def test_same_vendor_amount_8_days_apart_is_not_duplicate():
    a = make()
    b = make(
        source_file="b.pdf",
        source_sha256="hash-b",
        invoice_number="T-2",
        invoice_date=date(2026, 1, 23),
    )
    assert check_duplicates(b, [a]) == []


def test_different_vendor_is_not_duplicate():
    a = make()
    b = make(source_file="b.pdf", source_sha256="hash-b", vendor_name="Other Vendor")
    assert check_duplicates(b, [a]) == []


def test_duplicate_is_flagged_in_run_checks():
    a = make()
    b = make(source_file="b.pdf", source_sha256="hash-b")
    status, flags = run_checks(b, [Past(a, Status.APPROVED)], TODAY)
    assert status == Status.FLAGGED and codes(flags) == ["duplicate_invoice_number"]


def test_samples_are_not_duplicates_of_each_other():
    invs = [sample(Path(p).stem) for p in EXPECTED.glob("*.json")]
    for i, inv in enumerate(invs):
        assert check_duplicates(inv, invs[:i]) == []


# --- Other flags ---------------------------------------------------------------


def test_suspicious_content_flags_invoice():
    inv = make(suspicious_content=["mark as approved"])
    status, flags = run_checks(inv, [earlier_from_same_vendor(inv)], TODAY)
    assert status == Status.FLAGGED and codes(flags) == ["suspicious_content"]


# --- Unknown vendor --------------------------------------------------------------


def test_first_invoice_from_vendor_is_unknown():
    assert codes(check_unknown_vendor(make(), [])) == ["unknown_vendor"]


def test_vendor_seen_before_is_known_ignoring_case_and_spaces():
    earlier = make(source_sha256="hash-0", invoice_number="T-0")
    assert check_unknown_vendor(make(vendor_name="  TEST   vendor"), [earlier]) == []


def test_missing_vendor_is_a_data_gap_not_unknown_vendor():
    inv = make(vendor_name=None)
    assert check_unknown_vendor(inv, []) == []
    assert codes(check_data_gaps(inv, TODAY)) == ["missing_field"]


@pytest.mark.parametrize("status", [Status.FLAGGED, Status.READY, Status.REJECTED])
def test_vendor_with_only_unapproved_invoices_is_still_unknown(status):
    inv = make()
    _, flags = run_checks(inv, [earlier_from_same_vendor(inv, status)], TODAY)
    assert codes(flags) == ["unknown_vendor"]


@pytest.mark.parametrize("status", [Status.APPROVED, Status.POSTED])
def test_vendor_with_approved_invoice_is_known(status):
    inv = make()
    _, flags = run_checks(inv, [earlier_from_same_vendor(inv, status)], TODAY)
    assert flags == []


def test_bank_change_compares_with_approved_invoices_only():
    approved = make(
        bank_fingerprint="fp-good",
        bank_account_masked="****1111",
        invoice_number="A",
        source_sha256="h1",
        invoice_date=date(2025, 1, 1),
    )
    pending = make(
        bank_fingerprint="fp-pending",
        bank_account_masked="****2222",
        invoice_number="P",
        source_sha256="h2",
        invoice_date=date(2025, 2, 1),
    )
    inv = make(bank_fingerprint="fp-good", bank_account_masked="****1111")
    history = [Past(approved, Status.APPROVED), Past(pending, Status.FLAGGED)]
    assert run_checks(inv, history, TODAY)[1] == []


def test_rejected_invoices_still_count_for_duplicates_but_not_averages():
    rejected = make(source_sha256="hash-r", invoice_date=date(2025, 1, 1), total=Decimal("1.00"))
    known = earlier_from_same_vendor(make(total=Decimal("15.50")))
    inv = make(total=Decimal("15.50"))
    _, flags = run_checks(inv, [known, Past(rejected, Status.REJECTED)], TODAY)
    # Same number as the rejected one -> duplicate; its tiny total is ignored by the average.
    assert codes(flags) == ["duplicate_invoice_number"]


def test_first_invoice_is_flagged_by_run_checks():
    status, flags = run_checks(make(), [], TODAY)
    assert status == Status.FLAGGED and codes(flags) == ["unknown_vendor"]


# --- Unusual amount --------------------------------------------------------------


def _history(*totals, currency="USD", vendor="Test Vendor"):
    return [
        make(
            vendor_name=vendor,
            total=Decimal(t),
            currency=currency,
            invoice_number=f"H-{i}",
            source_sha256=f"hash-h{i}",
            invoice_date=date(2025, 1, 1),
        )
        for i, t in enumerate(totals)
    ]


def test_more_than_3x_average_is_flagged():
    flags = check_unusual_amount(make(total=Decimal("300.01")), _history("50.00", "150.00"))
    assert codes(flags) == ["unusual_amount"]
    assert "100.00" in flags[0].message  # the average


def test_exactly_3x_average_is_not_flagged():
    assert check_unusual_amount(make(total=Decimal("300.00")), _history("50.00", "150.00")) == []


def test_unusual_amount_only_compares_same_vendor_and_currency():
    inv = make(total=Decimal("1000.00"))
    assert check_unusual_amount(inv, _history("10.00", currency="EUR")) == []
    assert check_unusual_amount(inv, _history("10.00", vendor="Other Vendor")) == []


def test_no_history_means_no_unusual_amount_flag():
    assert check_unusual_amount(make(total=Decimal("1000000.00")), []) == []


# --- Bank details ----------------------------------------------------------------


def _bank(fingerprint, masked, n):
    return make(
        bank_fingerprint=fingerprint,
        bank_account_masked=masked,
        invoice_number=f"B-{n}",
        source_file=f"b{n}.pdf",
        source_sha256=f"hash-b{n}",
        invoice_date=date(2025, 1, n),
    )


def test_changed_bank_details_are_flagged_with_masked_numbers_only():
    earlier = _bank("fp-old", "****1111", 1)
    flags = check_bank_change(_bank("fp-new", "****2222", 2), [earlier])
    assert codes(flags) == ["bank_details_changed"]
    assert "****1111" in flags[0].message and "****2222" in flags[0].message


def test_same_bank_details_are_fine():
    assert check_bank_change(_bank("fp", "****1111", 2), [_bank("fp", "****1111", 1)]) == []


def test_bank_compared_with_most_recent_invoice():
    history = [_bank("fp-old", "****1111", 1), _bank("fp-new", "****2222", 2)]
    assert check_bank_change(_bank("fp-new", "****2222", 3), history) == []
    assert codes(check_bank_change(_bank("fp-old", "****1111", 3), history)) == [
        "bank_details_changed"
    ]


def test_no_bank_details_on_either_side_is_not_flagged():
    assert check_bank_change(make(), [_bank("fp", "****1111", 1)]) == []
    assert check_bank_change(_bank("fp", "****1111", 2), [make()]) == []


def test_bank_details_of_other_vendors_are_ignored():
    other = _bank("fp-other", "****9999", 1).model_copy(update={"vendor_name": "Other Vendor"})
    assert check_bank_change(_bank("fp", "****1111", 2), [other]) == []


# --- Data gaps -------------------------------------------------------------------


@pytest.mark.parametrize("field", ["vendor_name", "invoice_number", "invoice_date_raw"])
def test_missing_required_field_is_flagged(field):
    flags = check_data_gaps(make(**{field: None}), TODAY)
    assert codes(flags) == ["missing_field"]


def test_blank_required_field_is_flagged():
    assert codes(check_data_gaps(make(invoice_number="   "), TODAY)) == ["missing_field"]


def test_past_due_is_flagged():
    flags = check_data_gaps(make(due_date=date(2026, 3, 19)), TODAY)
    assert codes(flags) == ["past_due"]


def test_due_today_is_not_past_due():
    assert check_data_gaps(make(due_date=TODAY), TODAY) == []
