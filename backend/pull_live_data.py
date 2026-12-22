"""Copy the live PreQue site's data into your LOCAL database, for testing.

    .venv\\Scripts\\python.exe pull_live_data.py                 # data only
    .venv\\Scripts\\python.exe pull_live_data.py --with-files    # also download File Cabinet files
    .venv\\Scripts\\python.exe pull_live_data.py --files-only    # ONLY download the File Cabinet files;
                                                                  # the local database is not touched

It asks for your live-site username and password (typed here, never stored), signs in, and
only READS from the live site: one login request, then GET requests. Nothing is sent back to the
live site and its data is never changed.

What is copied (each local table is emptied first, then filled with the live rows):
    Company Data fields, Financials, Project References, Subcontractors,
    File Cabinet / Documents list, Workspaces, Project Data sheets + records + columns.
Not copied: users (passwords are not exposed by the API -- keep your local login), filled-form
history, and Unified Projects (rebuilt locally from backend/data_sources/ on startup).

Safety:
- Runs only when the local database is the SQLite file (DATABASE_URL=sqlite:...), so it can never
  write into an online Postgres database by mistake.
- Copies preque.db to preque.db.bak-<timestamp> before changing anything.
- Afterwards the Contact Person-1 sub-contacts are re-added if the live data does not have them
  (services/contacts.py).
"""
import argparse
import getpass
import json
import os
import shutil
import sys
import hashlib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)  # the app's relative paths (preque.db, uploads/) are relative to backend/
sys.path.insert(0, HERE)

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(HERE, ".env"))

DEFAULT_URL = os.getenv("PREQUE_LIVE_URL", "")  # the live site's address: set PREQUE_LIVE_URL in backend/.env or pass --url
FILES_DIR = os.path.join("uploads", "project_files")


class LiveAPI:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.token = None

    def _request(self, method, path, body=None, raw=False):
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                content = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise SystemExit(f"Live site returned {e.code} for {method} {path}: {detail}")
        except urllib.error.URLError as e:
            raise SystemExit(f"Could not reach {self.base}: {e.reason}")
        return content if raw else json.loads(content or b"null")

    def login(self, username, password):
        d = self._request("POST", "/api/auth/login", {"username": username, "password": password})
        self.token = d.get("access_token") or d.get("token")
        if not self.token:
            raise SystemExit("Login did not return a token.")

    def get(self, path, **params):
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return self._request("GET", path + (f"?{qs}" if qs else ""))

    def download(self, path):
        return self._request("GET", path, raw=True)


def q(segment: str) -> str:
    return urllib.parse.quote(str(segment), safe="")


# ── fetch ────────────────────────────────────────────────────────────────
def fetch_all(api: LiveAPI) -> dict:
    out = {}

    print("Company Data fields ...", end=" ", flush=True)
    out["company_fields"] = api.get("/api/company/fields")["fields"]
    print(len(out["company_fields"]))

    print("Financial records ...", end=" ", flush=True)
    out["financial_records"] = api.get("/api/company/financial-records")
    print(len(out["financial_records"]))

    print("Project references ...", end=" ", flush=True)
    refs, page = [], 1
    while True:
        d = api.get("/api/company/project-references", page=page, page_size=200)
        refs += d["items"]
        if not d["items"] or len(refs) >= d["total"]:
            break
        page += 1
    out["project_references"] = refs
    print(len(refs))

    print("Subcontractors ...", end=" ", flush=True)
    out["subcontractors"] = api.get("/api/subcontractors/")
    print(len(out["subcontractors"]))

    print("File Cabinet / Documents list ...", end=" ", flush=True)
    out["project_files"] = api.get("/api/project-files/")["files"]
    print(len(out["project_files"]))

    print("Workspaces ...", end=" ", flush=True)
    out["workspace_packages"] = api.get("/api/workspace/")
    print(len(out["workspace_packages"]))

    print("Project Data ...", end=" ", flush=True)
    files = api.get("/api/project-data/files")
    sheets, records = [], []
    for f in files:
        for s in f["sheets"]:
            sheets.append({
                "source_file": f["source_file"], "source_sheet": s["source_sheet"],
                "column_order": s.get("columns"), "row_count": s.get("row_count") or 0,
                "parser_used": s.get("parser_used"), "first_uploaded_at": f.get("first_uploaded_at"),
            })
            page = 1
            while True:
                d = api.get(f"/api/project-data/files/{q(f['source_file'])}/sheets/{q(s['source_sheet'])}/records",
                            page=page, page_size=200)
                for r in d["records"]:
                    data = r.get("data") or {}
                    hash_input = f"{f['source_file']}|{s['source_sheet']}|{r.get('row_number')}|{sorted(data.items())}"
                    records.append({
                        "id": r["id"], "source_file": f["source_file"], "source_sheet": s["source_sheet"],
                        "row_number": r.get("row_number"), "primary_label": None, "data": data,
                        "search_text": " ".join(str(v).lower() for v in data.values() if v),
                        "row_hash": hashlib.sha256(hash_input.encode("utf-8")).hexdigest(),
                    })
                if not d["records"] or page * 200 >= d["total"]:
                    break
                page += 1
    out["project_data_sheets"] = sheets
    out["project_data_records"] = records
    out["project_data_columns"] = api.get("/api/project-data/columns")
    print(f"{len(sheets)} sheets, {len(records)} rows, {len(out['project_data_columns'])} columns")
    return out


# ── write locally ────────────────────────────────────────────────────────
def to_rows(model, items):
    from sqlalchemy import DateTime
    cols = {c.name: c for c in model.__table__.columns}
    rows = []
    for item in items:
        row = {}
        for k, v in item.items():
            if k not in cols:
                continue
            if isinstance(cols[k].type, DateTime) and isinstance(v, str):
                try:
                    v = datetime.fromisoformat(v.replace("Z", "+00:00")).replace(tzinfo=None)
                except ValueError:
                    v = None
            row[k] = v
        rows.append(row)
    return rows


def write_local(data: dict):
    from models.database import (SessionLocal, CompanyField, FinancialRecord, ProjectReference, SubContractor,
                                 ProjectFile, WorkspacePackage, ProjectDataSheet, ProjectDataRecord, ProjectDataColumn)
    from services.contacts import ensure_sub_contact_rows

    plan = [
        (CompanyField, "company_fields"), (FinancialRecord, "financial_records"),
        (ProjectReference, "project_references"), (SubContractor, "subcontractors"),
        (ProjectFile, "project_files"), (WorkspacePackage, "workspace_packages"),
        (ProjectDataSheet, "project_data_sheets"), (ProjectDataRecord, "project_data_records"),
        (ProjectDataColumn, "project_data_columns"),
    ]
    db = SessionLocal()
    try:
        for model, key in plan:
            db.query(model).delete()
            rows = to_rows(model, data[key])
            if model is ProjectDataColumn or model is ProjectDataSheet:
                for r in rows:
                    r.pop("id", None)  # these endpoints do not return ids; let the database number them
            if rows:
                db.bulk_insert_mappings(model, rows)
            print(f"  {model.__tablename__}: {len(rows)} rows")
        db.commit()
        added = ensure_sub_contact_rows(db)
        if added:
            print(f"  + re-added {added} Contact Person-1 sub-contact rows")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def download_files(api: LiveAPI, files: list):
    os.makedirs(FILES_DIR, exist_ok=True)
    got = skipped = missing = 0
    for f in files:
        name = f.get("filename")
        if not name:
            continue
        dest = os.path.join(FILES_DIR, os.path.basename(name))
        if os.path.exists(dest):
            skipped += 1
            continue
        try:
            content = api.download(f"/api/project-files/{f['id']}/download")
        except SystemExit as e:
            print(f"  could not download '{name}': {e}")
            missing += 1
            continue
        with open(dest, "wb") as out:
            out.write(content)
        got += 1
        print(f"  {got}: {name}")
    print(f"Files: {got} downloaded, {skipped} already here, {missing} not available")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=DEFAULT_URL, help=f"live site address (default {DEFAULT_URL})")
    ap.add_argument("--with-files", action="store_true", help="also download the File Cabinet / Documents files")
    ap.add_argument("--files-only", action="store_true",
                    help="only download the File Cabinet / Documents files; the local database is left as it is")
    ap.add_argument("--yes", action="store_true", help="do not ask before replacing local data")
    args = ap.parse_args()
    if not args.url:
        sys.exit("Give the live site's address: --url https://... (or set PREQUE_LIVE_URL in backend/.env)")

    from models.database import DATABASE_URL
    if not DATABASE_URL.startswith("sqlite"):
        raise SystemExit("Stopped: DATABASE_URL in backend/.env is not the local SQLite file. This script only "
                         "writes into a local preque.db, so it never touches an online database.")
    db_file = DATABASE_URL.split("///", 1)[-1]

    print(f"Live site: {args.url}")
    print("Sign in with your LIVE-site account (only used to read data; nothing is stored).")
    username = input("Username: ").strip()
    password = getpass.getpass("Password (hidden): ")
    api = LiveAPI(args.url)
    api.login(username, password)
    if args.files_only:
        print("Signed in. Reading the File Cabinet list ...")
        files = api.get("/api/project-files/")["files"]
        print(f"{len(files)} entries. Downloading files (nothing in the local database is changed) ...")
        download_files(api, files)
        print("\nDone. Workspace ZIPs and SharePoint exports can now include these files.")
        return

    print("Signed in. Reading data ...")

    data = fetch_all(api)

    if not args.yes:
        ans = input(f"\nReplace the local copies of these tables in {db_file} with the live data? [y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            raise SystemExit("Cancelled, nothing changed.")

    if os.path.exists(db_file):
        backup = f"{db_file}.bak-{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        shutil.copy2(db_file, backup)
        print(f"Backed up local database to {backup}")

    print("Writing local database ...")
    write_local(data)

    if args.with_files:
        print("Downloading files ...")
        download_files(api, data["project_files"])

    print("\nDone. Refresh http://localhost:5173 to see the live data locally.")


if __name__ == "__main__":
    main()
