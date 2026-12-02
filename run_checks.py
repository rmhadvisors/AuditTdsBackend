"""Run every client folder in backend/input through the engine and the independent JSON check.

usage:  python run_checks.py            (all folders under input/ that hold Master.json + Transactions.json)
        python run_checks.py input/x    (one folder)

For each client it reports:
  * JSON check   – every voucher accounted for and TDS in Tally = TDS in the output (must be 0 problems)
  * open points  – things the engine could not decide by itself (section conflicts, TDS without section,
                   implied bases, s.197 lower rates, missing PAN …). These need a person, not a code change.
Exit code 1 if any JSON check fails – run it after every engine change and on every new client.
"""
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from app.engine import TDSEngine  # noqa: E402
from app.main import _overrides  # noqa: E402
from app.tally import parse_masters, parse_transactions  # noqa: E402

NEEDS_PERSON = ("Section differs from nature", "TDS without section", "TDS base not supported by bills",
                "Lower rate – s.197 certificate", "Year-end provision", "Other payee in narration",
                "Possible duplicate bill", "TDS reversal in Tally", "TDS liability written back")


def folders():
    if len(sys.argv) > 1:
        return [Path(a) for a in sys.argv[1:]]
    return sorted(p.parent for p in (HERE / "input").glob("*/Master.json") if (p.parent / "Transactions.json").exists())


def main():
    failed = 0
    for f in folders():
        out = subprocess.run([sys.executable, str(HERE / "verify_against_json.py"), str(f)], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", cwd=HERE,
                             env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
        text = out.stdout + out.stderr
        probs = re.search(r"PROBLEMS: (\d+)", text)
        tds = re.search(r"TDS BOOKED.*?JSON ([\d,.\-]+) \| output ([\d,.\-]+) -> (\w+)", text)
        n = int(probs.group(1)) if probs else -1
        print(f"\n=== {f.name}")
        if tds:
            print(f"  JSON check : TDS in Tally {tds.group(1)} | in output {tds.group(2)} -> {tds.group(3)}; problems {n}")
        else:
            print("  JSON check : could not run\n" + text[-800:])
        for line in text.splitlines():
            if line.strip().startswith("✗"):
                print("   ", line.strip())
        if n != 0:
            failed += 1

        ov = (f / "overrides.json").read_bytes() if (f / "overrides.json").exists() else None
        res = TDSEngine(parse_masters((f / "Master.json").read_bytes()),
                        parse_transactions((f / "Transactions.json").read_bytes()), _overrides(ov)).run()
        rem = Counter((r.remark or "").split(" –")[0] for r in res.rows)
        print(f"  rows       : {len(res.rows)}  " + ", ".join(f"{k} {v}" for k, v in rem.most_common()))
        pts = Counter(p.category for p in res.review if p.category in NEEDS_PERSON)
        if pts:
            print("  open points: " + ", ".join(f"{k} {v}" for k, v in pts.most_common()))
    print("\nRESULT:", "all JSON checks passed" if not failed else f"{failed} client(s) FAILED the JSON check")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
