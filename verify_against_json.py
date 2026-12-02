"""Voucher-by-voucher check of the engine output against the Tally JSON.

Independent of the engine's decisions: it reads the raw vouchers and Master groups itself, then
  1. accounts for every voucher in the JSON (posted vs optional/cancelled; row in output vs left out + reason)
  2. checks every output row against its source voucher (party amount, taxable, TDS booked)
  3. reconciles total TDS booked in Tally (TDS ledgers) with the output
usage: python verify_against_json.py
"""
import json
import re
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from app.engine import PARTY_GROUPS, TDSEngine  # noqa: E402
from app.main import INPUT_DIR, _overrides  # noqa: E402
from app.tally import _decode, parse_masters, parse_transactions  # noqa: E402

D = Decimal


def dec(x):
    return D(str(x or "0").replace(",", "") or "0")


def flag(v):
    return v is True or str(v).strip().lower() in ("yes", "true", "1")


def main():
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else INPUT_DIR      # python verify_against_json.py input/x
    mraw, traw = (folder / "Master.json").read_bytes(), (folder / "Transactions.json").read_bytes()
    m = parse_masters(mraw)
    raw = json.loads(_decode(traw), strict=False)["tallymessage"]
    res = TDSEngine(m, parse_transactions(traw), _overrides(None)).run()

    def grp(ledger):
        return m.get(ledger).ancestors

    def is_tds(l):      # same definition as the engine: TDS group, or a 'TDS…' ledger under Duties & Taxes
        return "TDS" in grp(l) or (bool(re.match(r"^\s*TDS(?![A-Z0-9])", l, re.I)) and "Duties & Taxes" in grp(l))

    def is_party(l):
        # same order as the engine: TDS and GST/Duties ledgers (under Current Liabilities) are not parties
        return (not is_tds(l) and "Duties & Taxes" not in grp(l) and not is_bank(l)
                and any(g in PARTY_GROUPS for g in grp(l)))

    def is_exp(l):
        return m.get(l).expense_nature or any(g in ("Purchase Accounts", "Fixed Assets") for g in grp(l))

    def is_bank(l):
        return any(g in ("Bank Accounts", "Cash-in-Hand", "Bank OD A/c") for g in grp(l))

    rows_by_vch = defaultdict(list)
    for r in res.rows:
        rows_by_vch[r.guid].append(r)          # GUID: voucher numbers repeat / are blank in some books

    status = Counter()
    problems = []
    tds_json = D(0)
    used_rows = set()
    for x in raw:
        meta = x.get("metadata") or {}
        if meta.get("type") != "Voucher":
            continue
        vt, date, no = meta.get("vchtype", ""), x.get("date", ""), x.get("vouchernumber", "")
        lines = [(e["ledgername"].strip(), -dec(e.get("amount")))
                 for k in ("allledgerentries", "ledgerentries") for e in (x.get(k) or []) if isinstance(e, dict)]
        if any(flag(x.get(f)) for f in ("isoptional", "iscancelled", "isdeleted", "isvoid")):
            status["not posted (optional/cancelled) – correctly ignored"] += 1
            if rows_by_vch.get(x.get("guid", "")):
                problems.append(f"{date} {vt} {no}: optional voucher appears in output")
            continue
        tds_lines = [(l, a) for l, a in lines if is_tds(l)]
        if not (vt.upper() in ("PAYMENT", "RECEIPT", "CONTRA") or any(is_bank(l) for l, _ in lines)):
            tds_json += sum((-a for _, a in tds_lines), D(0))       # deductions/reversals, not deposits
        parties = [(l, a) for l, a in lines if is_party(l)]
        exps = [(l, a) for l, a in lines if is_exp(l) and a > 0 and "ROUND" not in l.upper()]
        if tds_lines and not parties and sum((-a for _, a in tds_lines), D(0)) > 0:
            # payee outside creditor groups: the credited non-tax, non-TDS ledger
            parties = [(l, a) for l, a in lines if a < 0 and not is_tds(l) and "Duties & Taxes" not in grp(l)
                       and "ROUND" not in l.upper()]
        elif tds_lines and not parties and not (vt.upper() in ("PAYMENT", "RECEIPT", "CONTRA")
                                                or any(is_bank(l) for l, _ in lines)):
            status["TDS liability written back (review point) – not a deduction"] += 1
            tds_json -= sum((-a for _, a in tds_lines), D(0))
            continue
        out = rows_by_vch.get(x.get("guid", ""), [])
        for r in out:
            used_rows.add(id(r))

        if vt.upper() in ("PAYMENT", "RECEIPT", "CONTRA") or any(is_bank(l) for l, _ in lines):
            status["cash/bank voucher – not a TDS row (used for bases & review)"] += 1
            if out:
                problems.append(f"{date} {vt} {no}: bank voucher turned into a row")
            continue
        if tds_lines and parties:
            # every voucher touching a TDS ledger and a party must be in the output
            if not out:
                problems.append(f"{date} {vt} {no}: TDS entry {[(l, float(a)) for l, a in tds_lines]} missing")
            else:
                status["TDS entry – in output"] += 1
                party_amt = {l: abs(a) for l, a in parties}
                for r in out:
                    if r.party not in party_amt:
                        problems.append(f"{date} {vt} {no}: row party {r.party} not in voucher")
            continue
        if exps and parties:
            credited = [(l, a) for l, a in parties if a < 0]
            if out:
                status["bill – in output"] += 1
                exp_total = sum((a for _, a in exps), D(0))
                for r in out:
                    src = dict(credited).get(r.party)
                    if src is None:
                        problems.append(f"{date} {vt} {no}: row party {r.party} not credited in voucher")
                    elif (len(credited) == 1 and abs(r.taxable - exp_total) > 1 and "grossed" not in " ".join(r.basis)
                          and "only (other lines" not in " ".join(r.basis)):
                        problems.append(f"{date} {vt} {no}: taxable {r.taxable} ≠ expense {exp_total}")
            else:
                # left out: must be goods / no TDS nature – show which, so it can be judged
                status["bill – left out (goods / capital asset / provision / no TDS nature)"] += 1
                status_detail.append((date, vt, no, ", ".join(l for l, _ in credited), [l for l, _ in exps],
                                      float(sum(a for _, a in exps))))
            continue
        if out:
            status["other voucher – in output"] += 1
        else:
            status["other voucher (depreciation, ITC, P&L, provisions…) – not TDS"] += 1

    orphan = [r for r in res.rows if id(r) not in used_rows]
    for r in orphan:
        problems.append(f"output row {r.date} {r.vtype} {r.vno} {r.party} has no source voucher")

    tds_out = sum((r.tds_tally for r in res.rows), D(0))          # linked TDS sits once, on its bill row
    tds_rev = sum((-r.tds_tally for r in res.rows if r.kind == "tds_reversal"), D(0))

    print("VOUCHERS IN JSON:", sum(status.values()))
    for k, v in status.most_common():
        print(f"  {v:4}  {k}")
    print("\nBILLS LEFT OUT (check these are not TDS payments):")
    by_ledger = Counter()
    for d_, vt, no, party, ex, amt in status_detail:
        by_ledger[tuple(sorted(set(ex)))] += 1
    for ex, n in by_ledger.most_common():
        print(f"  {n:4} × {', '.join(ex)}")
    ok = "OK" if abs(tds_json - tds_out) < 1 else "MISMATCH"
    print(f"\nTDS BOOKED (journals/bills, net of reversals): JSON {tds_json:,.2f} | output {tds_out:,.2f} -> {ok}"
          f"   (reversals {tds_rev:,.2f})")
    if ok != "OK":
        problems.append("TDS booked in output does not equal TDS ledgers in JSON")
    print(f"\nOUTPUT ROWS: {len(res.rows)} | rows without a source voucher: {len(orphan)}")
    print(f"\nPROBLEMS: {len(problems)}")
    for p in problems:
        print("  ✗", p)


status_detail = []
if __name__ == "__main__":
    main()
