from fastapi import APIRouter, Depends, HTTPException, Body
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
import os, re, tempfile, zipfile
from sqlalchemy.orm import Session
from models.database import get_db, Base, engine, WorkspacePackage
from datetime import datetime
from pydantic import BaseModel
from typing import Optional, Dict, Any
from routers.sharepoint import export_workspace_to_sharepoint

router = APIRouter()

class PackageCreate(BaseModel):
    name: str
    client: str
    target_sharepoint_url: str
    data: Dict[str, Any]

class PackageImport(BaseModel):
    name: str
    client: str
    target_sharepoint_url: str

class PackageUpdate(BaseModel):
    name: Optional[str] = None
    client: Optional[str] = None
    target_sharepoint_url: Optional[str] = None
    data: Optional[Dict[str, Any]] = None
    status: Optional[str] = None

@router.get("/")
def get_packages(db: Session = Depends(get_db)):
    return db.query(WorkspacePackage).order_by(WorkspacePackage.updated_at.desc()).all()

@router.post("/")
def create_package(pkg: PackageCreate, db: Session = Depends(get_db)):
    db_pkg = WorkspacePackage(
        name=pkg.name,
        client=pkg.client,
        target_sharepoint_url=pkg.target_sharepoint_url,
        data=pkg.data,
        status="Draft"
    )
    db.add(db_pkg)
    db.commit()
    db.refresh(db_pkg)
    return db_pkg

@router.post("/import")
def import_package(pkg: PackageImport, db: Session = Depends(get_db)):
    from routers.sharepoint import import_workspace_from_sharepoint
    try:
        data = import_workspace_from_sharepoint(pkg.target_sharepoint_url, db)
        db_pkg = WorkspacePackage(
            name=pkg.name,
            client=pkg.client,
            target_sharepoint_url=pkg.target_sharepoint_url,
            data=data,
            status="Exported"  # Keep it as exported since it's a historic package
        )
        db.add(db_pkg)
        db.commit()
        db.refresh(db_pkg)
        return db_pkg
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Import failed: {str(e)}")

@router.get("/{pkg_id}")
def get_package(pkg_id: int, db: Session = Depends(get_db)):
    pkg = db.query(WorkspacePackage).filter(WorkspacePackage.id == pkg_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    return pkg

@router.put("/{pkg_id}")
def update_package(pkg_id: int, pkg_update: PackageUpdate, db: Session = Depends(get_db)):
    pkg = db.query(WorkspacePackage).filter(WorkspacePackage.id == pkg_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    
    if pkg_update.name is not None:
        pkg.name = pkg_update.name
    if pkg_update.client is not None:
        pkg.client = pkg_update.client
    if pkg_update.target_sharepoint_url is not None:
        pkg.target_sharepoint_url = pkg_update.target_sharepoint_url
    if pkg_update.data is not None:
        pkg.data = pkg_update.data
    if pkg_update.status is not None:
        pkg.status = pkg_update.status
        
    db.commit()
    db.refresh(pkg)
    return pkg

@router.delete("/{pkg_id}")
def delete_package(pkg_id: int, db: Session = Depends(get_db)):
    """Delete a workspace package. Only the package goes: its files stay in the File Cabinet,
    and anything already exported to SharePoint stays there."""
    pkg = db.query(WorkspacePackage).filter(WorkspacePackage.id == pkg_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    db.delete(pkg)
    db.commit()
    return {"deleted": pkg_id}

_ZIP_BAD = re.compile(r'[\\/:*?"<>|]+')


def _zip_name(name: str, fallback: str = "Folder") -> str:
    """A name Windows can unzip: no path separators or reserved characters."""
    s = re.sub(r"\s+", " ", _ZIP_BAD.sub(" ", str(name or ""))).strip().strip(".")
    return s[:120] or fallback


def _disk_path(pf):
    """Where a File Cabinet file sits on this server, or None when it isn't here (e.g. a local
    copy of the live data made without its files)."""
    from routers.project_files import FILES_DIR
    if not pf or not pf.filename:
        return None
    for base in (FILES_DIR, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), FILES_DIR)):
        p = os.path.join(base, pf.filename)
        if os.path.exists(p):
            return p
    return None


@router.get("/{pkg_id}/files-status")
def package_files_status(pkg_id: int, db: Session = Depends(get_db)):
    """How many of the workspace's documents have their file on this server (checked before a ZIP
    download / export, so the user is told instead of getting empty folders)."""
    from models.database import ProjectFile
    pkg = db.query(WorkspacePackage).filter(WorkspacePackage.id == pkg_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    items = (pkg.data or {}).get("items") or []
    ids = {(i.get("file") or {}).get("id") for i in items} - {None}
    files = {f.id: f for f in db.query(ProjectFile).filter(ProjectFile.id.in_(ids)).all()} if ids else {}
    missing = []
    for i in items:
        info = i.get("file") or {}
        if not _disk_path(files.get(info.get("id"))):
            missing.append(info.get("name") or "file")
    return {"total": len(items), "available": len(items) - len(missing), "missing": sorted(set(missing))}


@router.get("/{pkg_id}/download-zip")
def download_package_zip(pkg_id: int, db: Session = Depends(get_db)):
    """The workspace as a ZIP, with the same folder tree as in Workspaces / SharePoint:
    <workspace name>/<folder>/<sub-folder>/<file>. Files that only exist as a SharePoint link
    (or are missing on disk) are left out; they are only noted in the backend log."""
    from models.database import ProjectFile
    from routers.project_files import FILES_DIR

    pkg = db.query(WorkspacePackage).filter(WorkspacePackage.id == pkg_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    data = pkg.data or {}
    root = _zip_name(pkg.name, "Workspace")
    folders = {f.get("id"): f for f in (data.get("folders") or []) if f.get("id")}

    def folder_path(fid):
        parts, cur, guard = [], folders.get(fid), 0
        while cur and guard < 30:
            parts.append(_zip_name(cur.get("name")))
            cur = folders.get(cur.get("parentId"))
            guard += 1
        return "/".join([root] + list(reversed(parts)))

    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    tmp.close()
    used, skipped, added = set(), [], 0
    with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as zf:
        for fid in folders:                       # keep empty folders too
            zf.writestr(folder_path(fid) + "/", "")
        for item in data.get("items") or []:
            info = item.get("file") or {}
            pf = db.query(ProjectFile).filter(ProjectFile.id == info.get("id")).first() if info.get("id") else None
            where = folder_path(item.get("folderId"))
            label = (pf.name if pf else None) or info.get("name") or "file"
            disk = _disk_path(pf)
            if not disk:
                link = getattr(pf, "sharepoint_link", "") if pf else ""
                skipped.append(f"{where[len(root) + 1:] or '(top)'} :: {label}" + (f"  ->  {link}" if link else ""))
                continue
            ext = os.path.splitext(pf.filename)[1]
            base = _zip_name(label, "file")
            if ext and not base.lower().endswith(ext.lower()):
                base += ext
            arc, n = f"{where}/{base}", 2
            while arc.lower() in used:            # same name twice in one folder
                stem, e = os.path.splitext(base)
                arc, n = f"{where}/{stem} ({n}){e}", n + 1
            used.add(arc.lower())
            zf.write(disk, arc)
            added += 1
        if skipped:
            print(f"[ZIP] Workspace {pkg_id}: {len(skipped)} document(s) have no file on the server and were left out:")
            for s in skipped:
                print("   ", s)
    if not added and not skipped and not folders:
        os.unlink(tmp.name)
        raise HTTPException(status_code=400, detail="This workspace is empty")
    return FileResponse(tmp.name, media_type="application/zip", filename=f"{root}.zip",
                        background=BackgroundTask(os.unlink, tmp.name))


@router.post("/{pkg_id}/export")
def export_package(pkg_id: int, db: Session = Depends(get_db)):
    pkg = db.query(WorkspacePackage).filter(WorkspacePackage.id == pkg_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    
    if not pkg.target_sharepoint_url:
        raise HTTPException(status_code=400, detail="No target SharePoint URL provided")
        
    try:
        export_workspace_to_sharepoint.last_failed = []
        share_link = export_workspace_to_sharepoint(pkg.target_sharepoint_url, pkg.data, pkg.name, db)
        failed = list(getattr(export_workspace_to_sharepoint, "last_failed", []) or [])
        data = dict(pkg.data or {})
        data["export_failed"] = failed               # shown to the user after the export
        pkg.data = data
        pkg.status = "Exported"
        pkg.share_link = share_link
        db.commit()
        db.refresh(pkg)
        return pkg
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Export failed: {str(e)}")
