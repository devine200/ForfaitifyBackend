# Forfaitify Backend

Django + DRF API for the Forfaitify verified invoice-financing marketplace.

**Configuration:** see [`docs/ENVIRONMENT.md`](docs/ENVIRONMENT.md) for env vars, prod toggles, bootstrap, and deploy recipes.  
**Security audit scope:** production failure mechanics only (`FORFAITIFY_MODE=prod` + live rails + Redis/Postgres + API/worker/single Beat). Test/stub-only gaps are accepted non-goals — details in that doc.

## Stack

- Django 5.2 / DRF / SimpleJWT / Channels (WebSocket) / Celery (+ Beat)
- Apps by domain: `accounts`, `kyc`, `balances`, `payments`, `pools`, `epochs`, `invoices`, `cosign`, `notifications`, `support`, `admin_ops`
- External integrations in `utils/` (Didit KYB/KYC, Flutterwave or dummy payments, DocuSign stub/live)
- **Auth = Django passwords + local OTP + SimpleJWT** (not Supabase — `utils/supabase_auth.py` is deprecated)
- Live updates: WebSocket `ws/live/` via single-use `POST /auth/ws-ticket` then `{type:auth}` (prod rejects `?token=`)
- Email: branded templates via Celery. Set `EMAIL_BACKEND=zoho_cpaas` plus `ZOHO_CPAAS_API_KEY` for Zoho CPaaS.

## Quick start (Docker — recommended)

```bash
cd ForfaitifyBackend
cp .env.example .env
# Required: set POSTGRES_PASSWORD (and preferably DJANGO_SECRET_KEY) in .env
docker compose up --build
```

Services:

| Service | Role |
|---------|------|
| `api` | ASGI (HTTP + WebSocket) on `:8000` |
| `worker` | Celery worker |
| `beat` | Celery Beat (schedules repay / lateness / epochs / expiry / KYC TTL) — **one replica only** |
| `redis` | Channels + Celery broker (internal network only — no host port) |
| `db` | Postgres 16 (internal network only) |

API: `http://127.0.0.1:8000/api/v1/`  
Live socket: `ws://127.0.0.1:8000/ws/live/` (authenticate with ticket/auth message)

Hot-reload bind mount (includes beat):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

Production overlay (pins live rails; keep a single Beat — see `docs/ENVIRONMENT.md`):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up --build -d
```

## Quick start (local venv)

```bash
cd ForfaitifyBackend
source .venv/bin/activate   # or env/bin/activate
pip install -r requirements.txt
cp .env.example .env
# FORFAITIFY_MODE must be set explicitly (test|prod) — see .env.example
python manage.py migrate
python manage.py create_admin --email admin@forfaitify.com --password 'ChangeMe123!' --name Admin
```

### HTTP + WebSocket (ASGI)

```bash
uvicorn ForfaitifyApiCore.asgi:application --reload --host 127.0.0.1 --port 8000
```

### Celery worker + Beat

`.env.example` defaults `CELERY_TASK_ALWAYS_EAGER=False`. Either set it `True` for in-process tasks, or run Redis + worker + beat:

```bash
redis-server
celery -A ForfaitifyApiCore worker -l info
celery -A ForfaitifyApiCore beat -l info
```

Without Beat, scheduled jobs never run unless you invoke management commands.

## Runtime toggles

| Env | Test | Prod |
|-----|------|------|
| `FORFAITIFY_MODE` | `test` | `prod` (required for live rails) |
| `PAYMENT_PROCESSOR` | `dummy` or `flutterwave` | `flutterwave` only |
| `COSIGN_MODE` | `stub` or `live` | `live` only |
| `AUTH_STUB_MODE` | optional | must be `False` |

Insurance must be **verified** before any fund path. `funding_closes_at` blocks funding when set and past.

## Jobs (manual)

```bash
python manage.py roll_epochs
python manage.py sweep_repayments
python manage.py accrue_lateness
python manage.py send_repayment_reminders
python manage.py expire_payment_intents
```

## Auth smoke test

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"email":"m@example.com","password":"password12","full_name":"Merchant One","country":"Nigeria","phone":"+234","date_of_birth":"1990-01-01","role":"merchant"}'
```

OTP is emailed via the configured backend (not a hardcoded stub in the live Django auth path).
