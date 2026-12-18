"""Post approved invoices to QuickBooks (sandbox) as unpaid bills.

Rules (CLAUDE-invoice-agent.md, user decisions 2026-12-19):
* Only APPROVED invoices with no accounting_bill_id are posted. Never twice.
* Unpaid bills only. Nothing is paid, edited, voided or deleted.
* The vendor must already exist in QuickBooks; the agent never creates vendors.
* Every line goes to one expense account, QBO_EXPENSE_ACCOUNT.
* Numbers are sent exactly as extracted. If the bill's lines wouldn't add up to the printed
  total, or an amount has more decimals than the currency allows, the invoice is refused,
  never adjusted.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from invoice_agent.checks import norm_name
from invoice_agent.db import Database, StoredInvoice
from invoice_agent.models import Invoice, Status
from invoice_agent.quickbooks import QuickBooksClient, QuickBooksError

# Decimal places per currency (ISO 4217 minor unit); 2 unless listed.
MINOR_UNITS = {
    "JPY": 0,
    "KRW": 0,
    "VND": 0,
    "CLP": 0,
    "ISK": 0,
    "HUF": 2,
    "BHD": 3,
    "KWD": 3,
    "OMR": 3,
    "JOD": 3,
    "TND": 3,
    "IQD": 3,
    "LYD": 3,
}


class PostingRefused(Exception):
    """The invoice can't be posted as it is. The reason is shown to the reviewer."""


@dataclass
class PostResult:
    invoice_id: int
    source_file: str
    bill_id: str | None = None
    error: str | None = None
    existing: bool = False


@dataclass(frozen=True)
class Lookups:
    """Things read from QuickBooks once per posting run."""

    vendors: list[dict[str, Any]]
    expense_account_id: str
    home_currency: str | None


# -- money as exact JSON numbers ----------------------------------------------------

_DEC = "\x00DEC:"


def dumps_exact(obj: Any) -> bytes:
    """JSON with Decimal written as an exact number (json can't do it without float)."""

    def mark(o: Any) -> Any:
        if isinstance(o, Decimal):
            return f"{_DEC}{o}"
        if isinstance(o, dict):
            return {k: mark(v) for k, v in o.items()}
        if isinstance(o, list):
            return [mark(v) for v in o]
        return o

    text = json.dumps(mark(obj), ensure_ascii=False)
    text = re.sub(r'"\\u0000DEC:(-?\d+(?:\.\d+)?)"', r"\1", text)
    if "DEC:" in text:
        raise ValueError("A Decimal could not be written exactly")
    return text.encode("utf-8")


# -- reading what we need from QuickBooks --------------------------------------------


def load_lookups(qbo: QuickBooksClient, expense_account: str | None) -> Lookups:
    if not expense_account:
        raise QuickBooksError("Set QBO_EXPENSE_ACCOUNT in .env to the expense account's name.")
    accounts = [
        a
        for a in qbo.query("select * from Account where Active = true")
        if norm_name(a.get("Name")) == norm_name(expense_account)
        or norm_name(a.get("FullyQualifiedName")) == norm_name(expense_account)
    ]
    if len(accounts) != 1:
        found = "no" if not accounts else f"{len(accounts)}"
        raise QuickBooksError(
            f"Found {found} active QuickBooks account named {expense_account!r}; need exactly one."
        )
    prefs = qbo.query("select * from Preferences")
    home = prefs[0].get("CurrencyPrefs", {}).get("HomeCurrency", {}).get("value") if prefs else None
    vendors = qbo.query("select * from Vendor where Active = true")
    return Lookups(vendors=vendors, expense_account_id=str(accounts[0]["Id"]), home_currency=home)


def find_vendor(inv: Invoice, vendors: list[dict[str, Any]]) -> dict[str, Any]:
    name = norm_name(inv.vendor_name)
    matches = [
        v
        for v in vendors
        if name and name in (norm_name(v.get("DisplayName")), norm_name(v.get("CompanyName")))
    ]
    if not matches:
        raise PostingRefused(
            f"Vendor {inv.vendor_name!r} isn't in QuickBooks. Add it there (same name), then "
            "post again. The agent never creates vendors."
        )
    if len(matches) > 1:
        ids = ", ".join(str(v["Id"]) for v in matches)
        raise PostingRefused(f"More than one QuickBooks vendor matches {inv.vendor_name!r} ({ids})")
    return matches[0]


# -- building the bill ----------------------------------------------------------------


def _check_places(amount: Decimal, currency: str, what: str) -> None:
    places = MINOR_UNITS.get(currency, 2)
    exponent = amount.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > places:
        raise PostingRefused(
            f"{what} {amount} has more decimal places than {currency} allows ({places}); "
            "it would have to be rounded, so it wasn't posted"
        )


def build_bill(stored: StoredInvoice, lookups: Lookups) -> dict[str, Any]:
    inv = stored.invoice
    if inv is None:
        raise PostingRefused("No extracted data")
    if inv.currency is None:
        raise PostingRefused("No currency on the invoice")
    if inv.total is None:
        raise PostingRefused("No total on the invoice")
    if not inv.invoice_number:
        raise PostingRefused("No invoice number")
    if not inv.line_items or any(li.amount is None for li in inv.line_items):
        raise PostingRefused("Every line item needs an amount")

    vendor = find_vendor(inv, lookups.vendors)
    vendor_currency = vendor.get("CurrencyRef", {}).get("value") or lookups.home_currency
    if vendor_currency is None:
        raise PostingRefused("Couldn't tell which currency the QuickBooks vendor uses")
    if vendor_currency != inv.currency:
        raise PostingRefused(
            f"Invoice is in {inv.currency} but the QuickBooks vendor uses {vendor_currency}"
        )

    account = {"value": lookups.expense_account_id}

    def line(amount: Decimal, description: str) -> dict[str, Any]:
        _check_places(amount, inv.currency, description)
        return {
            "DetailType": "AccountBasedExpenseLineDetail",
            "Amount": amount,
            "Description": description[:4000],
            "AccountBasedExpenseLineDetail": {"AccountRef": account},
        }

    lines = []
    for li in inv.line_items:
        desc = li.description or "Item"
        if li.quantity is not None and li.unit_price is not None:
            desc = f"{desc} ({li.quantity} x {li.unit_price})"
        lines.append(line(li.amount, desc))
    if inv.discount:
        lines.append(line(-inv.discount, "Discount"))
    if inv.tax:
        lines.append(line(inv.tax, "Tax"))
    if inv.shipping:
        lines.append(line(inv.shipping, "Shipping"))

    lines_total = sum((ln["Amount"] for ln in lines), Decimal("0"))
    if lines_total != inv.total:
        raise PostingRefused(
            f"The bill's lines would add up to {lines_total}, but the invoice total is "
            f"{inv.total}. Numbers are never adjusted: get a corrected invoice from the vendor."
        )

    bill: dict[str, Any] = {
        "VendorRef": {"value": str(vendor["Id"])},
        "CurrencyRef": {"value": inv.currency},
        "DocNumber": inv.invoice_number,
        "PrivateNote": (
            f"Created by invoice-agent from {inv.source_file} (sha256 {inv.source_sha256[:16]}), "
            f"approved by {stored.reviewed_by}"
        )[:4000],
        "Line": lines,
    }
    if inv.invoice_date:
        bill["TxnDate"] = inv.invoice_date.isoformat()
    if inv.due_date:
        bill["DueDate"] = inv.due_date.isoformat()
    return bill


def request_id(stored: StoredInvoice) -> str:
    """Same invoice, same id: QuickBooks returns the first bill instead of a second one."""
    return f"ia-{stored.sha256[:40]}"


def _existing_bill(
    qbo: QuickBooksClient, vendor_id: str, doc_number: str, total: Decimal
) -> dict[str, Any] | None:
    """A bill already in QuickBooks for this vendor and invoice number, if any.

    Same number and total: it's this invoice, posted before (e.g. the run was interrupted).
    Same number, different total: refused, a person must look at it.
    """
    if not vendor_id.isdigit():  # ids are numeric; never put other text into a query
        raise QuickBooksError(f"Unexpected QuickBooks vendor id {vendor_id!r}")
    for bill in qbo.query(f"select * from Bill where VendorRef = '{vendor_id}'"):
        if bill.get("DocNumber") != doc_number:
            continue
        if Decimal(str(bill.get("TotalAmt"))) == total:
            return bill
        raise PostingRefused(
            f"QuickBooks already has bill {bill.get('Id')} from this vendor with invoice number "
            f"{doc_number} but total {bill.get('TotalAmt')}, not {total}. Check it by hand."
        )
    return None


# -- posting --------------------------------------------------------------------------


def to_post(db: Database) -> list[StoredInvoice]:
    return [s for s in db.list_invoices(Status.APPROVED) if s.accounting_bill_id is None]


def post_approved(
    db: Database, qbo: QuickBooksClient, expense_account: str | None
) -> list[PostResult]:
    pending = to_post(db)
    if not pending:
        return []
    lookups = load_lookups(qbo, expense_account)
    results = []
    for stored in pending:
        result = PostResult(stored.id, stored.source_file)
        try:
            bill = build_bill(stored, lookups)
            existing = _existing_bill(
                qbo, bill["VendorRef"]["value"], bill["DocNumber"], stored.invoice.total
            )
            if existing is not None:
                result.bill_id, result.existing = str(existing["Id"]), True
            else:
                created = qbo.create_bill(dumps_exact(bill), request_id(stored))
                result.bill_id = str(created["Id"])
            db.mark_posted(stored.id, result.bill_id, existing=result.existing)
        except (PostingRefused, QuickBooksError) as e:
            result.error = str(e)
            db.record_posting_failed(stored.id, result.error)
        results.append(result)
    return results
