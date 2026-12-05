"""FastAPI entry point.

Run:  uvicorn app.main:app --reload      (from the backend folder)
Docs: http://127.0.0.1:8000/docs
"""
from __future__ import annotations

import datetime as dt
import json
import re
import os
import secrets
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.engine import Result, TDSEngine
from app.report import build_workbook
from app.tally import parse_masters, parse_transactions

BASE = Path(__file__).resolve().parent.parent
INPUT_DIR = BASE / "input"
OUTPUT_DIR = BASE / "output"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# built frontend repo, cloned next to this one (…/backend and …/frontend); override with AUDITTDS_FRONTEND_DIST
FRONTEND_DIST = Path(os.getenv("AUDITTDS_FRONTEND_DIST") or BASE.parent / "frontend" / "dist")

MAX_UPLOAD = int(os.getenv("AUDITTDS_MAX_UPLOAD_MB", "1024")) * 1024 * 1024   # per file, default 1 GB
KEEP_DAYS = float(os.getenv("AUDITTDS_KEEP_DAYS", "7"))                       # generated Excel kept this long
# Only needed when the frontend is served from another origin (e.g. Vite on :5173 without its proxy).
# Comma-separated, e.g. "https://tds.example.com". Empty = same-origin only.
ORIGINS = [o.strip() for o in os.getenv("AUDITTDS_CORS_ORIGINS", "").split(",") if o.strip()]

app = FastAPI(title="Audit TDS", version="1.0.0")
if ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "POST"], allow_headers=["*"],
                       expose_headers=["Content-Disposition", "X-Summary"])


def _cleanup_output() -> None:
    """Delete generated workings older than KEEP_DAYS (client data must not pile up on the server)."""
    if not OUTPUT_DIR.exists():
        return
    cutoff = time.time() - KEEP_DAYS * 86400
    for f in OUTPUT_DIR.glob("TDS_Working_*.xlsx"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:          # open in Excel / already gone
            pass


@app.on_event("startup")
def _startup():
    _cleanup_output()


def _out_name() -> str:
    """Unguessable file name: the download URL is the only key to a client's working."""
    return f"TDS_Working_{dt.datetime.now():%Y%m%d_%H%M%S}_{secrets.token_urlsafe(12)}.xlsx"


async def _read(f: Optional[UploadFile], label: str) -> Optional[bytes]:
    if f is None:
        return None
    if f.size is not None and f.size > MAX_UPLOAD:
        raise HTTPException(413, f"{label} is larger than {MAX_UPLOAD // 1048576} MB")
    data = await f.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, f"{label} is larger than {MAX_UPLOAD // 1048576} MB")
    return data


def _overrides(raw: Optional[bytes]) -> dict:
    if raw:
        return json.loads(raw.decode("utf-8-sig"))
    f = INPUT_DIR / "overrides.json"
    return json.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else {}


def _run(master: bytes, trans: bytes, overrides: dict):
    try:
        masters = parse_masters(master)
        vouchers = parse_transactions(trans)
    except ValueError as e:
        raise HTTPException(400, f"Invalid Tally JSON: {e}")
    if not masters.ledgers:
        raise HTTPException(400, "Master file has no ledgers – did you upload Transactions as Master?")
    if not vouchers:
        raise HTTPException(400, "Transactions file has no vouchers")
    res = TDSEngine(masters, vouchers, overrides).run()
    xlsx = build_workbook(res, title="TDS Working")
    return res, xlsx


def _stats(res: Result) -> dict:
    from collections import Counter
    c = Counter(r.remark for r in res.rows)
    return {
        "period": {"from": res.period[0], "to": res.period[1]},
        "rows": len(res.rows),
        "tds_as_per_tally": float(sum(r.tds_tally for r in res.rows)),
        "tds_to_be_deducted": float(sum(r.tds_due for r in res.rows)),
        "remarks": dict(c),
        "review_points": len(res.review),
        "short_or_not_deducted": sum(1 for r in res.rows if (r.remark or "").startswith(("Short", "TDS applicable"))),
    }


@app.get("/health")
@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/process")
async def process(master: UploadFile = File(..., description="Tally Master.json"),
                  transactions: UploadFile = File(..., description="Tally Transactions.json"),
                  overrides: Optional[UploadFile] = File(None, description="overrides.json, optional")):
    """Upload the Tally JSONs; returns the TDS working Excel (also saved in backend/output)."""
    m, t, o = await _read(master, "Master.json"), await _read(transactions, "Transactions.json"),         await _read(overrides, "overrides.json")
    res, xlsx = await run_in_threadpool(_run, m, t, _overrides(o))
    name = _out_name()
    OUTPUT_DIR.mkdir(exist_ok=True)
    _cleanup_output()
    (OUTPUT_DIR / name).write_bytes(xlsx)
    summary = quote(json.dumps(_stats(res)))
    return Response(xlsx, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                    "X-Summary": summary})


@app.post("/api/process-local")
def process_local():
    """Run on backend/input/Master.json + Transactions.json (+ overrides.json if present)."""
    m, t = INPUT_DIR / "Master.json", INPUT_DIR / "Transactions.json"
    if not (m.exists() and t.exists()):
        raise HTTPException(404, "Put Master.json and Transactions.json in backend/input")
    res, xlsx = _run(m.read_bytes(), t.read_bytes(), _overrides(None))
    OUTPUT_DIR.mkdir(exist_ok=True)
    name = "TDS_Working_generated.xlsx"
    note = ""
    try:
        (OUTPUT_DIR / name).write_bytes(xlsx)
    except PermissionError:                      # file is open in Excel: save a timestamped copy instead
        note = f"{name} is open in Excel; saved a new copy instead"
        name = f"TDS_Working_{dt.datetime.now():%Y%m%d_%H%M%S}.xlsx"
        (OUTPUT_DIR / name).write_bytes(xlsx)
    return {"file": name, "download": f"/api/download/{name}", "note": note, **_stats(res)}


def _safe_name(s: str) -> str:
    """Keep a download name readable but harmless: letters, digits, spaces and . - _ & ( ) only."""
    s = re.sub(r"[^\w .&()-]+", " ", s or "", flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip(" .")[:120]


def _fy(period_from: str) -> str:
    """'20250401' -> 'FY 2025-26' (Indian financial year April–March)."""
    if len(period_from) != 8:
        return ""
    y, mth = int(period_from[:4]), int(period_from[4:6])
    start = y if mth >= 4 else y - 1
    return f"FY {start}-{(start + 1) % 100:02d}"


_ENTITY_WORDS = {
    "private", "pvt", "pvt.", "limited", "ltd", "ltd.", "llp", "opc", "inc", "co", "co.", "company",
    "corporation", "corp", "enterprises", "enterprise", "traders", "trading", "industries", "and", "&",
    "sons", "brothers", "bros", "associates", "agencies", "agency", "the", "(india)", "india",
}


def _client_prefix(client: str) -> str:
    """'ABC Private Limited' -> 'ABC', 'M M Enterprises' -> 'MM': drop the business-type words,
    join single-letter initials. Falls back to the first word if nothing is left."""
    words = _safe_name(client).split()
    if not words:
        return ""
    core = [w for w in words if w.lower().strip("().,") not in _ENTITY_WORDS and w.lower() not in _ENTITY_WORDS]
    core = core or words[:1]
    if all(len(w.strip(".")) == 1 for w in core):          # initials: 'M M' -> 'MM'
        return "".join(w.strip(".") for w in core).upper()
    out, buf = [], ""
    for w in core:                                       # 'A B C Infra' -> 'ABC Infra'
        if len(w.strip(".")) == 1:
            buf += w.strip(".").upper()
        else:
            if buf:
                out.append(buf)
                buf = ""
            out.append(w)
    if buf:
        out.append(buf)
    return " ".join(out)


_MON = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _period_label(p_from: str, p_to: str) -> str:
    """Name the span the vouchers cover, by month:
    whole FY -> 'FY 2025-26'; a quarter -> 'Q2 FY 2025-26'; one month -> 'Jun 2025';
    other spans -> 'Apr-Aug 2025' or 'Nov 2025-Feb 2026'."""
    if len(p_from) != 8:
        return ""
    if len(p_to) != 8:
        return _fy(p_from)
    y1, m1, y2, m2 = int(p_from[:4]), int(p_from[4:6]), int(p_to[:4]), int(p_to[4:6])
    fy1, fy2 = _fy(p_from), _fy(p_to)
    fm1, fm2 = (m1 - 4) % 12, (m2 - 4) % 12            # month index inside the FY: Apr = 0 ... Mar = 11
    if fy1 == fy2:
        if fm1 == 0 and fm2 == 11:
            return fy1
        if fm1 % 3 == 0 and fm2 == fm1 + 2:
            return f"Q{fm1 // 3 + 1} {fy1}"
    elif fm1 == 0 and fm2 == 11:                       # several whole FYs: 'FY 2024-25 to 2025-26'
        return f"{fy1} to {fy2[3:]}"
    if (y1, m1) == (y2, m2):
        return f"{_MON[m1 - 1]} {y1}"
    if y1 == y2:
        return f"{_MON[m1 - 1]}-{_MON[m2 - 1]} {y1}"
    return f"{_MON[m1 - 1]} {y1}-{_MON[m2 - 1]} {y2}"


def _download_name(client: str, period_from: str, period_to: str = "") -> str:
    """'TDS Working - MM - FY 2025-26.xlsx' (client prefix and period left out when not known)."""
    parts = ["TDS Working", _client_prefix(client), _period_label(period_from, period_to)]
    return " - ".join(p for p in parts if p) + ".xlsx"


@app.get("/api/download/{name}")
def download(name: str, as_name: Optional[str] = Query(None, alias="as")):
    """The stored file keeps its unguessable name; `as` is the readable name the browser saves it under."""
    p = (OUTPUT_DIR / name).resolve()
    if p.parent != OUTPUT_DIR.resolve() or not p.exists():
        raise HTTPException(404, "File not found")
    nice = _safe_name(as_name or "")
    nice = (nice if nice.lower().endswith(".xlsx") else f"{nice}.xlsx") if nice else name
    return FileResponse(p, media_type=XLSX, filename=nice)


# ---------------------------------------------------------------------------------------------- dashboard API
def _f(x) -> float:
    return float(x or 0)


def _analyse_payload(engine: TDSEngine, res: Result, vouchers, name: str, client: str = "") -> dict:
    """Everything the web dashboard shows: totals, section table, issues, review points, JSON check."""
    from collections import Counter, defaultdict
    from app.engine import family
    from app.report import REVIEW

    live = [r for r in res.rows if r.applicable and r.kind != "covered"]
    tally = sum(r.tds_tally for r in res.rows if r.kind != "tds_reversal")
    reversals = -sum(r.tds_tally for r in res.rows if r.kind == "tds_reversal")
    due = sum(r.tds_due for r in live)
    short = sum(max(r.tds_due - r.tds_tally, 0) for r in live)
    excess = sum(max(r.tds_tally - r.tds_due, 0) for r in live)

    sec = defaultdict(lambda: {"base": 0.0, "tally": 0.0, "due": 0.0, "rows": 0})
    for r in res.rows:
        if r.section and r.kind != "tds_reversal" and (r.applicable or r.tds_tally):
            s = sec[family(r.section)]
            s["rows"] += 1
            s["tally"] += _f(r.tds_tally)
            if r.applicable and r.kind != "covered":
                s["base"] += _f(r.due_base)
                s["due"] += _f(r.tds_due)

    bad = ("Short", "TDS applicable", "Excess", "Lower rate")
    issues = [{
        "date": r.date, "party": r.party, "vno": r.vno, "vtype": r.vtype, "section": r.section,
        "rate": _f(r.rate) * 100 if r.rate is not None else None, "base": _f(r.due_base or r.taxable),
        "tally": _f(r.tds_tally), "due": _f(r.tds_due), "diff": _f(r.tds_due - r.tds_tally),
        "remark": r.remark, "basis": "; ".join(r.basis),
    } for r in sorted(res.rows, key=lambda r: (r.date, r.party)) if (r.remark or "").startswith(bad)]

    groups: dict = {}
    for p in res.review:
        g = groups.setdefault((p.category, p.party), {"category": p.category, "party": p.party, "entries": 0,
                                                      "amount": 0.0, "detail": p.detail})
        g["entries"] += 1
        g["amount"] += _f(p.amount)
    review = []
    for g in sorted(groups.values(), key=lambda g: (REVIEW.get(g["category"], (9,))[0], -g["amount"])):
        order, label, todo = REVIEW.get(g["category"], (9, g["category"], ""))
        review.append({**g, "label": label, "todo": todo, "priority": "high" if order <= 3 else
                       "medium" if order <= 5 else "low"})

    # independent reconciliation: TDS ledgers in the books (non-bank vouchers) vs TDS carried in the working
    books = 0
    for v in vouchers:
        kinds = [engine.kind_of(l.ledger) for l in v.lines]
        if v.vtype.upper() in ("PAYMENT", "RECEIPT", "CONTRA") or "BANK" in kinds:
            continue
        books += sum(-l.dr for l, k in zip(v.lines, kinds) if k == "TDS")
    carried = sum(r.tds_tally for r in res.rows)
    # TDS ledgers debited without a payee (old TDS payable written back to P&L): not a deduction, so kept out of
    # the comparison and listed on their own (they are also a review point)
    adj = [{"date": p.date, "ledger": p.party, "amount": -_f(p.amount), "detail": p.detail}
           for p in res.review if p.category == "TDS liability written back"]
    books_net = books - sum(Decimal(str(a["amount"])) for a in adj)
    nice = _download_name(client, res.period[0], res.period[1])

    return {
        "file": nice, "client": client,
        "download": f"/api/download/{name}?as={quote(nice)}",
        "period": {"from": res.period[0], "to": res.period[1]},
        "vouchers": len(vouchers), "rows": len(res.rows),
        "totals": {"tally": _f(tally), "reversals": _f(reversals), "due": _f(due), "short": _f(short),
                   "excess": _f(excess)},
        "check": {"books": _f(books_net), "working": _f(carried), "ok": abs(books_net - carried) < 1,
                  "diff": _f(carried - books_net), "adjustments": adj},
        "sections": [{"section": k, **v} for k, v in sorted(sec.items())],
        "remarks": dict(Counter((r.remark or "").split(" –")[0] for r in res.rows).most_common()),
        "issues": issues,
        "review": review,
    }


def _analyse_sync(m: bytes, t: bytes, o: Optional[bytes], client: str = "") -> dict:
    try:
        masters = parse_masters(m)
        vouchers = parse_transactions(t)
    except ValueError as e:
        raise HTTPException(400, f"Invalid Tally JSON: {e}")
    if not masters.ledgers:
        raise HTTPException(400, "Master file has no ledgers – did you upload Transactions as Master?")
    if not vouchers:
        raise HTTPException(400, "Transactions file has no vouchers – did you upload Master as Transactions?")
    try:
        ov = _overrides(o)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"overrides.json is not valid JSON: {e}")
    engine = TDSEngine(masters, vouchers, ov)
    res = engine.run()
    client = _safe_name(client)
    xlsx = build_workbook(res, title=f"TDS Working – {client}" if client else "TDS Working")
    name = _out_name()
    OUTPUT_DIR.mkdir(exist_ok=True)
    _cleanup_output()
    (OUTPUT_DIR / name).write_bytes(xlsx)
    return _analyse_payload(engine, res, vouchers, name, client)


@app.post("/api/analyse")
async def analyse(master: UploadFile = File(..., description="Tally Master.json"),
                  transactions: UploadFile = File(..., description="Tally Transactions.json"),
                  overrides: Optional[UploadFile] = File(None, description="overrides.json, optional"),
                  client: Optional[str] = Form(None, description="client name for the download, optional")):
    """Upload the Tally JSONs; saves the Excel in backend/output and returns the dashboard data as JSON.
    The heavy work runs in a worker thread so one large client does not block other requests."""
    m = await _read(master, "Master.json")
    t = await _read(transactions, "Transactions.json")
    o = await _read(overrides, "overrides.json")
    return await run_in_threadpool(_analyse_sync, m, t, o, client or "")


# ---------------------------------------------------------------------------------------------- built frontend
# In production the React build (frontend/dist) is served from here, so one process serves the whole app.
if FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
