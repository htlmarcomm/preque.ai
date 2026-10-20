# Deploying PreQue on Google Cloud Run (free tier) with Neon Postgres

How it fits together:

| Piece | Service | Why |
|---|---|---|
| The app (API + screens) | **Cloud Run** | Runs the Docker image (LibreOffice and the search model included), switches off when idle, so you only use the free allowance while someone is working |
| Database | **Neon** (free Postgres) | The app's tables. The data is about 62 MB, the free plan holds 0.5 GB |
| Uploaded files | **Cloud Storage** bucket, mounted as the `uploads` folder | No code change: the app keeps reading and writing `uploads/...` as before |
| Secrets | **Secret Manager** | Gemini key, login secret and database address are not stored in the image |

Tested here: the whole app against Postgres (login, form fill, project tables with extra rows, documents folder, downloads, zip, search, Excel export) and the SQLite to Postgres copy. **Not tested here: the Google Cloud and Neon steps themselves**, because they need your accounts. The commands below follow Google's current documentation; if a command errors, send me the message.

## Before you start

- A **Google account** and a **billing card** (needed even for free-tier use; new accounts also get a trial credit).
- A **Neon account** (free, no card): https://neon.com
- **Google Cloud CLI** (`gcloud`): https://cloud.google.com/sdk/docs/install
- Pick the region **`us-central1`**: Cloud Run's free tier applies to certain US regions (check the current list on https://cloud.google.com/run/pricing). The app will be a bit slower from India (about 0.3 s per click) but still fine.

## 1. Neon database

1. Create a Neon project, region **AWS US East (Ohio)** (closest to `us-central1`).
2. Copy the **connection string** (looks like `postgresql://user:password@ep-xxx.us-east-2.aws.neon.tech/neondb?sslmode=require`).
3. Copy your current data into it. From the `backend` folder:
   ```powershell
   venv\Scripts\python.exe migrate_sqlite_to_postgres.py preque.db "PASTE_NEON_CONNECTION_STRING"
   ```
   It prints how many rows it copied per table. Your admin login (`admin` / your password) is copied too.

## 2. Google Cloud project

```powershell
gcloud auth login
gcloud projects create preque-htl --name "HTL PreQue"        # pick any unique id
gcloud config set project preque-htl
# link your billing account (list them with: gcloud billing accounts list)
gcloud billing projects link preque-htl --billing-account=XXXXXX-XXXXXX-XXXXXX
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com storage.googleapis.com
```

## 3. File storage bucket

```powershell
gcloud storage buckets create gs://preque-htl-files --location=us-central1 --uniform-bucket-level-access
gcloud storage rsync --recursive backend\uploads gs://preque-htl-files
```

The second command copies your existing uploads (about 140 MB).

## 4. Secrets

```powershell
# the Neon connection string from step 1
"PASTE_NEON_CONNECTION_STRING" | gcloud secrets create preque-database-url --data-file=-
# a long random string used to sign logins
python -c "import secrets; print(secrets.token_urlsafe(48))" | gcloud secrets create preque-jwt-secret --data-file=-
# your Gemini key (the OPENAI_API_KEY line in backend\.env)
"PASTE_GEMINI_KEY" | gcloud secrets create preque-gemini-key --data-file=-

# let the app read them and use the bucket
$PROJECT_NUMBER = gcloud projects describe preque-htl --format="value(projectNumber)"
$SA = "$PROJECT_NUMBER-compute@developer.gserviceaccount.com"
foreach ($s in "preque-database-url","preque-jwt-secret","preque-gemini-key") {
  gcloud secrets add-iam-policy-binding $s --member="serviceAccount:$SA" --role="roles/secretmanager.secretAccessor"
}
gcloud storage buckets add-iam-policy-binding gs://preque-htl-files --member="serviceAccount:$SA" --role="roles/storage.objectUser"
```

## 5. Deploy

Run this from the repository folder (the one with the `Dockerfile`). The first build takes about 15-25 minutes (LibreOffice and the search model are large).

```powershell
gcloud run deploy preque `
  --source . `
  --region us-central1 `
  --allow-unauthenticated `
  --memory 4Gi --cpu 2 --cpu-boost `
  --timeout 3600 --concurrency 4 `
  --min-instances 0 --max-instances 1 `
  --execution-environment gen2 `
  --set-secrets "DATABASE_URL=preque-database-url:latest,JWT_SECRET=preque-jwt-secret:latest,OPENAI_API_KEY=preque-gemini-key:latest" `
  --set-env-vars "INITIAL_ADMIN_USERNAME=admin" `
  --add-volume "name=uploads,type=cloud-storage,bucket=preque-htl-files,mount-options=uid=1000;gid=1000" `
  --add-volume-mount "volume=uploads,mount-path=/app/backend/uploads"
```

It prints the app's address (`https://preque-xxxxx-uc.a.run.app`). Open it and sign in with `admin` and your usual password.

Why these settings:
- `--max-instances 1`: one running copy keeps the login lock-out counter and memory use simple.
- `--min-instances 0`: switches off when idle, which keeps it free. The first click after a quiet spell takes about 30-90 seconds.
- `--timeout 3600`: a big form fill can take minutes.
- `--memory 4Gi --cpu 2`: LibreOffice and the search model need the room.

## 6. Check it

- `https://YOUR-ADDRESS/api/health` shows `{"status":"PreQue Automation API running"}`.
- Sign in, then upload a form on Fill Form and run it once end to end.
- The first request after idle is slow; that is expected.

## 7. Updating later

Re-run the `gcloud run deploy ...` command from step 5 after pulling the latest code. To roll back, open the service in the Cloud Run console, Revisions, and send traffic to the earlier one.

## Keeping it free

- Set a **budget alert** (Billing, Budgets & alerts, about ₹500 a month, alerts at 80% and 100%).
- The free allowance is per month (roughly 2 million requests, 180,000 vCPU-seconds and 360,000 GiB-seconds on Google's published free tier; confirm the current numbers). With 2 vCPU and 4 GiB, that is roughly 25 hours of active running a month, enough for occasional use by a small team. Heavy daily use may go beyond it and cost a few dollars.
- Neon's free plan sleeps the database after a few minutes idle; the first query after that adds about a second.

## Known differences from the always-on setup

- **Cold starts** after idle (30-90 s on the first request).
- **Login lock-out and rate limits** are held in memory, so they reset when the app switches off and on.
- **Files** live in the bucket and are read through a mount, so very large folders (thousands of files) list a little slower than a local disk.
- **Gemini's free daily quota** is separate and is shared by everyone using the app.
