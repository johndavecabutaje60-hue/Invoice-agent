"""Checks. An invoice that fails a check is flagged, never silently fixed."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from invoice_agent.models import Flag, Invoice, Status

TOLERANCE = Decimal("0.01")
DUPLICATE_WINDOW_DAYS = 7
UNUSUAL_MULTIPLE = 3
CENT = Decimal("0.01")
ZERO = Decimal("0")


def check_math(inv: Invoice) -> list[Flag]:
    """sum(line items) - discount + tax + shipping must equal total, within 0.01.

    A discount, tax or shipping line that isn't on the document counts as zero.
    """
    flags: list[Flag] = []
    if inv.currency is None:
        flags.append(Flag(code="missing_currency", message="No currency code on the invoice"))
    if inv.total is None:
        flags.append(Flag(code="missing_total", message="No total found; cannot check the math"))
        return flags
    if not inv.line_items:
        flags.append(Flag(code="no_line_items", message="No line items; cannot check the math"))
        return flags
    missing = [i + 1 for i, li in enumerate(inv.line_items) if li.amount is None]
    if missing:
        flags.append(
            Flag(code="line_amount_missing", message=f"Line item(s) {missing} have no amount")
        )
        return flags

    lines_sum: Decimal = sum((li.amount for li in inv.line_items if li.amount is not None), ZERO)
    if inv.subtotal is not None and abs(lines_sum - inv.subtotal) > TOLERANCE:
        flags.append(
            Flag(
                code="subtotal_mismatch",
                message=f"Line items add up to {lines_sum}, but subtotal is {inv.subtotal}",
            )
        )
    expected = lines_sum - (inv.discount or ZERO) + (inv.tax or ZERO) + (inv.shipping or ZERO)
    if abs(expected - inv.total) > TOLERANCE:
        flags.append(
            Flag(
                code="math_mismatch",
                message=(
                    f"Line items {lines_sum} - discount {inv.discount or ZERO} + tax "
                    f"{inv.tax or ZERO} + shipping {inv.shipping or ZERO} = {expected}, "
                    f"but total is {inv.total} (difference {inv.total - expected})"
                ),
            )
        )
    return flags


def norm_name(text: str | None) -> str | None:
    return " ".join(text.casefold().split()) if text else None


def check_duplicates(inv: Invoice, others: Iterable[Invoice]) -> list[Flag]:
    """Compare against invoices already seen. One flag per earlier invoice, strongest reason."""
    flags: list[Flag] = []
    vendor = norm_name(inv.vendor_name)
    number = norm_name(inv.invoice_number)
    for other in others:
        same_vendor = vendor is not None and vendor == norm_name(other.vendor_name)
        if other.source_sha256 == inv.source_sha256:
            flags.append(Flag(code="duplicate_file", message=f"Same file as {other.source_file}"))
        elif same_vendor and number is not None and number == norm_name(other.invoice_number):
            flags.append(
                Flag(
                    code="duplicate_invoice_number",
                    message=f"Same vendor and invoice number as {other.source_file}",
                )
            )
        elif (
            same_vendor
            and inv.total is not None
            and inv.total == other.total
            and inv.currency == other.currency
            and inv.invoice_date is not None
            and other.invoice_date is not None
            and abs((inv.invoice_date - other.invoice_date).days) <= DUPLICATE_WINDOW_DAYS
        ):
            flags.append(
                Flag(
                    code="possible_duplicate",
                    message=(
                        f"Same vendor and amount as {other.source_file}, dated within "
                        f"{DUPLICATE_WINDOW_DAYS} days"
                    ),
                )
            )
    return flags


def check_suspicious(inv: Invoice) -> list[Flag]:
    return [
        Flag(code="suspicious_content", message=f"Document contains instruction-like text: {s!r}")
        for s in inv.suspicious_content
    ]


def _same_vendor(inv: Invoice, history: Iterable[Invoice]) -> list[Invoice]:
    vendor = norm_name(inv.vendor_name)
    if vendor is None:
        return []
    return [h for h in history if norm_name(h.vendor_name) == vendor]


def check_unknown_vendor(inv: Invoice, history: Iterable[Invoice]) -> list[Flag]:
    """No approved invoice from this vendor yet. A missing vendor name is a data gap instead."""
    if inv.vendor_name is None or _same_vendor(inv, history):
        return []
    return [
        Flag(
            code="unknown_vendor",
            message=f"No approved invoice from {inv.vendor_name!r} yet",
        )
    ]


def check_unusual_amount(inv: Invoice, history: Iterable[Invoice]) -> list[Flag]:
    """Total more than UNUSUAL_MULTIPLE x the vendor's average, in the same currency."""
    if inv.total is None:
        return []
    past = [
        h.total
        for h in _same_vendor(inv, history)
        if h.total is not None and h.currency == inv.currency
    ]
    if not past:
        return []
    average = sum(past, ZERO) / len(past)
    if inv.total > average * UNUSUAL_MULTIPLE:
        return [
            Flag(
                code="unusual_amount",
                message=(
                    f"Total {inv.total} {inv.currency or ''} is more than {UNUSUAL_MULTIPLE}x "
                    f"this vendor's average of {average.quantize(CENT)} over {len(past)} "
                    "earlier invoice(s)"
                ),
            )
        ]
    return []


def check_bank_change(inv: Invoice, history: Iterable[Invoice]) -> list[Flag]:
    """Bank details differ from the vendor's most recent approved invoice that showed them.

    A common fraud sign. Only masked numbers appear in the message.
    """
    if inv.bank_fingerprint is None:
        return []
    with_bank = [h for h in _same_vendor(inv, history) if h.bank_fingerprint is not None]
    if not with_bank:
        return []
    last = with_bank[-1]
    if last.bank_fingerprint == inv.bank_fingerprint:
        return []
    return [
        Flag(
            code="bank_details_changed",
            message=(
                f"Bank details differ from this vendor's last approved invoice "
                f"({last.source_file}): "
                f"was {last.bank_account_masked}, now {inv.bank_account_masked}. "
                "Confirm with the vendor by phone before paying."
            ),
        )
    ]


def check_data_gaps(inv: Invoice, today: date) -> list[Flag]:
    """Required fields missing, or the due date has passed.

    Missing currency, total and unreadable values are flagged by other checks already.
    """
    flags: list[Flag] = []
    required = {
        "vendor_name": inv.vendor_name,
        "invoice_number": inv.invoice_number,
        "invoice_date": inv.invoice_date_raw,
    }
    for name, value in required.items():
        if value is None or not str(value).strip():
            flags.append(Flag(code="missing_field", message=f"Required field missing: {name}"))
    if inv.due_date is not None and inv.due_date < today:
        flags.append(
            Flag(
                code="past_due",
                message=f"Due date {inv.due_date} has already passed (checked on {today})",
            )
        )
    return flags


@dataclass(frozen=True)
class Past:
    """An earlier invoice and its current status."""

    invoice: Invoice
    status: Status


# Only invoices a person approved make a vendor "known" or set its trusted bank details.
TRUSTED = frozenset({Status.APPROVED, Status.POSTED})


def run_checks(
    inv: Invoice, history: Iterable[Past] = (), today: date | None = None
) -> tuple[Status, list[Flag]]:
    """Run every check. `history` is every earlier extracted invoice, oldest first.

    * duplicates: compared with every earlier invoice, rejected ones included
    * unknown vendor and bank details: compared with approved/posted invoices only
    * unusual amount: averaged over every earlier invoice that wasn't rejected
    """
    history = list(history)
    everything = [p.invoice for p in history]
    trusted = [p.invoice for p in history if p.status in TRUSTED]
    not_rejected = [p.invoice for p in history if p.status != Status.REJECTED]
    flags = [
        *inv.parse_issues,
        *check_suspicious(inv),
        *check_math(inv),
        *check_duplicates(inv, everything),
        *check_unknown_vendor(inv, trusted),
        *check_unusual_amount(inv, not_rejected),
        *check_bank_change(inv, trusted),
        *check_data_gaps(inv, today or date.today()),
    ]
    return (Status.FLAGGED if flags else Status.READY), flags
