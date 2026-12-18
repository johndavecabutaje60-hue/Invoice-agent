from datetime import date
from decimal import Decimal

import pytest

from invoice_agent.parsing import parse_amount, parse_currency, parse_date


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("161.98", Decimal("161.98")),
        ("0.1", Decimal("0.1")),
        ("-60.00", Decimal("-60.00")),
        ("1000", Decimal("1000")),
    ],
)
def test_parse_amount_ok(raw, expected):
    value, flag = parse_amount(raw, "total")
    assert value == expected and isinstance(value, Decimal) and flag is None


def test_parse_amount_keeps_exact_decimal():
    value, _ = parse_amount("0.10", "x")
    assert str(value) == "0.10"  # not 0.1000000000000000055511151231257827 (float)


@pytest.mark.parametrize("raw", ["$10.00", "1,234.56", "1.234,56", "ten", "", "1e3"])
def test_parse_amount_rejects_unclear(raw):
    value, flag = parse_amount(raw, "total")
    assert value is None and flag.code == "unreadable_amount"


def test_parse_amount_none_is_not_a_problem():
    assert parse_amount(None, "tax") == (None, None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-11-02", date(2026, 11, 2)),
        ("14 March 2026", date(2026, 3, 14)),
        ("November 20, 2026", date(2026, 11, 20)),
        ("Nov 20, 2026", date(2026, 11, 20)),
        ("25/12/2026", date(2026, 12, 25)),  # day must be first: 25 can't be a month
        ("12/25/2026", date(2026, 12, 25)),  # month must be first
        ("07/07/2026", date(2026, 7, 7)),  # same either way
    ],
)
def test_parse_date_unambiguous(raw, expected):
    assert parse_date(raw, "invoice_date") == (expected, None)


@pytest.mark.parametrize("raw", ["03/04/2026", "01.02.2026", "11-12-2026"])
def test_parse_date_ambiguous_is_flagged(raw):
    value, flag = parse_date(raw, "invoice_date")
    assert value is None and flag.code == "ambiguous_date"


@pytest.mark.parametrize("raw", ["2026-02-30", "next Tuesday", "31/31/2026"])
def test_parse_date_unreadable_is_flagged(raw):
    value, flag = parse_date(raw, "invoice_date")
    assert value is None and flag.code == "unreadable_date"


def test_parse_currency():
    assert parse_currency("usd") == ("USD", None)
    assert parse_currency(None) == (None, None)
    value, flag = parse_currency("$")
    assert value is None and flag.code == "unreadable_currency"
