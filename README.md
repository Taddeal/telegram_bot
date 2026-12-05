# Telegram Lottery Bot Prototype (Non-Monetary)

A modular monolithic Python application combining a **Telegram bot** (`python-telegram-bot`) and a **FastAPI backend** (`uvicorn`), backed by **PostgreSQL** (with SQLite support for local development and isolated unit tests).

> **IMPORTANT PROTOTYPE & LEGAL NOTICE**  
> This application is strictly a **NON-MONETARY PROTOTYPE**.  
> - There are **no real payments, no cash collection, no paid tickets, and no real prizes**.  
> - Real-money functionality is hardcoded and validated to remain disabled (`REAL_MONEY_ENABLED=false`) until all applicable **Ethiopian licensing** and **payment-provider approvals** are obtained.  
> - Never deploy or market this prototype as a paid or real-money lottery.

---

## 1. Architecture & Why Each Component Exists

This project uses a **modular monolithic architecture** so the Telegram bot and HTTP API share one source of truth (PostgreSQL), one configuration layer, and one transactional service layer without microservice overhead.

```text
lottery_bot/
├── app/
│   ├── main.py                 # Application entrypoint: FastAPI lifespan + Telegram bot startup/shutdown + --bot-only worker mode
│   ├── config.py               # Typed Pydantic Settings from env/.env, DATABASE_URL normalization, secret-redacting structured logging
│   ├── api/
│   │   └── routes.py           # FastAPI endpoints: /health, /lotteries, protected /admin/* endpoints, and /telegram/webhook
│   ├── bot/
│   │   ├── handlers.py         # Telegram command, menu, inline callback, announcement, and ADMIN_IDS-checked admin handlers
│   │   └── keyboards.py        # Persistent main menu buttons and inline lottery action buttons
│   ├── services/
│   │   ├── exceptions.py       # Domain errors + append-only AuditEvent helper
│   │   ├── registration.py     # User registration strictly keyed by Telegram user ID + privacy-safe winner display
│   │   ├── lottery.py          # Admin checks, lottery CRUD/lifecycle, demo lottery seeding, status payloads
│   │   ├── tickets.py          # Concurrency-safe sequential ticket issuance + atomic auto-closure trigger
│   │   └── draw.py             # Cryptographically secure (`secrets.choice`) exactly-once draw + SHA-256 frozen entry proof
│   └── database/
│       ├── models.py           # SQLAlchemy 2.x ORM models: User, Lottery, Ticket, Draw, AuditEvent
│       └── connection.py       # Engine/session factory, SQLite concurrency pragmas, schema init (`init_db`)
├── tests/                      # Isolated pytest suite (registration, limits, concurrency, auto-draw, API auth, bot handlers)
├── .env.example                # Safe environment variable template (no real secrets)
├── .gitignore                  # Excludes .env, .venv, local SQLite DBs, and caches
├── pytest.ini                  # Pytest discovery and asyncio configuration
├── render.yaml                 # Render deployment blueprint (Web Service + PostgreSQL)
├── requirements.txt            # Pinned Python dependency ranges
└── README.md                   # This guide
```

### Why Each Major Component Exists
- **`app/database/models.py` & `connection.py`**: Enforces data integrity at the database level using `BIGINT` Telegram IDs, foreign keys, `UNIQUE (lottery_id, ticket_number)` on `tickets`, `UNIQUE (lottery_id)` on `draws`, and check constraints on ticket capacity and lottery states.
- **`app/services/tickets.py` & `draw.py`**: Keeps business rules out of Telegram/HTTP handlers. Uses database transactions, row locking (`SELECT ... FOR UPDATE` on PostgreSQL), and an atomic guarded `UPDATE` (`tickets_assigned < capacity`) so simultaneous requests cannot overfill a lottery or run a draw more than once. When the final ticket is assigned, the lottery closes and draws atomically inside the same transaction, storing a canonical JSON snapshot and its SHA-256 hash.
- **`app/bot/`**: Presents a beginner-friendly Telegram interface (`Register`, `View Lottery`, `Get Free Test Ticket`, `My Tickets`, `Help`) while never trusting user-supplied IDs or usernames for identity or authorization.
- **`app/api/`**: Provides `/health` for monitoring/Render health checks, read-only public lottery status endpoints, and `X-Admin-API-Key`-protected admin endpoints.
- **`app/config.py`**: Validates configuration at startup, automatically converts Render's `postgres://` URLs to `postgresql+psycopg://`, enforces `REAL_MONEY_ENABLED=false`, and redacts secrets from logs.

---

## 2. Setup on Windows PowerShell

Open **PowerShell** inside the project folder (`lottery_bot`):

```powershell
# 1. Create a Python virtual environment
python -m venv .venv

# 2. Activate the virtual environment
.\.venv\Scripts\Activate.ps1

# 3. Install dependencies
pip install -r requirements.txt

# 4. Create your local .env file from the template
Copy-Item .env.example .env
```

> If PowerShell blocks `Activate.ps1` with an execution-policy error, you can either run commands directly with `.\.venv\Scripts\python.exe` or run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` first.

---

## 3. Creating a Telegram Bot via BotFather & Finding Your Admin ID

1. Open Telegram and chat with **@BotFather**.
2. Send `/newbot`, follow the prompts for a display name and username (must end in `bot`).
3. Copy the HTTP API token BotFather gives you and paste it into `.env` as `TELEGRAM_BOT_TOKEN=...`.
4. **Find your numeric Telegram user ID** (required for `ADMIN_IDS`):
   - Message `@userinfobot` or `@RawDataBot` on Telegram to see your numeric `id` (for example `123456789`).
   - Put that number in `.env` as `ADMIN_IDS=123456789` (comma-separated for multiple admins).
   - **Never** rely on Telegram usernames for admin security—usernames can be changed or spoofed, whereas numeric IDs in `ADMIN_IDS` are verified from Telegram's `Update.effective_user.id`.
5. **Optional announcement channel**:
   - Create a Telegram channel, add your bot as an administrator with permission to post messages, and set `TELEGRAM_ANNOUNCEMENT_CHANNEL_ID=@your_channel` (or its `-100...` numeric ID).

---

## 4. Configuring PostgreSQL

### Local PostgreSQL Setup
1. Install PostgreSQL locally and create a database and user:
   ```sql
   CREATE USER lottery_user WITH PASSWORD 'your_strong_password';
   CREATE DATABASE lottery_bot OWNER lottery_user;
   ```
2. Set `DATABASE_URL` in `.env`:
   ```env
   DATABASE_URL=postgresql+psycopg://lottery_user:your_strong_password@localhost:5432/lottery_bot
   ```
3. Initialize the database tables (also runs automatically on app startup):
   ```powershell
   .\.venv\Scripts\python.exe -m app.database.connection
   ```

### Quick Local Fallback (SQLite)
For quick offline testing without PostgreSQL installed, `.env.example` defaults to:
```env
DATABASE_URL=sqlite:///./lottery_dev.db
```
Note: PostgreSQL is strongly recommended for production because it provides native row-level `SELECT ... FOR UPDATE` locking across processes.

---

## 5. Environment Variables Reference

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `REAL_MONEY_ENABLED` | Yes | `false` | Safety lock. Must remain `false` in this prototype. |
| `DATABASE_URL` | Yes | `sqlite:///./lottery_dev.db` | PostgreSQL (`postgresql+psycopg://...`) or SQLite URL. `postgres://` is auto-normalized. |
| `TELEGRAM_BOT_TOKEN` | For bot | *(empty)* | Token from `@BotFather`. Keep secret! |
| `BOT_MODE` | No | `polling` | `polling`, `webhook`, or `disabled` (API-only). |
| `TELEGRAM_ANNOUNCEMENT_CHANNEL_ID` | No | *(empty)* | Optional `@channel` or `-100...` ID for draw announcements. |
| `TELEGRAM_WEBHOOK_URL` | Webhook only | *(empty)* | Public HTTPS URL when `BOT_MODE=webhook`. |
| `TELEGRAM_WEBHOOK_SECRET` | Webhook only | *(empty)* | Secret checked via `X-Telegram-Bot-Api-Secret-Token`. |
| `ADMIN_IDS` | For bot admins | *(empty)* | Comma-separated numeric Telegram user IDs. |
| `ADMIN_API_KEY` | For admin API | *(empty)* | Required in `X-Admin-API-Key` header for `/admin/*` endpoints. |
| `DEFAULT_LOTTERY_CAPACITY` | No | `25` | Default ticket capacity for seeded/new lotteries (5×5 interactive 1–25 board). |
| `DEFAULT_MAX_TICKETS_PER_USER` | No | `1` | Per-user ticket limit (`empty` = unlimited up to capacity). |
| `SEED_DEMO_LOTTERY` | No | `true` | Seeds `Prototype Demo Lottery #1` if database has zero lotteries. |
| `HOST` / `PORT` | No | `0.0.0.0` / `8000` | HTTP server bind address and port. |

---

## 6. Starting the Application

### Option 1: FastAPI + Telegram Bot Polling Together (Local Development)
Ensure `BOT_MODE=polling` and `TELEGRAM_BOT_TOKEN` are set in `.env`, then run:
```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000
```
- FastAPI docs: `http://127.0.0.1:8000/docs`
- Health check: `http://127.0.0.1:8000/health`

### Option 2: API-Only Mode or Standalone Bot Worker
- **FastAPI only** (set `BOT_MODE=disabled` in `.env`):
  ```powershell
  .\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000
  ```
- **Standalone Telegram polling worker** (useful as a dedicated background worker):
  ```powershell
  .\.venv\Scripts\python.exe -m app.main --bot-only
  ```

---

## 7. Running Tests

Run the full isolated test suite (uses temporary per-test SQLite databases; no external services required):
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

### Running PostgreSQL Concurrency Integration Tests
When you have a local or test PostgreSQL instance available, set `TEST_POSTGRES_URL` to execute the PostgreSQL concurrency test (`test_concurrent_ticket_issuance_postgresql`):
```powershell
$env:TEST_POSTGRES_URL="postgresql+psycopg://lottery_user:your_password@localhost:5432/lottery_bot_test"
.\.venv\Scripts\python.exe -m pytest -v
```
If `TEST_POSTGRES_URL` is not set, that specific test is automatically skipped with a clear message while all SQLite unit/integration/API/bot tests execute.

---

## 8. Creating an Admin & Managing Lotteries

### In Telegram (requires your numeric ID in `ADMIN_IDS`)
- `/admin_help` — Show available admin commands
- `/admin_list` — List recent lotteries and fill counts
- `/admin_create 50 | Community Demo | Prototype T-Shirt | 1` — Create a draft lottery (`<capacity> | <title> | <prize> [| <max_per_user>]`)
- `/admin_open <lottery_id>` — Open a draft lottery
- `/admin_close <lottery_id>` — Close an open lottery manually
- `/admin_draw <lottery_id>` — Run an exactly-once draw on a closed, undrawn lottery
- `/admin_inspect <lottery_id>` — View lottery status, SHA-256 verification digest, and recent audit events

> Completed draws are **immutable**: admins cannot alter entries or re-run a draw once completed.

### Via Protected FastAPI Admin Endpoints
Include `-H "X-Admin-API-Key: <your-ADMIN_API_KEY>"`:
- `POST /admin/lotteries`
- `POST /admin/lotteries/{lottery_id}/open`
- `POST /admin/lotteries/{lottery_id}/close`
- `POST /admin/lotteries/{lottery_id}/draw`
- `GET /admin/lotteries/{lottery_id}/audit`

---

## 9. Deploying to Render

This repository includes a [`render.yaml`](render.yaml) blueprint.

### Important Note on Polling vs. Webhooks on Render
- **Telegram Polling (`BOT_MODE=polling`)** requires a **persistent running process** (for example, a **Render Background Worker** running `python -m app.main --bot-only`). Free Render Web Services spin down after inactivity and cannot reliably sustain long-polling on their own; also never run multiple polling instances against the same bot token (`409 Conflict` from Telegram).
- **Telegram Webhooks (`BOT_MODE=webhook`)** are ideal for a **Render Web Service** because Render provides HTTPS automatically and Telegram pushes updates to `/telegram/webhook`.

### Recommended Render Deployment Steps (Web Service + Webhook + PostgreSQL)
1. Push this repository to GitHub/GitLab.
2. In Render, create a **PostgreSQL** database (or deploy via `render.yaml` Blueprint).
3. Create a **Web Service** connected to your repo:
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
   - **Health Check Path**: `/health`
4. Set Environment Variables in Render:
   - `DATABASE_URL`: Internal Database URL from your Render PostgreSQL instance
   - `REAL_MONEY_ENABLED`: `false`
   - `BOT_MODE`: `webhook`
   - `TELEGRAM_BOT_TOKEN`: Your BotFather token
   - `TELEGRAM_WEBHOOK_URL`: `https://<your-render-service>.onrender.com`
   - `TELEGRAM_WEBHOOK_SECRET`: A random secret string
   - `ADMIN_IDS`: Your numeric Telegram user ID(s)
   - `ADMIN_API_KEY`: A strong random API key
   - `TELEGRAM_ANNOUNCEMENT_CHANNEL_ID`: *(optional)* `@your_channel`
5. *(Alternative: Dedicated Polling Worker)*: If you prefer polling instead of webhooks, set `BOT_MODE=disabled` on the Web Service and add a **Render Background Worker** with start command `python -m app.main --bot-only` and `BOT_MODE=polling` sharing the same `DATABASE_URL` and `TELEGRAM_BOT_TOKEN`.
