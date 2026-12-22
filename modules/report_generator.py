"""CSV / Excel / PDF export from rows of REAL database records.
Callers pass already-authorised rows (filtered by owner); this module only formats them."""
from __future__ import annotations

import csv
import io
from datetime import datetime

PROJECT_NAME = "Smart Cold Storage Monitoring & Food Spoilage Prediction"


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return v


def _safe_csv(v):
    """Neutralise spreadsheet formula injection for user-entered text."""
    v = _cell(v)
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") and not _is_number(v):
        return "'" + v
    return v


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def _meta(title, filters, generated):
    return [("Project", PROJECT_NAME), ("Report", title),
            ("Generated (UTC)", generated.strftime("%Y-%m-%d %H:%M:%S")),
            ("Filters", "; ".join(f"{k}={v}" for k, v in filters.items() if v) or "none")]


def to_csv(title: str, columns: list[str], rows: list[dict], filters: dict, generated: datetime) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    for k, v in _meta(title, filters, generated):
        w.writerow([f"# {k}", v])
    w.writerow(columns)
    for r in rows:
        w.writerow([_safe_csv(r.get(c)) for c in columns])
    return buf.getvalue().encode("utf-8-sig")


def to_xlsx(title: str, columns: list[str], rows: list[dict], filters: dict, generated: datetime) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Report"[:31]
    r = 1
    for k, v in _meta(title, filters, generated):
        ws.cell(row=r, column=1, value=k).font = Font(bold=True)
        ws.cell(row=r, column=2, value=str(v))
        r += 1
    r += 1
    for j, c in enumerate(columns, 1):
        cell = ws.cell(row=r, column=j, value=c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="0B5C6B")
    head = r
    for row in rows:
        r += 1
        for j, c in enumerate(columns, 1):
            v = _cell(row.get(c))
            cell = ws.cell(row=r, column=j, value=v if not isinstance(v, str) else v)
            if isinstance(v, str):
                cell.data_type = "s"           # never interpret user text as a formula
    for j, c in enumerate(columns, 1):
        width = max([len(str(c))] + [len(str(_cell(x.get(c)))) for x in rows[:200]]) + 2
        ws.column_dimensions[ws.cell(row=head, column=j).column_letter].width = min(width, 45)
    ws.freeze_panes = ws.cell(row=head + 1, column=1)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def to_pdf(title: str, columns: list[str], rows: list[dict], filters: dict, generated: datetime,
           summary: dict | None = None) -> bytes:
    from reportlab.graphics.charts.barcharts import VerticalBarChart
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm, title=title, author=PROJECT_NAME)
    st = getSampleStyleSheet()
    small = st["BodyText"].clone("small")
    small.fontSize, small.leading = 7.5, 9
    els = [Paragraph(escape(PROJECT_NAME), st["Title"]), Paragraph(escape(title), st["Heading2"])]
    for k, v in _meta(title, filters, generated)[2:]:
        els.append(Paragraph(f"<b>{escape(k)}:</b> {escape(str(v))}", st["BodyText"]))
    els.append(Paragraph(f"<b>Rows:</b> {len(rows)}", st["BodyText"]))
    els.append(Spacer(1, 6))
    if summary:
        numeric = {k: v for k, v in summary.items() if isinstance(v, (int, float)) and v >= 0}
        if numeric:
            d = Drawing(500, 150)
            ch = VerticalBarChart()
            ch.x, ch.y, ch.width, ch.height = 40, 25, 430, 110
            ch.data = [list(numeric.values())]
            ch.categoryAxis.categoryNames = [str(k)[:18] for k in numeric]
            ch.categoryAxis.labels.fontSize = 7
            ch.valueAxis.valueMin = 0
            ch.bars[0].fillColor = colors.HexColor("#0b8a8f")
            d.add(ch)
            els += [Paragraph("<b>Summary</b>", st["BodyText"]), d, Spacer(1, 6)]
    if not rows:
        els.append(Paragraph("No records match the selected filters.", st["BodyText"]))
    else:
        data = [[Paragraph(f"<b>{escape(c)}</b>", small) for c in columns]]
        for r in rows:
            data.append([Paragraph(escape(str(_cell(r.get(c)))), small) for c in columns])
        t = Table(data, repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d7eef0")),
                               ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#9fb8bb")),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4fafa")])]))
        els.append(t)

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.drawString(12 * mm, 6 * mm, f"{PROJECT_NAME} - generated {generated:%Y-%m-%d %H:%M} UTC - "
                                           "simulated/imported/manual values are labelled by source_type")
        canvas.drawRightString(285 * mm, 6 * mm, f"Page {d.page}")
        canvas.restoreState()
    doc.build(els, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()
