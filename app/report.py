"""Excel output: 'TDS Working' (grouped: Tally | My Working | WinMan | To be Deducted | Difference) + 'Review Points'."""
from __future__ import annotations

import datetime as dt
import io
import re
from decimal import Decimal
from typing import Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.engine import Result

D0 = Decimal("0")
NUM = '#,##0.00;[Red]-#,##0.00;"-"'
PCT = '0.00%'                                # 1.00%, 2.00%, 10.00%, 0.10%, 0.04%
DATE = "DD-MM-YYYY"
GREY = Side(style="thin", color="D9D9D9")
CELL = Border(bottom=GREY)
WHITE = Font(bold=True, color="FFFFFF")

# (title, header colour, header tint, first col, last col, body tint)
GROUPS = [
    ("Entry", "404040", "F2F2F2", 1, 6, None),
    ("As per Tally", "2F5597", "DDEBF7", 7, 9, "F3F8FD"),
    ("As per My Working", "548235", "E2EFDA", 10, 11, "F4F9F0"),
    ("As per WinMan (enter)", "BF8F00", "FFF2CC", 12, 13, "FFF8E1"),
    ("To be Deducted", "7030A0", "EDE4F5", 14, 15, "F8F4FB"),
    ("Difference", "C00000", "FBE5E5", 16, 17, "FDF5F5"),
    ("", "404040", "F2F2F2", 18, 19, None),
]
LINE = Side(style="thin", color="E3E3E3")      # between columns / rows
SEP = Side(style="medium", color="404040")     # between groups
HEADERS = ["Date", "Particulars", "Voucher Type", "Vch No", "Section", "Rate",
           "Gross Total", "Taxable", "TDS",
           "Taxable", "TDS",
           "Taxable", "TDS",
           "Taxable", "TDS",
           "Tally vs To be Deducted", "WinMan vs To be Deducted",
           "Remarks", "Basis / audit trail"]
WIDTHS = [11, 42, 15, 8, 10, 9, 14, 14, 11, 14, 11, 14, 11, 14, 11, 13, 13, 38, 70]
NUM_COLS = (7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17)
BLOCK_STARTS = {g[3] for g in GROUPS[1:]}          # vertical separators between groups
BLOCK_ENDS = {g[4] for g in GROUPS}


def _border(c: int, top=None, bottom=LINE) -> Border:
    return Border(left=SEP if c in BLOCK_STARTS else LINE, right=SEP if c in BLOCK_ENDS else LINE,
                  top=top, bottom=bottom)


def _date(d: str):
    try:
        return dt.datetime.strptime(d, "%Y%m%d")
    except Exception:
        return None


def _f(x: Optional[Decimal]):
    return None if x is None else float(x)


def build_workbook(res: Result, winman=None, title: str = "") -> bytes:
    wb = Workbook()
    _working(wb.active, res, title)
    _review(wb.create_sheet("Review Points"), res)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _working(ws, res: Result, title: str):
    ws.title = "TDS Working"
    ws.sheet_view.showGridLines = False
    ws["A1"] = title or "TDS Working"
    ws["A1"].font = Font(bold=True, size=14)
    p0, p1 = _date(res.period[0]), _date(res.period[1])
    if p0 and p1:
        ws["A2"] = f"Period {p0:%d-%m-%Y} to {p1:%d-%m-%Y}   ·   WinMan columns are for you to fill in"
        ws["A2"].font = Font(italic=True, color="7F7F7F")

    # two-row header: group band (row 4) + column names (row 5)
    for name, dark, light, c0, c1, _ in GROUPS:
        if c1 > c0:
            ws.merge_cells(start_row=4, start_column=c0, end_row=4, end_column=c1)
        for c in range(c0, c1 + 1):
            top = ws.cell(4, c)
            top.fill = PatternFill("solid", fgColor=dark)
            top.font = WHITE
            top.alignment = Alignment(horizontal="center", vertical="center")
            top.border = _border(c, bottom=None)
            h = ws.cell(5, c, HEADERS[c - 1])
            h.fill = PatternFill("solid", fgColor=light)
            h.font = Font(bold=True, color=dark)
            h.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            h.border = _border(c, bottom=SEP)
        ws.cell(4, c0).value = name
    ws.row_dimensions[4].height = 20
    ws.row_dimensions[5].height = 32

    tint = {c: g[2] for g in GROUPS for c in range(g[3], g[4] + 1)}
    body = {c: g[5] for g in GROUPS for c in range(g[3], g[4] + 1)}
    rows = sorted(res.rows, key=lambda r: (r.date, r.party.upper(), r.kind != "bill"))
    first = 6
    for i, r in enumerate(rows):
        n = first + i
        live = r.applicable and r.kind != "covered"
        rate = r.rate if r.applicable else None
        work_tax = r.taxable if r.section and r.kind != "covered" else None
        vals = {
            1: _date(r.date), 2: r.party, 3: r.vtype, 4: int(r.vno) if r.vno.isdigit() else r.vno,
            5: r.section or "NA", 6: _f(rate),
            7: _f(r.gross), 8: _f(r.taxable) if r.tds_tally else None, 9: _f(r.tds_tally) or None,
            10: _f(work_tax), 11: _f(r.tds_due) if r.applicable else None,
            12: _f(r.portal) if r.portal is not None else None, 13: None,     # WinMan: entered by the user
            # To be Deducted: the amount TDS is due on (194Q: only the part above 50 lakh) and the TDS on it
            14: _f(r.due_base) if live and rate else 0, 15: _f(r.tds_due) if live else 0,
            16: f"=I{n}-O{n}", 17: f'=IF(M{n}="","",M{n}-O{n})',
            18: r.remark, 19: "; ".join(r.basis),
        }
        for c in range(1, 20):
            cell = ws.cell(n, c, vals.get(c))
            cell.border = _border(c)
            if c in NUM_COLS:
                cell.number_format = NUM
            if body[c]:
                cell.fill = PatternFill("solid", fgColor=body[c])
        ws.cell(n, 1).number_format = DATE
        ws.cell(n, 6).number_format = PCT
        ws.cell(n, 4).alignment = Alignment(horizontal="center")
        ws.cell(n, 5).alignment = Alignment(horizontal="center")
        ws.cell(n, 19).font = Font(color="808080", size=9)
        rem = ws.cell(n, 18)
        if (r.remark or "").startswith(("Short", "TDS applicable", "Excess", "Lower rate")):
            rem.font = Font(color="C00000", bold=True)
        elif r.remark == "Tally = working":
            rem.font = Font(color="548235")
        else:
            rem.font = Font(color="595959")

    last = first + len(rows) - 1
    tot = last + 2
    ws.cell(tot, 2, "Total").font = Font(bold=True)
    for c in range(1, 20):
        ws.cell(tot, c).border = _border(c, top=SEP, bottom=SEP)
    for c in NUM_COLS:
        L = get_column_letter(c)
        cell = ws.cell(tot, c, f"=SUBTOTAL(9,{L}{first}:{L}{max(last, first)})")
        cell.number_format = NUM
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor=tint[c])
        cell.border = _border(c, top=SEP, bottom=SEP)

    ws.auto_filter.ref = f"A5:S{max(last, 5)}"
    for c, w in enumerate(WIDTHS, 1):
        ws.column_dimensions[get_column_letter(c)].width = w


# category -> (order, short label, what to do)
REVIEW = {
    "TDS reversal in Tally": (1, "TDS reversed", "Confirm why TDS was reversed"),
    "TDS base not supported by bills": (2, "TDS without bill", "Get bills for the TDS base"),
    "Possible duplicate bill": (3, "Duplicate bill?", "Check if booked twice"),
    "Lower rate – s.197 certificate": (3, "Lower rate (s.197?)", "Get the certificate; enter in overrides.json"),
    "Wrong GST divisor in TDS on payments": (3, "GST divisor", "Base recomputed with the GST on the bills"),
    "Other payee in narration": (4, "Other payee?", "Separate deductee? Split if so"),
    "Year-end provision": (4, "Provision", "Get party-wise break-up; TDS on provisions"),
    "Payment without bill": (5, "Paid, no bill", "Get bill; check nature & TDS"),
    "Expense paid directly from bank": (6, "No payee ledger", "Check TDS payee-wise"),
    "TDS liability written back": (2, "TDS payable written back", "Was this TDS paid to Govt? Get the challan; if unpaid it is still payable with interest"),
    "PAN not in Tally": (7, "PAN missing", "Get PAN (else 20%)"),
    "Section differs from nature": (2, "Section vs nature", "Confirm section & rate with the bill"),
    "TDS without section": (2, "No section", "Set section in overrides.json"),
}


def _review(ws, res: Result):
    ws.sheet_view.showGridLines = False
    heads = ["#", "Point", "Party / Ledger", "Entries", "Amount", "What to do"]
    for c, h in enumerate(heads, 1):
        cell = ws.cell(1, c, h)
        cell.fill = PatternFill("solid", fgColor="404040")
        cell.font = WHITE
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 22

    groups: dict = {}
    for p in res.review:
        g = groups.setdefault((p.category, p.party), {"n": 0, "amt": D0})
        m = re.search(r"in (\d+) payment", p.detail or "")
        g["n"] += int(m.group(1)) if m else 1
        g["amt"] += p.amount
    order = sorted(groups, key=lambda k: (REVIEW.get(k[0], (9,))[0], k[0], -groups[k]["amt"]))
    prev = None
    n = 2
    for i, (cat, party) in enumerate(order, 1):
        _, label, todo = REVIEW.get(cat, (9, cat, ""))
        if prev is not None and cat != prev:
            n += 1                                     # blank line between kinds of point
        g = groups[(cat, party)]
        vals = [i, label, party, g["n"], _f(g["amt"]), todo]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(n, c, v)
            cell.border = CELL
        ws.cell(n, 1).alignment = Alignment(horizontal="center")
        ws.cell(n, 4).alignment = Alignment(horizontal="center")
        ws.cell(n, 2).font = Font(bold=True, color="C00000" if REVIEW.get(cat, (9,))[0] <= 3 else "404040")
        ws.cell(n, 5).number_format = NUM
        ws.cell(n, 6).font = Font(color="595959")
        prev = cat
        n += 1
    for c, w in enumerate([5, 18, 44, 9, 15, 34], 1):
        ws.column_dimensions[get_column_letter(c)].width = w
