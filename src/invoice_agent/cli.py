"""Command line.

python -m invoice_agent run --input data/inbox --dry-run
python -m invoice_agent list [--status flagged]
python -m invoice_agent review --docs data/inbox
"""

from __future__ import annotations

import argparse
import csv
import logging
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from invoice_agent.checks import run_checks
from invoice_agent.collect import list_inbox, sha256_of
from invoice_agent.config import Settings
from invoice_agent.db import Database, StoredInvoice
from invoice_agent.extract import ExtractionError, extract_invoice
from invoice_agent.models import Flag, Invoice, Status

log = logging.getLogger("invoice_agent")

DEFAULT_DB = Path("data/invoice_agent.db")

CSV_COLUMNS = [
    "invoice_id",
    "source_file",
    "sha256",
    "status",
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
    "line_item_count",
    "flags",
    "flag_details",
    "model",
    "error",
    "note",
]


@dataclass
class Result:
    invoice_id: int
    source_file: str
    sha256: str
    status: Status
    invoice: Invoice | None = None
    flags: list[Flag] = field(default_factory=list)
    error: str | None = None
    note: str | None = None


def _safe_text(value: str | None) -> str:
    """Stop spreadsheet apps from running text from an invoice as a formula."""
    if not value:
        return ""
    return "'" + value if value[0] in "=+-@\t\r" else value


def _fmt(value: Any) -> str:
    return "" if value is None else str(value)


def result_row(r: Result) -> dict[str, str]:
    inv = r.invoice
    row = {
        "invoice_id": str(r.invoice_id),
        "source_file": _safe_text(r.source_file),
        "sha256": r.sha256,
        "status": r.status.value,
        "flags": "; ".join(f.code for f in r.flags),
        "flag_details": _safe_text(" | ".join(f.message for f in r.flags)),
        "error": _safe_text(r.error),
        "note": _safe_text(r.note),
    }
    if inv is not None:
        row |= {
            "vendor_name": _safe_text(inv.vendor_name),
            "invoice_number": _safe_text(inv.invoice_number),
            "invoice_date": _fmt(inv.invoice_date) or _safe_text(inv.invoice_date_raw),
            "due_date": _fmt(inv.due_date) or _safe_text(inv.due_date_raw),
            "currency": _fmt(inv.currency),
            "subtotal": _fmt(inv.subtotal),
            "discount": _fmt(inv.discount),
            "tax": _fmt(inv.tax),
            "shipping": _fmt(inv.shipping),
            "total": _fmt(inv.total),
            "line_item_count": str(len(inv.line_items)),
            "model": _fmt(inv.model),
        }
    return {col: row.get(col, "") for col in CSV_COLUMNS}


def write_csv(results: list[Result], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(result_row(r) for r in results)


def _already_processed(path: Path, sha256: str, stored: StoredInvoice) -> Result:
    note = f"Already processed as invoice #{stored.id} ({stored.source_file}); not re-extracted"
    return Result(
        stored.id, path.name, sha256, stored.status, stored.invoice, stored.flags, note=note
    )


def process_folder(
    folder: Path, client: Any, settings: Settings, db: Database, today: date | None = None
) -> list[Result]:
    files, skipped = list_inbox(folder)
    for p in skipped:
        log.warning("Skipped unsupported file: %s", p.name)

    results: list[Result] = []
    for path in files:
        sha256 = sha256_of(path.read_bytes())
        stored = db.find_by_sha256(sha256)
        if stored is not None and stored.status != Status.NEW:
            log.info("%s: already processed as invoice #%s", path.name, stored.id)
            results.append(_already_processed(path, sha256, stored))
            continue
        # New file, or one whose extraction failed before: (re)try it.
        invoice_id = stored.id if stored is not None else db.add_new(path.name, sha256)

        try:
            invoice = extract_invoice(path, client, settings)
        except ExtractionError as e:
            log.error("Extraction failed for %s: %s", path.name, e)
            db.record_extraction_failed(invoice_id, str(e))
            results.append(Result(invoice_id, path.name, sha256, Status.NEW, error=str(e)))
            continue
        db.save_extraction(invoice_id, invoice)

        # History checks (duplicates, vendor, amount, bank) use every earlier invoice.
        status, flags = run_checks(invoice, db.history(exclude_id=invoice_id), today)
        db.record_checks(invoice_id, status, flags)
        log.info("%s: %s %s", path.name, status.value, [f.code for f in flags] or "")
        results.append(Result(invoice_id, path.name, sha256, status, invoice, flags))
    return results


def cmd_run(args: argparse.Namespace) -> int:
    if not args.dry_run:
        print(
            "Posting to accounting is not built yet. Re-run with --dry-run.",
            file=sys.stderr,
        )
        return 2

    settings = Settings.from_env()
    import anthropic  # imported here so --help works without credentials

    client = anthropic.Anthropic()
    with Database(args.db) as db:
        results = process_folder(args.input, client, settings, db)
    write_csv(results, args.output)

    ready = sum(r.status == Status.READY and r.note is None for r in results)
    flagged = sum(r.status == Status.FLAGGED and r.note is None for r in results)
    failed = sum(r.error is not None for r in results)
    already = sum(r.note is not None for r in results)
    print(
        f"Processed {len(results)} file(s): {ready} ready, {flagged} flagged, {failed} failed, "
        f"{already} already processed. Results: {args.output}"
    )
    return 1 if failed else 0


def cmd_list(args: argparse.Namespace) -> int:
    status = Status(args.status) if args.status else None
    with Database(args.db) as db:
        rows = db.list_invoices(status)
    if not rows:
        print("No invoices.")
        return 0
    print(f"{'ID':>4}  {'STATUS':<9} {'VENDOR':<28} {'INVOICE #':<14} {'TOTAL':>14}  FLAGS")
    for s in rows:
        inv = s.invoice
        vendor = (inv.vendor_name or "?") if inv else s.source_file
        number = (inv.invoice_number or "?") if inv else ""
        total = f"{_fmt(inv.total)} {_fmt(inv.currency)}".strip() if inv else ""
        flags = ", ".join(f.code for f in s.flags) or (f"error: {s.error}" if s.error else "")
        print(
            f"{s.id:>4}  {s.status.value:<9} {vendor[:28]:<28} {number[:14]:<14} "
            f"{total:>14}  {flags}"
        )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    import getpass
    import webbrowser

    from invoice_agent.review import create_app

    reviewer = (args.reviewer or getpass.getuser()).strip()
    app = create_app(args.db, args.docs, reviewer)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Review screen for {reviewer}: {url}  (only reachable from this PC; Ctrl+C to stop)")
    if not args.no_browser:
        webbrowser.open(url)
    app.run(host="127.0.0.1", port=args.port, debug=False)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="invoice_agent")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite database file")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="Extract and check every invoice in a folder")
    run.add_argument("--input", type=Path, required=True, help="Folder of PDFs/images")
    run.add_argument(
        "--output", type=Path, default=Path("data/output/results.csv"), help="CSV to write"
    )
    run.add_argument("--dry-run", action="store_true", help="Extract and check; never post")
    run.set_defaults(func=cmd_run)

    lst = sub.add_parser("list", help="Show invoices stored in the database")
    lst.add_argument("--status", choices=[s.value for s in Status])
    lst.set_defaults(func=cmd_list)

    rev = sub.add_parser("review", help="Open the review screen to approve or reject invoices")
    rev.add_argument(
        "--docs", type=Path, default=Path("data/inbox"), help="Folder with the original files"
    )
    rev.add_argument("--port", type=int, default=8765)
    rev.add_argument("--reviewer", help="Your name for the audit log (default: your login)")
    rev.add_argument("--no-browser", action="store_true", help="Don't open a browser")
    rev.set_defaults(func=cmd_review)

    from invoice_agent import gmail_commands, qbo_commands

    gmail_commands.add_commands(sub)
    qbo_commands.add_commands(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    return args.func(args)
