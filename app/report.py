"""Excel output: 'TDS Working' (grouped: Tally | Tool's Working | WinMan | Difference) + 'Review Points'."""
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
    ("Entry", "404040", "F2F2F2", 1, 7, None),
    ("As per Tally", "2F5597", "DDEBF7", 8, 10, "F3F8FD"),
    ("As per Tool's Working", "548235", "E2EFDA", 11, 12, "F4F9F0"),
    ("As per WinMan (enter)", "BF8F00", "FFF2CC", 13, 14, "FFF8E1"),
    ("Difference", "C00000", "FBE5E5", 15, 16, "FDF5F5"),
    ("", "404040", "F2F2F2", 17, 18, None),
]
LINE = Side(style="thin", color="E3E3E3")      # between columns / rows
SEP = Side(style="medium", color="404040")     # between groups
HEADERS = ["Date", "Particulars", "Voucher Type", "Vch No", "Nature (enter)", "Section", "Rate",
           "Gross Total", "Taxable", "TDS",
           "Taxable", "TDS",
           "Taxable", "TDS",
           "Tally vs Tool's Working", "WinMan vs Tool's Working",
           "Remarks", "Basis / audit trail"]
WIDTHS = [11, 42, 15, 8, 22, 10, 9, 14, 14, 11, 14, 11, 14, 11, 13, 13, 38, 60]
NUM_COLS = (8, 9, 10, 11, 12, 13, 14, 15, 16)
NATURE = 5                                         # left empty for the user to fill in
USER_FILL = "FFF8E1"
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


# ---------------------------------------------------------------------------------------------- short basis
def _amt(s: str) -> str:
    """'514,927' -> '₹5.15 L', '30,000' -> '₹30k', '7,096' -> '₹7,096'."""
    try:
        v = float(s.replace(",", ""))
    except ValueError:
        return s
    if v >= 1e7:
        return f"₹{v / 1e7:.2f} Cr"
    if v >= 1e5:
        return f"₹{v / 1e5:.2f} L".replace(".00 L", " L")
    if v >= 1000 and v % 1000 == 0:
        return f"₹{v / 1000:.0f}k"
    return f"₹{v:,.0f}"


def _vchs(text: str) -> str:
    """'19-01-2026 Vch 191, 16-03-2026 Vch 215' -> 'Vch 191, 215'."""
    nos = re.findall(r"Vch (\S+?),?(?=\s|$)", text)
    return "Vch " + ", ".join(nos) if nos else text


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _over(total: str, lim: str, what: str) -> str:
    if _num(total) > _num(lim):
        return f"{what} {_amt(total)} is over the {_amt(lim)} limit, so TDS applies."
    return f"{what} {_amt(total)} is under the {_amt(lim)} limit – no TDS due."


def _194c(bill: str, total: str) -> str:
    if _num(bill) > 30000:
        return f"Bill {_amt(bill)} is over ₹30k, so TDS applies."
    if _num(total) > 100000:
        return f"Bills this year total {_amt(total)}, over ₹1 L, so TDS applies."
    return f"Bill and year total ({_amt(total)}) are under the ₹30k / ₹1 L limits – no TDS due."


_N = r"([\d,]+(?:\.\d+)?)"
# each rule: (pattern, fn(match, section) -> plain sentence, or None to leave the step out)
_SHORT = [
    (r"^TDS ledger '.*' in voucher$", lambda m, s: None),                   # TDS amount is in the TDS column
    (r"^TDS ledger '[^']*'$", lambda m, s: None),
    (r"^PAN [A-Z0-9]{10} \(from party GSTIN.*$", lambda m, s: "PAN taken from the party's GSTIN."),
    (r"^PAN [A-Z0-9]{10}$", lambda m, s: None),                              # PAN present: nothing to explain
    (r"^PAN not in Tally$", lambda m, s: "No PAN in Tally."),
    (r"^PAN not in Tally . entity rate ([\d.]+)% as booked.*$",
     lambda m, s: f"No PAN in Tally; {m[1]}% used, as the client did."),
    (r"^PAN not in Tally . assumed individual.*$", lambda m, s: "No PAN in Tally; individual rate used."),
    (r"^PAN not in Tally . company/LLP.*$", lambda m, s: "No PAN in Tally; company rate used (name says Ltd/LLP)."),
    (r"^PAN not in Tally . s\.206AA rate ([\d.]+%?).*$", lambda m, s: f"No PAN, so {m[1]} under s.206AA."),
    (r"^nature of '([^']*)'.*$", lambda m, s: f"{m[1]}, so {s}." if s else f"Expense: {m[1]}."),
    (r"^section from party's TDS entries.*$", lambda m, s: f"{s}, as the client deducts for this party."),
    (r"^section from overrides$", lambda m, s: "Section set in overrides."),
    (r"^partner remuneration/interest.*$", lambda m, s: f"Paid to a partner, so {s or '194T'}."),
    (r"^section (\S+) inferred: .*= ([\d.]+)%.*$",
     lambda m, s: f"{m[1]} assumed from the {float(m[2]):g}% the client deducted – confirm the nature."),
    (r"^194C: bill " + _N + r" / FY total " + _N + r" vs .*$", lambda m, s: _194c(m[1], m[2])),
    (r"^194I: single year-end rent credit " + _N + r" .*= " + _N + r" per month.*$",
     lambda m, s: f"One year-end rent entry of {_amt(m[1])} = {_amt(m[2])} a month – confirm the rent period."),
    (r"^194I: month total " + _N + r" vs " + _N + r"$", lambda m, s: _over(m[1], m[2], "Rent for the month")),
    (r"^194Q: seller FY total " + _N + r"; liable part of this bill above 50 lakh " + _N + r".*$",
     lambda m, s: f"194Q is only on purchases above ₹50 L a year; due on {_amt(m[2])} of this bill. "
                  "Confirm turnover is over ₹10 Cr."),
    (r"^\d{3}[A-Z]{0,2}: FY total " + _N + r" vs " + _N + r"$", lambda m, s: _over(m[1], m[2], "Year total")),
    (r"^\S+: no threshold$", lambda m, s: None),
    (r"^deducted although below threshold$", lambda m, s: None),            # merged into the limit sentence
    (r"^TDS journal (\S+) dt (\S+) linked.*$", lambda m, s: f"TDS booked separately in Jv {m[1]}."),
    (r"^linked to bill\(s\) (.*)$", lambda m, s: f"TDS entry only – its TDS is counted on bill {_vchs(m[1])}."),
    (r"^covered by later bill dt (\S+) Vch (\S+)$",
     lambda m, s: f"Already covered by the TDS on bill Vch {m[2]} ({m[1]})."),
    (r"^covers bill\(s\) (.*)$", lambda m, s: f"This TDS also covers bill(s) of {m[1]}."),
    (r"^inside base .* of TDS journal (\S+)$", lambda m, s: f"Already included in the TDS of Jv {m[1]}."),
    (r"^client computed TDS on payments.*$", lambda m, s: "Client worked out TDS on payments, not on this bill."),
    (r"^base = payments .*\(no bill.*$", lambda m, s: "No bill found; base = payments + TDS."),
    (r"^base IMPLIED from TDS booked.*$", lambda m, s: "No matching bill; base worked back from the TDS – check."),
    (r"^corrected: GST on bills is ([\d.]+)%.*$",
     lambda m, s: f"Base = payments ÷ {1 + float(m[1]) / 100:g} (bills carry {float(m[1]):g}% GST)."),
    (r"^client: payments .*÷ ([\d.]+)%.*$",
     lambda m, s: f"Base = payments ÷ {float(m[1]) / 100:g}, as the client calculated."),
    (r"^base = (.*?) only.*$", lambda m, s: f"Only {m[1]} is taxed under this section."),
    (r"^TDS ledger '[^']*' is at ([\d.]+)%, below the normal ([\d.]+)%.*$",
     lambda m, s: f"Deducted at {m[1]}% instead of {m[2]}% – get the s.197 certificate."),
    (r"^party credited, TDS ledger debited; narration: ?(.*)$",
     lambda m, s: (f"TDS reversed (\"{m[1].strip()[:40]}\") – confirm why." if m[1].strip()
                   else "TDS reduced with no reason given – ask the client.")),
    (r"^s\.197 certificate (\S+) @ (\S+).*$", lambda m, s: f"s.197 certificate {m[1]} applied at {m[2]}."),
    (r"^s\.197 certificate (\S+) not applied . (.*?);.*$",
     lambda m, s: f"s.197 certificate {m[1]} not used ({m[2]})."),
    (r"^grossed up.*$", lambda m, s: "Net payment grossed up – payer bears the TDS."),
    (r"^rate from overrides$", lambda m, s: "Rate set in overrides."),
    (r"^no statutory rule for (.*)$", lambda m, s: f"No TDS rule found for {m[1]}."),
]
_SHORT = [(re.compile(p), f) for p, f in _SHORT]


def short_basis(parts, section: str = "") -> str:
    """The engine's audit trail as a few plain sentences: why this section, why TDS is or isn't due, why this
    rate. e.g. 'Labour Charges, so 194C. Bill ₹1.70 L is over ₹30k, so TDS applies. No PAN in Tally; 1% used,
    as the client did.'"""
    out = []
    for b in parts:
        for rx, fn in _SHORT:
            m = rx.match(b)
            if m:
                s = fn(m, section)
                break
        else:                                       # anything new: its first clause, kept short
            s = re.split(r" [–-] |; ", b)[0]
            s = (s if len(s) <= 70 else s[:67] + "…").rstrip(".") + "."
        if s and s not in out:
            out.append(s)
    if "deducted although below threshold" in parts:             # one sentence, not "no TDS due" + "deducted"
        out = [x.replace("– no TDS due.", "– no TDS due, but the client deducted anyway.") for x in out]
    jvs = [x[len("TDS booked separately in Jv "):-1] for x in out if x.startswith("TDS booked separately in Jv ")]
    if len(jvs) > 1:                                              # several TDS journals: one sentence
        at = next(i for i, x in enumerate(out) if x.startswith("TDS booked separately in Jv "))
        out = [x for x in out if not x.startswith("TDS booked separately in Jv ")]
        out.insert(at, f"TDS booked separately in Jv {', '.join(jvs)}.")
    return " ".join(out)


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
        ws["A2"] = f"Period {p0:%d-%m-%Y} to {p1:%d-%m-%Y}   ·   Nature and WinMan columns are for you to fill in"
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
            NATURE: None,                                                     # Nature: entered by the user
            6: r.section or "NA", 7: _f(rate),
            8: _f(r.gross), 9: _f(r.taxable) if r.tds_tally else None, 10: _f(r.tds_tally) or None,
            # Tool's working: the taxable amount and the TDS the tool says is due on it
            11: _f(work_tax), 12: _f(r.tds_due) if live else None,
            13: _f(r.portal) if r.portal is not None else None, 14: None,     # WinMan: entered by the user
            15: f"=J{n}-L{n}", 16: f'=IF(N{n}="","",N{n}-L{n})',
            17: r.remark, 18: short_basis(r.basis, r.section),
        }
        for c in range(1, 19):
            cell = ws.cell(n, c, vals.get(c))
            cell.border = _border(c)
            if c in NUM_COLS:
                cell.number_format = NUM
            if body[c]:
                cell.fill = PatternFill("solid", fgColor=body[c])
            elif c == NATURE:
                cell.fill = PatternFill("solid", fgColor=USER_FILL)
        ws.cell(n, 1).number_format = DATE
        ws.cell(n, 7).number_format = PCT
        ws.cell(n, 4).alignment = Alignment(horizontal="center")
        ws.cell(n, 6).alignment = Alignment(horizontal="center")
        ws.cell(n, 18).font = Font(color="808080", size=9)
        rem = ws.cell(n, 17)
        if (r.remark or "").startswith(("Short", "TDS applicable", "Excess", "Lower rate")):
            rem.font = Font(color="C00000", bold=True)
        elif r.remark == "Tally = working":
            rem.font = Font(color="548235")
        else:
            rem.font = Font(color="595959")

    # every other payee, straight below the TDS rows: name + amount; TDS columns left empty
    for j, (name, credited, paid, on) in enumerate(res.others):
        n = first + len(rows) + j
        vals = {1: _date(on), 2: name, 8: _f(credited or paid),
                17: f"No TDS row – credited in bills {credited:,.0f}; paid {paid:,.0f} (date = last bill/payment)"}
        for c in range(1, 19):
            cell = ws.cell(n, c, vals.get(c))
            cell.border = _border(c)
            if c in NUM_COLS:
                cell.number_format = NUM
            if body[c]:
                cell.fill = PatternFill("solid", fgColor=body[c])
            elif c == NATURE:
                cell.fill = PatternFill("solid", fgColor=USER_FILL)
        ws.cell(n, 1).number_format = DATE
        ws.cell(n, 17).font = Font(color="808080")

    last = first + len(rows) + len(res.others) - 1
    tot = last + 2
    ws.cell(tot, 2, "Total").font = Font(bold=True)
    for c in range(1, 19):
        ws.cell(tot, c).border = _border(c, top=SEP, bottom=SEP)
    for c in NUM_COLS:
        L = get_column_letter(c)
        cell = ws.cell(tot, c, f"=SUBTOTAL(9,{L}{first}:{L}{max(last, first)})")
        cell.number_format = NUM
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor=tint[c])
        cell.border = _border(c, top=SEP, bottom=SEP)

    ws.auto_filter.ref = f"A5:R{max(last, 5)}"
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
