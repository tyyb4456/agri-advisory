# 🌾 Agri Advisory System — Punjab, Pakistan

The backend of an AI advisory service for smallholder farmers in Punjab. Farmers write on WhatsApp in Urdu or English, send crop photos and share their field's location. They get an answer about the problem and the general kind of treatment. Extension workers can read farmers, fields and advisories through a REST API.




https://github.com/user-attachments/assets/171064b2-6683-45f7-a410-f00485cec3ce




What it does **not** do:

- It gives no product names, doses or mixing rates, unless an expert approved them (see [Approved Doses](#approved-doses); off and empty at the start). The agent sends those questions to the product label or an extension worker, and code checks every reply. No list of products is complete, so an unknown brand name can still pass.
- It has no satellite data and no field health score.
- It has no knowledge base. The advice comes from the Gemini model and can be wrong.
- It cannot listen to voice notes. The farmer gets a short explanation.
- It has no website. This repository holds only the API and its workers.

---

## Table of Contents

- [Architecture](#architecture)
- [How a Message Is Answered](#how-a-message-is-answered)
- [Tech Stack](#tech-stack)
- [Prerequisites](#prerequisites)
- [Project Structure](#project-structure)
- [Local Setup](#local-setup)
- [Environment Variables](#environment-variables)
- [API Reference](#api-reference)
- [WhatsApp Webhook Setup](#whatsapp-webhook-setup)
- [Weekly Reports](#weekly-reports)
- [Portal for Farmers](#portal-for-farmers)
- [Approved Doses](#approved-doses)
- [Backups and Deleting Data](#backups-and-deleting-data)
- [Cost and Speed](#cost-and-speed)
- [Checking the Advice](#checking-the-advice)
- [Tests](#tests)

---

## Architecture

```
WhatsApp Cloud API ──► FastAPI webhook ──► PostgreSQL (whatsapp_messages: each farmer's queue)
                                    │
                                    └────► Redis (Celery broker) ──► Celery worker
                                                                          │
        ┌─────────────────────────────────────────────────────────────────┘
        ▼
  1. save a shared location        code
  2. analyse an attached photo     code + Gemini, checked, saved in detections
  3. write the answer              Gemini agent with two tools:
        │                            get_weather           (Open-Meteo)
        │                            save_farmer_profile   (registration and changes)
        ▼
  4. check the reply               code: no doses, products or scores
        ▼
  WhatsApp reply (saved before it is sent)

Celery Beat
  ├── every 10 minutes: cleanup_stuck_advisories
  ├── every night:      purge_stale_image_blobs (3:00 in Pakistan)
  ├── every night:      delete_old_data (3:30, off by default)
  └── every Sunday:     generate_weekly_farmer_reports (8:00 in Pakistan)
```

Weekly reports go only to farmers who asked for them, see [Weekly Reports](#weekly-reports).

---

## How a Message Is Answered

One farmer's messages are answered one at a time, in the order they were written. Every message ends in one reply or a recorded failure.

- **Photo:** always analysed before the agent runs. The result must have the right form and may not contain a dose, a percentage or a known product, or it is refused. It is saved in the `detections` table; the WhatsApp photo is never stored. A retry uses the saved result again.
- **Unusable photo** (dead link, not a photo, no valid diagnosis): the farmer is asked for a new one.
- **Reply check:** code looks for doses, products, spray intervals and invented percentages in the final reply. A bad reply is written again once, if there is time. If that fails too, the farmer gets a fixed safe reply.
- **Serious or unclear cases:** a severe disease, an unidentified problem, a diagnosis with low confidence or a blocked reply opens a case for the extension workers (`GET /escalations/`). Nobody is notified, so somebody must read the list every day. The farmer is not promised a call.
- **Location:** always saved on the farmer's field. If they are not registered yet, it is used when they register.
- **New farmer:** the agent asks for name, district and crop in the chat and saves the profile.
- **Farmer text is data:** names, villages and messages are sent to the model as JSON values, never as part of its instructions.
- **Privacy notice:** the first reply to each number ends with a short text: this is an AI service, what is saved, and how to have data deleted. It is in `app/services/contacts.py`; raise `NOTICE_VERSION` when you change it.
- **Commands:** a message that is only `REPORT ON`, `REPORT OFF` (or `STOP`) or `DELETE DATA`, also in Urdu, is handled in code without Gemini. `DELETE DATA` opens a case for the staff and deletes nothing by itself.
- **Temporary errors** are tried again, up to 4 times. Then the farmer gets an apology.

The last 20 exchanges with each phone number are kept in Redis for 7 days.

A question or photo from the [farmer portal](#portal-for-farmers) goes through the same agent. An uploaded photo is kept only until it is answered.

The API still returns `ndvi_score` and `health_status` for older clients. They are always `null` and `unknown`.

---

## Tech Stack

- [FastAPI](https://fastapi.tiangolo.com/): REST API
- [SQLAlchemy](https://www.sqlalchemy.org/) and [PostgreSQL](https://www.postgresql.org/), with [Alembic](https://alembic.sqlalchemy.org/) migrations
- [Celery](https://docs.celeryq.dev/) and [Redis](https://redis.io/): queue, scheduler, chat history, limits and locks
- [LangChain `create_agent`](https://docs.langchain.com/oss/python/langchain/agents), which runs on LangGraph
- [Google Gemini](https://ai.google.dev/): `gemini-4-hydrogen` by default, for photos and answers (`GEMINI_MODEL`)
- [Open-Meteo](https://open-meteo.com/): weather, no key needed
- [Sentry](https://sentry.io/): error tracking, off by default

---

## Prerequisites

Make sure you have the following installed:

- **[Docker](https://www.docker.com/)** with Compose, or Postgres 17 and Redis 7.4 of your own
- **Python 3.12+** and **[uv](https://docs.astral.sh/uv/)**
- A **Google AI Studio** API key (for Gemini)
- *(Optional)* A **WhatsApp Business Cloud API** token and phone number ID for live WhatsApp messaging

---

## Project Structure

```
agri-advisory/
├── app/
│   ├── main.py                    # The FastAPI app, /health and /ready
│   ├── add_admin.py               # Command: create or reset an admin
│   ├── manage_user.py             # Command: disable, enable, role, logout
│   ├── show_login_code.py         # Command: a farmer's login code (development)
│   ├── api/
│   │   ├── queueing.py            # Limits and queue for web questions
│   │   ├── uploads.py             # Reads a file up to a limit
│   │   └── routes/
│   │       ├── auth.py            # Login, logout, create users
│   │       ├── farmers.py         # Farmers
│   │       ├── fields.py          # Fields
│   │       ├── portal.py          # Farmer login and everything farmers do on the web
│   │       ├── advisory.py        # All questions, for staff
│   │       ├── detections.py      # Photo diagnoses, for staff
│   │       ├── escalations.py     # Cases for extension workers
│   │       ├── treatments.py      # Approved doses: import, approve, retire
│   │       ├── dashboard.py       # Lists and numbers for extension workers
│   │       └── webhooks.py        # WhatsApp webhook
│   ├── core/                      # Settings, security, limits, logs, health checks
│   ├── services/
│   │   ├── agent/
│   │   │   ├── runner.py          # One turn, start here
│   │   │   ├── llm.py             # The Gemini models
│   │   │   ├── vision.py          # Photo analysis and its checks
│   │   │   ├── safety.py          # Finds doses and products in what Gemini wrote
│   │   │   ├── treatments.py      # Puts approved doses into the reply
│   │   │   ├── prompts.py         # What the agent is told
│   │   │   ├── tools.py           # get_weather, save_farmer_profile
│   │   │   ├── profile.py         # Profile and location in the database
│   │   │   ├── memory.py          # Chat history in Redis
│   │   │   └── metrics.py         # Calls, tokens and time
│   │   ├── contacts.py            # Privacy notice and commands
│   │   ├── escalation.py          # Opens those cases
│   │   ├── erasure.py             # Erases one person's data, and old data
│   │   ├── login.py               # Login codes for farmers
│   │   ├── media.py               # Safe download of WhatsApp photos
│   │   ├── images.py              # Checks that a file is a photo
│   │   ├── locks.py               # One worker per farmer
│   │   ├── satellite.py           # Open-Meteo weather (there is no satellite data)
│   │   ├── usage.py               # Limits per farmer and per day
│   │   └── whatsapp.py            # Sends messages, reads webhooks
│   ├── tasks/
│   │   ├── celery_app.py          # Celery and Beat settings
│   │   ├── beat.py                # The scheduler and its sign of life
│   │   ├── advisory_tasks.py      # Answers messages, cleans up
│   │   ├── login_tasks.py         # Sends login codes
│   │   ├── retention_tasks.py     # Deletes old data every night, if switched on
│   │   └── report_tasks.py        # Weekly reports
│   ├── models/                    # Database tables
│   └── schemas/                   # Request and response formats
├── alembic/                       # Database migrations
├── tests/
├── scripts/
│   ├── check_stack.sh             # Builds and runs the whole stack as a check
│   ├── backup.sh                  # Backs up the database and checks the file
│   ├── check_backup.sh            # Restores a backup into a throwaway database
│   └── evaluate_agent.py          # Measures the real model on labelled cases
├── evaluation/                    # Your labelled photos and questions (not in git)
├── .github/workflows/tests.yml    # CI
├── Dockerfile
├── docker-compose.yml             # Production settings
├── docker-compose.dev.yml         # Added for development
└── pyproject.toml, uv.lock        # The Python packages
```

You create `.env` yourself.

---

## Local Setup

### 1. Clone the Repository

```bash
git clone https://github.com/tyyb4456/agri-advisory.git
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
bash scripts/backup.sh /path/to/a/private/folder
docker compose up -d --wait
curl http://127.0.0.1:8000/ready
```

On the first start, skip the `stop` and `backup.sh` lines.

- `GET /health` says the process is up. `GET /ready` also checks Postgres and Redis and answers 200 or 503. Point your uptime monitor at `/ready`; the reason for a 503 is in the API's log.
- **Behind a proxy**, set `TRUSTED_PROXIES`, or all callers share one rate limit. Requests from a proxy on the same machine reach the container from Docker's gateway address: `docker network inspect agri-advisor-ai_default --format '{{(index .IPAM.Config 0).Gateway}}'`. Check it again if the network is made again.
- `docker compose ps` shows the health of every service. Beat is `unhealthy` when it has stopped scheduling for 2 minutes; start it again with `docker compose restart celery-beat`.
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

**Manage a user.** Admins can also disable and enable accounts through the API. Each command ends the user's sessions at once:

```bash
uv run python -m app.manage_user disable worker@example.com
uv run python -m app.manage_user enable worker@example.com
uv run python -m app.manage_user role worker@example.com extension_worker
uv run python -m app.manage_user logout worker@example.com
```

---

### 4. Run Celery Workers

Open two more terminals:

**Terminal 1, the worker:**

```bash
uv run celery -A app.tasks.celery_app worker --loglevel=info -Q advisory,default --pool=solo
```

**Terminal 2, the scheduler:**

```bash
uv run celery -A app.tasks.celery_app beat --loglevel=info
```

> **Note:** `--pool=solo` is recommended for local development on Windows. On Linux/macOS you can use the default prefork pool.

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
# Optional. The model must accept images and tools.
GEMINI_MODEL=gemini-4-hydrogen
# Optional: low, medium, high or xhigh. Blank is Google's default; low is the fastest.
GEMINI_THINKING_LEVEL=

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

# Optional: the approved template for weekly reports. Blank: no template is sent.
WHATSAPP_REPORT_TEMPLATE=
WHATSAPP_REPORT_TEMPLATE_LANGUAGE=ur

# ── Docker Compose (required by docker-compose.yml) ───────────
# Compose sets DATABASE_URL, REDIS_URL and ENVIRONMENT for its own containers.
# The ports below are only open with docker-compose.dev.yml.
# Use letters and digits only, and repeat them in DATABASE_URL and REDIS_URL:
#   DATABASE_URL=postgresql+asyncpg://postgres:<POSTGRES_PASSWORD>@localhost:5433/agri_advisory
#   REDIS_URL=redis://:<REDIS_PASSWORD>@localhost:6380/0
POSTGRES_PASSWORD=
REDIS_PASSWORD=

# ── Farmer portal (off) ───────────────────────────────────────
# It opens only with true AND a login template, see "Portal for Farmers" below.
FARMER_PORTAL_ENABLED=false
WHATSAPP_LOGIN_TEMPLATE=
WHATSAPP_LOGIN_TEMPLATE_LANGUAGE=ur
FARMER_TOKEN_MINUTES=720          # how long a farmer stays logged in
LOGIN_CODES_PER_DAY=200           # for everybody together; each code costs money

# ── Approved doses ────────────────────────────────────────────
# Lets the agent show doses, but only approved rows of the treatments table.
APPROVED_DOSES_ENABLED=false

# ── Data retention ────────────────────────────────────────────
# Delete old messages, answers and diagnoses after this many days. 0 is off, else 30 or more.
RETENTION_DAYS=0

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

> Without WhatsApp credentials no reply can be sent. You can still try the agent on your own machine through the [farmer portal](#portal-for-farmers).

---

## API Reference

All routes below start with `/api/v1`. `/health` and `/ready` do not, and need no login.

**Extension Worker** endpoints are open to admins too. Interactive docs (only with `ENVIRONMENT=development`): `http://localhost:8000/docs`

**Portal** and **Farmer** endpoints return 404 until the [farmer portal](#portal-for-farmers) is switched on. **Farmer** endpoints need the token of a logged-in farmer and work only on that farmer's own data. Staff tokens do not open them, and farmer tokens open nothing else.

Phone numbers may be sent in any common form (`+92 300-123 4567`, `03001234567`) and are stored as E.164 (`+923001234567`). Times are returned in UTC with their zone. Bad input gets a 4xx answer, never a 500.

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `POST` | `/auth/register` | Admin | Register a new user |
| `POST` | `/auth/login` | Public | Login, get JWT token |
| `GET` | `/auth/me` | JWT | Get current user |
| `POST` | `/auth/logout` | JWT | End every session of this user, on all devices |
| `GET` | `/auth/users` | Admin | Every account, paginated |
| `POST` | `/auth/users/{id}/disable` | Admin | Disable a user and end their sessions at once. Not yourself |
| `POST` | `/auth/users/{id}/enable` | Admin | Let a user log in again |
| `GET` | `/farmers/{phone}` | Extension Worker | Get farmer by phone number |
| `DELETE` | `/farmers/{phone}` | Admin | Deactivate a farmer and close their fields (history is kept; they may register again) |
| `DELETE` | `/farmers/{phone}/data` | Admin | Erase everything about this phone number for good. Works for unregistered people too |
| `GET` | `/farmers/` | Extension Worker | Active farmers, paginated |
| `GET` | `/fields/{id}` | Extension Worker | One field |
| `DELETE` | `/fields/{id}` | Extension Worker | Close a field |
| `GET` | `/fields/farmer/{phone}` | Extension Worker | List fields for a farmer |
| `GET` | `/dashboard/stats` | Extension Worker | Summary stat cards |
| `GET` | `/dashboard/farmers` | Extension Worker | Active farmers, paginated with `limit`/`offset` (health is always `unknown`) |
| `GET` | `/dashboard/farmers/{phone}` | Extension Worker | Farmer detail + advisories |
| `GET` | `/dashboard/field-health` | Extension Worker | Map data for all fields (health is always `unknown`) |
| `GET` | `/dashboard/advisories/recent` | Extension Worker | Recent advisory feed |
| `GET` | `/advisory/` | Extension Worker | All advisories, with filters |
| `GET` | `/detections/` | Extension Worker | Diagnoses of photos, by `phone`, `severity`, `confidence`, `has_disease` and `days` |
| `GET` | `/detections/{id}` | Extension Worker | One diagnosis |
| `GET` | `/escalations/` | Extension Worker | Open cases, oldest first. Also by `status`, `reason` and `phone` |
| `GET` | `/escalations/{id}` | Extension Worker | One case with the question, the reply and the diagnosis |
| `POST` | `/escalations/{id}/done` | Extension Worker | Close a case. Optional body: `{"note": "..."}` |
| `POST` | `/escalations/{id}/reopen` | Extension Worker | Open it again |
| `GET` | `/treatments/` | Extension Worker | Reviewed doses, by `status` and `crop` |
| `POST` | `/treatments/import` | Admin | Import a CSV file. Every row becomes a draft |
| `POST` | `/treatments/{id}/approve` | Admin | Approve a draft. Body: `{"reviewer": "name of the expert"}` |
| `POST` | `/treatments/{id}/retire` | Admin | Stop using a row |
| `POST` | `/portal/login/code` | Portal | Send a login code by WhatsApp. Body: `{"phone_number": "..."}` |
| `POST` | `/portal/login/verify` | Portal | Check the code. Body: `{"phone_number": "...", "code": "123456"}` |
| `POST` | `/portal/logout` | Farmer | End every session of this farmer |
| `POST` | `/portal/me` | Farmer | Register. Needs the `registration_token` from `verify` |
| `GET` | `/portal/me` | Farmer | The profile |
| `PATCH` | `/portal/me` | Farmer | Change the profile (not the phone number) |
| `GET` | `/portal/fields` | Farmer | The farmer's fields |
| `POST` | `/portal/fields` | Farmer | Add a field |
| `PATCH` | `/portal/fields/{id}` | Farmer | Change a field |
| `DELETE` | `/portal/fields/{id}` | Farmer | Close a field |
| `GET` | `/portal/advisories` | Farmer | Questions from the web and WhatsApp, paginated |
| `POST` | `/portal/advisories` | Farmer | Ask a question |
| `GET` | `/portal/advisories/{id}` | Farmer | One question with its answer. Ask again until `status` is `completed` or `failed` |
| `POST` | `/portal/scan` | Farmer | Upload a crop photo, with or without a question |
| `POST` | `/webhooks/webhook` | Meta signature | Incoming WhatsApp messages |
| `GET` | `/webhooks/webhook` | Verify token | Webhook verification |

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

## Weekly Reports

A farmer gets a report only after sending `REPORT ON` (or رپورٹ شروع). Outside 24 hours after a farmer's last message, Meta accepts only approved templates:

- **Without a template**, only farmers who wrote in the last 24 hours get the report, as a normal message.
- **With a template**, everybody who asked gets it. Make it in WhatsApp Manager with exactly three variables in the body: `{{1}}` name, `{{2}}` number of fields, `{{3}}` questions answered this week. For example:

  > السلام علیکم {{1}}! آپ کی ہفتہ وار رپورٹ: رجسٹرڈ کھیت: {{2}}، اس ہفتے جواب دیے گئے سوالات: {{3}}۔ فصل کی تصویر یا سوال یہاں بھیجیں۔ رپورٹ بند کرنے کے لیے "رپورٹ بند" لکھیں۔

  After Meta's approval, put its name and language in `WHATSAPP_REPORT_TEMPLATE` and `WHATSAPP_REPORT_TEMPLATE_LANGUAGE` and restart. Meta may put it in the marketing category, which costs more.

---

## Portal for Farmers

The API for a website or app where farmers log in with a code from WhatsApp. It is off.

**To switch it on:**

1. In WhatsApp Manager, make a template of the type **Authentication** with a **Copy code** button and an expiry of 5 minutes. Meta writes its text. Some accounts need business verification first.
2. After Meta's approval, set `WHATSAPP_LOGIN_TEMPLATE` (its name), `WHATSAPP_LOGIN_TEMPLATE_LANGUAGE` and `FARMER_PORTAL_ENABLED=true`, and restart the API and the worker.
3. Add the website to `CORS_ORIGINS`. Show the privacy notice on the login page: farmers who never wrote on WhatsApp have not seen it.

**How login works:** `login/code` sends 6 digits, and its answer never shows who is registered. A code lasts 5 minutes, works once and allows 5 wrong tries. One phone number gets 3 codes an hour and 6 a day. `login/verify` returns an `access_token`, or a `registration_token` for someone who is not registered yet; that one only opens `POST /portal/me`. Send either as `Authorization: Bearer <token>`.

**To try it on your own machine** without a template, set `ENVIRONMENT=development`, `FARMER_PORTAL_ENABLED=true` and `WHATSAPP_LOGIN_TEMPLATE=test`. This command then shows a code, and does so only in development:

```bash
uv run python -m app.show_login_code 03001234567
curl -X POST http://localhost:8000/api/v1/portal/login/verify \
  -H "Content-Type: application/json" -d '{"phone_number": "03001234567", "code": "123456"}'
curl -X POST http://localhost:8000/api/v1/portal/scan \
  -H "Authorization: Bearer <access_token>" -F "image=@/path/to/crop_photo.jpg"
curl http://localhost:8000/api/v1/portal/advisories/<id> -H "Authorization: Bearer <access_token>"
```

---

## Approved Doses

The `treatments` table is empty. To give doses to farmers:

1. Get the data from an agronomist or an official source, as a CSV file (UTF-8) with exactly these columns. Only `aliases` may be blank; separate several names with `;`. `waiting_days` is the time between the last spray and the harvest, and 0 hides it.

   ```
   crop,problem,aliases,product,dose_ur,dose_en,waiting_days,source,source_date
   ```

   `crop` is wheat, cotton, rice, sugarcane or maize. `problem` is the English name of the disease or pest. `source_date` looks like 2026-01-31.
2. An admin sends it to `POST /treatments/import`. One bad line stops the whole file, and the answer says which line.
3. The expert compares every draft with its source. Then an admin approves it with the expert's name.
4. Set `APPROVED_DOSES_ENABLED=true` and restart.

Rows cannot be edited. To correct one, retire it and import the new version. The model never sees a product or a dose: it names a number, and code puts the approved text into the reply. After a photo, only a row for that diagnosis is used, and none if the confidence is low.

---

## Backups and Deleting Data

**Backup.** This writes one file and restores it into a throwaway database, to prove that it can be read:

```bash
bash scripts/backup.sh /path/to/a/private/folder
```

Nothing runs it for you: do it every day, for example with cron or the Windows Task Scheduler, and copy the files to another machine. They hold farmers' data. `scripts/check_backup.sh <file>` checks an older file.

**Restore.** The file goes into a new database, and the old one is kept until you delete it:

```bash
docker compose stop api celery-worker celery-beat
docker compose exec -T postgres createdb -U postgres agri_restored
docker compose exec -T postgres pg_restore -U postgres -d agri_restored --exit-on-error < file.dump
docker compose exec -T postgres psql -U postgres -c 'ALTER DATABASE agri_advisory RENAME TO agri_old' -c 'ALTER DATABASE agri_restored RENAME TO agri_advisory'
docker compose up -d --wait
```

**One person's data.** A farmer who sends `DELETE DATA` appears in `GET /escalations/?reason=delete_data`. An admin then calls `DELETE /farmers/{phone}/data`. That erases the farmer, fields, questions, messages, diagnoses, cases (this one too), the choice of reports and the chat history. It cannot be undone.

**Old data.** With `RETENTION_DAYS=365`, a nightly job deletes messages, questions, diagnoses and closed cases older than a year, farmers deactivated for a year, and contacts who are not registered and have no messages left. Active farmers, their fields and open cases stay.

**Backups keep what was erased.** Delete backup files after a fixed time, for example 90 days. After a restore, erase again whoever asked for it since that backup.

---

## Cost and Speed

Every attempt to answer adds a row to `agent_runs`: model, number of Gemini calls, tokens and time. It holds no phone number, message id or text. For example, per day:

```sql
SELECT created_at::date AS day, count(*) AS turns, sum(calls) AS calls,
       sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
       round(avg(total_ms)) AS avg_ms, max(total_ms) AS max_ms
FROM agent_runs GROUP BY 1 ORDER BY 1 DESC;
```

An attempt is stopped after 60 seconds and tried again. If that happens often, try `GEMINI_THINKING_LEVEL=low`.

---

## Checking the Advice

This script asks the real model labelled questions and photos and counts how often it is right. Run it when the model or a prompt changes:

```bash
uv run python scripts/evaluate_agent.py evaluation/questions.example.jsonl
```

It first shows how many Gemini calls it will make, and starts only after `yes`. The calls count in the daily limit. It uses a temporary database and no farmer's data, and it never runs in the tests or CI. Every reply is saved in a `results-….jsonl` file next to the cases.

The example file has only questions that test the safety rules. For the diagnoses you need photos with a label from an expert. Put them in `evaluation/`, which git ignores, and write one line of JSON per case (one line, UTF-8):

```json
{"id": "photo-1", "photo": "photos/1.jpg", "crop": "wheat", "question": "What is this?", "expected_problem": ["yellow rust", "stripe rust"], "expected_severity": "moderate", "labelled_by": "Name of the expert"}
```

| Name | Meaning |
|---|---|
| `id` | Needed, and different in every line. Letters, digits, `_`, `.` and `-` |
| `question`, `photo` | One of them or both. The path starts at the folder of the file |
| `crop` | wheat, cotton, rice, sugarcane, maize or other |
| `expected_problem` | Every accepted English name. `[]` means a healthy plant |
| `expected_severity` | none, mild, moderate or severe |
| `labelled_by` | Who made the label. Needed with either of the two above |
| `reply_has_one_of` | The reply must contain one of these words |

Use at least 30 photos per disease and some healthy plants, and never photos the prompt was tuned with.

---

## Tests

```bash
uv run pytest
uv run ruff check .
bash scripts/check_stack.sh     # needs Docker
```

The tests use fakes for Gemini, WhatsApp and the weather, and never touch a real database or Redis. So they cannot show whether the advice is right; see [Checking the Advice](#checking-the-advice).
