# KharchIQ API on Vercel

FastAPI + SQLAlchemy backend, ready to deploy as a Vercel serverless function backed by Postgres (Neon).

Vercel detects `app/main.py` and the `app` object automatically. No `api/` folder or adapter is needed.

## Deploy

**1. Push to GitHub** (from this folder)

```bash
git init
git add .
git commit -m "KharchIQ backend"
git branch -M main
git remote add origin https://github.com/<you>/<repo>.git
git push -u origin main
```

Check that `cashfree.local.json` and `.env` are not in the commit (`.gitignore` already excludes them).

**2. Import into Vercel**

Vercel dashboard → **Add New → Project** → pick the repo → **Deploy**.
If the repo contains this folder as a subfolder, set **Root Directory** to it.

The first deploy will answer every request with a `503 No database configured` message. That is expected until step 3.

**3. Attach a database**

Project → **Storage** → **Create Database** → **Neon** (Postgres).

- Region: **Singapore (aws-ap-southeast-1)**. It is the closest Neon region to India, and `vercel.json` already runs the function in Singapore (`sin1`) so the two sit side by side.
- Connect it to **all environments**. Vercel adds `DATABASE_URL` for you.

Tables and the starter campaign are created automatically on first start.

**4. Add environment variables**

Project → **Settings → Environment Variables**. See `.env.example` for the full list.

| Variable | Needed for |
| --- | --- |
| `KHARCHIQ_BRAND_TOKEN` | Brand endpoints (`/brands/...`) |
| `KHARCHIQ_ADMIN_TOKEN` | Admin endpoints (`/admin/...`) |
| `KHARCHIQ_ORIGINS` | Your frontend URL(s), comma separated, e.g. `https://myapp.vercel.app` |
| `KHARCHIQ_CONSUMER_TOKEN` | Optional shared demo consumer |
| `GOOGLE_WEB_CLIENT_ID` | Google sign-in |
| `CASHFREE_APP_ID`, `CASHFREE_SECRET_KEY` | Brand funding (payment links) |
| `CASHFREE_PAYOUT_APP_ID`, `CASHFREE_PAYOUT_SECRET_KEY` | Reviewer bank accounts and payouts |

Generate each token with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Every role must use a different token, and the app refuses to start otherwise. Treat these like passwords.

**5. Redeploy**

Deployments → latest → **⋯ → Redeploy**. Environment variable changes only apply to new deployments.

## Your endpoints

Base URL: `https://<your-project>.vercel.app`

| URL | What |
| --- | --- |
| `/health` | Health check |
| `/docs` | Interactive list of every endpoint (Swagger UI) |
| `/api/v1/auth/signup`, `/auth/login`, `/auth/google` | Consumer accounts |
| `/api/v1/home`, `/tasks`, `/surveys/...`, `/receipts`, `/wallet`, ... | Consumer app |
| `/api/v1/brands/...` | Brand campaigns |
| `/api/v1/admin/...` | Moderation and payouts |

Send `Authorization: Bearer <token>` on every `/api/v1` call except signup and login.

## Things to know on Vercel

- **Request size limit is 4.5 MB.** Images are sent as base64 (about 33% bigger), so a photo above roughly 3 MB will get a `413` before it reaches the app. Resize or compress images in the frontend before upload.
- **No local disk.** SQLite will not work on Vercel, which is why Postgres is required.
- **Cashfree calls go to the sandbox** (`sandbox.cashfree.com` is hardcoded in `app/payments.py`). Change it before taking real money.
- **Preview deployments may sit behind Vercel's Deployment Protection**, which returns a login page instead of your API. Use the production URL from your frontend, or adjust it under Settings → Deployment Protection.
- Tables are created with `create_all`, which only adds missing tables. If you change columns later, use a migration tool such as Alembic.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload        # uses a local SQLite file
python -m unittest tests.test_workflows
```

To test against Postgres locally, set `DATABASE_URL` first. `postgres://` and `postgresql://` URLs are converted automatically.

## If Vercel cannot find the app

Add a `pyproject.toml` that names it explicitly and lists the same dependencies as `requirements.txt`:

```toml
[project]
name = "kharchiq-backend"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
  "fastapi>=0.115,<1",
  "uvicorn>=0.34,<1",
  "sqlalchemy>=2.0,<2.1",
  "psycopg[binary]>=3.2,<4",
  "pillow>=12.2,<13",
  "httpx>=0.28,<1",
  "google-auth[requests]>=2.38,<3",
]

[tool.vercel]
entrypoint = "app.main:app"
```
