"""The BIRA master project sheet: loading it, and matching its rows to the projects already in the register.

Used by both apps: PreQue's Unified Projects table and the deck app's Project list hold the same projects, so one
matching routine decides, for every row of the sheet, which existing project it describes (update that one) or
that it is new (add it). Nothing in the sheet is dropped.

Sheet columns: Sector | Project Name | Sq. Ft. / Capacity | Location | Scope of Work | Type of Project | Value (Rs Cr) | Remarks
"""
import re
from typing import Dict, List, Optional

import openpyxl

SOURCE_LABEL = "Master data for projects BIRA.xlsx"

STOP = {"ltd", "limited", "pvt", "private", "india", "the", "and", "of", "by", "at", "co", "inc", "llp", "corp", "company",
        "phase", "floor", "st", "nd", "tower", "towers", "park", "hotel", "hotels", "centre", "center"}

CITY_WORDS = [("bengaluru", "Bengaluru"), ("bangalore", "Bengaluru"), ("mumbai", "Mumbai"), ("navi mumbai", "Navi Mumbai"),
              ("pune", "Pune"), ("hyderabad", "Hyderabad"), ("chennai", "Chennai"), ("delhi", "Delhi"), ("noida", "Delhi"),
              ("gurugram", "Delhi"), ("gurgaon", "Delhi"), ("lucknow", "Lucknow"), ("thane", "Mumbai"), ("goa", "Goa"),
              ("gujarat", "Gujarat"), ("vadodara", "Vadodara"), ("alibaug", "Alibaug"), ("hosur", "Hosur"),
              ("sambhajinagar", "Sambhajinagar"), ("bkc", "Mumbai"), ("powai", "Mumbai"), ("mahim", "Mumbai"),
              ("kalwa", "Mumbai"), ("colaba", "Mumbai"), ("worli", "Mumbai"), ("goregaon", "Mumbai"),
              ("churchgate", "Mumbai"), ("chandivali", "Mumbai"), ("baner", "Pune"), ("kharadi", "Pune"),
              ("hinjewadi", "Pune"), ("magarpatta", "Pune"), ("koregaon", "Pune"), ("bodhgaya", "Bodhgaya")]

SECTOR_FIX = {"commerical": "Commercial"}   # typo in the sheet


def _s(v) -> Optional[str]:
    if v is None:
        return None
    t = re.sub(r"\s+", " ", str(v).replace("\xa0", " ")).strip()
    return t or None


def toks(text: str) -> set:
    t = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    return {w for w in t.split() if w not in STOP and (len(w) > 1 or w.isdigit())}


def city_of(location: str) -> Optional[str]:
    low = (location or "").lower()
    for key, city in CITY_WORDS:
        if re.search(r"\b" + re.escape(key) + r"\b", low):
            return city
    return None


def load_master(path: str) -> List[Dict]:
    """One dict per non-empty row, every column kept as written (typo in the sector name aside)."""
    ws = openpyxl.load_workbook(path, data_only=True)["Master"]
    out = []
    for n, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not any(v not in (None, "") for v in row):
            continue
        sector, name, cap, loc, scope, ptype, value, remarks = (list(row) + [None] * 8)[:8]
        name = _s(name)
        if not name:
            continue
        cap_s = _s(cap)
        area = None
        capacity = None
        if cap_s:
            if re.fullmatch(r"[\d,\.]+", cap_s):
                area = float(cap_s.replace(",", ""))
            else:                       # "10 MW", "42.8 MW"
                capacity = cap_s
        val = None
        if value not in (None, ""):
            try:
                val = float(str(value).replace(",", ""))
            except ValueError:
                val = None
        sec = _s(sector)
        if sec:
            sec = SECTOR_FIX.get(sec.lower(), sec)
        out.append({
            "row": n, "sector": sec, "project_name": name, "area_sqft": area, "capacity": capacity,
            "location": _s(loc), "city": city_of(_s(loc) or ""), "scope": _s(scope), "project_type": _s(ptype),
            "value_cr": val, "remarks": _s(remarks),
        })
    return out


def _close(a, b, tol):
    return a is not None and b is not None and a > 0 and abs(a - b) <= tol * max(a, b)


def score(m: Dict, e: Dict) -> float:
    """How well an existing project row `e` fits master row `m` (higher is better; >= ACCEPT means the same project)."""
    tm = toks(m["project_name"])
    if not tm:
        return 0
    names = [toks(e.get("project_name") or ""), toks(e.get("client_name") or "")]
    best = 0
    cm = re.sub(r"[^a-z0-9]", "", m["project_name"].lower())     # "BOM 10" == "BOM10", "CTRL S" == "CtrlS"
    for field in (e.get("project_name"), e.get("client_name")):
        if cm and cm == re.sub(r"[^a-z0-9]", "", (field or "").lower()):
            best = 3
    for te in names:
        if not te:
            continue
        if tm == te:
            best = max(best, 3)
        elif tm <= te:
            best = max(best, 2)
        elif te <= tm and len(te) >= 1:
            best = max(best, 1.5)
    if best == 0:
        return 0
    s = best
    ecity = e.get("city") or city_of(e.get("location") or "")
    if m["city"] and ecity and m["city"] == ecity:
        s += 1
    elif m["city"] and ecity and m["city"] != ecity:
        return 0          # same name in a different city is a different project
    if _close(m["area_sqft"], e.get("area_sqft"), 0.03):
        s += 2
    if _close(m["value_cr"], e.get("value_cr"), 0.05):
        s += 2
    ms, es = (m["scope"] or "").lower(), (e.get("scope") or "").lower()
    if ms and es and (ms in es or es in ms or any(w in es for w in re.split(r"[^a-z]+", ms) if len(w) > 3)):
        s += 1
    return s


ACCEPT = 4.0


def match(master: List[Dict], existing: List[Dict]) -> Dict[int, Optional[int]]:
    """master row number -> index into `existing`, or None when the project is new. One-to-one, best scores first."""
    cands = []
    for mi, m in enumerate(master):
        for ei, e in enumerate(existing):
            sc = score(m, e)
            if sc >= ACCEPT:
                cands.append((sc, mi, ei))
    cands.sort(key=lambda t: -t[0])
    used_m, used_e, result = set(), set(), {}
    for sc, mi, ei in cands:
        if mi in used_m or ei in used_e:
            continue
        used_m.add(mi); used_e.add(ei)
        result[master[mi]["row"]] = (ei, sc)
    return {m["row"]: result.get(m["row"]) for m in master}
