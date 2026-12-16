from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, Spacer, Table, TableStyle

from truckmaster.paper import money_txt, weight_txt
from truckmaster.reports import pdf_response

BLACK = colors.black
GRID = [
    ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#555555")),
    ("BOX", (0, 0), (-1, -1), 0.7, BLACK),
    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
    ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#eeeeee")),
    ("LINEABOVE", (0, -1), (-1, -1), 0.8, BLACK),
    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
    ("FONTSIZE", (0, 0), (-1, -1), 7),
    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ("LEFTPADDING", (0, 0), (-1, -1), 2),
    ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ("LEADING", (0, 0), (-1, -1), 8),
    ("TOPPADDING", (0, 0), (-1, -1), 1),
    ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
]


def _a(v, keep_zero=False):
    return money_txt(v, blank_zero=not keep_zero)


def _d(value):
    if not value:
        return ""
    return value.strftime("%d-%m-%Y")


def _title(text, size=14):
    return Paragraph(
        escape(text),
        ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=size, alignment=1, leading=size + 2),
    )


def _sub(text):
    return Paragraph(
        escape(text or ""),
        ParagraphStyle("s", fontName="Helvetica", fontSize=9, alignment=1, leading=12),
    )


def _sheet(data, widths, text_cols, portrait=False, size=7):
    available = (A4[0] if portrait else landscape(A4)[0]) - 16 * mm - 13
    style = ParagraphStyle("cell", fontName="Helvetica", fontSize=size, leading=size + 1)
    for row in data[1:-1]:
        for col in text_cols:
            if row[col]:
                row[col] = Paragraph(escape(str(row[col])), style)
    return Table(data, colWidths=[available * w / sum(widths) for w in widths], repeatRows=1)


def pnl_pdf(ctx, filename):
    codes = ctx.get("truck_codes") or ["-"]
    story = []
    for start in range(0, len(codes), 9):
        group = codes[start:start + 9]
        data = [["Particulars", *group, "Fleet total"]]
        for row in ctx["display_rows"]:
            amounts = row["values"][start:start + 9] or [None]
            data.append([row["label"], *[_a(v, row.get("is_net")) for v in amounts], _a(row["total"], True)])
        previous = ctx["prev_nets"][start:start + 9] or [None]
        data.append(["Net  /  " + ctx["prev_label"], *[_a(v, True) for v in previous], _a(ctx["prev_total"], True)])
        table = _sheet(data, [145] + [65] * len(group) + [83], [])
        table.setStyle(TableStyle(GRID + [
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("FONTSIZE", (0, 0), (-1, -1), 9 if len(group) > 5 else 10),
            ("LEADING", (0, 0), (-1, -1), 12),
            ("FONTNAME", (-1, 0), (-1, -1), "Helvetica-Bold"),
            ("LINEABOVE", (0, -2), (-1, -2), 1, BLACK),
            ("BACKGROUND", (0, -1), (-1, -1), colors.white),
            ("FONTNAME", (0, -2), (-1, -1), "Helvetica-Bold"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
            ("BACKGROUND", (0, -2), (-1, -2), colors.HexColor("#eeeeee")),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.extend([_title(ctx["company_name"]), _sub("Monthly Profit & Loss   |   " + ctx["start"].strftime("%B %Y") + "   |   INR"),
                      Spacer(1, 8), table, Spacer(1, 12)])
    return pdf_response(filename, story, landscape_mode=True, tight=True)


def vakara_pdf(ctx, filename):
    data = [[
        "Date", "Trip", "Weight", "Description", "Party Name", "Rate M.T.", "Freight",
        "Payment", "BILL NO", "Diesel", "Pump", "Dri.Adv", "Repair",
    ]]
    for r in ctx.get("rows") or []:
        data.append([
            _d(r["date"]),
            r["trip"],
            weight_txt(r["weight"], r.get("is_hold")),
            r.get("description") or "",
            r.get("party") or "",
            _a(r.get("rate")),
            _a(r.get("freight"), True),
            r.get("payment") or "",
            r.get("bill_no") or "",
            _a(r.get("diesel")),
            r.get("pump") or "",
            _a(r.get("advance")),
            _a(r.get("repair")),
        ])
    tot = ctx.get("tot") or {}
    data.append([
        "TOTAL", "", weight_txt(tot.get("weight"), True), "", "", "",
        _a(tot.get("freight"), True), "", "", _a(tot.get("diesel_ltr"), True), "",
        _a(tot.get("advance"), True), _a(tot.get("repair"), True),
    ])
    tbl = _sheet(data, [51, 119, 41, 84, 92, 44, 54, 48, 60, 40, 58, 46, 46], [1, 3, 4, 7, 8, 10])
    tbl.setStyle(TableStyle(GRID + [
        ("ALIGN", (2, 1), (2, -1), "RIGHT"),
        ("ALIGN", (5, 1), (6, -1), "RIGHT"),
        ("ALIGN", (9, 1), (9, -1), "RIGHT"),
        ("ALIGN", (11, 1), (12, -1), "RIGHT"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f2f2")),
    ]))
    def summary_table(title, entries, widths, total=None):
        label_style = ParagraphStyle("label", fontName="Helvetica", fontSize=7, leading=8)
        lines = [[title, "Amount"]]
        for label, amount in entries:
            lines.append([Paragraph(escape(label), label_style), _a(amount, True)])
        if total is not None:
            lines.append(["TOTAL", _a(total, True)])
        table = Table(lines, colWidths=widths, repeatRows=1)
        table.setStyle(TableStyle(GRID + [
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ]))
        return table

    left = summary_table("Freight by customer", ctx["party_totals"], [215, 78], ctx["freight_total"])
    middle = summary_table("Payment mode", ctx["payments"], [98, 72], ctx["freight_total"])
    right = summary_table("Profit & Loss", [(r["label"], r["amount"]) for r in ctx["box"]], [157, 78])
    bottom = Table([[left, middle, right]], colWidths=[315, 204, 263])
    bottom.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    summaries = [bottom] if left.wrap(293, 500)[1] < 450 else [left, Spacer(1, 8), middle, Spacer(1, 8), right]
    story = [
        _title(ctx.get("company_name") or ""),
        _sub(ctx.get("date_range") or ""),
        _sub(f"{ctx.get('truck_no') or ''}   VAKARA REPORT"),
        Spacer(1, 6),
        tbl,
        Spacer(1, 8),
        *summaries,
    ]
    return pdf_response(filename, story, landscape_mode=True, tight=True)


def voucher_month_pdf(ctx, filename):
    data = [[
        "Date", "Trip", "Weight", "Loading", "Unloading", "Labour", "Commi", "Toll Tax", "Other Exp", "Total", "Remark",
    ]]
    for r in ctx.get("rows") or []:
        data.append([
            _d(r["date"]),
            r["trip"],
            weight_txt(r.get("weight")),
            _a(r.get("loading")),
            _a(r.get("unloading")),
            _a(r.get("labour")),
            _a(r.get("commission")),
            _a(r.get("toll")),
            _a(r.get("other")),
            _a(r.get("total"), True),
            r.get("remark") or "",
        ])
    t = ctx.get("totals") or {}
    data.append([
        "TOTAL", "", weight_txt(t.get("weight"), True), _a(t.get("loading"), True), _a(t.get("unloading"), True),
        _a(t.get("labour"), True), _a(t.get("commission"), True), _a(t.get("toll"), True),
        _a(t.get("other"), True), _a(t.get("total"), True), "",
    ])
    data.append(["Expenses", "DAY", str(ctx.get("day_count") or ""), _a(ctx.get("day_exp")), "", "", "", "", "", _a(ctx.get("day_exp"), True), ""])
    data.append(["", "NIGHT", str(ctx.get("night_count") or ""), _a(ctx.get("night_exp")), "", "", "", "", "", _a(ctx.get("night_exp"), True), ""])
    formula = ctx.get("diesel_formula") or ""
    data.append([f"DIESEL BILL {formula}", "", "", _a(ctx.get("diesel_total")), "", "", "", "", "", _a(ctx.get("diesel_total"), True), ""])
    data.append(["Repair & Maintenance (With Labour)", "", "", "", "", "", "", "", "", "", ""])
    for m in ctx.get("repairs") or []:
        name = (m.description or m.get_maintenance_type_display() or "").upper()
        data.append([_d(m.entry_date), name, "", _a(m.labour_charges), "", "", "", "", "", _a(m.labour_charges), ""])
    data.append(["", "", "", "", "", "", "", "", "", _a(ctx.get("repair_labour_total"), True), ""])
    data.append(["Repair & Spare parts(Material)", "", "", "", "", "", "", "", "", "", ""])
    for m in ctx.get("parts_repairs") or []:
        name = (m.description or m.get_maintenance_type_display() or "").upper()
        data.append([_d(m.entry_date), name, "", _a(m.spare_parts_cost), "", "", "", "", "", _a(m.spare_parts_cost), ""])
    data.append(["", "", "", "", "", "", "", "", "", _a(ctx.get("parts_total"), True), ""])
    data.append(["Truck Expenses", "", "", "", "", "", "", "", "", "", ""])
    for e in ctx.get("truck_exp_rows") or []:
        data.append(["", e["name"], "", _a(e["amount"]), "", "", "", "", "", _a(e["amount"]), ""])
    data.append(["", "", "", "", "", "", "", "", "", _a(ctx.get("truck_exp_total"), True), ""])
    data.append(["FAST TAG STATEMENT (BANK)", "", "", "", "", "", "", "", "", _a(ctx.get("fastag_total"), True), ""])
    data.append(["NET TOTAL", "", "", "", "", "", "", "", "", _a(ctx.get("net"), True), ""])
    spans = []
    daily_total = len(ctx["rows"]) + 1
    for i, line in enumerate(data):
        if line[0].startswith("DIESEL BILL"):
            spans.append(("SPAN", (0, i), (2, i)))
        elif line[0].startswith(("Repair &", "Truck Expenses", "FAST TAG")):
            spans.append(("SPAN", (0, i), (8, i)))
            spans.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#eeeeee")))
        elif i > daily_total and not any(line[:9]):
            line[0] = "Subtotal"
            spans.append(("SPAN", (0, i), (8, i)))
    tbl = _sheet(data, [54, 106, 40, 40, 45, 36, 36, 36, 42, 49, 54], [0, 1, 10], portrait=True, size=7.5)
    last = len(data) - 1
    tbl.setStyle(TableStyle(GRID + spans + [
        ("LEADING", (0, 0), (-1, -1), 9.5),
        ("FONTSIZE", (0, 1), (-1, -1), 7.5),
        ("BACKGROUND", (0, daily_total), (-1, daily_total), colors.HexColor("#eeeeee")),
        ("FONTNAME", (0, daily_total), (-1, daily_total), "Helvetica-Bold"),
        ("LINEABOVE", (0, daily_total), (-1, daily_total), 0.9, BLACK),
        ("ALIGN", (2, 1), (9, -1), "RIGHT"),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f2f2")),
        ("FONTNAME", (0, last), (-1, last), "Helvetica-Bold"),
        ("SPAN", (0, last), (8, last)),
    ]))
    story = [
        _title(ctx.get("company_name") or ""),
        _sub(ctx.get("truck_no") or ""),
        _sub(f"{ctx.get('date_range') or ''}   VOUCHER REPORT"),
        Spacer(1, 6),
        tbl,
    ]
    summary = [["Code", "Expense summary", "Amount"]]
    summary.extend([[code, label, _a(amount, True)] for code, label, amount in ctx["voucher_summary"]])
    summary.append(["Total excluding FASTag", "", _a(ctx["subtotal"], True)])
    box = Table(summary, colWidths=[48, 120, 65], hAlign="LEFT")
    box.setStyle(TableStyle(GRID + [
        ("SPAN", (0, -1), (1, -1)),
        ("ALIGN", (2, 1), (2, -1), "RIGHT"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
    ]))
    reconciliation = Table([
        ["Monthly expenses", "Amount"],
        ["Subtotal excluding FASTag", _a(ctx["subtotal"], True)],
        ["FASTag", _a(ctx["fastag_total"], True)],
        ["NET TOTAL", _a(ctx["net"], True)],
    ], colWidths=[134, 70])
    reconciliation.setStyle(TableStyle(GRID + [
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
    ]))
    footer = Table([[box, reconciliation]], colWidths=[300, 235])
    footer.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.extend([Spacer(1, 8), footer])
    return pdf_response(filename, story, landscape_mode=False, tight=True)


def invoice_statement_pdf(ctx, filename):
    name = ctx.get("company_name") or ""
    gst = ctx.get("company_gst") or ""
    pan = ctx.get("company_pan") or ""
    address = ctx.get("company_address") or ""
    party = ctx.get("party")
    obj = ctx.get("obj")
    bill_no = ctx.get("bill_no") or (obj.invoice_no if obj else "")
    date_txt = ""
    if obj:
        date_txt = obj.invoice_date.strftime("%d-%m-%Y")
    elif ctx.get("end"):
        date_txt = ctx["end"].strftime("%d-%m-%Y")
    party_name = ""
    party_gst = ""
    party_addr = ""
    if party:
        party_name = party.name
        party_gst = party.gstin or "-"
        party_addr = ", ".join(p for p in (party.address, party.city, party.state) if p)
    elif obj:
        party_name = obj.party.name if obj.party_id else ""
        party_gst = obj.gstin or "-"
        party_addr = obj.customer_address or ""

    avail = landscape(A4)[0] - 16 * mm - 13
    center_p = ParagraphStyle("ic", fontName="Helvetica", fontSize=8.5, alignment=1, leading=11)
    title_p = ParagraphStyle("it", fontName="Helvetica-Bold", fontSize=11, alignment=1, leading=14)
    left_p = ParagraphStyle("il", fontName="Helvetica", fontSize=8.5, alignment=0, leading=11)
    right_p = ParagraphStyle("ir", fontName="Helvetica", fontSize=8.5, alignment=2, leading=11)

    tax_line_parts = []
    if gst:
        tax_line_parts.append(f"GSTIN : {gst}")
    if pan:
        tax_line_parts.append(f"PAN No. : {pan}")
    tax_line = "  |  ".join(tax_line_parts)

    doc_title = "TAX INVOICE" if obj else "INVOICE STATEMENT"
    header_rows = [
        [Paragraph(f"<b><font size='12'>{escape(name)}</font></b>" + (f"<br/><font size='8'>{escape(address)}</font>" if address else ""), center_p)],
        [Paragraph(escape(tax_line), center_p)],
        [Paragraph(f"<b>{doc_title}</b>", title_p)],
    ]
    header_tbl = Table(header_rows, colWidths=[avail])
    header_tbl.setStyle(TableStyle([
        ("LINEABOVE", (0, 0), (-1, 0), 0.8, BLACK),
        ("LINEBELOW", (0, 1), (-1, 1), 0.6, BLACK),
        ("LINEBELOW", (0, 2), (-1, 2), 0.8, BLACK),
        ("BOX", (0, 0), (-1, -1), 0.8, BLACK),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    to_lines = [Paragraph("<b>TO,</b>", left_p), Paragraph(f"<b>{escape(party_name)}</b>", left_p)]
    if party_addr:
        to_lines.append(Paragraph(escape(party_addr), left_p))
    to_lines.append(Paragraph(f"GST NO. : {escape(party_gst)}", left_p))

    bill_lines = [
        Paragraph(f"<b>Bill No. :</b> {escape(str(bill_no))}", right_p),
        Paragraph(f"<b>Bill Date :</b> {escape(date_txt)}", right_p),
        Paragraph("<b>SAC Code :</b> 996511", right_p),
    ]
    if obj and obj.from_location:
        bill_lines.append(Paragraph(f"<b>From :</b> {escape(obj.from_location)}", right_p))

    meta_tbl = Table([[to_lines, bill_lines]], colWidths=[avail * 0.68, avail * 0.32])
    meta_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, BLACK),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))

    if not obj:
        header_tbl = Table([[
            Paragraph(f"<b><font size='12'>{escape(name)}</font></b><br/>{escape(address or '')}<br/>{escape(tax_line)}", left_p),
            Paragraph("<b><font size='11'>STATEMENT</font></b><br/>" + escape(ctx["date_range"]) + "<br/>SAC Code 996511", center_p),
            Paragraph("<b>Bill to: " + escape(party_name or "All customers") + "</b><br/>" +
                      escape(party_addr) + ("<br/>GSTIN: " + escape(party_gst) if party else ""), right_p),
        ]], colWidths=[avail * .36, avail * .28, avail * .36])
        header_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
        meta_tbl = Paragraph("Bill No. " + escape(bill_no) if bill_no else "", left_p)

    ref_col = "Challan No." if obj else "Invoice No."
    data = [[
        "Sr. No.", "Date", ref_col, "Lorry No.", "From", "Destination", "Taluka", "Dist.",
        "Weight", "Rent" if obj else "Rate", "Labour", "Total", "Advance", "Balance",
    ]]
    for line in ctx.get("lines") or []:
        ref_val = (line.get("challan_no") or line.get("invoice_no") or "") if obj else (line.get("invoice_no") or "")
        data.append([
            str(line["no"]),
            _d(line["date"]),
            ref_val,
            line.get("lorry") or "",
            line.get("from_location") or "",
            line.get("destination") or "",
            line.get("taluka") or "",
            line.get("district") or "",
            weight_txt(line.get("weight")),
            _a(line.get("rent")),
            _a(line.get("labour")),
            _a(line.get("total")),
            _a(line.get("advance")),
            _a(line.get("balance")),
        ])
    tot = ctx.get("totals") or {}
    data.append([
        "TOTAL", "", "", "", "", "", "", "",
        weight_txt(tot.get("weight"), True), _a(tot.get("rent"), True) if obj else "", _a(tot.get("labour"), True),
        _a(tot.get("total"), True), _a(tot.get("advance"), True), _a(tot.get("balance"), True),
    ])
    widths = [31, 48, 62, 64, 70, 77, 66, 61, 45, 48, 44, 53, 49, 53]
    if not obj:
        widths.insert(-1, 54)
        data[0].insert(-1, "Received")
        for row, line in zip(data[1:-1], ctx["lines"]):
            row.insert(-1, _a(line["received"]))
        data[-1].insert(-1, _a(tot["received"], True))
    tbl = _sheet(data, widths, [2, 3, 4, 5, 6, 7], size=8)
    tbl.setStyle(TableStyle(GRID + [
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),
        ("ALIGN", (0, 1), (3, -2), "CENTER"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("LEADING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 1), (-1, -2), 3),
        ("BOTTOMPADDING", (0, 1), (-1, -2), 3),
        ("ALIGN", (8, 1), (-1, -1), "RIGHT"),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f5f5f5")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f5f5f5")),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("SPAN", (0, -1), (7, -1)),
        ("LINEABOVE", (0, 0), (-1, 0), 0.9, BLACK),
        ("LINEBELOW", (0, 0), (-1, 0), 0.9, BLACK),
        ("LINEABOVE", (0, -1), (-1, -1), 0.9, BLACK),
        ("TOPPADDING", (0, 0), (-1, 0), 4),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 4),
        ("TOPPADDING", (0, -1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, -1), (-1, -1), 4),
    ]))

    sig_p = ParagraphStyle("sg", fontName="Helvetica", fontSize=8.5, alignment=1, leading=11)
    footer_tbl = Table(
        [
            [Paragraph("__________________", sig_p), Paragraph("__________________", sig_p), Paragraph("__________________", sig_p)],
            [Paragraph("<b>Verified By</b>", sig_p), Paragraph("<b>Recommended By</b>", sig_p), Paragraph(f"<b>For, {escape(name)}</b><br/><font size='7'>Authorised Signatory</font>", sig_p)],
        ],
        colWidths=[avail / 3.0] * 3,
    )
    footer_tbl.setStyle(TableStyle([
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, 0), 16),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
    ]))

    story = [
        header_tbl,
        meta_tbl,
        Spacer(1, 4),
        Paragraph("<b>PARTICULARS</b>", ParagraphStyle("pt", fontName="Helvetica-Bold", fontSize=9.5, alignment=1, leading=12)),
        Spacer(1, 4),
        tbl,
    ]
    if not obj:
        footer_tbl = Paragraph("For <b>" + escape(name) + "</b><br/><br/><br/>Authorised Signatory", right_p)
    if obj and obj.remarks:
        story.extend([Spacer(1, 6), Paragraph(f"<b>Remarks :</b> {escape(obj.remarks)}", left_p)])
    story.extend([Spacer(1, 10), footer_tbl])
    return pdf_response(filename, story, landscape_mode=True, tight=True)
