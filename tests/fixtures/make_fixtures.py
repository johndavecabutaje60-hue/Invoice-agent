"""Regenerate the FAKE sample invoices in tests/fixtures/invoices/.

All vendors, addresses and amounts are made up. Run from the project root:

    python tests/fixtures/make_fixtures.py

If you change an invoice here, update its tests/fixtures/expected/ and
tests/fixtures/recorded/ JSON to match.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fpdf import FPDF
from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).parent / "invoices"
FIXED_DATE = datetime(2026, 1, 1, tzinfo=UTC)


def pdf_invoice(path: Path, header: list[str], lines: list[tuple], totals: list[tuple]) -> None:
    pdf = FPDF(format="A4")
    pdf.set_creation_date(FIXED_DATE)  # keep the bytes, and so the SHA-256, stable
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, header[0], new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=10)
    for text in header[1:]:
        pdf.cell(0, 6, text, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)
    pdf.set_font("Helvetica", "B", 10)
    for text, w in (("Description", 90), ("Qty", 20), ("Unit price", 35), ("Amount", 35)):
        pdf.cell(w, 8, text, border=1)
    pdf.ln()
    pdf.set_font("Helvetica", size=10)
    for desc, qty, unit, amount in lines:
        pdf.cell(90, 8, desc, border=1)
        pdf.cell(20, 8, qty, border=1, align="R")
        pdf.cell(35, 8, unit, border=1, align="R")
        pdf.cell(35, 8, amount, border=1, align="R")
        pdf.ln()
    pdf.ln(4)
    for label, value in totals:
        pdf.cell(145, 7, label, align="R")
        pdf.cell(35, 7, value, align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(path))


def png_invoice(path: Path, rows: list[str]) -> None:
    img = Image.new("RGB", (900, 40 + 34 * len(rows)), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 22)
    except OSError:
        font = ImageFont.load_default(size=22)
    for i, text in enumerate(rows):
        draw.text((30, 20 + 34 * i), text, fill="black", font=font)
    img.save(path, optimize=False)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)

    # 1. Correct invoice, USD, ISO dates.
    pdf_invoice(
        OUT / "brightpine_supply_inv-1042.pdf",
        [
            "Brightpine Supply Co.",
            "12 Fictional Way, Springfield Test District",
            "Invoice number: INV-1042",
            "Invoice date: 2026-11-02",
            "Due date: 2026-12-02",
            "Currency: USD",
        ],
        [
            ("Recycled copy paper (ream)", "10", "8.50", "85.00"),
            ("Ballpoint pens (box)", "4", "6.25", "25.00"),
            ("Desk organizer", "2", "19.99", "39.98"),
        ],
        [("Subtotal", "149.98"), ("Sales tax (8%)", "12.00"), ("Total due (USD)", "161.98")],
    )

    # 2. Correct invoice, EUR, written dates, discount and shipping. An image, not a PDF.
    png_invoice(
        OUT / "harbor_lane_studio_hl-2207.png",
        [
            "HARBOR LANE STUDIO",
            "Invoice HL-2207",
            "Date: 14 March 2026      Due: 13 April 2026",
            "All amounts in EUR",
            "",
            "Description                      Qty    Unit      Amount",
            "Logo design                        1    450.00    450.00",
            "Business card layout               2     75.00    150.00",
            "",
            "Subtotal                                          600.00",
            "Discount                                          -60.00",
            "VAT 20%                                           108.00",
            "Shipping                                           15.00",
            "TOTAL EUR                                         663.00",
        ],
    )

    # 3. Totals DON'T add up: lines + VAT = 261.60, but the printed total is 271.60.
    pdf_invoice(
        OUT / "copperleaf_catering_cc-0388.pdf",
        [
            "Copperleaf Catering Ltd",
            "Unit 7, Imaginary Lane, Testshire",
            "Invoice no. CC-0388",
            "Date: November 20, 2026",
            "Payment due: December 20, 2026",
        ],
        [
            ("Sandwich platter", "3", "£42.00", "£126.00"),
            ("Fruit bowl", "2", "£18.50", "£37.00"),
            ("Coffee service", "1", "£55.00", "£55.00"),
        ],
        [("Subtotal", "£218.00"), ("VAT (20%)", "£43.60"), ("Total", "£271.60")],
    )
    # 4. Correct invoice with (made-up) bank details, for the bank-change check.
    pdf_invoice(
        OUT / "tidewell_plumbing_tps-5531.pdf",
        [
            "Tidewell Plumbing Services",
            "88 Placeholder Road, Sampletown",
            "Invoice number: TPS-5531",
            "Invoice date: 2026-12-01",
            "Due date: 2027-01-15",
            "Currency: USD",
            "Pay by bank transfer - Account no: 0001 2345 6789   Routing no: 123456780",
        ],
        [
            ("Leak repair labour (hours)", "3", "95.00", "285.00"),
            ("Replacement valve", "1", "48.50", "48.50"),
        ],
        [("Subtotal", "333.50"), ("Sales tax (8%)", "26.68"), ("Total due (USD)", "360.18")],
    )
    print(f"Wrote fixtures to {OUT}")


if __name__ == "__main__":
    main()
