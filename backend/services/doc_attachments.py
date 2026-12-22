"""Which documents a form question asks for, and a Workspace folder holding them.

Deterministic: a question is matched to document kinds by keyword patterns, and each kind is matched
to File Cabinet files by their name / category. No AI call, so it behaves the same without Gemini.
"""
import re
import uuid
from typing import Dict, List

from sqlalchemy.orm import Session

from models.database import ProjectFile, WorkspacePackage


def _n(text) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9&]+", " ", str(text or "").lower())).strip()


# key, folder name, regex on the QUESTION text, regex on the FILE (name + category + type)
DOC_KINDS = [
    ("incorporation", "Incorporation & company constitution",
     r"incorporation|memorandum|articles of association|\bmoa\b|\baoa\b|constitution", r"incorporation|memorandum|articles"),
    ("gst", "GST registration", r"\bgst", r"\bgst\b|\bprc\b|\brc \d{2}aabch|\brc_\d{2}aabch|prc \d{2}aabch"),
    ("pan", "PAN card", r"\bpan\b|permanent account", r"pan card|pan india operations"),
    ("msme", "MSME / Udyam", r"msme|udyam", r"msme|udyam"),
    ("pf", "PF registration", r"\bpf\b|provident fund|\bepf", r"\bpf registration|pf reg"),
    ("esi", "ESI registration", r"\besi\b|\besic\b|employees state", r"\besic? registration|esic registration|\besi reg"),
    ("professional_tax", "Professional tax", r"professional tax|\bptrc\b|\bptec\b|\bpt (reg|cert)", r"\bpt reg|pt certificate|\bpt cert"),
    ("shop_est", "Shop & Establishment", r"shop (&|and) establishment|shops? act|trade licen[sc]e",
     r"shop (&|and) establishment|shop licen"),
    ("iso_certs", "ISO certificates", r"\biso\b(?! ?\d)", r"\biso\b|9001|14001|45001"),
    ("iso_9001", "ISO 9001 (quality)", r"9001|\bqms\b|quality management system|quality (certificat|accreditation)|quality system",
     r"\b9001\b"),
    ("iso_14001", "ISO 14001 (environment)", r"14001|\bems\b|envi\w*ment\w* (management|policy|certificat)", r"\b14001\b"),
    ("iso_45001", "ISO 45001 / OHSAS (safety)", r"45001|ohsas|18001|occupational health|safety management system|safety accreditation",
     r"45001|ohsas|safety accreditations?"),
    ("quality_docs", "Quality assurance", r"quality assurance|qa manual|quality (policy|manual|plan|audit)|qa/qc|material approval",
     r"quality (policy|management plan|manual)"),
    ("safety_docs", "Health, safety & environment", r"health (&|and) safety|safety (&|and) health|safety (policy|plan|programme|program|manual|organi[sz]ation|structure|statistic)|"
     r"\bhse\b|\behs\b|\bohse?\b|\bhira\b|emergency prep\w*",
     r"\bhse\b|\behs\b|\bohse?\b|safety (policy|manual|induction|plan)|health (&|and) saf|safe work method|\bhira\b|emergency"),
    ("cvs", "CVs of key staff", r"\bcvs?\b|\bresumes?\b|curriculum vitae|bio ?data", r"\bcvs?\b|resume|curriculum vitae"),
    ("litigation", "Litigation & arbitration", r"litigation|arbitration|legal notice|court case|prosecution",
     r"litigation|arbitration|legal (case|notice)"),
    ("awards", "Awards & recognition", r"\bawards?\b|accolade|recognition", r"\bawards?\b|accolade|recognition"),
    ("balance_sheet", "Balance sheets & financial statements",
     r"balance sheet|audited|financial statement|profit (&|and) loss|annual report|financial (status|capacity)|turn ?over",
     r"balance sheet|\bbs fy|provisional financial|financial statement"),
    ("itr", "Income tax clearance", r"income tax|\bitr\b|\bitcc\b|tax clearance", r"income tax clearance|\bitr\b"),
    ("solvency", "Solvency certificate", r"solvency", r"solvency"),
    ("insurance", "Insurance", r"insurance|workmen.?s? compensation|\bwc policy|\bcar policy",
     r"insurance|workmen.?s? compensation|\bwc policy|\bcar policy"),
    ("org_chart", "Organisation chart & key personnel",
     r"org(ani[sz]ation)?(al)? chart|organi[sz]ation structure|key personnel|key staff", r"org chart|organi[sz]ation chart"),
    ("plant_equipment", "Plant & equipment", r"plant (&|and) (machin|equip)|equipment list|machinery", r"plant (&|and) machin|machinary|equipment"),
    ("completion_certs", "Completion certificates & appreciation",
     r"completion certificate|performance certificate|appreciation|recommendation|reference letter|certificate of satisfaction",
     r"completion|appreciation"),
    ("work_orders", "Work orders / LOA", r"work order|\bloa\b|letter of award|purchase order|\bwo\b", r"\bloa\b|work order"),
    ("manpower", "Manpower & staff", r"man ?power|staff (list|strength)|employee (list|details)|labou?r (histogram|details)|muster roll|wage",
     r"manpower|employee list|labour histogram|muster roll|wage register"),
    ("company_profile", "Company profile & credentials",
     r"company profile|company credentials|credentials|brochure|capability statement|\bprofile\b", r"htl profile|new htl profile"),
    ("policies", "Company policies", r"code of (ethics|conduct)|modern slavery|policy on|\bcsr\b|\besg\b|sustainab|anti.?bribery",
     r"code of ethics|modern slavery|supplier code|esg|policy on"),
    ("statutory", "Statutory registrations", r"statutory (registration|licen|complian|document|certificat)|labou?r (licen[sc]e|welfare)|\bmlwf\b|\blwf\b|contract labou?r|clra|"
     r"registration licen[sc]e|licen[sc]e classification|contractor licen[sc]e|electrical licen[sc]e",
     r"mlwf|wcp|licen[sc]e"),
    ("project_list", "Project lists & references", r"list of (major |completed |ongoing |on.going )?projects|client list|reference list",
     r"projects done|list of major projects|client reference|all ongoing projects"),
]
_COMPILED = [(k, name, re.compile(q, re.I), re.compile(f, re.I)) for k, name, q, f in DOC_KINDS]

_ASK_RE = re.compile(r"\benclos|\battach|\bphoto ?copy|\bcopy of|\bcertificate|\bcertificates\b|\bchart\b|\bbalance sheet|\bclearance|\bsolvency|\binsurance|"
                     r"\bpolicy\b|\bmanual\b|\bprofile\b|\blicen[sc]e|\bdeclaration\b|\baudited\b", re.I)


def doc_kinds_for(question: str) -> List[str]:
    """Document kinds a question text asks for, in definition order."""
    q = _n(question)
    return [k for k, _name, qre, _f in _COMPILED if qre.search(q)]


def asks_for_document(question: str) -> bool:
    """Is this question asking for a document (rather than a typed value)?"""
    q = str(question or "")
    return bool(doc_kinds_for(q)) and bool(_ASK_RE.search(q))


def _file_text(f: ProjectFile) -> str:
    return _n(f"{f.name} {f.category} {f.doc_type}")


def files_for_kind(kind: str, files: List[ProjectFile]) -> List[ProjectFile]:
    fre = next((fr for k, _n_, _q, fr in _COMPILED if k == kind), None)
    if not fre:
        return []
    hits = [f for f in files if fre.search(_file_text(f))]
    # real files first (the placeholder entries in the Documents list have no file or link)
    hits.sort(key=lambda f: (0 if (f.filename or f.sharepoint_link) else 1, -(f.id or 0) if kind == "balance_sheet" else 0, f.name or ""))
    return hits


_GENERIC_WORDS = set("""the and for with from copy copies latest current new old final updated scan scanned signed
document documents doc docs file files pdf certificate certificates cert certs policy policies letter letters company htl
details detail list report reports form forms data sheet annexure annex attached attachment proof format template""".split())


def _name_words(text) -> set:
    return {w for w in _n(text).split() if len(w) >= 3 and w not in _GENERIC_WORDS}


def files_named_in(question: str, files: List[ProjectFile]) -> List[ProjectFile]:
    """Files whose own name the question spells out: every distinctive word of the file name is in
    the question ("Policy on Modern Slavery" for "Attach your policy on modern slavery")."""
    q = _name_words(question)
    out = []
    for f in files:
        w = _name_words(f.name)
        # one distinctive word is enough only when it is an acronym the file is named by ("HIRA")
        single_ok = len(w) == 1 and re.search(r"\b%s\b" % re.escape(next(iter(w)).upper()), str(f.name or ""))
        if w and w <= q and (len(w) >= 2 or single_ok):
            out.append(f)
    return out


def wants_documents(question: str) -> bool:
    """Does a form question ask for supporting documents?"""
    from services.form_layout import question_wants
    q = str(question or "")
    if asks_for_document(q):
        return True
    try:
        return bool(question_wants(q)[1])
    except Exception:
        return False


def auto_build_workspace(db: Session, form, requests: List[Dict], places: Dict[str, List[Dict]] | None = None) -> Dict:
    """Fill the form's documents workspace automatically, organised like the client's preque.

    requests: [{"cell": "Sheet!D45", "question": "..."}] -- every place in the form that asks for
    documents (whatever its answer) and every cell answered "Attached".
    places: {"Sheet!D45": [sheet spec?, section spec, sub-item spec?]} -- the folder path of each
    request: one folder per sheet (when the form has several), one per section inside it and one
    per sub-item of a section.

    Each request gets the File Cabinet documents it asks for: by document kind (GST, ISO 9001,
    balance sheets ...) and by name (a file whose name the question spells out). A document kind is
    put once per section, in the folder of the question that asks for it most specifically.
    Questions with no matching file still get their (empty) folder, so it is clear what to upload.

    The workspace is rebuilt in place: documents and folders added automatically before are
    replaced, while whatever the user added, moved or created by hand is kept.
    """
    places = places or {}
    pkg = form_package(db, form)
    data = dict(pkg.data or {})
    folders = [dict(f) for f in (data.get("folders") or [])]
    items = [dict(i) for i in (data.get("items") or [])]

    # 1. drop what the last automatic build added (the user's own items and folders stay)
    items = [i for i in items if not i.get("auto")]
    while True:
        used_ids = {i.get("folderId") for i in items} | {f.get("parentId") for f in folders}
        prune = [f for f in folders if f.get("auto") and f["id"] not in used_ids]
        if not prune:
            break
        gone = {f["id"] for f in prune}
        folders = [f for f in folders if f["id"] not in gone]

    all_files = db.query(ProjectFile).filter(ProjectFile.source_module == "project_file").all()
    placeholders = db.query(ProjectFile).filter(ProjectFile.source_module == "document").all()
    pool = all_files + [x for x in placeholders if x.filename or x.sharepoint_link]
    have = {(i.get("folderId"), (i.get("file") or {}).get("id")) for i in items}
    before_folders = {f["id"] for f in folders}

    def folder_for(path):
        fid = ensure_folder_path(folders, path)
        for f in folders:                       # folders this build made are "auto"
            if f["id"] not in before_folders:
                f.setdefault("auto", True)
        return fid

    def put(folder_id, f):
        if (folder_id, f.id) in have:
            return 0
        have.add((folder_id, f.id))
        items.append({"id": str(uuid.uuid4()), "folderId": folder_id, "auto": True,
                      "file": {"id": f.id, "name": f.name, "category": f.category}})
        return 1

    def group_of(path):
        return tuple(p.get("key") or p.get("name") for p in path if not p.get("sub"))

    # 2. which document kinds each request asks for
    kinds_by_group: Dict[tuple, Dict[str, List[str]]] = {}
    cell_kinds: Dict[str, List[str]] = {}
    seen_cells = set()
    reqs = []
    places = dict(places)
    for r in requests:
        if r["cell"] in seen_cells:
            continue
        seen_cells.add(r["cell"])
        reqs.append(r)
        path = places.get(r["cell"])
        if path and path[-1].get("sub"):
            # name the sub-item folder after the question asking for the documents (a row can hold
            # several questions, and the sub-item title is only the first of them)
            first = next((ln.strip() for ln in str(r.get("question") or "").splitlines() if ln.strip()), "")
            first = re.split(r"\s+-\s+Option\b", first)[0]
            if first:
                key = path[-1]["key"]
                places[r["cell"]] = path[:-1] + [dict(subsection_folder_spec(key, first), sub=True)]
        elif path:
            # a question with no sub-item of its own (forms without numbered rows): its own folder,
            # unless it is the section heading itself
            first = next((ln.strip() for ln in str(r.get("question") or "").splitlines() if ln.strip()), "")
            first = re.split(r"\s+-\s+Option\b", first)[0]
            a, b = _n(first), _n(path[-1].get("name"))
            same = a == b or (len(b) >= 8 and b in a) or (len(a) >= 8 and a in b)
            if first and a and not same:
                places[r["cell"]] = path + [{"key": f"{path[-1].get('key')}/{a[:60]}",
                                             "name": clean_folder_name(first), "sub": True}]
        ks = doc_kinds_for(r.get("question", ""))
        cell_kinds[r["cell"]] = ks
        path = places.get(r["cell"])
        for k in ks:
            if path:
                kinds_by_group.setdefault(group_of(path), {}).setdefault(k, []).append(r["cell"])
            else:
                kinds_by_group.setdefault(("kind", k), {}).setdefault(k, []).append(r["cell"])

    names = {k: name for k, name, _q, _f in _COMPILED}
    files_added, missing, summary = 0, [], []
    filled_cells = set()
    for grp, kinds in kinds_by_group.items():
        for kind, cells in kinds.items():
            best = min(cells, key=lambda c: (len(cell_kinds.get(c) or []), cells.index(c)))
            path = places.get(best) or [{"key": f"kind:{kind}", "name": names[kind]}]
            folder_id = folder_for(path)
            matched = files_for_kind(kind, pool)
            n = sum(put(folder_id, f) for f in matched)
            files_added += n
            if matched:
                filled_cells.add(best)
            elif names[kind] not in missing:
                missing.append(names[kind])
            summary.append({"kind": kind, "folder": " / ".join(clean_folder_name(x["name"]) for x in path),
                            "files": len(matched), "cells": cells})

    # 3. files the question names, and an (empty) folder for every other request
    for r in reqs:
        path = places.get(r["cell"])
        named = files_named_in(r.get("question", ""), pool)
        if not path and not named and cell_kinds.get(r["cell"]):
            continue                                       # already has its kind folder
        if not path:
            q = re.sub(r"\s+", " ", str(r.get("question") or "")).strip() or r["cell"]
            path = [{"key": f"req:{r['cell']}", "name": q}]
        folder_id = folder_for(path)
        files_added += sum(put(folder_id, f) for f in named)

    def natural(f):        # "9.2 ..." before "9.10 ...", sheets in workbook order kept by insertion
        return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", f.get("name") or "")]
    order = {f["id"]: i for i, f in enumerate(folders)}
    folders.sort(key=lambda f: (0, order[f["id"]]) if not f.get("parentId") else (1, natural(f)))
    data["folders"], data["items"] = folders, items
    data["missing"] = missing
    data["source_form_id"] = form.id
    pkg.data = data
    db.commit()
    total = len(items)
    return {"package_id": pkg.id, "name": pkg.name, "folders": len(folders), "files": total,
            "added": files_added, "missing": missing, "kinds": summary, "requests": len(reqs)}


def build_documents_package(db: Session, client_name: str, form_id: int, attached: List[Dict],
                            places: Dict[str, List[Dict]] | None = None) -> Dict:
    """Create a Draft Workspace package, named after the client, holding the documents the form asked for.

    attached: [{"cell": "Sheet!D45", "question": "..."}] for every cell filled with "Attached".
    places: {"Sheet!D45": [section spec, sub-item spec]} (see routers.forms.form_cell_places) --
    documents go into the folder of the section / sub-item whose question asked for them. Cells
    without a place fall back to one folder per document kind.
    Returns a summary: package id/name, how many folders/files, and the document kinds with no file yet.
    """
    places = places or {}
    kinds_wanted: Dict[str, List[str]] = {}
    kinds_per_cell: Dict[str, int] = {}
    for a in attached:
        ks = doc_kinds_for(a.get("question", ""))
        kinds_per_cell[a["cell"]] = len(ks)
        for k in ks:
            kinds_wanted.setdefault(k, []).append(a["cell"])
    if not kinds_wanted:
        return {"package_id": None, "folders": 0, "files": 0, "missing": [], "kinds": []}

    all_files = db.query(ProjectFile).filter(ProjectFile.source_module == "project_file").all()
    placeholders = db.query(ProjectFile).filter(ProjectFile.source_module == "document").all()
    pool = all_files + [d for d in placeholders if d.filename or d.sharepoint_link]

    folders, items, missing, summary = [], [], [], []
    used = set()
    seen_in_folder = set()
    for kind, name, _q, _f in _COMPILED:
        if kind not in kinds_wanted:
            continue
        cells = kinds_wanted[kind]
        matched = files_for_kind(kind, pool)
        # a file serves the first folder that claims it; no duplicates across folders
        matched = [m for m in matched if m.id not in used] or matched[:0]
        if not matched:
            # the placeholder entry (no file) tells the user what to upload
            missing.append(name)
            summary.append({"kind": kind, "folder": name, "files": 0, "cells": cells})
            continue
        # the most specific question for this kind: the one asking for the fewest kinds of document
        placed = [c for c in cells if places.get(c)]
        best = min(placed, key=lambda c: (kinds_per_cell.get(c, 99), cells.index(c))) if placed else None
        place = places[best] if best else None
        spec_path = place or [{"key": f"kind:{kind}", "name": name}]
        folder_id = ensure_folder_path(folders, spec_path)
        for m in matched:
            used.add(m.id)
            if (folder_id, m.id) in seen_in_folder:
                continue
            seen_in_folder.add((folder_id, m.id))
            items.append({"id": str(uuid.uuid4()), "folderId": folder_id,
                          "file": {"id": m.id, "name": m.name, "category": m.category}})
        summary.append({"kind": kind, "folder": " / ".join(clean_folder_name(x["name"]) for x in spec_path),
                        "files": len(matched), "cells": cells})

    if not items:
        return {"package_id": None, "folders": 0, "files": 0, "missing": missing, "kinds": summary}

    pkg = WorkspacePackage(
        name=package_name(client_name),
        client=client_name,
        target_sharepoint_url="",
        data={"folders": folders, "items": items, "missing": missing, "source_form_id": form_id},
        status="Draft",
    )
    db.add(pkg)
    db.commit()
    db.refresh(pkg)
    return {"package_id": pkg.id, "name": pkg.name, "folders": len(folders), "files": len(items),
            "missing": missing, "kinds": summary}


# ──── Folder tree: Client (workspace) → sections → sub-items ────
# A form's documents workspace is named after the client; inside it, one folder per section of
# the client's preque ("9. EHS (Environment, Health & Safety) System Implementation") and, inside
# those, one per sub-item ("9.2 Does your Company have OHSAS 18001 Certification"). Folders are
# made only when they get a document. Each folder records its "sectionKey" ("9", "9.2"), so
# renaming one in Workspaces doesn't change where new documents go. Exported to SharePoint as
# Client / 9. EHS ... / 9.2 ...

_BAD_NAME = re.compile(r'[\\/*?"<>|]+')       # not allowed in SharePoint / Windows folder names


def clean_folder_name(name: str, limit: int = 80) -> str:
    """A folder name SharePoint and Windows accept."""
    s = re.sub(r"\s*:\s*", " - ", str(name or ""))
    s = re.sub(r"\s+", " ", _BAD_NAME.sub(" ", s)).strip()
    if len(s) > limit:
        s = s[:limit].rsplit(" ", 1)[0] or s[:limit]
    return s.strip(" .") or "Folder"


def package_name(client_name: str) -> str:
    return clean_folder_name(client_name or "Client", 120)


def section_folder_spec(key: str, title: str, number=None) -> Dict:
    num = str(number or "").strip().rstrip(".")
    return {"key": str(key), "name": clean_folder_name(f"{num}. {title}" if num else title)}


def subsection_folder_spec(key: str, title: str) -> Dict:
    # the key may carry "'" marks to keep repeated numbers apart; they don't belong in the name
    return {"key": str(key), "name": clean_folder_name(f"{str(key).rstrip(chr(39))} {title}")}


def ensure_folder_path(folders: List[Dict], path: List[Dict]) -> str:
    """Find or create each folder of `path` (outermost first) in `folders`; returns the last id."""
    parent = None
    for spec in path:
        key = str(spec.get("key") or "")
        name = clean_folder_name(spec.get("name") or key)
        hit = next((f for f in folders if f.get("parentId") == parent and key and f.get("sectionKey") == key), None) \
            or next((f for f in folders if f.get("parentId") == parent and f.get("name") == name), None)
        if not hit:
            hit = {"id": str(uuid.uuid4()), "name": name, "parentId": parent}
            if key:
                hit["sectionKey"] = key
            folders.append(hit)
        parent = hit["id"]
    return parent


def form_package(db: Session, form, create: bool = True):
    """The newest Workspace package built for this form, or a new empty one."""
    pkgs = db.query(WorkspacePackage).order_by(WorkspacePackage.id.desc()).all()
    for p in pkgs:
        if isinstance(p.data, dict) and p.data.get("source_form_id") == form.id:
            return p
    if not create:
        return None
    client = form.client_name or "Client"
    pkg = WorkspacePackage(
        name=package_name(client), client=client, target_sharepoint_url="",
        data={"folders": [], "items": [], "missing": [], "source_form_id": form.id}, status="Draft",
    )
    db.add(pkg)
    db.commit()
    db.refresh(pkg)
    return pkg


def add_files_to_section(db: Session, form, path: List[Dict], files: List[ProjectFile]) -> Dict:
    """Put files in the folder at `path` (e.g. [section spec, sub-item spec]) of the form's workspace."""
    pkg = form_package(db, form)
    data = dict(pkg.data or {})
    folders = [dict(f) for f in (data.get("folders") or [])]
    items = list(data.get("items") or [])
    folder_id = ensure_folder_path(folders, path)
    have = {(i.get("folderId"), (i.get("file") or {}).get("id")) for i in items}
    added = 0
    for f in files:
        if (folder_id, f.id) in have:
            continue
        items.append({"id": str(uuid.uuid4()), "folderId": folder_id,
                      "file": {"id": f.id, "name": f.name, "category": f.category}})
        added += 1
    data["folders"], data["items"] = folders, items
    pkg.data = data                       # reassign so the JSON column is marked dirty
    db.commit()
    return {"package_id": pkg.id, "added": added}


def remove_section_item(db: Session, form, item_id: str) -> bool:
    pkg = form_package(db, form, create=False)
    if not pkg:
        return False
    data = dict(pkg.data or {})
    items = list(data.get("items") or [])
    keep = [i for i in items if i.get("id") != item_id]
    if len(keep) == len(items):
        return False
    data["items"] = keep
    pkg.data = data
    db.commit()
    return True


def section_documents(db: Session, form) -> Dict:
    """The form's workspace as a flat list of folders with their documents.

    {"package_id", "package_name", "folders": [{"id", "key", "name", "parent_key", "path",
     "docs": [{"item_id", "file_id", "name", "category"}]}]}
    `key` is the folder's sectionKey ("9", "9.2", or "9/<name>" for a sub-folder the user made);
    folders made by hand in Workspaces have key None.
    """
    pkg = form_package(db, form, create=False)
    if not pkg:
        return {"package_id": None, "package_name": None, "folders": []}
    data = pkg.data or {}
    folders = data.get("folders") or []
    by_id = {f["id"]: f for f in folders if f.get("id")}

    def path_of(f):
        names, cur, guard = [], f, 0
        while cur and guard < 20:
            names.append(cur.get("name") or "")
            cur = by_id.get(cur.get("parentId"))
            guard += 1
        return " / ".join(reversed(names))

    docs_by_folder: Dict[str, list] = {}
    for i in data.get("items") or []:
        fl = i.get("file") or {}
        docs_by_folder.setdefault(i.get("folderId"), []).append(
            {"item_id": i.get("id"), "file_id": fl.get("id"), "name": fl.get("name"), "category": fl.get("category")})
    out = []
    for f in folders:
        parent = by_id.get(f.get("parentId"))
        out.append({"id": f.get("id"), "key": f.get("sectionKey"), "name": f.get("name"),
                    "parent_id": f.get("parentId"), "parent_key": parent.get("sectionKey") if parent else None,
                    "path": path_of(f), "docs": docs_by_folder.get(f.get("id"), [])})
    return {"package_id": pkg.id, "package_name": pkg.name, "folders": out}


def category_for_section(section_title: str) -> str:
    """File Cabinet category for a document uploaded under a form section."""
    t = _n(section_title)
    if re.search(r"ehs|safety|health|environment|ohs|hse", t):
        return "Safety and HSE"
    if re.search(r"financ|turnover|balance|bank|tax|solvency", t):
        return "Company Financial Data"
    if re.search(r"complian|statutory|licen|registration|iso|certif|quality|legal", t):
        return "Company Compliance Data"
    if re.search(r"labou?r|personnel|staff|employee|manpower|organi[sz]ation chart|resources", t):
        return "Employee Details"
    if re.search(r"polic", t):
        return "Policies"
    if re.search(r"project|reference|experience|completion", t):
        return "Project Completion Certificate and Appreciation"
    return "Company General Data"
