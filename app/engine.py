"""TDS working engine.

Turns Tally Masters + Transactions into one working row per TDS-relevant bill / TDS entry, then
checks each payee against the statutory threshold and rate.

Principles (see README):
  * Section: override > TDS ledger used in the voucher > TDS ledger the party is usually deducted under >
    expense-ledger nature keyword (statutory registry) > Tally TDS category on the expense ledger.
    Nothing found -> the bill is not a TDS row (never defaulted to 194C).
  * Rate: from section + PAN (4th char P/H = individual/HUF). No PAN in Tally -> company/firm if the name says
    so, else the rate the client booked if it is a valid rate for that section, else individual — always flagged.
    The rate is never "fitted" from the booked TDS amount.
  * Threshold per payee (PAN, else name without project suffix) per section for the financial year.
  * TDS-only journals are linked to the bills they cover; a TDS entry with no bill gets its base from the
    client's own method (e.g. "117%" of payments in the narration) or from purchases, else implied from the
    booked TDS — the basis column always says which.
"""
from __future__ import annotations

import contextvars
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, List, Optional, Tuple

from app.rates import find_matching_rules, get_statutory_rule_by_section, rate_for_pan
from app.tally import Line, Masters, Voucher

D0 = Decimal("0")
CASH_FLOW_TYPES = {"PAYMENT", "RECEIPT", "CONTRA"}
SKIP_SECTIONS = {"192", "192A", "206C", "TCS"}          # salary (24Q) and TCS are outside this working

PARTY_GROUPS = ("Sundry Creditors", "Sundry Debtors", "Capital Account", "Unsecured Loans", "Secured Loans",
                "Loans (Liability)",
                "Current Liabilities", "Loans & Advances (Asset)", "Suspense A/c")
EXPENSE_GROUPS = ("Direct Expenses", "Indirect Expenses", "Purchase Accounts", "Fixed Assets",
                  "Misc. Expenses (ASSET)")
BANK_GROUPS = ("Bank Accounts", "Cash-in-Hand", "Bank OD A/c")

CATEGORY_SECTION = {
    "PAYMENTS TO CONTRACTORS": "194C", "CONTRACTOR": "194C",
    "FEES FOR PROFESSIONAL SERVICES": "194J(b)", "PROFESSIONAL": "194J(b)",
    "FEES FOR TECHNICAL SERVICES": "194J(a)", "TECHNICAL": "194J(a)",
    "RENT": "194I(b)", "RENT FOR LAND": "194I(b)", "RENT FOR PLANT": "194I(a)",
    "COMMISSION": "194H", "BROKERAGE": "194H", "INTEREST": "194A",
    "PURCHASE OF GOODS": "194Q", "PARTNER": "194T",
}
COMPANY_RE = re.compile(r"\b(PVT|PRIVATE|LTD|LIMITED|LLP|CORPORATION|CORP)\b", re.I)
# Project / branch tags that clients append to ledger names ("D K Enterprise - Maitri", "Labour (Site A)").
# Detected per client from the Master (see detect_project_suffixes); never hard-coded.
_SUFFIXES: "contextvars.ContextVar[frozenset]" = contextvars.ContextVar("project_suffixes", default=frozenset())
_TAIL_RE = re.compile(r"(?:\s*[-–]\s*|\s*\()([A-Z0-9 .&']{3,40})\)?\s*$")
_NOT_TAGS = {"LTD", "PVT LTD", "LLP", "CREDITORS", "CREDITOR", "LABOUR", "PURCHASE", "SALES", "EXP", "EXPENSES",
             "ADVANCE", "ADVANCES", "PAYABLE", "RECEIVABLE", "INPUT", "OUTPUT", "TDS", "GST"}
PARTNER_194T_RE = re.compile(r"REMUNERATION|INTEREST ON CAPITAL|SALARY|COMMISSION|BONUS", re.I)
PROVISION_RE = re.compile(r"^\s*(O/S|OUTSTANDING|PROVISION|PROV\.)|\b(PAYABLE|OUTSTANDING|PROVISION)\s*$", re.I)
TAX_PROVISION_RE = re.compile(r"INCOME\s*TAX|TAX\s*PROVISION|PROVISION\s*FOR\s*(INCOME\s*)?TAX|(?<![A-Z])GST(?![A-Z])|"
                              r"DEPRECIATION|DEFERRED\s*TAX|ADVANCE\s*TAX", re.I)
ROUND_OFF_RE = re.compile(r"ROUND\s*OFF|ROUNDING", re.I)
NARRATION_DIVISOR_RE = re.compile(r"(\d{3})\s*%")    # "tds recorded on total payment at 117%"


def money(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def family(section: str) -> str:
    """194J(b) -> 194J ; 194I(a) -> 194I ; 194-IA -> 194IA."""
    s = (section or "").upper().replace("-", "").replace(" ", "")
    return re.sub(r"\(.*\)$", "", s)


def _tag(text: str) -> str:
    t = re.sub(r"^(SHRI|SHREE|SRI)\s+", "", text.strip().upper())
    return re.sub(r"\s+", " ", t).strip()


def detect_project_suffixes(ledger_names, min_count: int = 3) -> frozenset:
    """Trailing ' - X' / '(X)' tags repeated on several ledgers are project/branch tags (e.g. MAITRI)."""
    from collections import Counter
    c: Counter = Counter()
    for n in ledger_names:
        m = _TAIL_RE.search((n or "").upper())
        if m:
            c[_tag(m.group(1))] += 1
    tags = set()
    for t, k in c.items():
        if k >= min_count and t not in _NOT_TAGS and not re.search(r"\d+\s*%|@", t):
            tags.add(t)
            words = t.split()
            if len(words) > 1:
                tags.add(words[0])           # "MAITRI HEIGHTS" also covers "- Maitri"
    return frozenset(tags)


def set_project_suffixes(tags) -> None:
    _SUFFIXES.set(frozenset(_tag(t) for t in tags))


def norm_name(name: str) -> str:
    n = re.sub(r"^\s*\d+\)\s*", "", (name or "").upper())
    tags = _SUFFIXES.get()
    n = re.sub(r"\s*\((?![^)]*\)\s*$)[^)]*\)", " ", n).strip()     # inner "(...)" notes
    m = re.search(r"\s*\(([^)]*)\)\s*$", n)
    if m and _tag(m.group(1)) not in tags:                          # trailing "(...)" that is not a tag
        n = n[:m.start()]
    while tags:                                   # strip trailing project tags, repeatedly
        m = _TAIL_RE.search(n)
        if not m or _tag(m.group(1)) not in tags:
            break
        n = n[:m.start()]
    n = re.sub(r"\(.*?\)", " ", n)
    n = re.sub(r"[^A-Z0-9 ]", " ", n)
    n = re.sub(r"\b(PVT|PRIVATE)\b", "PVT", n)
    n = re.sub(r"\b(LTD|LIMITED)\b", "LTD", n)
    return re.sub(r"\s+", " ", n).strip()


def parse_rate(r) -> Optional[Decimal]:
    if r is None or r == "":
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", str(r))
    if not m:
        return None
    v = Decimal(m.group(1))
    return v / 100 if (v >= 1 or "%" in str(r)) else v


# ----------------------------------------------------------------------------------------------- data
@dataclass
class WorkRow:
    date: str
    party: str
    vtype: str
    vno: str
    gross: Decimal
    taxable: Decimal
    section: str                 # "" -> NA
    rate: Optional[Decimal]
    tds_tally: Decimal
    key: str
    kind: str                    # bill | tds | tds_reversal | partner
    basis: List[str] = field(default_factory=list)
    remark: str = ""
    applicable: bool = False
    tds_due: Decimal = D0
    portal: Optional[Decimal] = None
    linked: bool = False         # tds entry linked to bill(s)
    covered_base: Decimal = D0   # bill: part of the taxable already covered by linked TDS journals
    narration: str = ""
    reference: str = ""          # supplier invoice / bill number in Tally
    guid: str = ""               # Tally voucher GUID (voucher numbers can repeat or be blank)
    lower_rate: Optional[Decimal] = None   # client deducted at a lower rate via a '@x%' TDS ledger (s.197?)
    certificate: str = ""        # s.197 certificate applied to this row
    due_base: Decimal = D0       # amount TDS is due on (194Q: only the part above 50 lakh)


@dataclass
class ReviewPoint:
    category: str
    party: str
    date: str
    amount: Decimal
    detail: str


@dataclass
class Settings:
    gross_up_net_payments: bool = False      # treat net cash paid as 99%/98% of the bill (only if you decide so)
    use_narration_divisor: bool = True       # honour "117%" style base given in the client's TDS narration
    link_tolerance: Decimal = Decimal("1.00")
    apply_206aa: bool = False                # True: no PAN -> s.206AA rate (20%; 5% for 194Q). Off by user decision: PAN usually furnished but not in Tally


@dataclass
class Result:
    rows: List[WorkRow]
    review: List[ReviewPoint]
    party_pan: Dict[str, str]
    party_display: Dict[str, str]
    company: str = ""
    period: Tuple[str, str] = ("", "")
    # payees with no row in the working: (ledger, credited in bills, paid, date of last bill/payment)
    others: List[Tuple[str, Decimal, Decimal, str]] = field(default_factory=list)


# ----------------------------------------------------------------------------------------------- engine
class TDSEngine:
    def __init__(self, masters: Masters, vouchers: List[Voucher], overrides: Optional[dict] = None,
                 settings: Optional[Settings] = None):
        self.m = masters
        self.v = vouchers
        st0 = (overrides or {}).get("settings") or {}
        tags = st0.get("project_suffixes")
        set_project_suffixes(tags if tags is not None else detect_project_suffixes(masters.ledgers.keys()))
        self.project_suffixes = sorted(_SUFFIXES.get())
        self.ov = {norm_name(k): val for k, val in ((overrides or {}).get("parties") or {}).items()}
        self.ov_raw = (overrides or {}).get("parties") or {}
        self.settings = settings or Settings()
        st = (overrides or {}).get("settings") or {}
        for k, val in st.items():
            if hasattr(self.settings, k):
                setattr(self.settings, k, val if not isinstance(getattr(self.settings, k), Decimal) else Decimal(str(val)))
        self.review: List[ReviewPoint] = []
        self.pan_by_key: Dict[str, str] = {}
        self.pan_from_gstin: Dict[str, str] = {}
        self._cert_used: Dict[str, Decimal] = defaultdict(lambda: D0)   # certificate no. -> amount used
        self._lower_flagged: set = set()
        # PAN missing in the ledger master: take it from the party GSTIN on its vouchers (GSTIN chars 3-12 = PAN)
        for vch in vouchers:
            led = self.m.ledgers.get(vch.party_ledger)
            pan = vch.party_gstin[2:12] if len(vch.party_gstin) == 15 else ""
            if led is not None and not led.pan and re.match(r"^[A-Z]{5}[0-9]{4}[A-Z]$", pan):
                led.pan = pan
                self.pan_from_gstin[led.name] = pan
        self.display: Dict[str, str] = {}
        self._ledgers_of: Dict[str, List[str]] = {}
        self._learned: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._gst_pct: Dict[str, Dict[Decimal, int]] = defaultdict(lambda: defaultdict(int))  # key -> GST% on bills

    # ---------- classification
    def kind_of(self, ledger: str) -> str:
        led = self.m.get(ledger)
        if led.under("TDS") or re.match(r"^\s*TDS\b", ledger, re.I) and led.under("Duties & Taxes"):
            return "TDS"
        if led.under("Duties & Taxes", "GST"):
            return "TAX"
        if led.under(*BANK_GROUPS):
            return "BANK"
        if led.under(*EXPENSE_GROUPS) or led.expense_nature:
            return "EXP"   # expense_nature: clients that rename primary groups (e.g. Schedule III 'Other Expenses')
        if led.under(*PARTY_GROUPS):
            return "PARTY"
        return "OTHER"

    def override(self, ledger: str) -> dict:
        return self.ov_raw.get(ledger) or self.ov.get(norm_name(ledger)) or {}

    def key_of(self, ledger: str) -> str:
        ov = self.override(ledger)
        pan = (ov.get("pan") or self.m.get(ledger).pan or "").upper()
        if ov.get("payee"):
            k = "N:" + norm_name(ov["payee"])
        else:
            # Same PAN = same payee. Without a PAN, each Tally ledger is its own payee (a differently named
            # ledger is a different person); merge deliberately with "payee" in overrides.json.
            k = ("P:" + pan) if pan else ("L:" + re.sub(r"\s+", " ", ledger.strip().upper()))
        if pan:
            self.pan_by_key[k] = pan
        names = self._ledgers_of.setdefault(k, [])
        if ledger not in names:
            names.append(ledger)
        self.display[k] = ov.get("payee") or " / ".join(names)
        return k

    # ---------- sections
    def section_of_tds_ledger(self, ledger: str) -> Optional[str]:
        led = self.m.get(ledger)
        m = re.search(r"19[2-6][A-Z]{0,2}(\([ab]\))?", ledger.upper().replace("-", ""))
        if m:
            return m.group(0).replace("(A)", "(a)").replace("(B)", "(b)")
        cat = (led.tds_category or "").upper()
        for k, sec in CATEGORY_SECTION.items():
            if k in cat:
                return sec
        text = re.sub(r"^\s*(TDS|TAX DEDUCTED)\s*(ON|OF|U/S)?\s*", "", ledger, flags=re.I)
        hits = find_matching_rules(text)
        return (hits[0][0].sub_section or hits[0][0].section_code) if hits else None

    def section_of_expense(self, ledger: str) -> Tuple[Optional[str], str]:
        hits = find_matching_rules(ledger)
        if hits:
            r, kw = hits[0]
            return r.sub_section or r.section_code, f"nature of '{ledger}' ({kw})"
        cat = (self.m.get(ledger).tds_category or "").upper()
        for k, sec in CATEGORY_SECTION.items():
            if k in cat:
                return sec, f"Tally TDS category of '{ledger}'"
        return None, ""

    def learned_section(self, key: str) -> Optional[str]:
        votes = self._learned.get(key)
        if not votes:
            return None
        return max(votes.items(), key=lambda kv: kv[1])[0]

    # ---------- rate
    def rate_for(self, section: str, key: str, ledger: str, booked: Decimal, base: Decimal,
                 basis: List[str], statutory: bool = False) -> Optional[Decimal]:
        """statutory=True: the rate the law requires (s.206AA when no PAN). Otherwise the normal rate, used only
        to match the client's TDS entries to bills."""
        ov = self.override(ledger)
        if ov.get("rate") is not None:
            basis.append("rate from overrides")
            return parse_rate(ov["rate"])
        rule = get_statutory_rule_by_section(section)
        if not rule:
            basis.append(f"no statutory rule for {section}")
            return None
        pan = self.pan_by_key.get(key) or self.m.get(ledger).pan
        if pan:
            r = parse_rate(rate_for_pan(rule, pan))
            basis.append(f"PAN {pan}" + (" (from party GSTIN on vouchers)" if self.pan_from_gstin.get(ledger) else ""))
            return r
        if statutory and self.settings.apply_206aa:
            basis.append(f"PAN not in Tally – s.206AA rate {rule.rate_no_pan} "
                         "(add the PAN in overrides.json if the party has furnished it)")
            return parse_rate(rule.rate_no_pan)
        ind, co = parse_rate(rule.rate_individual_huf), parse_rate(rule.rate_company_firm)
        if ind == co:
            basis.append("PAN not in Tally")
            return ind
        if COMPANY_RE.search(ledger):
            basis.append("PAN not in Tally – company/LLP by name")
            return co
        if booked > 0 and base > 0:
            booked_rate = booked / base
            for cand in (ind, co):
                if abs(booked_rate - cand) <= cand * Decimal("0.05"):
                    basis.append(f"PAN not in Tally – entity rate {cand*100:.0f}% as booked by client")
                    return cand
        basis.append("PAN not in Tally – assumed individual/HUF")
        return ind

    # ---------- main
    def run(self) -> Result:
        # pass 1: learn which TDS section each payee is deducted under
        for vch in self.v:
            tds_lines = [l for l in vch.lines if self.kind_of(l.ledger) == "TDS"]
            if not tds_lines:
                continue
            for l in vch.lines:
                if self.kind_of(l.ledger) == "PARTY":
                    for t in tds_lines:
                        sec = self.section_of_tds_ledger(t.ledger)
                        if sec:
                            self._learned[self.key_of(l.ledger)][sec] += 1

        self._infer_sections_from_rate()

        rows: List[WorkRow] = []
        tds_entries: List[WorkRow] = []
        purchases: Dict[str, List[Tuple[str, Decimal]]] = defaultdict(list)   # key -> [(date, ex-GST)]
        payments: Dict[str, List[Tuple[str, Decimal]]] = defaultdict(list)    # ledger -> [(date, paid)]
        billed_keys = set()
        goods_billed = set()                   # payees with a real Purchase-type bill (not just a journal)
        pay_narr: List[tuple] = []

        for vch in self.v:
            vt = vch.vtype.upper()
            kinds = [(l, self.kind_of(l.ledger)) for l in vch.lines]
            parties = [l for l, k in kinds if k == "PARTY"]
            exps = [l for l, k in kinds if k == "EXP"]
            tdsl = [l for l, k in kinds if k == "TDS"]

            if vt in CASH_FLOW_TYPES or any(k == "BANK" for _, k in kinds):
                for p in parties:
                    if p.dr > 0:
                        payments[p.ledger].append((vch.date, p.dr))
                        pay_narr.append((p.ledger, vch.date, p.dr, vch.narration, vch.number))
                if not parties and exps:
                    self._direct_expense(vch, exps)
                continue

            # ---- 194T: remuneration / interest credited to partners
            partners = [p for p in parties if p.dr < 0 and self.m.get(p.ledger).under("Capital Account")]
            if partners and not tdsl and PARTNER_194T_RE.search(vch.narration or ""):
                for p in partners:
                    rows.append(self._bill_row(vch, p, -p.dr, -p.dr, "194T", D0,
                                               ["partner remuneration/interest (narration)"], kind="partner"))
                    billed_keys.add(rows[-1].key)
                continue

            # ---- TDS-only journal: party <-> TDS ledger
            if tdsl and parties and not exps:
                tds_total = sum((-t.dr for t in tdsl), D0)
                sec = self.section_of_tds_ledger(tdsl[0].ledger) or ""
                if not sec and len(parties) == 1:          # ledger names no section: the party's own section
                    sec = self.learned_section(self.key_of(parties[0].ledger)) or ""
                for p in parties:
                    amt = p.dr if len(parties) > 1 else tds_total
                    if amt == 0:
                        continue
                    key = self.key_of(p.ledger)
                    row = WorkRow(date=vch.date, party=p.ledger, vtype=vch.vtype, vno=vch.number,
                                  gross=abs(amt), taxable=D0, section=sec, rate=None, tds_tally=amt,
                                  key=key, kind="tds" if amt > 0 else "tds_reversal", narration=vch.narration,
                                  basis=[f"TDS ledger '{tdsl[0].ledger}'"], guid=vch.guid)
                    tds_entries.append(row)
                    rows.append(row)
                continue

            # ---- TDS credited but the payee ledger is not in a creditor group (e.g. 'Aarav Shah Salary' under an
            #      expense group, a supplier under a custom 'SUNDRY DR' group): the credited ledger is the payee
            if tdsl and not parties and sum((-t.dr for t in tdsl), D0) > 0:
                payees = [l for l, k in kinds if l.dr < 0 and k in ("EXP", "OTHER")
                          and not ROUND_OFF_RE.search(l.ledger)]
                if payees and any(e.dr > 0 for e in exps):
                    parties = payees
            elif tdsl and not parties and sum((-t.dr for t in tdsl), D0) < 0:
                self.review.append(ReviewPoint(
                    "TDS liability written back", tdsl[0].ledger, vch.date, sum((t.dr for t in tdsl), D0),
                    f"TDS ledger debited without a payee (Vch {vch.number}: {vch.narration[:60]}) – "
                    "confirm it is not TDS deducted this year"))
                continue

            # ---- bill: expense debited, party credited
            if exps and parties:
                credited = [p for p in parties if p.dr < 0]
                if not credited:
                    continue
                exps = [e for e in exps if not ROUND_OFF_RE.search(e.ledger)]   # rounding is not part of the base
                exp_total = sum((e.dr for e in exps if e.dr > 0), D0)
                gst_total = sum((l.dr for l, k in kinds if k == "TAX" and l.dr > 0), D0)
                if len(credited) == 1 and exp_total > 0 and gst_total > 0:
                    pct = (gst_total * 100 / exp_total).quantize(Decimal("1"))
                    if pct in (5, 12, 18, 28):
                        self._gst_pct[self.key_of(credited[0].ledger)][pct] += 1
                tds_total = sum((-t.dr for t in tdsl), D0)
                for p in credited:
                    ov = self.override(p.ledger)
                    if ov.get("exclude"):
                        continue
                    if not tdsl and not ov and PROVISION_RE.search(p.ledger) and not self.m.get(p.ledger).pan:
                        if TAX_PROVISION_RE.search(p.ledger + " " + " ".join(e.ledger for e in exps)):
                            continue          # the firm's own income tax / GST etc.: no payee, never TDS
                        self.review.append(ReviewPoint(
                            "Year-end provision", p.ledger, vch.date, -p.dr,
                            f"Expense provided for, payee not named (Vch {vch.number}: {vch.narration[:60]}). "
                            "TDS is due on provisions where the payees are identifiable – get the party-wise break-up"))
                        continue
                    key = self.key_of(p.ledger)
                    basis: List[str] = []
                    sec = ov.get("section")
                    if sec:
                        basis.append("section from overrides")
                    elif tdsl:
                        sec = self.section_of_tds_ledger(tdsl[0].ledger)
                        basis.append(f"TDS ledger '{tdsl[0].ledger}' in voucher")
                        nat = [self.section_of_expense(e.ledger)[0] for e in exps if e.dr > 0]
                        nat = [n for n in nat if n and family(n) not in SKIP_SECTIONS]   # a vendor's bill is never salary
                        if sec and nat and all(family(n) != family(sec) for n in nat):
                            basis.append(f"nature of expense points to {nat[0]}, not {sec} – verify")
                            self.review.append(ReviewPoint(
                                "Section differs from nature", p.ledger, vch.date, -p.dr,
                                f"TDS booked under {sec} but the expense ({', '.join(e.ledger for e in exps if e.dr > 0)}) "
                                f"is {nat[0]} in nature (Vch {vch.number}) – confirm the section and rate"))
                    if not sec:
                        nature = [self.section_of_expense(e.ledger) for e in exps if e.dr > 0]
                        nature = [n for n in nature if n[0]]
                        if nature:
                            sec, why = nature[0]
                            basis.append(why)
                    revenue_exp = [e for e in exps if e.dr > 0 and not self.m.get(e.ledger).under("Fixed Assets")]
                    if not sec and revenue_exp:      # a capital asset (car brought in by a partner) is not a service
                        sec = self.learned_section(key)
                        if sec:
                            basis.append(getattr(self, "_inferred", {}).get(key)
                                         or "section from party's TDS entries in Tally")
                    taxable = exp_total if len(credited) == 1 else (-p.dr)
                    if sec and len(credited) == 1 and not ov.get("section"):
                        # mixed bill (e.g. platinum purchase + certification charges): only the lines of this
                        # section's nature are the base; goods on the same bill are not
                        same = [e for e in exps if e.dr > 0
                                and family(self.section_of_expense(e.ledger)[0] or "") == family(sec)]
                        part = sum((e.dr for e in same), D0)
                        if same and part < exp_total - Decimal("1"):
                            taxable = part
                            basis.append("base = " + ", ".join(e.ledger for e in same)
                                         + f" only (other lines on the bill {exp_total - part:,.2f} are not {sec})")
                    if not sec or (family(sec) == "194Q" and not tdsl):
                        if revenue_exp:                                 # not a capital asset brought in
                            purchases[key].append((vch.date, taxable))  # goods: base for later TDS journals
                        if "PURCHASE" in vt:
                            goods_billed.add(key)
                        continue
                    if family(sec) in SKIP_SECTIONS:
                        continue
                    booked = tds_total if len(credited) == 1 else D0
                    rows.append(self._bill_row(vch, p, -p.dr + booked, taxable, sec, booked, basis))
                    billed_keys.add(key)

        self._link_tds(rows, tds_entries, purchases, payments)
        for t in tds_entries:
            if t.kind == "tds" and not t.linked and not t.section and t.tds_tally:
                self.review.append(ReviewPoint(
                    "TDS without section", t.party, t.date, t.tds_tally,
                    f"TDS ledger names no section and none could be found from the party's bills (Vch {t.vno}) – "
                    "set 'section' for this party in overrides.json"))
        self._link_earlier_tds_to_later_bill(rows, tds_entries)
        self._apply_thresholds(rows)
        self._remarks(rows)
        self._duplicates(rows)
        self._payments_without_bills(payments, billed_keys, goods_billed)
        self._narration_payees(pay_narr)
        self._pan_missing(rows)

        dates = [v.date for v in self.v if v.date]
        return Result(rows=rows, review=self.review, party_pan=self.pan_by_key, party_display=self.display,
                      period=(min(dates) if dates else "", max(dates) if dates else ""),
                      others=self._other_payees(rows))

    def _other_payees(self, rows: List[WorkRow]) -> List[Tuple[str, Decimal, Decimal, str]]:
        """Every payee in the books that has no row in the working: a party ledger that was paid (debited in a
        Payment voucher) or credited in a bill (a voucher with an expense ledger). Customers who only paid money
        in, banks and tax ledgers are not payees. Sorted by name."""
        in_working = {r.party for r in rows}
        credited: Dict[str, Decimal] = defaultdict(lambda: D0)
        paid: Dict[str, Decimal] = defaultdict(lambda: D0)
        last: Dict[str, str] = {}
        for vch in self.v:
            kinds = [(l, self.kind_of(l.ledger)) for l in vch.lines]
            vt = vch.vtype.upper()
            if vt in ("RECEIPT", "CONTRA"):
                continue
            has_exp = any(k == "EXP" and l.dr > 0 for l, k in kinds)
            for l, k in kinds:
                if k != "PARTY" or l.ledger in in_working:
                    continue
                if vt == "PAYMENT" and l.dr > 0:
                    paid[l.ledger] += l.dr
                elif has_exp and l.dr < 0:
                    credited[l.ledger] += -l.dr
                else:
                    continue
                last[l.ledger] = max(last.get(l.ledger, ""), vch.date)
        names = sorted(set(credited) | set(paid), key=str.upper)
        return [(n, credited[n], paid[n], last[n]) for n in names]

    def _bill_row(self, vch: Voucher, p: Line, gross: Decimal, taxable: Decimal, sec: str, booked: Decimal,
                  basis: List[str], kind: str = "bill") -> WorkRow:
        key = self.key_of(p.ledger)
        return WorkRow(date=vch.date, party=p.ledger, vtype=vch.vtype, vno=vch.number, gross=gross,
                       taxable=taxable, section=sec, rate=None, tds_tally=booked, key=key, kind=kind,
                       basis=list(basis), narration=vch.narration,
                       reference=(vch.reference or "").strip(), guid=vch.guid)

    INFER_SECTIONS = ("194C", "194J(b)", "194J(a)", "194I(b)", "194I(a)", "194H", "194Q")

    def _infer_sections_from_rate(self):
        """A party whose TDS sits in a ledger that names no section and that has no other TDS history: compare the
        TDS booked for the year with its purchases (ex-GST). If the ratio is exactly a statutory rate for its PAN
        (2% company / 1% individual -> 194C, 10% -> 194J(b) ...), that is the section the client applied."""
        tds_unknown: Dict[str, Decimal] = defaultdict(lambda: D0)
        bought: Dict[str, Decimal] = defaultdict(lambda: D0)
        ledger_of: Dict[str, str] = {}
        for vch in self.v:
            kinds = [(l, self.kind_of(l.ledger)) for l in vch.lines]
            if vch.vtype.upper() in CASH_FLOW_TYPES or any(k == "BANK" for _, k in kinds):
                continue
            tdsl = [l for l, k in kinds if k == "TDS"]
            parties = [l for l, k in kinds if k == "PARTY"]
            exps = [l for l, k in kinds if k == "EXP" and l.dr > 0 and not ROUND_OFF_RE.search(l.ledger)]
            if tdsl and len(parties) == 1 and not exps and not self.section_of_tds_ledger(tdsl[0].ledger):
                k = self.key_of(parties[0].ledger)
                tds_unknown[k] += sum((-t.dr for t in tdsl), D0)
                ledger_of[k] = parties[0].ledger
            credited = [p for p in parties if p.dr < 0]
            if exps and len(credited) == 1 and not tdsl:
                bought[self.key_of(credited[0].ledger)] += sum((e.dr for e in exps), D0)
        self._inferred: Dict[str, str] = {}
        for k, tds in tds_unknown.items():
            if tds <= 0 or self._learned.get(k) or bought.get(k, D0) <= 0:
                continue
            ratio = tds / bought[k]
            pan = self.pan_by_key.get(k) or self.m.get(ledger_of[k]).pan
            for sec in self.INFER_SECTIONS:
                rule = get_statutory_rule_by_section(sec)
                if not rule:
                    continue
                rates = [parse_rate(rate_for_pan(rule, pan))] if pan else \
                        [parse_rate(rule.rate_individual_huf), parse_rate(rule.rate_company_firm)]
                if any(r and abs(ratio - r) <= r * Decimal("0.005") for r in rates):
                    self._learned[k][sec] += 1
                    self._inferred[k] = (f"section {sec} inferred: TDS {tds:,.2f} / purchases {bought[k]:,.2f} "
                                         f"= {ratio * 100:.2f}% (TDS ledger names no section) – confirm nature")
                    break

    # ---------- link TDS journals to bills, or derive their base
    def _link_tds(self, rows, tds_entries, purchases, payments):
        bills_by_key: Dict[str, List[WorkRow]] = defaultdict(list)
        for r in rows:
            if r.kind in ("bill", "partner"):
                bills_by_key[r.key].append(r)
        covered: set = set()
        last_tds_date: Dict[str, str] = {}
        tol = self.settings.link_tolerance
        client_divisors = {d for d in (self._narration_divisor(t.narration) for t in tds_entries) if d}

        for t in sorted(tds_entries, key=lambda r: r.date):
            if t.kind == "tds_reversal":
                t.section = ""
                t.remark = "TDS ledger debited against party (reversal / adjustment)"
                self.review.append(ReviewPoint("TDS reversal in Tally", t.party, t.date, -t.tds_tally,
                                               f"TDS ledger debited, party credited (Vch {t.vno}: {t.narration[:60]})"
                                               " – confirm whether TDS was refunded to party or deposited"))
                t.basis.append(f"party credited, TDS ledger debited; narration: {t.narration[:60]}")
                continue
            sec_fam = family(t.section)
            ahead = _shift(t.date, LINK_AHEAD_DAYS)   # TDS is sometimes booked a few days before the bill
            cands = [b for b in bills_by_key.get(t.key, []) if id(b) not in covered and b.tds_tally == 0
                     and b.date <= ahead and (not sec_fam or family(b.section) == sec_fam)]
            divisor = self._narration_divisor(t.narration)
            linked = []
            if cands and divisor is None:
                # one bill whose TDS equals the booked amount (nearest date first) ...
                for b in sorted(cands, key=lambda b: _days(b.date, t.date)):
                    rate = self.rate_for(b.section, b.key, b.party, t.tds_tally, b.taxable, [])
                    if abs(money(b.taxable * (rate or D0)) - t.tds_tally) <= tol:
                        linked = [b]
                        break
                # ... else walk back from the latest earlier bill until the expected TDS adds up
                if not linked:
                    acc = D0
                    for b in sorted((b for b in cands if b.date <= t.date), key=lambda b: b.date, reverse=True):
                        rate = self.rate_for(b.section, b.key, b.party, t.tds_tally, b.taxable, [])
                        acc += money(b.taxable * (rate or D0))
                        linked.append(b)
                        if acc >= t.tds_tally - tol:
                            break
                    if abs(acc - t.tds_tally) > max(tol, t.tds_tally * Decimal("0.02")):
                        linked = [b for b in cands if b.date == t.date][:1]   # only a same-day bill
            if linked:
                share = t.tds_tally
                for i, b in enumerate(linked):
                    covered.add(id(b))
                    rate_b = self.rate_for(b.section, b.key, b.party, D0, b.taxable, []) or D0
                    b.covered_base += b.taxable if len(linked) > 1 or not rate_b else                         min(b.taxable, money(t.tds_tally / rate_b))
                    if i == len(linked) - 1:
                        b.tds_tally += share
                    else:
                        rate = self.rate_for(b.section, b.key, b.party, D0, b.taxable, []) or D0
                        part = min(share, money(b.taxable * rate))
                        b.tds_tally += part
                        share -= part
                    b.basis.append(f"TDS journal {t.vno} dt {_dmy(t.date)} linked")
                t.linked = True
                t.section = ""
                t.taxable = D0
                t.tds_tally = D0          # now carried on the bill row(s); the amount stays in Gross Total
                t.remark = "TDS entry recorded in Tally"
                t.basis.append("linked to bill(s) " + ", ".join(f"{_dmy(b.date)} Vch {b.vno}" for b in linked))
            else:
                since = last_tds_date.get(t.party, "")
                if divisor and self.settings.use_narration_divisor:
                    paid = sum((a for d, a in payments.get(t.party, []) if since < d <= t.date), D0)
                    if paid > 0:
                        t.taxable = self._payment_base(t, paid, divisor, since, "client's narration")
                        for b in bills_by_key.get(t.key, []):   # bills of this ledger in the window are covered
                            if b.party == t.party and since < b.date <= t.date and id(b) not in covered:
                                covered.add(id(b))
                                b.kind = "covered"
                                b.remark = f"Covered by TDS on payments – Vch {t.vno} dt {_dmy(t.date)}"
                                b.basis.append("client computed TDS on payments, not on this bill")
                if t.taxable == 0 and not divisor:
                    paid = sum((a for d, a in payments.get(t.party, []) if since < d <= t.date), D0)
                    rule = get_statutory_rule_by_section(t.section) if t.section else None
                    if paid > 0 and rule:
                        gross = paid + t.tds_tally
                        eff = t.tds_tally / gross
                        valid = {parse_rate(rule.rate_individual_huf), parse_rate(rule.rate_company_firm)}
                        if any(v and abs(eff - v) <= v * Decimal("0.02") for v in valid):
                            t.taxable = gross
                            t.basis.append(f"base = payments {paid:,.2f} + TDS {t.tds_tally:,.2f} "
                                           f"(no bill; = {eff*100:.2f}%)")
                if t.taxable == 0 and not divisor and client_divisors and self.settings.use_narration_divisor:
                    # the client's own method stated on its other TDS journals – accepted only if it reproduces
                    # the TDS booked here to the rupee
                    paid = sum((a for d, a in payments.get(t.party, []) if since < d <= t.date), D0)
                    rate = self.rate_for(t.section, t.key, t.party, D0, D0, []) if t.section else None
                    for dv in sorted(client_divisors):
                        if paid > 0 and rate:
                            base = money(paid * 100 / dv)
                            if abs(base * rate - t.tds_tally) <= tol:
                                divisor = dv
                                t.taxable = self._payment_base(
                                    t, paid, dv, since, f"client's method from its other TDS narrations; "
                                                        f"reproduces TDS {t.tds_tally:,.2f}")
                                for b in bills_by_key.get(t.key, []):
                                    if b.party == t.party and since < b.date <= t.date and id(b) not in covered:
                                        covered.add(id(b))
                                        b.kind = "covered"
                                        b.remark = f"Covered by TDS on payments – Vch {t.vno} dt {_dmy(t.date)}"
                                        b.basis.append("client computed TDS on payments, not on this bill")
                                break
                if t.taxable == 0 and not divisor:
                    bought = sum((a for d, a in purchases.get(t.key, []) if since < d <= t.date), D0)
                    if bought > 0 and sec_fam in ("194Q", "194C"):   # purchases are a base only for goods/works
                        t.taxable = bought
                        t.basis.append(f"base = purchases ex-GST since {_dmy(since) or 'FY start'}")
                implied = False
                if t.taxable == 0:
                    rate = self.rate_for(t.section, t.key, t.party, D0, D0, [])
                    if rate:
                        t.taxable = money(t.tds_tally / rate)
                        implied = True
                        t.basis.append("base IMPLIED from TDS booked – amount does not fit the bills in Tally")
                # Bills of this payee in the same window that fit inside this entry's base were not deducted
                # separately: the entry covers them. Leaving them open would tax the same amount twice.
                inside = []
                if t.taxable > 0 and not divisor:
                    inside = [b for b in bills_by_key.get(t.key, []) if id(b) not in covered and b.tds_tally == 0
                              and b.party == t.party        # same ledger: a PAN can span project ledgers
                              and since < b.date <= t.date and family(b.section) == sec_fam]
                    if inside and sum((b.taxable for b in inside), D0) <= t.taxable * Decimal("1.02"):
                        for b in inside:
                            covered.add(id(b))
                            b.kind = "covered"
                            b.remark = f"Covered by TDS entry – Vch {t.vno} dt {_dmy(t.date)}"
                            b.basis.append(f"inside base {t.taxable:,.2f} of TDS journal {t.vno}")
                        t.basis.append("covers bill(s) " + ", ".join(f"{_dmy(b.date)} {b.taxable:,.0f}" for b in inside))
                    else:
                        inside = []
                if implied:
                    self.review.append(ReviewPoint(
                        "TDS base not supported by bills", t.party, t.date, t.tds_tally,
                        f"Base {t.taxable:,.2f} implied from TDS; bills in Tally for the period "
                        f"{sum((b.taxable for b in inside), D0):,.2f} – get the bills / confirm the base."))
            last_tds_date[t.party] = t.date

    def _link_earlier_tds_to_later_bill(self, rows: List[WorkRow], tds_entries: List[WorkRow]):
        """A year-end bill often books the total of fees on which TDS journals were already passed during the year
        (e.g. TDS on each payment, bill of the total on 31-Dec). Those TDS entries belong to that bill."""
        open_tds = [t for t in tds_entries if t.kind == "tds" and not t.linked and t.taxable > 0]
        for b in sorted((r for r in rows if r.kind == "bill"), key=lambda r: r.date):
            remaining = b.taxable - b.covered_base
            if remaining <= Decimal("1"):
                continue
            cands = sorted((t for t in open_tds if not t.linked and t.key == b.key and t.date <= b.date
                            and family(t.section) == family(b.section)), key=lambda t: t.date)
            if not cands:
                continue
            tol = max(Decimal("1"), remaining * Decimal("0.01"))
            chosen = None
            for i in range(len(cands)):                       # contiguous run ending at the latest entry
                run = cands[i:]
                if abs(sum((t.taxable for t in run), D0) - remaining) <= tol:
                    chosen = run
                    break
            if not chosen:
                continue
            for t in chosen:
                b.tds_tally += t.tds_tally
                b.basis.append(f"TDS journal {t.vno} dt {_dmy(t.date)} linked (base {t.taxable:,.2f})")
                t.linked = True
                t.remark = "TDS entry recorded in Tally"
                t.basis.append(f"covered by later bill dt {_dmy(b.date)} Vch {b.vno}")
                t.section = ""
                t.taxable = D0
                t.tds_tally = D0
            b.covered_base = b.taxable

    def _payment_base(self, t: WorkRow, paid: Decimal, client_div: Decimal, since: str, src: str) -> Decimal:
        """Base for TDS computed on payments: payments ÷ (100 + GST% on the party's bills). The client's own
        divisor is shown alongside; if it differs from the GST on the bills, the corrected base is used and flagged."""
        votes = self._gst_pct.get(t.key)
        gst = max(votes.items(), key=lambda kv: kv[1])[0] if votes else None
        client_base = money(paid * 100 / client_div)
        t.basis.append(f"client: payments {paid:,.2f} since {_dmy(since) or 'FY start'} ÷ {client_div}% ({src})"
                       f" = {client_base:,.2f}")
        if gst is None:
            t.basis.append("no GST bills for this party – client's divisor kept")
            return client_base
        right = Decimal(100) + gst
        if right == client_div:
            t.basis.append(f"divisor {client_div}% agrees with GST {gst}% on the bills")
            return client_base
        base = money(paid * 100 / right)
        t.basis.append(f"corrected: GST on bills is {gst}% → payments ÷ {right}% = {base:,.2f}")
        self.review.append(ReviewPoint(
            "Wrong GST divisor in TDS on payments", t.party, t.date, t.tds_tally,
            f"Client took payments {paid:,.2f} ÷ {client_div}% = {client_base:,.2f}; bills carry GST {gst}%, "
            f"so base = ÷ {right}% = {base:,.2f} (Vch {t.vno})"))
        return base

    @staticmethod
    def _narration_divisor(narr: str) -> Optional[Decimal]:
        m = NARRATION_DIVISOR_RE.search(narr or "")
        if m and re.search(r"PAYMENT", narr or "", re.I):
            v = Decimal(m.group(1))
            if Decimal("100") < v < Decimal("130"):
                return v
        return None

    # ---------- thresholds
    def _apply_thresholds(self, rows: List[WorkRow]):
        groups: Dict[Tuple[str, str], List[WorkRow]] = defaultdict(list)
        for r in rows:
            if r.section and r.taxable and r.kind != "covered":
                groups[(r.key, r.section if family(r.section) == "194J" else family(r.section))].append(r)
        for (key, sec), rs in groups.items():
            rule = get_statutory_rule_by_section(sec)
            fam = family(sec)
            total = sum((r.taxable for r in rs), D0)
            liable_q: Dict[int, Decimal] = {}
            if fam == "194Q":                 # s.194Q: only the value in excess of Rs 50 lakh per seller per FY
                cum = D0
                for x in sorted(rs, key=lambda x: (x.date, x.vno)):
                    before, cum = cum, cum + x.taxable
                    liable_q[id(x)] = max(D0, cum - max(before, Decimal("5000000")))
            for r in rs:
                if fam == "194C":
                    ok = r.taxable > Decimal("30000") or total > Decimal("100000")
                    why = f"194C: bill {r.taxable:,.0f} / FY total {total:,.0f} vs 30,000 / 1,00,000"
                elif fam == "194I":
                    month = sum((x.taxable for x in rs if x.date[:6] == r.date[:6]), D0)
                    why = f"194I: month total {month:,.0f} vs 50,000"
                    if len(rs) == 1 and r.date[4:] == "0331":
                        # one rent credit for the whole year, booked on 31-March: the limit is per month of rent
                        month = money(r.taxable / 12)
                        why = (f"194I: single year-end rent credit {r.taxable:,.0f} treated as 12 months = "
                               f"{month:,.0f} per month vs 50,000 – confirm the rent period")
                    ok = month > Decimal("50000")
                elif fam == "194Q":
                    ok = liable_q.get(id(r), D0) > 0
                    why = (f"194Q: seller FY total {total:,.0f}; liable part of this bill above 50 lakh "
                           f"{liable_q.get(id(r), D0):,.2f} – confirm buyer turnover > 10 Cr")
                elif rule and rule.threshold_inr:
                    ok = total > rule.threshold_inr
                    why = f"{fam}: FY total {total:,.0f} vs {rule.threshold_inr:,.0f}"
                else:
                    ok, why = True, f"{fam}: no threshold"
                r.applicable = ok
                r.basis.append(why)
                if not ok and r.tds_tally > 0:
                    r.applicable = True       # client deducted below threshold: still check it at the rate
                    r.basis.append("deducted although below threshold")
                if r.applicable:
                    r.rate = self.rate_for(r.section, r.key, r.party, r.tds_tally, r.taxable, r.basis, statutory=True)
                    gross_up = self.override(r.party).get("gross_up", self.settings.gross_up_net_payments)
                    if gross_up and r.kind == "bill" and r.tds_tally == 0 and r.rate and r.rate < 1:
                        net = r.taxable
                        r.taxable = money(net / (1 - r.rate))
                        r.basis.append(f"grossed up: net {net:,.2f} ÷ (1 − {r.rate * 100:.2f}%) – TDS borne by payer")
                    base_due = liable_q.get(id(r), r.taxable) if fam == "194Q" else r.taxable
                    self._apply_certificate(r, fam)
                    r.due_base = base_due
                    r.tds_due = (base_due * (r.rate or D0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)  # s.288B

    def _apply_certificate(self, r: WorkRow, fam: str):
        """s.197 lower deduction certificate from overrides.json (party -> certificate: number, rate, from, to,
        limit, section). Applies only within its validity period and up to its amount limit. Without one, a TDS
        ledger named with a lower rate ('@0.04%') is recorded so the row can say 'verify certificate'."""
        cert = self.override(r.party).get("certificate")
        if cert:
            no = str(cert.get("number") or "certificate")
            frm = str(cert.get("from") or "").replace("-", "")
            to = str(cert.get("to") or "").replace("-", "")
            sec_ok = not cert.get("section") or family(cert["section"]) == fam
            date_ok = (not frm or r.date >= frm) and (not to or r.date <= to)
            limit = Decimal(str(cert.get("limit"))) if cert.get("limit") else None
            room = (limit - self._cert_used[no]) if limit is not None else r.taxable
            if sec_ok and date_ok and room >= r.taxable:
                self._cert_used[no] += r.taxable
                r.rate = parse_rate(cert.get("rate"))
                r.certificate = no
                r.basis.append(f"s.197 certificate {no} @ {cert.get('rate')} "
                               f"(valid {_dmy(frm) or '-'} to {_dmy(to) or '-'}"
                               + (f", limit {limit:,.0f}, used {self._cert_used[no]:,.0f})" if limit else ")"))
                return
            why = ("outside validity period" if not date_ok else "different section" if not sec_ok
                   else f"certificate limit exhausted ({self._cert_used[no]:,.0f} of {limit:,.0f} used)")
            r.basis.append(f"s.197 certificate {no} not applied – {why}; normal rate")
            return
        led = next((b.split("'")[1] for b in r.basis if b.startswith("TDS ledger '")), "")
        mm = re.search(r"@\s*([0-9]*\.?[0-9]+)\s*%", led)
        if mm and r.rate:
            lr = Decimal(mm.group(1)) / 100
            if lr < r.rate:
                r.lower_rate = lr
                r.basis.append(f"TDS ledger '{led}' is at {mm.group(1)}%, below the normal {r.rate * 100:.2f}% "
                               "– lower deduction certificate (s.197)? enter it in overrides.json")

    def _remarks(self, rows: List[WorkRow]):
        for r in rows:
            if r.kind in ("tds_reversal", "covered") or r.linked:
                continue
            if not r.applicable and r.tds_tally == 0:
                r.remark = "Applicable but limit not crossed"
                continue
            diff = r.tds_due - r.tds_tally
            if r.lower_rate is not None and r.tds_tally > 0 and diff > rounding_tolerance(r.tds_due):
                r.remark = f"Lower rate {(r.lower_rate * 100).normalize():f}% deducted – verify s.197 certificate"
                if r.key not in self._lower_flagged:
                    self._lower_flagged.add(r.key)
                    self.review.append(ReviewPoint(
                        "Lower rate – s.197 certificate", r.party, r.date, r.lower_rate * 100,
                        f"Deducted at {(r.lower_rate * 100).normalize():f}% instead of {r.rate * 100:.2f}% ({r.section}). Get the "
                        "lower deduction certificate (number, rate, validity, amount limit) and enter it in "
                        "overrides.json; without it the shortfall is a short deduction"))
                continue
            if r.tds_tally == 0:
                r.remark = "TDS applicable – not deducted in Tally"
            elif abs(diff) <= rounding_tolerance(r.tds_due):
                r.remark = "Tally = working"
            elif diff > 0:
                r.remark = "Short deduction in Tally"
            else:
                r.remark = "Excess deduction in Tally"

    # ---------- review points
    def _direct_expense(self, vch: Voucher, exps: List[Line]):
        for e in exps:
            if e.dr <= 0:
                continue
            sec, _ = self.section_of_expense(e.ledger)
            if sec and family(sec) not in SKIP_SECTIONS and e.dr > Decimal("30000"):
                self.review.append(ReviewPoint(
                    "Expense paid directly from bank", e.ledger, vch.date, e.dr,
                    f"{sec} nature, no party ledger – check payee-wise TDS (Vch {vch.number}: {vch.narration[:60]})"))

    def _duplicates(self, rows: List[WorkRow]):
        """Same payee, date and amount is a duplicate only if the supplier invoice number is also the same
        (or missing). Different invoice numbers in Tally = separate bills, no issue."""
        seen: Dict[tuple, List[WorkRow]] = defaultdict(list)
        for r in rows:
            if r.kind not in ("bill", "covered"):
                continue
            k = (r.key, r.date, r.taxable)
            ref = r.reference.upper()
            for o in seen[k]:
                if o.vno == r.vno:
                    continue
                oref = o.reference.upper()
                if ref and oref and ref != oref:
                    continue          # different invoice numbers – genuine separate bills
                why = (f"same invoice no. '{ref}'" if ref and ref == oref else "invoice no. missing in Tally")
                self.review.append(ReviewPoint(
                    "Possible duplicate bill", r.party, r.date, r.taxable,
                    f"Same payee, date and amount in Vch {o.vno} and Vch {r.vno}; {why}"))
                r.basis.append(f"possible duplicate of Vch {o.vno} ({why})")
                break
            seen[k].append(r)

    def _payments_without_bills(self, payments, billed_keys, goods_billed):
        for ledger, items in payments.items():
            led = self.m.get(ledger)
            if not led.under("Sundry Creditors"):
                continue
            key = self.key_of(ledger)
            if key in billed_keys or key in goods_billed:
                continue       # a journal that only clears the ledger (e.g. year-end "zero out") is not a bill
            total = sum((a for _, a in items), D0)
            if total > Decimal("30000"):
                self.review.append(ReviewPoint(
                    "Payment without bill", ledger, items[0][0], total,
                    f"Paid {total:,.2f} in {len(items)} payment(s) but no bill booked – check nature & TDS"))

    def _narration_payees(self, pay_narr: List[tuple]):
        """UPI payments whose narration names a payee sharing no word with the ledger (e.g. a sub-contractor
        paid through a firm's ledger). Separate deductee? -> review."""
        found: Dict[tuple, List] = defaultdict(list)
        for ledger, date, amt, narr, vno in pay_narr:
            name = _upi_payee(narr)
            if not name or not self.m.get(ledger).under("Sundry Creditors"):
                continue
            led_words = set(norm_name(ledger).split()) | set(re.sub(r"[^A-Z ]", " ", ledger.upper()).split())
            words = [w for w in name.split() if len(w) >= 3]
            if words and not any(w[:4] == lw[:4] for w in words for lw in led_words if len(lw) >= 3):
                found[(ledger, name)].append((date, amt))
        for (ledger, name), items in found.items():
            total = sum((a for _, a in items), D0)
            self.review.append(ReviewPoint(
                "Other payee in narration", ledger, items[0][0], total,
                f"'{name}' named in {len(items)} payment(s) – separate deductee?"))

    def _pan_missing(self, rows: List[WorkRow]):
        seen = set()
        for r in rows:
            if r.applicable and r.tds_due > 0 and not self.pan_by_key.get(r.key) and r.key not in seen:
                seen.add(r.key)
                self.review.append(ReviewPoint("PAN not in Tally", r.party, r.date, r.tds_due,
                                               "Rate assumed; 20% applies u/s 206AA if payee really has no PAN"))


LINK_AHEAD_DAYS = 31


def _shift(d: str, days: int) -> str:
    import datetime as _dt
    try:
        return (_dt.datetime.strptime(d, "%Y%m%d") + _dt.timedelta(days=days)).strftime("%Y%m%d")
    except ValueError:
        return d


def _days(a: str, b: str) -> int:
    import datetime as _dt
    try:
        return abs((_dt.datetime.strptime(a, "%Y%m%d") - _dt.datetime.strptime(b, "%Y%m%d")).days)
    except ValueError:
        return 10 ** 6


_UPI_NOISE = {"UPI", "PAYMENT", "PAYMENTS", "FOR", "MATERIAL", "MATERIALS", "RENT", "PAID", "TO", "THE", "AND",
              "TILES", "ADVANCE", "CHQ", "DEP"}


def _upi_payee(narration: str) -> str:
    """Payee name written in a UPI narration ('UPI-NAME-handle-...' or '...-ref-NAME'), else ''."""
    n = re.sub(r"\s+", " ", (narration or "").upper()).strip()
    if not n.startswith("UPI"):
        return ""
    for seg in [x.strip() for x in n.split("-")][1:]:
        if re.fullmatch(r"[A-Z][A-Z .]{3,}", seg) and "XXX" not in seg:
            words = [w for w in seg.replace(".", " ").split() if w not in _UPI_NOISE]
            if words and sum(len(w) for w in words) >= 6:
                return " ".join(words)
    return ""


def rounding_tolerance(due: Decimal) -> Decimal:
    """TDS is rounded per entry, so a party total can drift a few rupees: allow max(Rs 1, 0.5%)."""
    return max(Decimal("1"), abs(due) * Decimal("0.005"))


def _dmy(d: str) -> str:
    return f"{d[6:8]}-{d[4:6]}-{d[:4]}" if d and len(d) == 8 else ""
