import io
import re
import os
import hashlib
from datetime import datetime
from fastapi import APIRouter, Depends, UploadFile, File, Query, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import func

from models.database import get_db, ProjectDataRecord, ProjectDataColumn, ProjectDataSheet
from utils import sanitize_filename, enforce_upload_size
import openpyxl

router = APIRouter()

def slugify(text):
    text = str(text).lower()
    text = re.sub(r'[^a-z0-9]+', '-', text)
    return text.strip('-')

def normalize_column_key(text):
    return slugify(text).replace("-", "_")

def detect_header_row(ws, max_scan_rows=10):
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i >= max_scan_rows:
            break
        str_count = sum(1 for cell in row if cell is not None and str(cell).strip() != "" and isinstance(cell, str))
        non_empty = sum(1 for cell in row if cell is not None and str(cell).strip() != "")
        if non_empty > 0 and (str_count >= 3 or str_count / non_empty >= 0.5):
            return i
    return 0

def _delete_file_data(db: Session, source_file: str) -> int:
    """Remove every row and sheet imported from one Excel file."""
    n = db.query(ProjectDataRecord).filter(ProjectDataRecord.source_file == source_file).delete(synchronize_session=False)
    db.query(ProjectDataSheet).filter(ProjectDataSheet.source_file == source_file).delete(synchronize_session=False)
    db.commit()
    return n


def _sheet_names(data_or_path):
    try:
        src = io.BytesIO(data_or_path) if isinstance(data_or_path, (bytes, bytearray)) else data_or_path
        wb = openpyxl.load_workbook(src, read_only=True)
        names = {n.strip().lower() for n in wb.sheetnames}
        wb.close()
        return names
    except Exception:
        return set()


def _refresh_unified_projects(db: Session, filename: str, contents: bytes) -> dict:
    """Keep the Fill Form project picker (Unified Projects, built from backend/data_sources/) on the
    latest upload: when an uploaded workbook is a newer copy of one already in data_sources/ (same
    file name, or it holds all of that workbook's sheets), the newer copy takes its place -- the older
    one is moved to data_sources/_replaced/, never deleted -- and the picker is rebuilt."""
    import shutil
    from services import unified_projects as up
    try:
        new_sheets = _sheet_names(contents)
        if not new_sheets:
            return {"updated": False}
        name = sanitize_filename(filename)
        replaced = []
        for p in up.extra_sources():
            base = os.path.basename(p)
            old_sheets = _sheet_names(p)
            same = base.lower() == name.lower() or (len(old_sheets) >= 3 and old_sheets <= new_sheets)
            if same:
                bak = os.path.join(up.DATA_DIR, "_replaced")
                os.makedirs(bak, exist_ok=True)
                shutil.move(p, os.path.join(bak, f"{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{base}"))
                replaced.append(base)
        if not replaced:
            return {"updated": False}            # not a copy of a picker workbook: the picker is unchanged
        with open(os.path.join(up.DATA_DIR, name), "wb") as f:
            f.write(contents)
        stats = up.rebuild(db)
        return {"updated": True, "replaced": replaced, "projects": stats.get("unified_rows")}
    except Exception as e:                       # the Project History upload itself has already succeeded
        db.rollback()
        print(f"[Project data] could not refresh Unified Projects: {e}")
        return {"updated": False, "error": str(e)}


@router.post("/import")
async def import_project_data(file: UploadFile = File(...), replace: bool = Query(False),
                              db: Session = Depends(get_db)):
    """Read every sheet of a project Excel into Project Data (each sheet's header row is found
    automatically; each row becomes one project record).

    replace=true: an Excel with the same file name was uploaded before -> its old rows are removed
    first, so a modified copy doesn't leave stale or doubled projects behind. Without it, rows are
    added and rows that are already there unchanged are skipped.
    """
    contents = await file.read()
    enforce_upload_size(len(contents))
    try:
        wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
    except Exception:
        raise HTTPException(status_code=400, detail="This file could not be read as an Excel workbook (.xlsx).")
    rows_replaced = _delete_file_data(db, file.filename) if replace else 0
    
    upload_dir = "uploads/project_data_imports"
    os.makedirs(upload_dir, exist_ok=True)
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    safe_filename = f"{timestamp}_{sanitize_filename(file.filename)}"
    file_path = os.path.join(upload_dir, safe_filename)
    with open(file_path, "wb") as f:
        f.write(contents)
    
    source_file = file.filename
    sheets_processed = 0
    rows_ingested = 0
    rows_skipped_duplicate = 0
    new_columns_learned = []
    
    existing_columns = {col.column_key: col for col in db.query(ProjectDataColumn).all()}
    columns_to_update = {}
    
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        
        if ws.max_row == 0 or ws.max_column == 0:
            continue
            
        header_row_idx = detect_header_row(ws)
        
        headers = []
        column_order = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i < header_row_idx:
                continue
                
            if i == header_row_idx:
                sheets_processed += 1
                seen_keys = set()
                for h in row:
                    if h is not None and str(h).strip() != "":
                        base_key = normalize_column_key(h)
                        key = base_key
                        counter = 2
                        while key in seen_keys:
                            key = f"{base_key}_{counter}"
                            counter += 1
                        seen_keys.add(key)
                        headers.append((key, str(h).strip()))
                        column_order.append({"key": key, "display_label": str(h).strip()})
                    else:
                        headers.append((None, None))
                        
                # Create or fetch ProjectDataSheet
                sheet_record = db.query(ProjectDataSheet).filter(
                    ProjectDataSheet.source_file == source_file,
                    ProjectDataSheet.source_sheet == sheet_name
                ).first()
                if not sheet_record:
                    sheet_record = ProjectDataSheet(
                        source_file=source_file,
                        source_sheet=sheet_name,
                        column_order=column_order,
                        parser_used="tabular",
                        row_count=0
                    )
                    db.add(sheet_record)
                    db.commit()
                    db.refresh(sheet_record)
                continue
            
            # Process data row (a row with a single value -- a serial number, a sub-heading -- is no project)
            if sum(1 for cell in row if cell is not None and str(cell).strip() != "") < 2:
                continue
                
            row_data = {}
            for col_idx, cell in enumerate(row):
                if col_idx >= len(headers):
                    break
                col_key, original_label = headers[col_idx]
                if col_key is None:
                    continue
                
                cell_val = str(cell).strip() if cell is not None else ""
                row_data[col_key] = cell_val
                
                if col_key not in existing_columns:
                    new_col = ProjectDataColumn(
                        column_key=col_key,
                        display_label=original_label,
                        first_seen_file=source_file,
                        times_seen=0
                    )
                    db.add(new_col)
                    existing_columns[col_key] = new_col
                    new_columns_learned.append(col_key)
                
                if col_key not in columns_to_update:
                    columns_to_update[col_key] = 0
                columns_to_update[col_key] += 1

            if not row_data:
                continue
                
            search_text = " ".join(str(v).lower() for v in row_data.values() if v)
            sorted_items = sorted(row_data.items())
            hash_input = f"{source_file}|{sheet_name}|{i+1}|{sorted_items}"
            row_hash = hashlib.sha256(hash_input.encode('utf-8')).hexdigest()
            
            existing = db.query(ProjectDataRecord).filter(ProjectDataRecord.row_hash == row_hash).first()
            if existing:
                rows_skipped_duplicate += 1
                continue
                
            record = ProjectDataRecord(
                source_file=source_file,
                source_sheet=sheet_name,
                row_number=i+1,
                primary_label=None, # Removed the aggressive primary label logic as requested
                data=row_data,
                search_text=search_text,
                row_hash=row_hash
            )
            db.add(record)
            rows_ingested += 1

        db.commit()
        
        # Update row count for this sheet
        sheet_record = db.query(ProjectDataSheet).filter(
            ProjectDataSheet.source_file == source_file,
            ProjectDataSheet.source_sheet == sheet_name
        ).first()
        if sheet_record:
            sheet_record.row_count = db.query(ProjectDataRecord).filter(
                ProjectDataRecord.source_file == source_file,
                ProjectDataRecord.source_sheet == sheet_name
            ).count()
            db.commit()

    for col_key, increment in columns_to_update.items():
        col = existing_columns[col_key]
        col.times_seen += increment
        
    db.commit()
    
    unified = _refresh_unified_projects(db, file.filename, contents)

    total_cols = db.query(ProjectDataColumn).count()
    return {
        "unified_projects": unified,
        "file": source_file,
        "sheets_processed": sheets_processed,
        "rows_ingested": rows_ingested,
        "rows_skipped_duplicate": rows_skipped_duplicate,
        "rows_replaced": rows_replaced,
        "new_columns_learned": list(set(new_columns_learned)),
        "total_columns_now": total_cols
    }

@router.get("/files")
def get_files(db: Session = Depends(get_db)):
    sheets = db.query(ProjectDataSheet).order_by(ProjectDataSheet.first_uploaded_at.desc()).all()
    
    file_map = {}
    for sheet in sheets:
        if sheet.source_file not in file_map:
            file_map[sheet.source_file] = {
                "source_file": sheet.source_file,
                "first_uploaded_at": sheet.first_uploaded_at,
                "total_rows": 0,
                "sheets": []
            }
        file_map[sheet.source_file]["total_rows"] += sheet.row_count
        file_map[sheet.source_file]["sheets"].append({
            "source_sheet": sheet.source_sheet,
            "row_count": sheet.row_count,
            "parser_used": sheet.parser_used,
            "columns": sheet.column_order
        })
        
    return list(file_map.values())

@router.delete("/files/{source_file}")
def delete_file(source_file: str, db: Session = Depends(get_db)):
    """Remove an uploaded Excel's projects (all its sheets)."""
    if not db.query(ProjectDataSheet).filter(ProjectDataSheet.source_file == source_file).first():
        raise HTTPException(status_code=404, detail="File not found")
    return {"deleted_rows": _delete_file_data(db, source_file)}


# ── Which sheet to suggest for a PQ's project table ──────────────────────────────────────────
# (heading pattern, sheet-name pattern) per industry. Order matters: "hospital" before "hospitality"
# is avoided by word boundaries.
SECTORS = [
    ("Data Centres", r"data\s*cent(er|re)s?|\bdc\b|hyperscale|colocation", r"data\s*cent"),
    ("BFSI", r"\bbfsi\b|\bbank|financial\s+(services|institution)|insurance|\bnbfc\b", r"bfsi|bank"),
    ("Hospitals", r"\bhospitals?\b|health\s*care|healthcare|medical|clinic", r"^hospitals?\b|healthcare"),
    ("Hospitality", r"hospitality|\bhotels?\b|resort|\bf\s*&\s*b\b", r"hospitality|hotel"),
    ("Pharma", r"pharma|biotech|life\s*sciences?|laborator", r"pharma|biotech"),
    ("Industrial", r"industrial|manufactur|factory|factories|\bplants?\b", r"industrial|manufactur"),
    ("Warehousing", r"warehous|logistic", r"logistic|warehous"),
    ("Residential", r"residential|housing|apartment|villa", r"residential"),
    ("Education", r"education|school|college|universit|institut|campus", r"education"),
    ("Government", r"government|govt|\bpsu\b|public\s+sector|infrastructure|\bmetro\b|airport|railway", r"govern|govt"),
    ("Commercial", r"commercial|office|corporate|\bgcc\b|\bcre\b|co-?working|\bit\s*(park|campus)?\b|tech\s*park", r"^cre$|commercial|corporate"),
]
ONGOING_RE = re.compile(r"on-?going|current(ly)?|in\s+progress|under\s+(execution|construction)|running|present", re.I)
COMPLETED_RE = re.compile(r"complet|executed|past|done|finished|handed\s+over|previous|last\s+\d+\s+years", re.I)
STATUS_MATCH = {"Ongoing": ("ongoing", "on going", "in progress", "wip"),
                "Completed": ("completed", "closed", "complete", "handed over", "done")}


def _status_key(columns):
    for col in columns or []:
        label = (col.get("display_label") or col.get("key") or "") if isinstance(col, dict) else str(col)
        if "status" in label.lower():
            return col.get("key") if isinstance(col, dict) else col
    return None


def _status_matches(value, wanted):
    v = str(value or "").strip().lower()
    return bool(v) and any(w in v for w in STATUS_MATCH.get(wanted, ()))


@router.get("/suggest-sheet")
def suggest_sheet(text: str = "", sector: str = "", status: str = "", db: Session = Depends(get_db)):
    """The sheet to open first for a PQ project table, from its heading.

    A table about one industry ("Hospital projects", "Data centre experience") opens that industry's
    sheet of the projects workbook (the one with per-industry sheets, e.g. HTL Projects Automation);
    an ongoing-projects table lists Ongoing projects first (and, with no industry named, opens the
    sheet with the most ongoing projects). Anything else opens the workbook's master sheet.
    """
    sheets = db.query(ProjectDataSheet).all()
    usable = [s for s in sheets if len(s.column_order or []) >= 5 and (s.row_count or 0) > 1
              and not re.search(r"log\b|pq\s*form|client\s*ref|retired|\(reti", s.source_sheet or "", re.I)]
    if not usable:
        return {"source_file": None, "source_sheet": None}
    hay = f"{text or ''} {sector or ''}"

    want = None
    if (status or "").lower().startswith("ongoing") or ONGOING_RE.search(text or ""):
        want = "Ongoing"
    elif (status or "").lower().startswith("complet") or COMPLETED_RE.search(text or ""):
        want = "Completed"

    # the workbook that has industry sheets: prefer "Automation" in its name, then the one with the most
    def sector_sheets(file_name):
        return sum(1 for _, _, sp in SECTORS for s in usable if s.source_file == file_name and re.search(sp, s.source_sheet, re.I))
    files = sorted({s.source_file for s in usable},
                   key=lambda f: ("automation" not in f.lower(), -sector_sheets(f), f))
    main_file = files[0]

    found_sector, pick, reason = None, None, ""
    for name, heading_rx, sheet_rx in SECTORS:
        if re.search(heading_rx, hay, re.I):
            found_sector = name
            matches = [s for s in usable if re.search(sheet_rx, s.source_sheet.strip(), re.I)]
            matches.sort(key=lambda s: (s.source_file != main_file, -(s.row_count or 0)))
            if matches:
                pick = matches[0]
                reason = f"{name} projects"
            break

    if pick is None and want == "Ongoing":
        best, best_n = None, 0
        for s in [x for x in usable if x.source_file == main_file]:
            key = _status_key(s.column_order)
            if not key:
                continue
            n = sum(1 for (d,) in db.query(ProjectDataRecord.data).filter(
                ProjectDataRecord.source_file == s.source_file, ProjectDataRecord.source_sheet == s.source_sheet)
                if _status_matches((d or {}).get(key), "Ongoing"))
            if n > best_n:
                best, best_n = s, n
        if best:
            pick, reason = best, f"the sheet with the most ongoing projects ({best_n})"

    if pick is None:
        master = [s for s in usable if s.source_file == main_file and re.search(r"master|consolidated|all\s+projects", s.source_sheet, re.I)]
        pool = master or [s for s in usable if s.source_file == main_file]
        pick = max(pool, key=lambda s: s.row_count or 0)
        reason = "all projects"

    key = _status_key(pick.column_order)
    return {
        "source_file": pick.source_file, "source_sheet": pick.source_sheet,
        "sector": found_sector, "prefer_status": want if key else None, "status_key": key,
        "reason": reason + (f", {want.lower()} first" if want and key else ""),
    }


@router.get("/files/{source_file}/sheets/{source_sheet}/records")
def get_sheet_records(
    source_file: str,
    source_sheet: str,
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    search: str = None,
    prefer_status: str = None,
    status_key: str = None,
    db: Session = Depends(get_db)
):
    query = db.query(ProjectDataRecord).filter(
        ProjectDataRecord.source_file == source_file,
        ProjectDataRecord.source_sheet == source_sheet
    )
    
    if search:
        query = query.filter(ProjectDataRecord.search_text.ilike(f"%{search}%"))
        
    for key, val in request.query_params.items():
        if key.startswith("filter_"):
            col_key = key[7:]
            # JSON extract SQLite specific format: JSON_EXTRACT(data, '$."key"')
            query = query.filter(func.json_extract(ProjectDataRecord.data, f'$."{col_key}"') == val)
            
    total = query.count()
    if prefer_status and status_key:
        # projects with the wanted status (e.g. Ongoing) first, then the rest, each in sheet order
        everything = query.order_by(ProjectDataRecord.row_number).all()
        everything.sort(key=lambda r: not _status_matches((r.data or {}).get(status_key), prefer_status))
        records = everything[(page - 1) * page_size: page * page_size]
    else:
        records = query.order_by(ProjectDataRecord.row_number).offset((page - 1) * page_size).limit(page_size).all()
    
    sheet = db.query(ProjectDataSheet).filter(
        ProjectDataSheet.source_file == source_file,
        ProjectDataSheet.source_sheet == source_sheet
    ).first()
    columns = sheet.column_order if sheet else []
    
    return {
        "records": [
            {
                "id": r.id,
                "row_number": r.row_number,
                "data": r.data
            } for r in records
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "columns": columns
    }

@router.get("/files/{source_file}/sheets/{source_sheet}/filters")
def get_sheet_filters(
    source_file: str,
    source_sheet: str,
    db: Session = Depends(get_db)
):
    sheet = db.query(ProjectDataSheet).filter(
        ProjectDataSheet.source_file == source_file,
        ProjectDataSheet.source_sheet == source_sheet
    ).first()
    
    if not sheet or not sheet.column_order:
        return {"filters": []}
        
    records = db.query(ProjectDataRecord).filter(
        ProjectDataRecord.source_file == source_file,
        ProjectDataRecord.source_sheet == source_sheet
    ).all()
    
    filters = []
    for col in sheet.column_order:
        col_key = col["key"]
        distinct_vals = set()
        for r in records:
            val = r.data.get(col_key)
            if val and str(val).strip():
                distinct_vals.add(str(val).strip())
        
        if 2 <= len(distinct_vals) <= 20:
            filters.append({
                "key": col_key,
                "display_label": col["display_label"],
                "values": sorted(list(distinct_vals))
            })
            
    return {"filters": filters}

@router.get("/columns")
def get_columns(db: Session = Depends(get_db)):
    columns = db.query(ProjectDataColumn).order_by(ProjectDataColumn.times_seen.desc()).all()
    return [
        {
            "column_key": c.column_key,
            "display_label": c.display_label,
            "times_seen": c.times_seen,
            "first_seen_file": c.first_seen_file,
            "first_seen_at": c.first_seen_at
        } for c in columns
    ]

@router.get("/summary")
def get_summary(db: Session = Depends(get_db)):
    total_records = db.query(ProjectDataRecord).count()
    total_columns_learned = db.query(ProjectDataColumn).count()
    total_files = db.query(ProjectDataRecord.source_file).distinct().count()
    
    file_stats = db.query(
        ProjectDataRecord.source_file,
        func.count(ProjectDataRecord.id).label('record_count'),
        func.min(ProjectDataRecord.uploaded_at).label('first_uploaded_at')
    ).group_by(ProjectDataRecord.source_file).all()
    
    return {
        "total_records": total_records,
        "total_files": total_files,
        "total_columns_learned": total_columns_learned,
        "files": [
            {
                "source_file": f.source_file,
                "record_count": f.record_count,
                "first_uploaded_at": f.first_uploaded_at
            } for f in file_stats
        ]
    }

@router.delete("/records/{record_id}")
def delete_record(record_id: int, db: Session = Depends(get_db)):
    record = db.query(ProjectDataRecord).filter(ProjectDataRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Record not found")
        
    db.delete(record)
    db.commit()
    return {"status": "deleted"}
