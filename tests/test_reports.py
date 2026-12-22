import io
from datetime import datetime

from modules.report_generator import to_csv, to_pdf, to_xlsx

COLS = ["batch_code", "food", "source_type", "quantity"]
ROWS = [{"batch_code": "B1", "food": "Milk", "source_type": "manual", "quantity": 12.5},
        {"batch_code": "B2", "food": "=HYPERLINK(\"http://x\")", "source_type": "simulated", "quantity": 3}]
NOW = datetime(2026, 1, 1, 8, 30)
FILT = {"room": "CR-01", "from": "2026-01-01"}


def test_csv_contains_rows_filters_and_neutralises_formulas():
    text = to_csv("Inventory", COLS, ROWS, FILT, NOW).decode("utf-8-sig")
    assert "room=CR-01" in text and "B1,Milk,manual,12.5" in text
    assert "'=HYPERLINK" in text


def test_xlsx_roundtrip():
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(to_xlsx("Inventory", COLS, ROWS, FILT, NOW)))
    ws = wb.active
    vals = [[c.value for c in r] for r in ws.iter_rows()]
    assert ["batch_code", "food", "source_type", "quantity"] in vals
    assert any(r[:2] == ["B1", "Milk"] for r in vals)
    assert any(r[0] == "Filters" and "CR-01" in r[1] for r in vals)
    formula_cell = [c for row in ws.iter_rows() for c in row if isinstance(c.value, str) and c.value.startswith("=HYPERLINK")]
    assert all(c.data_type == "s" for c in formula_cell)


def test_pdf_is_valid_and_handles_empty():
    pdf = to_pdf("Inventory", COLS, ROWS, FILT, NOW, summary={"manual": 1, "simulated": 1})
    assert pdf.startswith(b"%PDF") and len(pdf) > 1500
    assert to_pdf("Empty", COLS, [], {}, NOW).startswith(b"%PDF")
