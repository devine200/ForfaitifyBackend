# Forfaitify environment & deploy configuration

Canonical config reference for the backend. Local `.env.example` is a **dev/demo starter**, not a production template.

## Audit scope

Findings and remediations are evaluated against **production failure mechanics**:

- `FORFAITIFY_MODE=prod`
- Live PSP / KYC / cosign rails
- Postgres + Redis
- API + Celery worker + **exactly one** Celery Beat

**Test / local stub environments are out of priority.** Gaps that only appear under `FORFAITIFY_MODE=test`, SQLite, an in-memory Celery broker, or dummy/stub rails are **accepted non-goals**, unless the same hole can be reached with a mis-set **prod** deploy.

Do not reopen test-DX exemptions as “unfixed audit.” Do block closeout on anything that can still burn money, double-pay, or leak data when prod toggles are set correctly.

---

## Environments

| Mode | Intent | Rails |
|------|--------|--------|
| `test` | Local / CI / demos | Dummy payments, Didit test, DocuSign stub allowed; not audit-complete |
| `prod` | Real money | Live Flutterwave, Didit live, DocuSign live; boot **fails closed** if toggles or secrets are wrong |

`FORFAITIFY_MODE` must be set explicitly (`test` or `prod`). There is no silent default.

### Health probes (liveness vs readiness)

| Probe | Path | Use |
|-------|------|-----|
| **Liveness** | `GET /health/` | Compose `api.healthcheck` / process-up (safe for `depends_on`) |
| **Readiness** | `GET /health/background` | Railway + ops smoke after Beat ticks (Redis + critical job markers) |

Do **not** point Compose `depends_on` at `/health/background`: in prod it returns 503 until Beat markers exist, which deadlocks worker/beat startup.

---

## Required processes

Always run **three** process roles that share the same `DATABASE_URL` and `REDIS_URL`:

| Process | Role |
|---------|------|
| **API** | ASGI (HTTP + WebSocket) |
| **Worker** | Celery worker (emails, reconcile, async tasks) |
| **Beat** | Celery Beat scheduler — **replicas = 1 only** |

### Single Beat (AUDIT-029)

Job locks and time limits exist in code. Multiple Beat instances can still double-fire schedules.

- Compose: one `beat` service; do **not** `docker compose up --scale beat=2`
- Railway: create **one** Beat service only (see `railway.toml`)
- No Redis leader election in-tree — scale Beat horizontally only after adding election

---

## Security toggles matrix

| Toggle | Prod must | Test may |
|--------|-----------|----------|
| `FORFAITIFY_MODE` | `prod` | `test` |
| `DJANGO_DEBUG` | `False` | `True` |
| `AUTH_STUB_MODE` | `False` | `True` |
| `PAYMENT_PROCESSOR` | `flutterwave` | `dummy` |
| `DIDIT_MODE` | `live` | `test` |
| `COSIGN_MODE` | `docusign` (live) | `stub` |
| `CELERY_TASK_ALWAYS_EAGER` | `False` | `True` only for single-process local |
| `REDIS_URL` | required | optional if eager + single process |
| `DATABASE_URL` | Postgres required | SQLite allowed for local/test |
| `PLATFORM_LEDGER_USER_ID` | required | optional until fee paths exercised |
| Webhook secrets | required (payment + DocuSign) | may derive from `DJANGO_SECRET_KEY` in test |

Boot refuses weak/shared webhook literals and prod+dummy/stub combinations.

---

## Variable reference

### Core

| Variable | Prod required? | Purpose | Audit |
|----------|----------------|---------|-------|
| `FORFAITIFY_MODE` | yes (`prod`) | Integration runtime gate | 020, 039 |
| `DJANGO_SECRET_KEY` | yes (strong) | Signing / derived test secrets | 015 |
| `DJANGO_DEBUG` | yes (`False`) | Debug tooling | 039 |
| `DJANGO_ALLOWED_HOSTS` | yes | Host allowlist | — |
| `LOG_LEVEL` | no (default `INFO`) | Logging verbosity | 045 |

### Data / jobs

| Variable | Prod required? | Purpose | Audit |
|----------|----------------|---------|-------|
| `DATABASE_URL` | yes (Postgres) | Primary store | 015, 040 |
| `ALLOW_SQLITE` | must be unset/false | Explicit SQLite opt-in; refused in prod | 040 |
| `REDIS_URL` | yes | Channels + Celery broker/result | 006, 015, 030 |
| `CELERY_TASK_ALWAYS_EAGER` | `False` | In-process Celery (local only) | 027, 015 |

### URLs / CORS / cookies

| Variable | Prod required? | Purpose |
|----------|----------------|---------|
| `FRONTEND_BASE_URL` | yes | Email/KYC/payment return links |
| `CORS_ALLOWED_ORIGINS` | yes | Browser origins |
| `CSRF_TRUSTED_ORIGINS` | yes (HTTPS SPA) | CSRF for cookie refresh |
| `REFRESH_COOKIE_SAMESITE` | optional | Default Strict when not DEBUG |

### Auth

| Variable | Prod required? | Purpose | Audit |
|----------|----------------|---------|-------|
| `AUTH_STUB_MODE` | `False` | Local stub auth | 044, 039 |
| `SUPABASE_*` | no (deprecated path) | Legacy; live auth is Django + JWT | 044 |

### Payments

| Variable | Prod required? | Purpose | Audit |
|----------|----------------|---------|-------|
| `PAYMENT_PROCESSOR` | `flutterwave` | PSP rail | 039 |
| `PAYMENT_WEBHOOK_SECRET` and/or `FLUTTERWAVE_WEBHOOK_HASH` | yes | Webhook auth | 010, 026 |
| `FLUTTERWAVE_SECRET_KEY` / `PUBLIC_KEY` | yes | Checkout + transfers | — |
| `FLUTTERWAVE_BASE_URL` | no | Default v3 API | — |
| `PLATFORM_LEDGER_USER_ID` | yes | Fee/lateness liability wallet | 024 |
| `PAYMENT_DUMMY_INSTANT_SETTLE` | n/a in prod | Dummy-only settle shortcut | — |
| `DEFAULT_CURRENCY` | no (`NGN`) | Amount currency | — |

### KYC (Didit)

| Variable | Prod required? | Purpose | Audit |
|----------|----------------|---------|-------|
| `DIDIT_MODE` | `live` | Sandbox vs live app | 027, 039 |
| `DIDIT_API_KEY` / workflow IDs / webhook secret | yes in live | Session + webhooks | 012 |
| `DIDIT_TEST_*` | test only | Sandbox credentials | — |
| `KYC_ADMIN_REVIEW_EMAIL` | no | Also email admins on Didit approve | — |

### Cosign (DocuSign)

| Variable | Prod required? | Purpose | Audit |
|----------|----------------|---------|-------|
| `COSIGN_MODE` | not `stub` | Live envelopes | 011, 039 |
| `DOCUSIGN_*` credentials | yes | API access | — |
| `DOCUSIGN_WEBHOOK_SECRET` | yes | Webhook auth | 026 |

### Email / bootstrap

| Variable | Prod required? | Purpose |
|----------|----------------|---------|
| `EMAIL_BACKEND` / Zoho / SMTP | recommended | Outbound mail |
| `DJANGO_SUPERUSER_*` | optional | Compose bootstrap admin |
| `POSTGRES_*` | Compose | DB container bootstrap |

---

## Bootstrap

```bash
python manage.py migrate
python manage.py platform_ledger create   # copy printed id → PLATFORM_LEDGER_USER_ID
python manage.py platform_ledger show
# create admin via create_admin / Django admin / DJANGO_SUPERUSER_* on api start
```

Restart API/worker/beat after setting `PLATFORM_LEDGER_USER_ID`.

---

## Deploy recipes

### Docker Compose (prod overlay)

```bash
cp .env.example .env   # then replace with prod secrets — do not ship example values
docker compose -f docker-compose.yml -f docker-compose.prod.yml up --build -d
```

- Overlay pins prod security toggles (AUDIT-039).
- Keep a **single** `beat` container.

### Railway

Three services from this repo (see `railway.toml`):

1. **API** — default `startCommand` (uvicorn); `healthcheckPath=/health/background`
2. **Worker** — `celery -A ForfaitifyApiCore worker -l info --concurrency=2`
3. **Beat** — `celery -A ForfaitifyApiCore beat -l info --schedule /var/lib/celery/celerybeat-schedule` (**one service only**)

Shared vars: `DATABASE_URL`, `REDIS_URL`, `FORFAITIFY_MODE=prod`, `DJANGO_SECRET_KEY`, payment/KYC/cosign secrets, `PLATFORM_LEDGER_USER_ID`.

### Ops smoke

- [ ] `platform_ledger create` + env set on all three services
- [ ] Worker + **one** Beat running
- [ ] `GET /health/background` → 200 after jobs tick
- [ ] No second Beat service / scale

---

## Frontend env (short)

Security audit closeout is **backend-prod scoped**. SPA still needs:

| Variable | Purpose |
|----------|---------|
| `VITE_API_BASE_URL` | Prefer `/api/v1` behind Vite proxy for same-site refresh cookies |
| `VITE_WS_BASE_URL` | WebSocket origin for `ws/live/` |

Access JWT remains short-lived (**5 minutes**) in memory with CSP meta + **Vercel response headers** (not Vite `server.headers` — those break React Refresh in local/dev). XSS can still steal the in-memory access token for ≤5m — accepted until a future BFF HttpOnly access-cookie epic.

---

## Appendix — accepted non-goals (test-only / deferred)

These do **not** block prod audit closeout:

| Item | Why accepted |
|------|----------------|
| AUDIT-006 / 040 test paths without Redis/Postgres | Prod boot refuses; exemptions are test-DX only |
| Stub/dummy defaults in `.env.example` | Local demos; prod overlay + boot gates override |
| AUDIT-019 full BFF HttpOnly access cookie | CSP (meta + response headers) + 5m in-memory access JWT; BFF deferred |
| Beat Redis leader election | Not needed while ops keep a single Beat |
| SPA admin route guards as sole authority | UI fails closed after fresh `/auth/me`; API `HasAdminCapability` remains authoritative |

All other AUDIT-001–045 items are treated as **CLOSED for prod** under documented config (ledger fence/verify, media auth, repay constraints, KYC bind, capability gates, CSRF refresh, health/background, Beat locks, 021 payload-bound `tx_ref` + kind-aware idempotency pre-check, 037 `support.manage` on ticket mutations, etc.).
