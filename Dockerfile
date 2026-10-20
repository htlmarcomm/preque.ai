# Multi-stage build: compile the frontend, then bake it into the backend
# image so one container serves both (same origin -- no CORS to configure
# in production, see backend/main.py's serve_spa).

# ---- Stage 1: build the frontend ----
FROM node:20-slim AS frontend-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
# No VITE_API_URL passed here on purpose -- the built bundle talks to
# whatever origin it's served from (see frontend/src/lib/api.js). There used
# to be a VITE_API_KEY build-arg baked in here too, which was the actual
# root cause of a real security finding: anyone who opened devtools on the
# live site could read that "secret" straight out of the public JS bundle.
# Auth is now real per-user login (backend/auth.py, routers/auth_router.py)
# -- nothing secret is compiled into the build anymore, so there's nothing
# to pass here.
RUN npm run build

# ---- Stage 2: backend + LibreOffice (needed to render each Excel sheet to
# an image for the GPT vision fill step) + poppler (pdf2image's pdftoppm) ----
FROM python:3.13-slim AS backend

# libreoffice-calc alone is frequently missing transitive deps for headless
# conversion in slim images; the full metapackage is the reliable option.
# fonts-dejavu-core keeps rendered PDFs from using garbled/missing-glyph
# fallback fonts. curl is only for the container healthcheck.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libreoffice \
    poppler-utils \
    fonts-dejavu-core \
    curl \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/backend

COPY backend/requirements.txt ./
# CPU-only torch build -- the default PyPI wheel pulls in ~2GB of nvidia
# CUDA/cuDNN packages this container will never use (no GPU on Railway/
# Oracle/most hosts). Installing this first satisfies sentence-transformers'
# torch dependency before requirements.txt gets to it.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./
COPY --from=frontend-build /app/frontend/dist ./static

# uploads/ and the sqlite db both live under here -- mount your platform's
# persistent volume at /app/backend/uploads (see DEPLOY.md) and set
# DATABASE_URL=sqlite:///./uploads/preque.db so a single volume covers both.
RUN mkdir -p uploads/forms uploads/outputs uploads/project_files uploads/project_data_imports uploads/outputs

# SECURITY FIX: this container used to run as root with no USER directive --
# standard defense-in-depth gap. If any dependency here (LibreOffice,
# poppler, a Python package) ever had an exploitable bug, root-in-container
# is a bigger blast radius than it needs to be for a process that only needs
# to read/write its own uploads dir and listen on 8000. -m creates a real
# home dir (/home/appuser) since LibreOffice's headless conversion needs a
# writable HOME for its profile -- it errors out without one. chown happens
# BEFORE the USER switch, and before any `docker run -v ...` volume mount
# would attach at /app/backend/uploads, so a fresh named volume inherits
# this ownership on first initialization (Docker copies the image's existing
# dir permissions into a brand-new volume).
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser
ENV HOME=/home/appuser

# Download the search model into the image now, so a cold start does not spend minutes fetching it.
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('all-MiniLM-L6-v2')"

# Cloud Run (and most PaaS hosts) tell the app which port to listen on through $PORT; 8000 otherwise.
ENV PORT=8000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -f http://127.0.0.1:${PORT}/api/health || exit 1

CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT}"]
