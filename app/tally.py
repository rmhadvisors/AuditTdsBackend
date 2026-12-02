"""Read Tally JSON exports (Master + Transactions) into plain objects.

Tally exports are usually UTF-16 with a BOM; UTF-8 is accepted too.
In the export, a negative ledger amount is a DEBIT. Here `dr` is positive for a debit and negative for a credit.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional, Union

PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")


def _decode(raw: bytes) -> str:
    """UTF-16/32 with or without BOM, UTF-8 (with or without BOM), else cp1252/latin-1."""
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8")
    if raw[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        return raw.decode("utf-32")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    if len(raw) >= 4 and raw[1:4] == b"\x00\x00\x00":
        return raw.decode("utf-32-le")
    if len(raw) >= 4 and raw[0:3] == b"\x00\x00\x00":
        return raw.decode("utf-32-be")
    if len(raw) >= 2 and raw[1] == 0:
        return raw.decode("utf-16-le")
    if len(raw) >= 2 and raw[0] == 0:
        return raw.decode("utf-16-be")
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("Cannot decode file (expected UTF-16 or UTF-8 Tally JSON)")


def _lower_keys(o):
    """XML-to-JSON exports use UPPERCASE keys and '.LIST' suffixes; normalise to the Tally Prime JSON shape."""
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            k2 = k.lower()
            if k2.endswith(".list"):
                k2 = k2[:-5]
                if isinstance(v, dict):
                    v = [v]
            out[k2] = _lower_keys(v)
        return out
    if isinstance(o, list):
        return [_lower_keys(x) for x in o]
    return o


_WRAPPERS = {"voucher": "Voucher", "ledger": "Ledger", "group": "Group"}


def _unwrap(m: dict) -> List[dict]:
    """{'VOUCHER': {...}} style message -> Tally Prime style object with metadata.type / name."""
    if "metadata" in m:
        return [m]
    out = []
    for key, typ in _WRAPPERS.items():
        objs = m.get(key)
        for o in (objs if isinstance(objs, list) else [objs] if isinstance(objs, dict) else []):
            md = {"type": typ, "name": o.get("name") or o.get("@name") or ""}
            if typ == "Voucher":
                md["vchtype"] = o.get("vouchertypename") or o.get("@vchtype") or ""
            out.append({**o, "metadata": md})
    return out


def load_messages(content: Union[bytes, str]) -> List[dict]:
    text = _decode(content) if isinstance(content, (bytes, bytearray)) else content
    data = _lower_keys(json.loads(text, strict=False))
    if isinstance(data, dict) and "envelope" in data:
        data = data["envelope"]
        data = (((data.get("body") or {}).get("importdata") or {}).get("requestdata") or {}) or data
    if isinstance(data, dict):
        data = data.get("tallymessage") or [data]
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("Unrecognised Tally JSON structure: no 'tallymessage' list")
    out: List[dict] = []
    for m in data:
        if isinstance(m, dict):
            out.extend(_unwrap(m))
    return out


def _s(v) -> str:
    return (v or "").strip() if isinstance(v, str) else ""


def _flag(v) -> bool:
    """Tally booleans arrive as true/false, 'Yes'/'No' or 'True'/'False'."""
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("yes", "true", "1")


def _dec(v) -> Decimal:
    try:
        return Decimal(str(v).replace(",", "").strip() or "0")
    except Exception:
        return Decimal("0")


# ----------------------------------------------------------------------------------------------- masters
@dataclass
class Ledger:
    name: str
    parent: str
    pan: str = ""
    deductee_type: str = ""
    tds_category: str = ""
    ancestors: List[str] = field(default_factory=list)   # parent chain up to the primary group
    expense_nature: bool = False   # primary group is a debit-nature P&L group (survives renamed groups)

    def under(self, *groups: str) -> bool:
        g = {x.upper() for x in groups}
        return any(a.upper() in g for a in self.ancestors)


@dataclass
class Masters:
    ledgers: Dict[str, Ledger]
    groups: Dict[str, str]                                 # group -> parent

    def get(self, name: str) -> Ledger:
        led = self.ledgers.get(name) or self.ledgers.get(name.strip())
        if led is None:                                    # ledger missing from master: unknown, no groups
            led = Ledger(name=name, parent="", ancestors=[])
        return led


def parse_masters(content: Union[bytes, str]) -> Masters:
    groups: Dict[str, str] = {}
    expense_group: Dict[str, bool] = {}   # group -> revenue (P&L) + debit nature, per Tally's own flags
    raw_ledgers: List[dict] = []
    for m in load_messages(content):
        typ = (m.get("metadata") or {}).get("type")
        name = _s((m.get("metadata") or {}).get("name")) or _s(m.get("name"))
        if typ == "Group":
            groups[name] = _s(m.get("parent"))
            expense_group[name] = _flag(m.get("isrevenue")) and _flag(m.get("isdeemedpositive"))
        elif typ == "Ledger":
            raw_ledgers.append(m)

    def chain(start: str) -> List[str]:
        out, seen, cur = [], set(), start
        while cur and cur not in seen:
            seen.add(cur)
            out.append(cur)
            cur = groups.get(cur, "")
        return out

    ledgers: Dict[str, Ledger] = {}
    for m in raw_ledgers:
        name = _s((m.get("metadata") or {}).get("name"))
        parent = _s(m.get("parent"))
        pan = _s(m.get("incometaxnumber")).upper()
        if not PAN_RE.match(pan):
            # no PAN field: take it from the ledger's GSTIN (characters 3-12 of a GSTIN are the PAN)
            for g in reversed(m.get("ledgstregdetails") or []):
                gst = _s(g.get("gstin")).upper() if isinstance(g, dict) else ""
                if len(gst) == 15 and PAN_RE.match(gst[2:12]):
                    pan = gst[2:12]
                    break
        cat = ""
        for c in m.get("tdscategorydetails") or []:
            if isinstance(c, dict) and _s(c.get("categoryname")):
                cat = _s(c.get("categoryname"))          # last dated entry wins
        anc = chain(parent)
        ledgers[name] = Ledger(
            name=name, parent=parent,
            pan=pan if PAN_RE.match(pan) else "",
            deductee_type=_s(m.get("tdsdeducteetype")),
            tds_category=cat,
            ancestors=anc,
            expense_nature=bool(anc) and expense_group.get(anc[-1], False),
        )
    return Masters(ledgers=ledgers, groups=groups)


# ----------------------------------------------------------------------------------------------- vouchers
@dataclass
class Line:
    ledger: str
    dr: Decimal          # + debit, - credit


@dataclass
class Voucher:
    date: str            # YYYYMMDD
    vtype: str
    number: str
    narration: str
    lines: List[Line]
    guid: str = ""
    reference: str = ""     # supplier invoice / bill number
    party_ledger: str = ""  # partyledgername
    party_gstin: str = ""   # party GSTIN on the voucher (characters 3-12 are the PAN)


def parse_transactions(content: Union[bytes, str]) -> List[Voucher]:
    out: List[Voucher] = []
    for m in load_messages(content):
        meta = m.get("metadata") or {}
        if meta.get("type") != "Voucher":
            continue
        # Optional (memorandum), cancelled, deleted and void vouchers are not posted to the books in Tally
        if any(_flag(m.get(f)) for f in ("isoptional", "iscancelled", "isdeleted", "isvoid")):
            continue
        lines: List[Line] = []
        for key in ("allledgerentries", "ledgerentries"):
            for e in m.get(key) or []:
                if isinstance(e, dict) and _s(e.get("ledgername")):
                    lines.append(Line(_s(e.get("ledgername")), -_dec(e.get("amount"))))
        # inventory vouchers: the purchase/sales ledger sits inside accountingallocations
        for inv in m.get("allinventoryentries") or m.get("inventoryentries") or []:
            if not isinstance(inv, dict):
                continue
            for a in inv.get("accountingallocations") or []:
                if isinstance(a, dict) and _s(a.get("ledgername")):
                    lines.append(Line(_s(a.get("ledgername")), -_dec(a.get("amount"))))
        if not lines:
            continue
        out.append(Voucher(
            date=_s(m.get("date")),
            vtype=_s(meta.get("vchtype")) or _s(m.get("vouchertypename")),
            number=_s(m.get("vouchernumber")),
            narration=_s(m.get("narration")),
            lines=lines,
            guid=_s(m.get("guid")),
            reference=_s(m.get("reference")),
            party_ledger=_s(m.get("partyledgername")),
            party_gstin=_s(m.get("partygstin")).upper(),
        ))
    out.sort(key=lambda v: (v.date, v.vtype, v.number))
    return out
