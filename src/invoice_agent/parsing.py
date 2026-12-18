"""Turn the strings Claude returns into typed values, strictly.

Nothing here guesses. A value that can't be read with certainty becomes None plus a Flag.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal

from invoice_agent.models import Flag

_AMOUNT_RE = re.compile(r"-?\d+(\.\d+)?")
_ISO_DATE_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_NUMERIC_DATE_RE = re.compile(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})")
_TEXT_DATE_FORMATS = (
    "%B %d, %Y",  # March 4, 2026
    "%b %d, %Y",  # Mar 4, 2026
    "%B %d %Y",
    "%b %d %Y",
    "%d %B %Y",  # 4 March 2026
    "%d %b %Y",  # 4 Mar 2026
    "%d %B, %Y",
    "%d %b, %Y",
)
_CURRENCY_RE = re.compile(r"[A-Z]{3}")


def parse_amount(raw: str | None, field: str) -> tuple[Decimal | None, Flag | None]:
    """Parse a plain decimal string ("1234.50") into a Decimal. Never goes through float."""
    if raw is None:
        return None, None
    text = raw.strip()
    if not _AMOUNT_RE.fullmatch(text):
        return None, Flag(code="unreadable_amount", message=f"{field}: could not read {raw!r}")
    return Decimal(text), None


def parse_currency(raw: str | None) -> tuple[str | None, Flag | None]:
    if raw is None:
        return None, None
    text = raw.strip().upper()
    if not _CURRENCY_RE.fullmatch(text):
        return None, Flag(code="unreadable_currency", message=f"currency: not ISO 4217: {raw!r}")
    return text, None


def parse_date(raw: str | None, field: str) -> tuple[date | None, Flag | None]:
    """Parse a date as printed. Numeric dates like 03/04/2026 are ambiguous and get flagged.

    Stage 1 has no record of each vendor's date format yet, so an ambiguous date is never
    resolved here; it is flagged for a person.
    """
    if raw is None:
        return None, None
    text = " ".join(raw.strip().split())

    if m := _ISO_DATE_RE.fullmatch(text):
        return _safe_date(int(m[1]), int(m[2]), int(m[3]), field, raw)

    if m := _NUMERIC_DATE_RE.fullmatch(text):
        first, second, year = int(m[1]), int(m[2]), int(m[3])
        if first > 12 and second <= 12:  # day/month
            return _safe_date(year, second, first, field, raw)
        if second > 12 and first <= 12:  # month/day
            return _safe_date(year, first, second, field, raw)
        if first == second:
            return _safe_date(year, first, second, field, raw)
        if first <= 12 and second <= 12:
            return None, Flag(
                code="ambiguous_date",
                message=f"{field}: {raw!r} could be day/month or month/day",
            )
        return None, Flag(code="unreadable_date", message=f"{field}: could not read {raw!r}")

    for fmt in _TEXT_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date(), None
        except ValueError:
            continue
    return None, Flag(code="unreadable_date", message=f"{field}: could not read {raw!r}")


def _safe_date(y: int, m: int, d: int, field: str, raw: str) -> tuple[date | None, Flag | None]:
    try:
        return date(y, m, d), None
    except ValueError:
        return None, Flag(code="unreadable_date", message=f"{field}: not a real date {raw!r}")


def _normalise_bank(value: str | None) -> str:
    return re.sub(r"[^0-9A-Z]", "", value.upper()) if value else ""


def bank_identity(account: str | None, routing: str | None) -> tuple[str | None, str | None]:
    """Return (masked account, fingerprint). The full number is not kept anywhere.

    Masked shows only the last 4 characters, e.g. ****6789. The fingerprint changes if the
    account or the routing code changes, so two invoices can be compared without storing either.
    """
    acct = _normalise_bank(account)
    if not acct:
        return None, None
    masked = "****" + acct[-4:] if len(acct) > 4 else "****"
    fingerprint = hashlib.sha256(f"{acct}|{_normalise_bank(routing)}".encode()).hexdigest()
    return masked, fingerprint
