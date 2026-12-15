"""PDF / Excel builders. Pure functions: data in, BytesIO out."""
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .services import PARTY_KIND_LABEL
from .util import inr, now_ist

INK = colors.HexColor("#1B2A41")
RULE = colors.HexColor("#C9CED6")
TINT = colors.HexColor("#EEF1F5")


def _particulars(r):
    k = r["kind"]
    if k == "fuel":
        return f"{r['fuel_code']} {r['qty']} {r.get('unit') or 'L'} @ {r['rate']}"
    if k == "lube":
        return f"{r.get('lube_name') or r.get('remarks') or 'Lube'} × {r['qty']}"
    if k == "payment":
        s = f"Received – {r['pay_mode']}"
        if r.get("reference"):
            s += f" ({r['reference']})"
        if r.get("receipt_no"):
            s += f" #{r['receipt_no']}"
        return s
    s = PARTY_KIND_LABEL.get(k, k)
    if r.get("remarks") and k not in ("fuel",):
        s += f" – {r['remarks']}"
    return s


def party_bill_pdf(p, stmt, start, end, st):
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=12 * mm, bottomMargin=14 * mm,
                            title=f"Statement – {p['name']}", author=st.get("station_name", ""))
    ss = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=ss["Title"], fontName="Helvetica-Bold", fontSize=17, textColor=INK,
                       alignment=0, spaceAfter=1 * mm)
    small = ParagraphStyle("s", parent=ss["Normal"], fontSize=8.5, textColor=colors.HexColor("#4A5568"),
                           leading=11)
    body = ParagraphStyle("b", parent=ss["Normal"], fontSize=10, leading=13)
    cell = ParagraphStyle("c", parent=ss["Normal"], fontSize=8.5, leading=10.5)
    story = [Paragraph(st.get("station_name") or "Statement", h)]
    sub = " | ".join(x for x in [st.get("station_address"), st.get("station_phone") and f"Ph {st.get('station_phone')}",
                                 st.get("station_gstin") and f"GSTIN {st.get('station_gstin')}"] if x)
    if sub:
        story.append(Paragraph(sub, small))
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(f"<b>Account statement:</b> {p['name']}"
                           + (f" &nbsp; Mobile {p['mobile']}" if p.get("mobile") else "")
                           + (f" &nbsp; GSTIN {p['gstin']}" if p.get("gstin") else ""), body))
    story.append(Paragraph(f"Period {start.strftime('%d %b %Y')} to {end.strftime('%d %b %Y')}", small))
    story.append(Spacer(1, 3 * mm))

    data = [["Date", "Particulars", "Vehicle", "Challan / Slip", "Debit (Rs)",
             "Credit (Rs)", "Balance (Rs)"]]
    data.append([start.strftime("%d-%m-%y"), "Opening balance", "", "", "", "", inr(stmt["opening"], symbol=False)])
    for r in stmt["rows"]:
        if r["voided"]:
            continue
        cs = " / ".join(x for x in [r.get("challan_no"), r.get("slip_no")] if x)
        data.append([r["business_date"].strftime("%d-%m-%y"), Paragraph(_particulars(r), cell),
                     r.get("vehicle_no") or "", cs,
                     inr(r["debit"], symbol=False) if r["debit"] else "",
                     inr(r["credit"], symbol=False) if r["credit"] else "",
                     inr(r["running"], symbol=False)])
    tot = stmt["totals"]
    data.append(["", "Total for period", "", "", inr(tot["debit"], symbol=False),
                 inr(tot["credit"], symbol=False), ""])
    data.append(["", "Closing balance (amount due)" if stmt["closing"] >= 0 else "Closing balance (advance)",
                 "", "", "", "", inr(stmt["closing"], symbol=False)])
    widths = [22 * mm, 92 * mm, 30 * mm, 38 * mm, 30 * mm, 30 * mm, 31 * mm]
    t = Table(data, colWidths=widths, repeatRows=1)
    style = [
        ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5),
        ("FONT", (0, 1), (-1, -1), "Helvetica", 8.5),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("BACKGROUND", (0, 0), (-1, 0), INK),
        ("ALIGN", (4, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 1), (-1, -3), 0.3, RULE),
        ("BACKGROUND", (0, -2), (-1, -1), TINT),
        ("FONT", (0, -2), (-1, -1), "Helvetica-Bold", 9),
        ("FONT", (0, 1), (-1, 1), "Helvetica-Oblique", 8.5),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    t.setStyle(TableStyle(style))
    story.append(t)
    story.append(Spacer(1, 5 * mm))
    story.append(Paragraph(f"Fuel supplied in period: {tot['fuel_qty']} L. "
                           "Please check and report any difference within 7 days.", small))

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#6B7280"))
        canvas.drawString(12 * mm, 7 * mm, f"Generated {now_ist().strftime('%d %b %Y %I:%M %p')}")
        canvas.drawRightString(landscape(A4)[0] - 12 * mm, 7 * mm, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    buf.seek(0)
    return buf


HEAD_FILL = PatternFill("solid", start_color="1B2A41")
HEAD_FONT = Font(bold=True, color="FFFFFF")
THIN = Side(style="thin", color="C9CED6")


def _excel_value(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    return v


def write_sheet(ws, headers, rows, money_cols=(), widths=None):
    ws.append(headers)
    for c in ws[ws.max_row]:
        c.fill, c.font = HEAD_FILL, HEAD_FONT
        c.alignment = Alignment(vertical="center")
    for r in rows:
        ws.append([_excel_value(v) for v in r])
    for col in money_cols:
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            for c in row:
                c.number_format = "#,##,##0.00"
    for i, h in enumerate(headers, 1):
        w = (widths or {}).get(i) or max(10, min(45, max((len(str(r[i - 1])) for r in rows), default=0) + 2,
                                               len(str(h)) + 2))
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"


def party_bill_xlsx(p, stmt, start, end, st):
    wb = Workbook()
    ws = wb.active
    ws.title = "Statement"
    ws.append([st.get("station_name", "")])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([f"Statement: {p['name']}  |  {start.strftime('%d %b %Y')} to {end.strftime('%d %b %Y')}"])
    ws.append([])
    rows = [[start, "Opening balance", "", "", "", None, None, stmt["opening"]]]
    for r in stmt["rows"]:
        if r["voided"]:
            continue
        rows.append([r["business_date"], _particulars(r), r.get("vehicle_no") or "", r.get("challan_no") or "",
                     r.get("slip_no") or "", r["debit"] or None, r["credit"] or None, r["running"]])
    rows.append([None, "Total", "", "", "", stmt["totals"]["debit"], stmt["totals"]["credit"], None])
    rows.append([None, "Closing balance", "", "", "", None, None, stmt["closing"]])
    start_row = ws.max_row + 1
    write_sheet(ws, ["Date", "Particulars", "Vehicle", "Challan", "Slip", "Debit", "Credit", "Balance"],
                rows, money_cols=(6, 7, 8), widths={1: 12, 2: 42})
    for row in ws.iter_rows(min_row=start_row + 1, min_col=1, max_col=1):
        for c in row:
            if isinstance(c.value, (date, datetime)):
                c.number_format = "dd-mm-yyyy"
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    ws.freeze_panes = ws.cell(row=start_row + 1, column=1)
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def workbook_bytes(sheets):
    """sheets: list of (title, headers, rows, money_cols)"""
    wb = Workbook()
    wb.remove(wb.active)
    for title, headers, rows, money_cols in sheets:
        ws = wb.create_sheet(title[:31])
        write_sheet(ws, headers, rows, money_cols)
        for row in ws.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value, (date, datetime)) and not isinstance(c.value, datetime):
                    c.number_format = "dd-mm-yyyy"
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


# ====================================================================== credit transport bill (v1 format)
import re as _re
import zipfile as _zip
from decimal import ROUND_HALF_UP as _RHU

GREEN = colors.HexColor("#16A34A")


def _safe(name):
    return _re.sub(r'[\\/:*?"<>|]', "", name or "Transporter").strip() or "Transporter"


def bill_filename(party_name, start, ext, end=None):
    """Day: 'SVT Logistics Bill 211026.pdf'   Month: 'SVT Logistics Bill Oct 2026.pdf'"""
    if end and end != start:
        if start.day == 1 and (end + __import__("datetime").timedelta(days=1)).day == 1 and start.month == end.month:
            return f"{_safe(party_name)} Bill {start.strftime('%b %Y')}.{ext}"
        return f"{_safe(party_name)} Bill {start.strftime('%d%m%y')}-{end.strftime('%d%m%y')}.{ext}"
    return f"{_safe(party_name)} Bill {start.strftime('%d%m%y')}.{ext}"


def bill_number(party, start, end):
    initials = "".join(w[0] for w in _re.findall(r"[A-Za-z0-9]+", party["name"]))[:4].upper() or "TR"
    return f"{initials}-{start.strftime('%d%m%y')}" + (f"-{end.strftime('%d%m%y')}" if end != start else "")


def bill_figures(party, rows):
    """Only the transport entries and their totals — no balance, discount or payments."""
    live = [r for r in rows if not r["voided"]]
    return {"rows": live,
            "litres": sum((Decimal(r["qty"]) for r in live if r["kind"] == "fuel"), Decimal(0)),
            "fuel_amount": sum((Decimal(r["fuel_amount"]) for r in live), Decimal(0)),
            "cash": sum((r["cash"] for r in live), Decimal(0)),
            "total": sum((Decimal(r["debit"]) for r in live), Decimal(0)),
            "days": len({r["business_date"] for r in live})}


def _letterhead(st, title, meta_lines, width):
    ss = getSampleStyleSheet()
    name = ParagraphStyle("n", parent=ss["Title"], fontName="Helvetica-Bold", fontSize=19, leading=22,
                          textColor=INK, alignment=0, spaceAfter=0)
    sub = ParagraphStyle("s", parent=ss["Normal"], fontSize=8.5, leading=12, textColor=colors.HexColor("#475467"))
    bt = ParagraphStyle("bt", parent=ss["Normal"], fontName="Helvetica-Bold", fontSize=12.5, leading=16,
                        textColor=colors.white, alignment=2)
    bm = ParagraphStyle("bm", parent=ss["Normal"], fontSize=8.5, leading=12, textColor=colors.white, alignment=2)
    left = [Paragraph((st.get("station_name") or "FUEL STATION").upper(), name)]
    if st.get("station_address"):
        left.append(Paragraph(st["station_address"], sub))
    bits = [x for x in [st.get("station_gstin") and f"GSTIN: {st['station_gstin']}",
                        st.get("station_phone") and f"Ph: {st['station_phone']}"] if x]
    if bits:
        left.append(Paragraph(" | ".join(bits), sub))
    right = [Paragraph(title, bt)] + [Paragraph(m, bm) for m in meta_lines]
    t = Table([[left, right]], colWidths=[width * 0.64, width * 0.36])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BACKGROUND", (1, 0), (1, 0), INK),
                           ("LEFTPADDING", (0, 0), (0, 0), 0), ("LEFTPADDING", (1, 0), (1, 0), 14),
                           ("RIGHTPADDING", (1, 0), (1, 0), 14), ("TOPPADDING", (0, 0), (-1, -1), 9),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 9)]))
    rule = Table([[""]], colWidths=[width], rowHeights=[3.5])
    rule.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), GREEN)]))
    return [t, Spacer(1, 3), rule, Spacer(1, 10)]


def _footer_fn(st, label, pagesize):
    def footer(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor("#E5E7EB"))
        canvas.line(20, 30, pagesize[0] - 20, 30)
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#667085"))
        canvas.drawString(20, 17, f"{st.get('station_name') or 'Fuel Station'} — {label} — computer generated "
                                  f"{now_ist().strftime('%d-%m-%Y %I:%M %p')}")
        canvas.drawRightString(pagesize[0] - 20, 17, f"Page {doc.page}")
        canvas.restoreState()
    return footer


BILL_HEAD = ["Date", "SL", "Vehicle No.", "Slip No.", "Challan No.", "HSD Qty (L)", "Rate", "HSD Amount",
             "Cash Taken", "Total"]


def _bill_cells(r):
    fuel = r["kind"] == "fuel"
    return [r["business_date"].strftime("%d-%m-%Y"), str(r["sl_no"] or ""), r["vehicle_no"] or "-",
            r["slip_no"] or "-", r["challan_no"] or "-",
            f"{Decimal(r['qty']):.2f}" if fuel else "-", f"{Decimal(r['rate']):.2f}" if fuel else "-",
            inr(r["fuel_amount"], symbol=False, decimals=0) if fuel else "-",
            inr(r["cash"], symbol=False, decimals=0) if r["cash"] else "-",
            inr(r["debit"], symbol=False, decimals=0)]


def transport_bill_pdf(party, rows, start, end, st):
    f = bill_figures(party, rows)
    monthly = start != end
    buf = BytesIO()
    ps = landscape(A4)
    width = ps[0] - 40
    doc = SimpleDocTemplate(buf, pagesize=ps, leftMargin=20, rightMargin=20, topMargin=20, bottomMargin=38,
                            title=f"Bill {party['name']}")
    ss = getSampleStyleSheet()
    lab = ParagraphStyle("l", parent=ss["Normal"], fontSize=10, leading=14, textColor=INK)
    period = (start.strftime("%B %Y") if (monthly and start.day == 1 and start.month == end.month)
              else start.strftime("%d-%m-%Y") + ("" if not monthly else " to " + end.strftime("%d-%m-%Y")))
    el = _letterhead(st, "CREDIT TRANSPORT BILL",
                     [f"Bill No: {bill_number(party, start, end)}", f"{'Month' if monthly else 'Date'}: {period}"], width)
    el.append(Paragraph(f"<b>Transporter:</b> {party['name']}"
                        + (f" &nbsp;&nbsp; <b>Mobile:</b> {party['mobile']}" if party.get("mobile") else ""), lab))
    el.append(Spacer(1, 8))
    data = [BILL_HEAD]
    style = []
    by_day = {}
    for r in f["rows"]:
        by_day.setdefault(r["business_date"], []).append(r)
    for d in sorted(by_day):
        for r in by_day[d]:
            data.append(_bill_cells(r))
        if monthly and len(by_day) > 1:   # day subtotal in a month bill
            dr = by_day[d]
            data.append([f"{d.strftime('%d-%m-%Y')} total", "", "", "", "",
                         f"{sum((Decimal(x['qty']) for x in dr if x['kind'] == 'fuel'), Decimal(0)):.2f}", "",
                         inr(sum((Decimal(x['fuel_amount']) for x in dr), Decimal(0)), symbol=False, decimals=0),
                         inr(sum((x['cash'] for x in dr), Decimal(0)), symbol=False, decimals=0),
                         inr(sum((Decimal(x['debit']) for x in dr), Decimal(0)), symbol=False, decimals=0)])
            i = len(data) - 1
            style += [("BACKGROUND", (0, i), (-1, i), colors.HexColor("#F1F5F9")),
                      ("FONTNAME", (0, i), (-1, i), "Helvetica-Bold"), ("SPAN", (0, i), (4, i))]
    if not f["rows"]:
        data.append(["No entries"] + [""] * 9)
    data.append(["TOTAL", "", "", "", "", f"{f['litres']:.2f}", "", inr(f["fuel_amount"], symbol=False, decimals=0),
                  inr(f["cash"], symbol=False, decimals=0), inr(f["total"], symbol=False, decimals=0)])
    ti = len(data) - 1
    style = [("BACKGROUND", (0, 0), (-1, 0), INK), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
             ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
             ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD2DB")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
             ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
             ("ALIGN", (1, 1), (1, -1), "CENTER"), ("ALIGN", (5, 1), (-1, -1), "RIGHT")] + style + [
             ("BACKGROUND", (0, ti), (-1, ti), colors.HexColor("#DCFCE7")), ("FONTNAME", (0, ti), (-1, ti), "Helvetica-Bold"),
             ("FONTSIZE", (0, ti), (-1, ti), 9.5), ("SPAN", (0, ti), (4, ti))]
    widths = [68, 30, 86, 66, 76, 72, 52, 86, 76, 92]
    t = Table(data, colWidths=[w * width / sum(widths) for w in widths], repeatRows=1)
    t.setStyle(TableStyle(style))
    el += [t, Spacer(1, 6),
           Paragraph(f"Entries: {len(f['rows'])}" + (f" &nbsp;·&nbsp; Days: {f['days']}" if monthly else ""),
                     ParagraphStyle("n", parent=ss["Normal"], fontSize=8.5, textColor=colors.HexColor("#475467"))),
           Spacer(1, 36)]
    sig = Table([["", ""], ["Prepared By", "Authorised Signatory"]], colWidths=[width / 2, width / 2])
    sig.setStyle(TableStyle([("LINEABOVE", (0, 1), (0, 1), 0.6, colors.HexColor("#94A3B8")),
                             ("LINEABOVE", (1, 1), (1, 1), 0.6, colors.HexColor("#94A3B8")),
                             ("FONTSIZE", (0, 1), (-1, 1), 8.5), ("TEXTCOLOR", (0, 1), (-1, 1), colors.HexColor("#667085")),
                             ("ALIGN", (1, 1), (1, 1), "RIGHT")]))
    el.append(sig)
    fn = _footer_fn(st, "Credit Transport Bill", ps)
    doc.build(el, onFirstPage=fn, onLaterPages=fn)
    buf.seek(0)
    return buf


def transport_bill_xlsx(party, rows, start, end, st):
    f = bill_figures(party, rows)
    monthly = start != end
    wb = Workbook()
    ws = wb.active
    ws.title = "Bill"
    period = start.strftime("%B %Y") if (monthly and start.day == 1) else (
        start.strftime("%d-%m-%Y") + (" to " + end.strftime("%d-%m-%Y") if monthly else ""))
    ws.append([st.get("station_name") or "Fuel Station"]); ws["A1"].font = Font(bold=True, size=14)
    ws.append([f"Credit Transport Bill {bill_number(party, start, end)}"]); ws["A2"].font = Font(bold=True)
    ws.append([f"Transporter: {party['name']}" + (f"   Mobile: {party['mobile']}" if party.get("mobile") else "")])
    ws.append([f"{'Month' if monthly else 'Date'}: {period}"])
    ws.append([])
    ws.append(BILL_HEAD)
    hr = ws.max_row
    for c in ws[hr]:
        c.fill, c.font = HEAD_FILL, HEAD_FONT
    sub_fill = PatternFill("solid", start_color="F1F5F9")
    by_day = {}
    for r in f["rows"]:
        by_day.setdefault(r["business_date"], []).append(r)
    for d in sorted(by_day):
        for r in by_day[d]:
            fuel = r["kind"] == "fuel"
            ws.append([r["business_date"], r["sl_no"], r["vehicle_no"], r["slip_no"], r["challan_no"],
                       float(r["qty"]) if fuel else None, float(r["rate"]) if fuel else None,
                       float(r["fuel_amount"]) if fuel else None, float(r["cash"]) if r["cash"] else None,
                       float(r["debit"])])
            ws.cell(row=ws.max_row, column=1).number_format = "dd-mm-yyyy"
        if monthly and len(by_day) > 1:
            dr = by_day[d]
            ws.append([f"{d.strftime('%d-%m-%Y')} total", None, None, None, None,
                       float(sum((Decimal(x["qty"]) for x in dr if x["kind"] == "fuel"), Decimal(0))), None,
                       float(sum((Decimal(x["fuel_amount"]) for x in dr), Decimal(0))),
                       float(sum((x["cash"] for x in dr), Decimal(0))),
                       float(sum((Decimal(x["debit"]) for x in dr), Decimal(0)))])
            for c in ws[ws.max_row]:
                c.font = Font(bold=True); c.fill = sub_fill
    ws.append(["TOTAL", None, None, None, None, float(f["litres"]), None, float(f["fuel_amount"]), float(f["cash"]),
               float(f["total"])])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", start_color="D9EAD3")
    for row in ws.iter_rows(min_row=hr + 1, min_col=6, max_col=7):
        for c in row:
            c.number_format = "#,##,##0.00"          # litres and rate keep decimals
    for row in ws.iter_rows(min_row=hr + 1, min_col=8, max_col=10):
        for c in row:
            c.number_format = "#,##,##0"             # rupee amounts: whole rupees
    for i, w in enumerate([13, 6, 14, 11, 13, 12, 9, 14, 13, 15], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=hr + 1, column=1)
    buf = BytesIO(); wb.save(buf); buf.seek(0)
    return buf


def transport_zip(pairs, st, start, end):
    """pairs: [(party, rows)]. For each transporter separately:
         <Transporter>/<Month YYYY> Month Bill (PDF + Excel)
         <Transporter>/Daily PDF/<one per day>   and   <Transporter>/Daily Excel/<one per day>"""
    buf = BytesIO()
    n = 0
    with _zip.ZipFile(buf, "w", _zip.ZIP_DEFLATED) as zf:
        for party, rows in pairs:
            live = [r for r in rows if not r["voided"]]
            if not live:
                continue
            folder = _safe(party["name"])
            for ext, maker in (("pdf", transport_bill_pdf), ("xlsx", transport_bill_xlsx)):
                zf.writestr(f"{folder}/{bill_filename(party['name'], start, ext, end)}",
                            maker(party, live, start, end, st).getvalue())
                n += 1
            if start == end:
                continue                      # a one-day ZIP needs no separate daily folder
            by_day = {}
            for r in live:
                by_day.setdefault(r["business_date"], []).append(r)
            for d, day_rows in sorted(by_day.items()):
                zf.writestr(f"{folder}/Daily PDF/{bill_filename(party['name'], d, 'pdf')}",
                            transport_bill_pdf(party, day_rows, d, d, st).getvalue())
                zf.writestr(f"{folder}/Daily Excel/{bill_filename(party['name'], d, 'xlsx')}",
                            transport_bill_xlsx(party, day_rows, d, d, st).getvalue())
                n += 2
    buf.seek(0)
    return buf, n


def daily_bills_zip(parties_rows, st):
    """Kept for compatibility: day files only."""
    if not parties_rows:
        return BytesIO(), 0
    dates = [r["business_date"] for _, rows in parties_rows for r in rows]
    return transport_zip(parties_rows, st, min(dates), max(dates)) if dates else (BytesIO(), 0)


# ====================================================================== generic report PDF
def report_pdf(st, title, subtitle, headers, rows, right_cols=(), totals=None, widths=None, landscape_mode=True,
               notes=None):
    buf = BytesIO()
    ps = landscape(A4) if landscape_mode else A4
    width = ps[0] - 40
    doc = SimpleDocTemplate(buf, pagesize=ps, leftMargin=20, rightMargin=20, topMargin=20, bottomMargin=38,
                            title=title)
    ss = getSampleStyleSheet()
    cell = ParagraphStyle("c", parent=ss["Normal"], fontSize=7.6, leading=9.4)
    el = _letterhead(st, title.upper(), [subtitle, f"Generated: {now_ist().strftime('%d-%m-%Y %H:%M')}"], width)

    def fmt(v):
        if v is None:
            return ""
        if isinstance(v, Decimal):
            return inr(v, symbol=False)
        if isinstance(v, (date,)) and not isinstance(v, datetime):
            return v.strftime("%d-%m-%Y")
        if isinstance(v, str) and len(v) > 28:
            return Paragraph(v, cell)
        return str(v)
    data = [headers] + [[fmt(v) for v in r] for r in rows]
    if not rows:
        data.append(["No data for this selection"] + [""] * (len(headers) - 1))
    if totals:
        data.append([fmt(v) for v in totals])
    if widths:
        sc = width / sum(widths)
        cw = [w * sc for w in widths]
    else:
        cw = [width / len(headers)] * len(headers)
    t = Table(data, colWidths=cw, repeatRows=1)
    style = [("BACKGROUND", (0, 0), (-1, 0), INK), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
             ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 7.6),
             ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
             ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
             ("ROWBACKGROUNDS", (0, 1), (-1, -1 if not totals else -2), [colors.white, colors.HexColor("#F8FAFC")])]
    for c in right_cols:
        style.append(("ALIGN", (c, 1), (c, -1), "RIGHT"))
    if totals:
        style += [("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#DCFCE7")), ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]
    t.setStyle(TableStyle(style))
    el.append(t)
    for n in notes or []:
        el += [Spacer(1, 6), Paragraph(n, ParagraphStyle("nt", parent=ss["Normal"], fontSize=8.5, leading=11))]
    fn = _footer_fn(st, title, ps)
    doc.build(el, onFirstPage=fn, onLaterPages=fn)
    buf.seek(0)
    return buf


# ------------------------------------------------------------------ transporters month by month (charts)
_Z = Decimal(0)
PALETTE = ["#1D4ED8", "#059669", "#D97706", "#DC2626", "#7C3AED", "#0891B2", "#DB2777", "#65A30D", "#94A3B8"]


def _num(v, dec=0):
    v = Decimal(v or 0)
    if not v:
        return "-"
    return f"{v:,.{dec}f}"


def transporter_months_pdf(st, d):
    from reportlab.graphics.charts.barcharts import HorizontalBarChart, VerticalBarChart
    from reportlab.graphics.charts.legends import Legend
    from reportlab.graphics.shapes import Drawing, String

    buf = BytesIO()
    ps = landscape(A4)
    width = ps[0] - 40
    doc = SimpleDocTemplate(buf, pagesize=ps, leftMargin=20, rightMargin=20, topMargin=20, bottomMargin=38,
                            title="Transporters month by month")
    ss = getSampleStyleSheet()
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=12, leading=15, textColor=INK, spaceBefore=6,
                        spaceAfter=4)
    note = ParagraphStyle("nt", parent=ss["Normal"], fontSize=8, leading=10, textColor=colors.HexColor("#475467"))
    months, labels, rows, g = d["months"], d["labels"], d["rows"], d["grand"]
    span = f"{labels[0]} to {labels[-1]}" if len(labels) > 1 else labels[0]
    el = _letterhead(st, "TRANSPORTERS — MONTHLY", [span, f"Generated: {now_ist().strftime('%d-%m-%Y %H:%M')}"],
                     width)

    # headline numbers
    kp = [["Diesel / fuel taken", "Fuel credit", "Cash advance", "Oil / lube credit", "Total credit", "Payments received"],
          [f"{_num(g['litres'], 2)} L", "Rs. "+inr(g["fuel"], symbol=False, decimals=0), "Rs. "+inr(g["cash"], symbol=False, decimals=0), "Rs. "+inr(g["lube"], symbol=False, decimals=0), "Rs. "+inr(g["credit"], symbol=False, decimals=0),
           "Rs. "+inr(g["paid"], symbol=False, decimals=0)]]
    kt = Table(kp, colWidths=[width / 6] * 6)
    kt.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, 0), 7.5), ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#667085")),
                            ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"), ("FONTSIZE", (0, 1), (-1, 1), 12),
                            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#D1D5DB")),
                            ("LINEBEFORE", (1, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
                            ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC"))]))
    el += [kt, Spacer(1, 8)]

    if not rows:
        el.append(Paragraph("No transporter credit or diesel in these months.", ss["Normal"]))
    else:
        # chart 1: litres per month, stacked by the biggest transporters
        top = rows[:8]
        rest = rows[8:]
        series = [[float(p["m"].get(m, {}).get("litres", 0) or 0) for m in months] for p in top]
        names = [p["name"][:22] for p in top]
        if rest:
            series.append([float(sum((p["m"].get(m, {}).get("litres", _Z) for p in rest), _Z)) for m in months])
            names.append(f"Others ({len(rest)})")
        dw = Drawing(width, 215)
        dw.add(String(0, 203, "Diesel taken per month (litres) — by transporter", fontName="Helvetica-Bold",
                      fontSize=10, fillColor=INK))
        bc = VerticalBarChart()
        bc.x, bc.y, bc.width, bc.height = 45, 22, width * 0.66, 170
        bc.data = series
        bc.categoryAxis.categoryNames = labels
        bc.categoryAxis.labels.fontName = "Helvetica"
        bc.categoryAxis.labels.fontSize = 7.5
        bc.categoryAxis.style = "stacked"
        bc.valueAxis.labels.fontName = "Helvetica"
        bc.valueAxis.labels.fontSize = 7
        bc.valueAxis.valueMin = 0
        bc.valueAxis.labelTextFormat = lambda v: f"{v:,.0f}"
        bc.barSpacing = 0
        bc.groupSpacing = 8
        for i in range(len(series)):
            bc.bars[i].fillColor = colors.HexColor(PALETTE[i % len(PALETTE)])
            bc.bars[i].strokeColor = None
        dw.add(bc)
        lg = Legend()
        lg.x, lg.y = width * 0.66 + 70, 190
        lg.fontName = "Helvetica"
        lg.fontSize = 7.5
        lg.boxAnchor = "nw"
        lg.columnMaximum = 10
        lg.dx = lg.dy = 7
        lg.colorNamePairs = [(colors.HexColor(PALETTE[i % len(PALETTE)]), names[i]) for i in range(len(names))]
        dw.add(lg)
        el += [dw, Spacer(1, 6)]

        # chart 2: total credit per transporter (fuel / cash / oil)
        tc = sorted(rows, key=lambda p: -p["credit"])[:12]
        h = 30 + 17 * len(tc)
        dw2 = Drawing(width, h + 22)
        dw2.add(String(0, h + 10, "Credit taken in the period (Rs.) — fuel, cash advance, oil / lube",
                       fontName="Helvetica-Bold", fontSize=10, fillColor=INK))
        hb = HorizontalBarChart()
        hb.x, hb.y, hb.width, hb.height = 150, 18, width * 0.62, h - 18
        hb.data = [[float(p[k]) for p in reversed(tc)] for k in ("fuel", "cash", "lube")]
        hb.categoryAxis.categoryNames = [p["name"][:26] for p in reversed(tc)]
        hb.categoryAxis.style = "stacked"
        hb.categoryAxis.labels.fontName = "Helvetica"
        hb.categoryAxis.labels.fontSize = 7.5
        hb.valueAxis.labels.fontName = "Helvetica"
        hb.valueAxis.labels.fontSize = 7
        hb.valueAxis.valueMin = 0
        hb.valueAxis.labelTextFormat = lambda v: f"{v:,.0f}"
        for i, c in enumerate(("#1D4ED8", "#D97706", "#059669")):
            hb.bars[i].fillColor = colors.HexColor(c)
            hb.bars[i].strokeColor = None
        dw2.add(hb)
        lg2 = Legend()
        lg2.x, lg2.y = width * 0.62 + 175, h
        lg2.fontName = "Helvetica"
        lg2.fontSize = 7.5
        lg2.boxAnchor = "nw"
        lg2.colorNamePairs = [(colors.HexColor("#1D4ED8"), "Fuel credit"), (colors.HexColor("#D97706"), "Cash advance"),
                              (colors.HexColor("#059669"), "Oil / lube")]
        dw2.add(lg2)
        el += [dw2]

        # tables
        def grid(title, key, dec, money_fmt):
            head = ["Transporter"] + labels + ["Total"]
            data = [head]
            for p in rows:
                vals = [p["m"].get(m, {}).get(key, _Z) for m in months]
                if not any(vals) and not p[key]:
                    continue
                data.append([Paragraph(p["name"], ParagraphStyle("c", parent=ss["Normal"], fontSize=7.4, leading=9))]
                            + [(inr(v, symbol=False, decimals=0) if money_fmt else _num(v, dec)) if v else "-" for v in vals]
                            + [inr(p[key], symbol=False, decimals=0) if money_fmt else _num(p[key], dec)])
            if len(data) == 1:
                return []
            data.append(["Total"] + [((inr(d["tot"][m][key], symbol=False, decimals=0) if money_fmt else _num(d["tot"][m][key], dec)) if d["tot"][m][key] else "-")
                                     for m in months]
                        + [inr(g[key], symbol=False, decimals=0) if money_fmt else _num(g[key], dec)])
            first = width * 0.2
            cw = [first] + [(width - first) / (len(months) + 1)] * (len(months) + 1)
            t = Table(data, colWidths=cw, repeatRows=1)
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), INK), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 7.4),
                ("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#F8FAFC")]),
                ("BACKGROUND", (-1, 1), (-1, -1), colors.HexColor("#EEF2FF")),
                ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#DCFCE7")),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("FONTNAME", (-1, 1), (-1, -1), "Helvetica-Bold"),
                ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
            return [Spacer(1, 8), Paragraph(title, h2), t]

        el += grid("Diesel / fuel taken (litres)", "litres", 2, False)
        el += grid("Fuel credit (Rs.) — slips + Daily Closing credit", "fuel", 0, True)
        el += grid("Cash advance (Rs.)", "cash", 0, True)
        el += grid("Oil / lube on credit (Rs.)", "lube", 0, True)
        el += grid("Total credit (Rs.) — fuel + cash + oil", "credit", 0, True)
        el += grid("Payments received (Rs.)", "paid", 0, True)
        el += [Spacer(1, 6), Paragraph(
            "Litres include slip entries and Daily Closing credit (Daily Closing credit not covered by slips is "
            "converted to litres at that day's HSD rate). Voided entries are left out.", note)]
    fn = _footer_fn(st, "Transporters monthly", ps)
    doc.build(el, onFirstPage=fn, onLaterPages=fn)
    buf.seek(0)
    return buf
