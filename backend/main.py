import re
from dotenv import load_dotenv
load_dotenv()

import os
from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from routers import company_data, company_search, forms, documents, agent, project_files, workspace, google, search, subcontractors, project_data, project_picker, auth_router, unified_projects
from models.database import engine, Base, SessionLocal, User
from auth import require_user, master_data_guard, client_ip, hash_password

Base.metadata.create_all(bind=engine)

# Additive schema patch: create_all() above creates missing TABLES but does not
# add new COLUMNS to a table that already exists (e.g. project_references on
# any install from before the price/area/third-party filter work). Each ALTER
# is tried independently and a "duplicate column" failure is silently ignored,
# so this is idempotent and safe to run on every startup.
def _migrate_project_reference_columns():
    from models.database import IS_SQLITE
    from models.migrations import add_missing_columns
    add_missing_columns(engine, IS_SQLITE)

_migrate_project_reference_columns()


def _seed_unified_projects():
    # Populate the unified project table on first boot (empty table) from the bundled data_sources/ workbooks.
    from models.database import SessionLocal, UnifiedProject
    from services import unified_projects as _up
    db = SessionLocal()
    try:
        if db.query(UnifiedProject).count() == 0:
            print("Unified projects:", _up.rebuild(db))
        else:
            # Rule: no start and no end date -> the project can't be called Ongoing; it's Unknown.
            n = db.query(UnifiedProject).filter(UnifiedProject.status == "Ongoing",
                                                (UnifiedProject.start_date.is_(None)) | (UnifiedProject.start_date == ""),
                                                (UnifiedProject.end_date.is_(None)) | (UnifiedProject.end_date == "")
                                                ).update({"status": "Unknown"}, synchronize_session=False)
            db.commit()
            if n:
                print(f"Unified projects: {n} ongoing projects without dates set to Unknown")
    except Exception as e:  # never block startup on seed data
        print("Unified projects seed failed:", e)
    finally:
        db.close()


_seed_unified_projects()


def _seed_contact_sub_rows():
    # Contact Person-1's three sub-contacts (MEP / HVAC / ALL) -- created once if missing, never
    # overwritten, so edits made on the Company page stick. See services/contacts.py.
    from services.contacts import ensure_sub_contact_rows
    db = SessionLocal()
    try:
        added = ensure_sub_contact_rows(db)
        if added:
            print(f"Contact Person-1 sub-contacts: added {added} rows")
    except Exception as e:  # never block startup on seed data
        print("Contact sub-contact seed failed:", e)
    finally:
        db.close()


_seed_contact_sub_rows()


def _warm_search_model():
    # Load the embedding model in the background at startup so the first Fill Form request does not
    # sit waiting on it (a cold load can take minutes).
    import threading

    def _load():
        try:
            from services.vector_store import VectorStore
            VectorStore()
            print("Search model ready")
        except Exception as e:
            print("Search model failed to load:", e)

    threading.Thread(target=_load, daemon=True).start()


_warm_search_model()

# First-boot admin seeding: if no users exist yet, create one from
# INITIAL_ADMIN_USERNAME/INITIAL_ADMIN_PASSWORD env vars so there's a way to
# log in at all on a fresh deploy. Only runs when the users table is empty --
# does nothing on every subsequent restart once at least one account exists.
def _seed_initial_admin():
    db = SessionLocal()
    try:
        if db.query(User).count() > 0:
            return
        username = os.getenv("INITIAL_ADMIN_USERNAME")
        password = os.getenv("INITIAL_ADMIN_PASSWORD")
        if not username or not password:
            print("[auth] No users exist yet and INITIAL_ADMIN_USERNAME/INITIAL_ADMIN_PASSWORD "
                  "are not set -- nobody will be able to log in until you set them and restart, "
                  "or create a user directly in the database.")
            return
        db.add(User(username=username, password_hash=hash_password(password), role="admin"))
        db.commit()
        print(f"[auth] Seeded initial admin user '{username}'.")
    finally:
        db.close()

_seed_initial_admin()


def _assign_roles():
    # Accounts made before roles existed have none: one of them becomes the admin (the
    # INITIAL_ADMIN_USERNAME account, else one named "admin", else the oldest) and the rest are users.
    db = SessionLocal()
    try:
        # Accounts without a role become users first and are saved, THEN one is made admin if none is:
        # this session doesn't flush on query, so doing it the other way round reset the new admin to "user".
        for u in db.query(User).filter((User.role.is_(None)) | (User.role == "")).all():
            u.role = "user"
        db.commit()
        if db.query(User).filter(User.role == "admin").count() == 0:
            first = (db.query(User).filter(User.username == (os.getenv("INITIAL_ADMIN_USERNAME") or "admin")).first()
                     or db.query(User).order_by(User.id).first())
            if first:
                first.role = "admin"
                db.commit()
                print(f"[auth] '{first.username}' is the admin.")
    except Exception as e:
        print("[auth] Could not assign roles:", e)
    finally:
        db.close()

_assign_roles()


def _fix_field_names():
    # Company Data label typos: "Years in Buniness" -> "Years in Business" (key too, so it is found
    # by the PQ rules). Runs on every start; does nothing once fixed.
    from models.database import CompanyField
    db = SessionLocal()
    try:
        wrong = db.query(CompanyField).filter(CompanyField.field_key == "years_in_buniness").first()
        if wrong:
            if not db.query(CompanyField).filter(CompanyField.field_key == "years_in_business").first():
                wrong.field_key = "years_in_business"
            wrong.field_label = "Years in Business"
            print("[data] Company Data field 'Years in Buniness' renamed to 'Years in Business'")
        for f in db.query(CompanyField).all():
            fixed = re.sub(r"\bBu(n|ss)iness\b", "Business", f.field_label or "", flags=re.I)
            if fixed != (f.field_label or ""):
                f.field_label = fixed
        db.commit()
    except Exception as e:
        print("[data] Could not fix field names:", e)
    finally:
        db.close()

_fix_field_names()

app = FastAPI(title="PreQue Automation API", version="1.0.0")

# SECURITY FIX: no rate limiting existed anywhere -- someone holding the
# (frontend-embedded, effectively public) API key could hammer any endpoint
# without limit. This throttles per source IP regardless of whether the key
# they're using is valid, which the auth.py lockout alone doesn't cover
# (that one only throttles INVALID keys). key_func reuses auth.py's
# client_ip so both defenses agree on who "one client" actually is behind
# Railway/Caddy's proxy, instead of slowapi's default (which would see only
# the proxy's own IP and rate-limit everyone as a single client).
limiter = Limiter(key_func=client_ip, default_limits=["120/minute"])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Every /api/* route requires a valid per-user JWT (see auth.py) obtained by
# logging in via /api/auth/login -- replaces the old model where a single
# static key was compiled into the public frontend build and shared by every
# visitor. auth_router itself is deliberately NOT in this list: /login has
# to be reachable without already having a token.
api_auth = [Depends(require_user)]
# Master data: readable by everyone, changed only by admins (auth.master_data_guard)
master_auth = [Depends(master_data_guard)]

app.include_router(auth_router.router, prefix="/api/auth", tags=["Auth"])
app.include_router(company_data.router, prefix="/api/company", tags=["Company Data"], dependencies=master_auth)
app.include_router(company_search.router, prefix="/api/company", tags=["Company Search"], dependencies=master_auth)
app.include_router(forms.router, prefix="/api/forms", tags=["Forms"], dependencies=api_auth)
app.include_router(documents.router, prefix="/api/documents", tags=["Documents"], dependencies=master_auth)
app.include_router(agent.router, prefix="/api/agent", tags=["Agent"], dependencies=api_auth)
app.include_router(project_files.router, prefix="/api/project-files", tags=["Project Files"], dependencies=master_auth)
app.include_router(workspace.router, prefix="/api/workspace", tags=["Workspace"], dependencies=api_auth)
app.include_router(google.router, prefix="/api/google", tags=["Google Integration"], dependencies=api_auth)
app.include_router(search.router, prefix="/api/search", tags=["Search"], dependencies=api_auth)
app.include_router(subcontractors.router, prefix="/api/subcontractors", tags=["Subcontractors"], dependencies=master_auth)
app.include_router(project_data.router, prefix="/api/project-data", tags=["Project Data"], dependencies=master_auth)
app.include_router(project_picker.router, prefix="/api/project-picker", tags=["Project Picker"], dependencies=api_auth)
app.include_router(unified_projects.router, prefix="/api/unified-projects", tags=["Unified Projects"], dependencies=master_auth)

# Always available, unauthenticated (registered directly on `app`, not
# through one of the api_auth-gated routers above) -- this is what the
# Docker HEALTHCHECK and any platform health-checker actually probes, and
# it works whether or not a built frontend is bundled.
@app.get("/api/health")
def health():
    return {"status": "PreQue Automation API running"}


# Serve the built frontend (frontend/dist, copied to backend/static in the
# Docker image) from the same origin as the API in production. This is
# entirely optional -- in local dev, backend/static doesn't exist, so none
# of this registers and the Vite dev server on :5173 is used instead, as
# before. Registered LAST so it can never shadow an /api/* route: FastAPI
# matches routes in registration order, and every router above was already
# added by this point.
FRONTEND_DIST = os.path.join(os.path.dirname(__file__), "static")

if os.path.isdir(FRONTEND_DIST):
    # FIX (found by actually testing this, not just reading it): a plain
    # `@app.get("/")` health-check endpoint used to live where this block
    # is now. Since it was registered before this catch-all, it permanently
    # shadowed "/" -- visiting the deployed app's root URL showed raw JSON
    # instead of the React app. Moved that check to /api/health above so
    # "/" is free for the SPA to actually own here.
    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        index_path = os.path.join(FRONTEND_DIST, "index.html")
        if not full_path:
            return FileResponse(index_path)
        # Path traversal guard: resolve and confirm the requested file is
        # still inside FRONTEND_DIST before ever serving it -- full_path
        # comes straight from the URL and a request like
        # "/../../backend/.env" would otherwise walk right out of the
        # intended static directory.
        candidate = os.path.normpath(os.path.join(FRONTEND_DIST, full_path))
        if os.path.commonpath([candidate, FRONTEND_DIST]) == FRONTEND_DIST and os.path.isfile(candidate):
            return FileResponse(candidate)
        # Any other unmatched path (a client-side route like /history,
        # /company, etc.) falls back to index.html so React Router can
        # handle it -- this is the standard SPA-hosting pattern.
        return FileResponse(index_path)
else:
    # No frontend bundled (e.g. plain local dev, `uvicorn main:app` without
    # having built into backend/static) -- keep "/" answering with a plain
    # status so hitting the bare API root isn't just a 404.
    @app.get("/")
    def root():
        return {"status": "PreQue Automation API running"}
