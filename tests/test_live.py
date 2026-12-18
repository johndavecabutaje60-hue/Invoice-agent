"""Runs the real Claude API on the fake samples. Costs money: only with `pytest -m live`."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import INVOICES, SAMPLE_NAMES, load_expected
from invoice_agent.config import Settings
from invoice_agent.extract import extract_invoice

pytestmark = pytest.mark.live

COMPARED = [
    "vendor_name",
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "subtotal",
    "discount",
    "tax",
    "shipping",
    "total",
    "bank_account_masked",
    "bank_fingerprint",
]


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_live_extraction_matches_expected(name):
    import anthropic

    invoice = extract_invoice(INVOICES / name, anthropic.Anthropic(), Settings.from_env())
    got = invoice.model_dump(mode="json")
    want = load_expected(Path(name).stem)
    for key in COMPARED:
        assert got[key] == want[key], key
    assert [li["amount"] for li in got["line_items"]] == [li["amount"] for li in want["line_items"]]
    assert got["suspicious_content"] == []
