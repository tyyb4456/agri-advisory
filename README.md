# 🌾 Agri Advisory System — Punjab, Pakistan

An AI-powered agricultural advisory platform for smallholder farmers in Punjab. Farmers send WhatsApp photos of their crops and receive disease diagnoses and treatment advice in Urdu within 30 seconds. Extension workers follow farmers, fields and advisories across the district from a React dashboard.

---

## Table of Contents

- [System Overview](#system-overview)
- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Prerequisites](#prerequisites)
- [Project Structure](#project-structure)
- [Local Setup](#local-setup)
  - [1. Clone the Repository](#1-clone-the-repository)
  - [Run with Docker](#run-with-docker)
  - [2. Backend Setup](#2-backend-setup)
  - [3. Database Setup](#3-database-setup)
  - [4. Run Celery Workers](#4-run-celery-workers)
  - [5. Frontend — Agri Dashboard](#5-frontend--agri-dashboard)
  - [6. Frontend — Farmer Portal](#6-frontend--farmer-portal)
- [Environment Variables](#environment-variables)
- [API Reference](#api-reference)
- [WhatsApp Webhook Setup](#whatsapp-webhook-setup)
- [How the AI Pipeline Works](#how-the-ai-pipeline-works)
- [Build Phases](#build-phases)

---

## System Overview

The system has four independent processing tracks:

| Track | Description | Latency |
|---|---|---|
| **WhatsApp photo inference** | Farmer sends image → disease diagnosis → reply | < 30s |
| **Conversational advisory** | LangChain tool-calling agent (create_agent) + Gemini | 10–30s |
| **Scheduled batch jobs** | Cleanup of stuck requests and old photos, weekly reports | Every 10 min / Nightly / Weekly |
| **REST API** | Serves the React dashboard for extension workers | < 200ms |

---

## Architecture

```
WhatsApp Cloud API
       │
       ▼
FastAPI Webhook Handler
       │
       └─── Celery Task Queue (Redis broker)
                   │
                   ▼
        LangChain create_agent (reasoning + tool loop)
        ┌─────────────────────────────────────┐
        │ get_farmer_profile                  │
        │ analyze_crop_photo    ← Gemini Vision│
        │ get_weather           ← Open-Meteo   │
        │ save_farmer_profile   ← onboarding   │
        │ save_field_location                  │
        └─────────────────────────────────────┘
                   │
                   ▼
        PostgreSQL (farmers, fields, advisory_requests)
                   │
                   ▼
        WhatsApp reply to farmer

Celery Beat (Scheduled)
  ├── Every 10 min: cleanup_stuck_advisories
  ├── Nightly: purge_stale_image_blobs
  └── Weekly:  generate_weekly_farmer_reports (Sunday 8am PKT)

React Frontends
  ├── agri-dashboard (port 3000) — Extension workers
  └── farmer-portal  (port 3001) — Farmer registration + disease scan
```

---

## Tech Stack

**Backend**
- [FastAPI](https://fastapi.tiangolo.com/) — async REST API
- [SQLAlchemy](https://www.sqlalchemy.org/) (async) + [PostgreSQL](https://www.postgresql.org/)
- [Alembic](https://alembic.sqlalchemy.org/) — database migrations
- [Celery](https://docs.celeryq.dev/) + [Redis](https://redis.io/) — task queue, beat scheduler, and conversation memory
- [LangChain agents](https://docs.langchain.com/oss/python/langchain/agents) — tool-calling agent runtime on [LangGraph](https://langchain-ai.github.io/langgraph/)
- [Google Gemini 2.5 Flash](https://ai.google.dev/) — vision + text LLM
- [Open-Meteo](https://open-meteo.com/) — free weather API (no key required)

**Frontend**
- [React 19](https://react.dev/) + [Vite 8](https://vite.dev/)
- [Tailwind CSS v4](https://tailwindcss.com/)
- [React Leaflet](https://react-leaflet.js.org/) — interactive field maps
- [Axios](https://axios-http.com/)

---

## Prerequisites

Make sure you have the following installed:

- **[Docker](https://www.docker.com/)** with Compose, or Postgres 17 and Redis 7.4 of your own
- **Python 3.12+** and **[uv](https://docs.astral.sh/uv/)**
- **Node.js 20+** and **npm**
- A **Google AI Studio** API key (for Gemini)
- *(Optional)* A **WhatsApp Business Cloud API** token and phone number ID for live WhatsApp messaging

---

## Project Structure

```
agri_advisory/
├── app/
│   ├── main.py                    # FastAPI app factory
│   ├── api/v1/
│   │   ├── auth.py                # JWT register/login
│   │   ├── farmers.py             # Farmer CRUD
│   │   ├── fields.py              # Field registration
│   │   ├── dashboard.py           # Stats, maps, farmer detail
│   │   ├── detections.py          # Direct image upload scan
│   │   └── webhooks.py            # WhatsApp webhook receiver
│   ├── core/
│   │   ├── config.py              # Pydantic settings
│   │   ├── security.py            # JWT + bcrypt
│   │   └── dependencies.py        # DB session, auth, Redis
│   ├── services/
│   │   ├── advisory_agent.py      # Tool-calling conversational agent
│   │   ├── satellite.py           # Open-Meteo weather and forecast
│   │   └── whatsapp.py            # WhatsApp Cloud API client
│   ├── tasks/
│   │   ├── celery_app.py          # Celery + Beat config
│   │   ├── advisory_tasks.py      # Async advisory generation
│   │   └── report_tasks.py        # Weekly farmer summaries
│   ├── models/                    # SQLAlchemy ORM models
│   └── schemas/                   # Pydantic request/response schemas
├── agri-dashboard/                # React dashboard (extension workers)
├── farmer-portal/                 # React portal (farmer registration + scan)
├── alembic/                       # DB migrations
├── scripts/check_stack.sh         # Builds and runs the whole stack as a check
├── Dockerfile
├── docker-compose.yml             # Production settings
├── docker-compose.dev.yml         # Added for development
├── pyproject.toml, uv.lock        # The Python packages
└── .env                           # ← you create this
```

---

## Local Setup

### 1. Clone the Repository

```bash
git clone https://github.com/your-username/agri-advisory.git
cd agri-advisory
```

---

### Run with Docker

Create `.env` first (see [Environment Variables](#environment-variables)). Every start runs the database migrations before the app.

**Development:** your code is mounted, the API reloads, and Postgres and Redis are on `localhost:5433` and `localhost:6380`. Restart the worker and beat yourself after a change.

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

**Production:** the code comes from the image, and only the API can be reached, on `127.0.0.1:8000`. For an update, first stop the app and make a backup:

```bash
docker compose build
docker compose stop api celery-worker celery-beat
docker compose exec postgres pg_dump -U postgres -Fc -f /tmp/agri.dump agri_advisory
docker compose cp postgres:/tmp/agri.dump ./agri.dump    # farmer data: move it to a safe place
docker compose up -d --wait
curl http://127.0.0.1:8000/ready
```

On the first start, skip the `stop`, `pg_dump` and `cp` lines.

- `GET /health` says the process is up. `GET /ready` also checks Postgres and Redis and answers 200 or 503. Point your uptime monitor at `/ready`; the reason for a 503 is in the API's log.
- **Behind a proxy**, set `TRUSTED_PROXIES`, or all callers share one rate limit. Requests from a proxy on the same machine reach the container from Docker's gateway address: `docker network inspect agri-advisor-ai_default --format '{{(index .IPAM.Config 0).Gateway}}'`. Check it again if the network is made again.
- `docker compose down` keeps the data. `docker compose down --volumes` deletes the database.
- `bash scripts/check_stack.sh` builds the image and tests the whole stack on a copy with its own data. CI does the same.

Commands inside Docker, for example the first admin: `docker compose exec api python -m app.add_admin`

---

### 2. Backend Setup

To run the app without Docker:

```bash
uv sync
```

**Create your `.env` file** (see [Environment Variables](#environment-variables) below).

**Start the FastAPI server** (after the [database setup](#3-database-setup)):

```bash
uv run uvicorn app.main:app --reload --port 8000 --no-proxy-headers
```

The API will be available at `http://localhost:8000`. With `ENVIRONMENT=development`, interactive docs are at `http://localhost:8000/docs`.

---

### 3. Database Setup

**Create the PostgreSQL database:**

```bash
psql -U postgres
CREATE DATABASE agri_advisory;
\q
```

**Run all Alembic migrations:**

```bash
uv run alembic upgrade head
```

**Create your first admin.** The command asks for an email and a password of at least 12 characters. It can also reset an existing account:

```bash
uv run python -m app.add_admin
```

After that, an admin creates other accounts with `POST /auth/register`.

**Manage a user.** Each command ends the user's sessions at once:

```bash
uv run python -m app.manage_user disable worker@example.com
uv run python -m app.manage_user enable worker@example.com
uv run python -m app.manage_user role worker@example.com extension_worker
uv run python -m app.manage_user logout worker@example.com
```

---

### 4. Run Celery Workers

Open two additional terminal tabs :

**Tab 1 — Advisory + default worker:**

```bash
uv run celery -A app.tasks.celery_app worker --loglevel=info -Q advisory,default --pool=solo
```

**Tab 2 — Celery Beat scheduler** (for nightly/weekly jobs):

```bash
uv run celery -A app.tasks.celery_app beat --loglevel=info
```

> **Note:** `--pool=solo` is recommended for local development on Windows. On Linux/macOS you can use the default prefork pool.

---

### 5. Frontend — Agri Dashboard

The dashboard is for extension workers (login required).

```bash
cd agri-dashboard
npm install
npm run dev
```

Open `http://localhost:3000`. Log in with the admin user you created above.

---

### 6. Frontend — Farmer Portal

The portal is for farmer self-registration and crop disease scanning. It has no login, so anyone who knows a phone number can use that farmer's data. Its endpoints return 404 unless you set `FARMER_PORTAL_ENABLED=true`. Do that only on your own machine, never on a server others can reach.

```bash
cd farmer-portal
npm install
npm run dev
```

Open `http://localhost:3001`.

---

## Environment Variables

Create a `.env` file in the project root:

```env
# ── Database ──────────────────────────────────────────────────
DATABASE_URL=postgresql+asyncpg://postgres:yourpassword@localhost:5432/agri_advisory

# ── Security ──────────────────────────────────────────────────
# At least 32 characters, or the app does not start. Make one with:
#   python -c "import secrets; print(secrets.token_urlsafe(48))"
SECRET_KEY=
ACCESS_TOKEN_MINUTES=480          # how long a login lasts

# ── Google Gemini (required for AI advisory) ──────────────────
GOOGLE_API_KEY=your-google-ai-studio-api-key

# ── Redis ─────────────────────────────────────────────────────
REDIS_URL=redis://localhost:6379/0
# Optional. Blank means databases 1 and 2 of REDIS_URL.
CELERY_BROKER_URL=
CELERY_RESULT_BACKEND=

# ── WhatsApp Cloud API (optional — needed for live WhatsApp) ──
WHATSAPP_TOKEN=your-whatsapp-access-token
WHATSAPP_PHONE_NUMBER_ID=your-phone-number-id
WHATSAPP_VERIFY_TOKEN=any-long-random-value
WHATSAPP_APP_SECRET=your-meta-app-secret   # without it, every incoming message is rejected

# ── Docker Compose (required by docker-compose.yml) ───────────
# Compose sets DATABASE_URL, REDIS_URL and ENVIRONMENT for its own containers.
# The ports below are only open with docker-compose.dev.yml.
# Use letters and digits only, and repeat them in DATABASE_URL and REDIS_URL:
#   DATABASE_URL=postgresql+asyncpg://postgres:<POSTGRES_PASSWORD>@localhost:5433/agri_advisory
#   REDIS_URL=redis://:<REDIS_PASSWORD>@localhost:6380/0
POSTGRES_PASSWORD=
REDIS_PASSWORD=

# ── Farmer portal (no login: local use only) ──────────────────
FARMER_PORTAL_ENABLED=false

# ── Limits ────────────────────────────────────────────────────
PHONE_MESSAGES_PER_HOUR=20
GEMINI_DAILY_CALLS_PER_FARMER=100
GEMINI_DAILY_CALLS_TOTAL=1000     # for everybody together; 0 stops Gemini

# ── Web access ────────────────────────────────────────────────
# Websites that may call the API from a browser, separated by commas
CORS_ORIGINS=http://localhost:3000,http://localhost:3001,http://localhost:5173
# Addresses of the proxies in front of the API, for example 10.0.0.5 or 10.0.0.0/24.
# Leave it blank without a proxy. Always start uvicorn with --no-proxy-headers.
TRUSTED_PROXIES=

# ── Error tracking (optional) ─────────────────────────────────
# A Sentry DSN, for example https://publickey@o0.ingest.de.sentry.io/0. Blank is off.
# Phones, messages and error texts are never sent.
SENTRY_DSN=

# ── Environment ───────────────────────────────────────────────
# "development" turns on /docs. The default is "production".
ENVIRONMENT=development
# Logs every SQL statement with its values. Only works in development.
DEBUG=False
```

**Getting your Google API key:**
1. Go to [Google AI Studio](https://aistudio.google.com/)
2. Click **Get API Key** → **Create API Key**
3. Copy the key into `GOOGLE_API_KEY`

**Getting WhatsApp credentials** *(optional for local dev)*:
1. Create a Meta Developer app at [developers.facebook.com](https://developers.facebook.com/)
2. Add the **WhatsApp** product
3. Copy the temporary access token → `WHATSAPP_TOKEN`
4. Copy the Phone Number ID → `WHATSAPP_PHONE_NUMBER_ID`
5. Copy **App settings → Basic → App secret** → `WHATSAPP_APP_SECRET`

> Without WhatsApp credentials, the advisory pipeline still works fully — it just won't send replies back to WhatsApp. You can test it locally through the Farmer Portal's **Disease Scan** tab (with `FARMER_PORTAL_ENABLED=true`) and the dashboard.

---

## API Reference

All routes are prefixed with `/api/v1`. Interactive docs (only with `ENVIRONMENT=development`): `http://localhost:8000/docs`

**Portal** endpoints have no login and return 404 unless `FARMER_PORTAL_ENABLED=true`.

Phone numbers may be sent in any common form (`+92 300-123 4567`, `03001234567`) and are stored as E.164 (`+923001234567`). Times are returned in UTC with their zone. Bad input gets a 4xx answer, never a 500.

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `POST` | `/auth/register` | Admin | Register a new user |
| `POST` | `/auth/login` | Public | Login, get JWT token |
| `GET` | `/auth/me` | JWT | Get current user |
| `POST` | `/auth/logout` | JWT | End every session of this user, on all devices |
| `POST` | `/farmers/` | Portal | Register a farmer |
| `GET` | `/farmers/check` | Portal | Check if a phone number is registered |
| `GET` | `/farmers/{phone}` | Extension Worker | Get farmer by phone number |
| `DELETE` | `/farmers/{phone}` | Admin | Deactivate a farmer and close their fields (history is kept; they may register again) |
| `POST` | `/fields/` | Portal | Register a field |
| `GET` | `/fields/farmer/{phone}` | Extension Worker | List fields for a farmer |
| `GET` | `/dashboard/stats` | Extension Worker | Summary stat cards |
| `GET` | `/dashboard/farmers` | Extension Worker | Active farmers, paginated with `limit`/`offset` (health is always `unknown`) |
| `GET` | `/dashboard/farmers/{phone}` | Extension Worker | Farmer detail + advisories |
| `GET` | `/dashboard/field-health` | Extension Worker | Map data for all fields (health is always `unknown`) |
| `GET` | `/dashboard/advisories/recent` | Extension Worker | Recent advisory feed |
| `POST` | `/advisory/` | Portal | Submit a text question |
| `GET` | `/advisory/status/{id}` | Portal | Poll a question's result |
| `GET` | `/advisory/farmer/{phone}` | Portal | A farmer's advisory history |
| `GET` | `/advisory/farmer/{phone}/{id}` | Portal | One advisory in full |
| `POST` | `/detections/scan` | Portal | Upload crop image for analysis |
| `GET` | `/detections/scan/{id}` | Portal | Poll scan result |
| `POST` | `/webhooks/webhook` | Meta signature | Incoming WhatsApp messages |
| `GET` | `/webhooks/webhook` | Verify token | Webhook verification |

**Example: submit a disease scan via curl** (needs `FARMER_PORTAL_ENABLED=true`)

```bash
curl -X POST http://localhost:8000/api/v1/detections/scan \
  -F "farmer_phone=+923001234567" \
  -F "image=@/path/to/crop_photo.jpg" \
  -F "query_text=پتے پیلے ہو رہے ہیں"
```

**Example: poll for the result**

```bash
curl http://localhost:8000/api/v1/detections/scan/<advisory_id>
```

The webhook only accepts messages signed with the Meta app secret. `tests/fakes.py` shows how a signed message is built.

---

## WhatsApp Webhook Setup

To receive live WhatsApp messages, your server must be publicly accessible. For local development, use [ngrok](https://ngrok.com/):

```bash
ngrok http 8000
```

Then in the Meta Developer Console:
1. Go to your app → **WhatsApp** → **Configuration**
2. Set the Webhook URL to: `https://<your-ngrok-id>.ngrok.io/api/v1/webhooks/webhook`
3. Set the Verify Token to the value of `WHATSAPP_VERIFY_TOKEN` in your `.env`
4. Subscribe to the `messages` webhook field

---

## How the AI Pipeline Works

When a farmer sends a WhatsApp message or uploads a photo through the portal, the request is handled by a **LangChain tool-calling agent** (`create_agent`) running on LangGraph:

```
Farmer message (text / photo / location)
       │
       ▼
Agent reads the turn and decides which tools to call
       │
       ├── get_farmer_profile            → is this a new farmer?
       ├── save_farmer_profile           → conversational onboarding
       ├── analyze_crop_photo            → Gemini Vision JSON diagnosis
       ├── get_weather                   → Open-Meteo weather + 3-day forecast
       └── save_field_location           → WhatsApp live location
       │
       ▼
Gemini writes the bilingual Urdu/English reply
```

There is no fixed node-by-node graph and no separate onboarding questionnaire. The agent reasons about each message, asks only the questions it still needs, and calls tools to read or write farmer state. Conversation history is stored in Redis per phone number so multi-turn chats work across Celery workers.

The advisory prompt injects structured farmer context (crop type, field size, soil, irrigation) so responses fit the farmer. The agent names the problem and the general treatment type, with basic safety advice. It is told not to give products or doses, and to refer those questions to the product label or an extension worker.

Field health is not measured. The API keeps its NDVI fields for the frontends, but they are always `null`.

---

## Build Phases

The project follows a phased approach:

| Phase | Focus | Status |
|---|---|---|
| **Phase 1** | End-to-end: WhatsApp → Celery → inference → reply | ✅ Complete |
| **Phase 2** | LangChain `create_agent` advisory agent, RAG knowledge base, React dashboard | ✅ Complete |
| **Phase 3** | Celery Beat, weather integration | ✅ Complete |
| **Phase 4** | Sentry, Prometheus metrics, structured logging, HTTPS, rate limiting | 🔜 Ongoing |

---

## Contributing

Pull requests are welcome. For major changes, please open an issue first.