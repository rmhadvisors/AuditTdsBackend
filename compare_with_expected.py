"""Compare the generated working with the manually prepared 'TDS Working format.xlsx'.

usage: python compare_with_expected.py [generated.xlsx] [expected.xlsx]
"""
import sys
from collections import defaultdict
from pathlib import Path

from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).parent))
from app.engine import TDSEngine, family, norm_name  # noqa: E402
from app.main import INPUT_DIR, OUTPUT_DIR, _overrides  # noqa: E402
from app.tally import parse_masters, parse_transactions  # noqa: E402


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def expected_rows(path):
    ws = load_workbook(path)["Actual Output"]
    out = []
    for r in range(5, ws.max_row + 1):
        dt, party, vt, gross, tax, rate, sec, h = [ws.cell(r, c).value for c in range(1, 9)]
        if not party:
            continue
        out.append(dict(row=r, date=dt.strftime("%Y%m%d") if dt else "", party=party, gross=num(gross),
                        taxable=num(tax) or 0, rate=num(rate), section=(sec or "NA"), h=num(h),
                        remark=ws.cell(r, 12).value))
    return out


def main():
    exp_path = Path(sys.argv[2]) if len(sys.argv) > 2 else OUTPUT_DIR / "TDS Working format.xlsx"
    res = TDSEngine(parse_masters((INPUT_DIR / "Master.json").read_bytes()),
                    parse_transactions((INPUT_DIR / "Transactions.json").read_bytes()), _overrides(None)).run()
    gen = defaultdict(list)
    for g in res.rows:
        gen[(g.date, norm_name(g.party))].append(g)
    used = set()
    ok = diff = missing = 0
    for e in expected_rows(exp_path):
        cands = [g for g in gen.get((e["date"], norm_name(e["party"])), []) if id(g) not in used]
        # pick the generated row whose gross / tds best fits
        def score(g):
            want_tds = e["section"] == "NA" or bool(e["h"] and e["gross"] and abs(e["h"] - e["gross"]) < 1)
            same_kind = g.kind.startswith("tds") == want_tds
            return (0 if same_kind else 1, abs(float(g.gross) - (e["gross"] or 0)))
        g = min(cands, key=score) if cands else None
        if g is None:
            missing += 1
            print(f"MISSING  r{e['row']:<3} {e['date']} {e['party'][:38]:38} gross={e['gross']} tax={e['taxable']}")
            continue
        used.add(id(g))
        issues = []
        if abs(float(g.taxable) - e["taxable"]) > 1:
            issues.append(f"taxable {e['taxable']:,.0f} vs {float(g.taxable):,.0f}")
        es, gs = family(e["section"]) if e["section"] != "NA" else "NA", family(g.section) or "NA"
        if es != gs:
            issues.append(f"section {es} vs {gs}")
        er = e["rate"] or 0
        gr = float(g.rate or 0) if g.applicable else 0
        if abs(er - gr) > 1e-6:
            issues.append(f"rate {er:.2%} vs {gr:.2%}")
        if issues:
            diff += 1
            print(f"DIFF     r{e['row']:<3} {e['date']} {e['party'][:38]:38} " + "; ".join(issues)
                  + f"   | exp: {e['remark']} | gen: {g.remark}")
        else:
            ok += 1
    extra = [g for rows in gen.values() for g in rows if id(g) not in used]
    print(f"\nexpected rows: {ok + diff + missing}  identical: {ok}  different: {diff}  missing: {missing}")
    print(f"generated rows not in expected sheet: {len(extra)}")
    for g in sorted(extra, key=lambda g: g.date):
        print(f"  EXTRA  {g.date} {g.party[:38]:38} {g.vtype:12} tax={float(g.taxable):>12,.0f} "
              f"sec={g.section or 'NA':8} tally={float(g.tds_tally):>9,.0f} due={float(g.tds_due):>9,.0f} {g.remark}")


if __name__ == "__main__":
    main()
