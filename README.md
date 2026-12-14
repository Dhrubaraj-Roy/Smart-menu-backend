# Smart Menu — Backend API

> **Production Django 6 REST API** for **Smart Menu** — a multi-tenant, QR-based daily menu system built with Django REST Framework, SimpleJWT, PostgreSQL (Neon), WhiteNoise, and Gunicorn.

**Stack:** Python 3 · Django 6.1 · Django REST Framework 3.18 · SimpleJWT 5.5 · PostgreSQL (Neon) / SQLite (dev) · Gunicorn · WhiteNoise · Render  
**Frontend Repository:** [smartmenu-forntend](https://github.com/Dhrubaraj-Roy/smartmenu-forntend)

---

## What Makes This Repository Production-Grade

A quick summary:

| Engineering Pillar | How It Is Implemented in This Repo | Primary Evidence |
| :--- | :--- | :--- |
| **Fail-Closed Production Config** | `DJANGO_DEBUG` defaults to `False`. Startup aborts with `ImproperlyConfigured` if `DJANGO_SECRET_KEY` or `DATABASE_URL` is missing when `DEBUG=False`, and automatically disables the DRF Browsable API renderer. | [config/settings.py](config/settings.py) |
| **TLS, Cookie & HSTS Hardening** | Behind Render's TLS proxy (`DEBUG=False`), enforces `SECURE_PROXY_SSL_HEADER`, `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, 1-year HSTS (`INCLUDE_SUBDOMAINS`, `PRELOAD`), and `X-Content-Type-Options: nosniff`. | [config/settings.py](config/settings.py) |
| **Multi-Tenant Isolation (Defense in Depth)** | Default-deny DRF permissions (`IsAuthenticated` + `JWTAuthentication`), object-level `IsRestaurantStaff` permission checks, user-scoped `get_queryset()`, and `_AssignedChoicesMixin` serializer filtering prevent cross-restaurant IDOR/mutations. | [menu/permissions.py](menu/permissions.py), [menu/views.py](menu/views.py), [menu/serializers.py](menu/serializers.py) |
| **Database Integrity & Query Optimization** | Composite index `menu_item_public_idx` on `(restaurant, is_active, is_available_today)`, `UniqueConstraint`s per restaurant/category, `Prefetch` elimination of N+1 queries on public menus, SQL `Exists` annotations for `Category.is_active`, and single-query `UPDATE` for bulk toggles. | [menu/models.py](menu/models.py), [menu/views.py](menu/views.py) |
| **Public QR Menu API** (`GET /api/menu/<slug>/`) | Cache-aside Redis layer (`REDIS_URL`) on `GET /api/menu/<slug>/` with ETag revalidation (`304 Not Modified`), singleflight stampede lock, transaction-safe post-commit invalidation (`signals.py` + bulk updates), trial/plan expiry TTL clamping, and fail-open DB fallback. | [config/settings.py](config/settings.py), [menu/services/menu_cache.py](menu/services/menu_cache.py), [menu/signals.py](menu/signals.py) |
| **Table Ordering, Kitchen Queue & Billing** | Server-priced `TableOrder` creation from available dishes, atomic row-locked `TableBill` aggregation (simple sum, no GST), `client_token` + `(IP + table)` 6-hour rejection cooldown without blocking shared Wi-Fi, idempotency deduplication, bounded/paginated staff history, and `is_open` / `table_ordering_enabled` enforcement. | [menu/models.py](menu/models.py), [menu/views.py](menu/views.py), [menu/serializers.py](menu/serializers.py) |
| **Real-Time SSE + Pub/Sub Push** | Async Server-Sent Events (`StreamingHttpResponse`, `text/event-stream`) via ASGI (`uvicorn` / `uvicorn-worker`, with sync WSGI fallback) backed by a single shared Redis Pub/Sub connection per worker (`REDIS_URL`, or an in-process broker fallback) push post-commit `order_created`, `order_updated`, `bill_paid`, and `menu_updated` events to kitchen tablets and guest phones with zero periodic DB polling inside the stream loop. | [menu/services/realtime.py](menu/services/realtime.py), [menu/sse_views.py](menu/sse_views.py), [config/asgi.py](config/asgi.py) |
| **Production Auth & Credential Security** | Custom `accounts.User` model locked in at initial migration (`AUTH_USER_MODEL`), username-or-email login, rotating JWT refresh tokens (`ROTATE_REFRESH_TOKENS=True`), and Django `AUTH_PASSWORD_VALIDATORS` enforcement on password change. | [accounts/models.py](accounts/models.py), [accounts/serializers.py](accounts/serializers.py) |
| **Connection Pooling & Health Probes** | PostgreSQL via `psycopg` 3 + `dj-database-url` with `conn_max_age=600`, `conn_health_checks=True`, and enforced SSL in production; `GET /api/health/` verifies live DB connectivity (`200` / `503`). | [config/settings.py](config/settings.py), [core/views.py](core/views.py) |
| **Automated Test Coverage** | **72 automated Django & DRF tests** verifying schema constraints, cross-tenant authorization boundaries, JWT login/refresh/password updates, single & bulk availability toggles, restaurant open/close status, Redis caching & ETag revalidation, SemVer versioning, visit/QR analytics, table ordering, billing, anti-spam cooldowns, SSE Pub/Sub streaming & auth scoping, and health checks. | [accounts/tests.py](accounts/tests.py), [menu/tests.py](menu/tests.py), [core/tests.py](core/tests.py) |
| **Deterministic Build & Asset Pipeline** | Fail-fast `build.sh` (`set -o errexit`) installs pinned dependencies, collects hashed/compressed static assets via WhiteNoise (`CompressedManifestStaticFilesStorage`), and runs migrations before Gunicorn boots. | [build.sh](build.sh), [requirements.txt](requirements.txt) |

---

## Problem & Domain Design

At many restaurants, printed or PDF table menus stay static all year even when the kitchen sells out of dishes or changes daily specials. Smart Menu eliminates that friction with three clean interfaces backed by one PostgreSQL database:

1. **Django Admin (`/admin/`)** — Reserved for the platform superuser to provision restaurants, create staff accounts, and assign multiple staff members to one or more restaurants.
2. **Staff Portal API (`/api/auth/`, `/api/staff/`)** — Authenticated JWT endpoints consumed by the React frontend so staff can toggle `is_available_today` in seconds (single item or bulk), accept/reject/advance incoming kitchen orders, manage open & paid table bills, switch `table_ordering_enabled` / `is_open`, manage categories/dishes, and update branding/profile.
3. **Public QR Menu & Table Ordering API (`/api/menu/<slug>/`, `/api/menu/<slug>/table/<table_number>/orders/`)** — Unauthenticated endpoint for read-only QR menu browsing (`available_today` and `all_dishes`) plus server-validated table QR order placement (`client_token` tracking, idempotency keys, pending caps, and 6-hour cooldown after repeated kitchen rejections).

---

## Architecture & Tech Stack

- **Modular Django Apps:**
  - `core/` — Shared `TimeStampedModel` abstract base (`created_at`, `updated_at`), Sentry initialization, and `/api/health/` readiness endpoint.
  - `accounts/` — Custom `User` model (`phone_number` + `AbstractUser`), username/email JWT login, profile management, and password change flow.
  - `menu/` — `Restaurant`, `Category`, `MenuItem`, `TableOrder`, `TableOrderItem`, and `TableBill` domain logic, tenant permissions, and optimized public/staff serializers.
- **Database:** PostgreSQL hosted on [Neon](https://neon.tech) in production (`DATABASE_URL` with SSL + connection health checks); automatic SQLite fallback in local `DEBUG=True` mode when `DATABASE_URL` is blank.
- **Caching:** Django native `RedisCache` backed by `REDIS_URL` in production for 0-DB-query public QR menu reads (`LocMemCache` fallback when `REDIS_URL` is blank in local dev/tests).
- **App Server & Hosting:** ASGI via `gunicorn config.asgi:application -k uvicorn_worker.UvicornWorker` (`uvicorn`) on [Render](https://render.com), with `whitenoise` serving compressed manifest static files for Django Admin.

---

## API Overview

| Scope | Method & Endpoint | Auth | Purpose |
| :--- | :--- | :--- | :--- |
| **System** | `GET /api/health/` | `AllowAny` | Verifies API and live database connectivity (`200` ok / `503` unavailable) |
| **Auth** | `POST /api/auth/login/` | `AllowAny` | Authenticates by username or case-insensitive email; returns user + JWT pair |
| **Auth** | `POST /api/auth/refresh/` | `AllowAny` | Rotates refresh token and issues a new 60-minute access token |
| **Auth** | `GET, PATCH /api/auth/me/` | `Bearer JWT` | Reads or updates authenticated staff profile (`username` immutable) |
| **Auth** | `POST /api/auth/change-password/` | `Bearer JWT` | Verifies current password and enforces `AUTH_PASSWORD_VALIDATORS` |
| **Staff** | `GET, PATCH /api/staff/restaurants/` | `Bearer JWT` | Lists or updates assigned restaurant profile (`description`, `currency`, `banner_alt`, `is_open`, `table_ordering_enabled`) |
| **Staff** | `PATCH, POST /api/staff/restaurants/{id}/status/` | `Bearer JWT` | One-click toggle or explicit update of `is_open` (row-locked) |
| **Staff** | `POST, PATCH, DELETE /api/staff/restaurants/{id}/branding/...` | `Bearer JWT` | Signed Cloudinary upload signatures, asset commit, and removal |
| **Staff** | `CRUD /api/staff/categories/` | `Bearer JWT` | Manages categories within assigned restaurants; dynamically annotates `is_active` |
| **Staff** | `CRUD /api/staff/items/` | `Bearer JWT` | Manages dishes with `restaurant`, `category`, `is_available_today`, `is_active`, `dietary_type`, `is_special`, and `search` filters |
| **Staff** | `PATCH / POST /api/staff/items/{id}/availability/` | `Bearer JWT` | Sets or flips `is_available_today` on a single dish (`update_fields` scoped) |
| **Staff** | `POST /api/staff/items/bulk-availability/` | `Bearer JWT` | Bulk-updates `is_available_today` across assigned items in a single SQL `UPDATE` |
| **Staff** | `GET /api/staff/orders/` & `/summary/` | `Bearer JWT` | Lists kitchen orders (bounded 48h history + optional `?page=` pagination) and unread summary counts (`pending_count`, `open_bills_count`, latest pending orders) |
| **Staff** | `PATCH, POST /api/staff/orders/{id}/status/` | `Bearer JWT` | Advances orders (`pending` → `preparing`/`rejected` → `ready` → `served`) while syncing the table's single open `TableBill` |
| **Staff** | `GET /api/staff/bills/` & `POST .../mark-paid/` | `Bearer JWT` | Lists open/paid table bills (simple sum, no GST) and marks open bills paid while cleanly closing settled order sessions |
| **Staff** | `GET /api/staff/events/` | `Bearer JWT` | Streams real-time SSE kitchen (`order_created`, `order_updated`, `bill_paid`) and menu (`menu_updated`) updates for assigned restaurants |
| **Public** | `GET /api/menu/<slug>/` | `AllowAny` | Returns `is_open`, `table_ordering_enabled`, `available_today`, and `all_dishes` grouped by category (`?dietary_type=`, `?is_special=`, `?search=`) |
| **Public** | `GET /api/menu/<slug>/events/` | `AllowAny` | Streams live SSE `menu_updated` events when dishes or open status change |
| **Public** | `POST /api/menu/<slug>/visit/` | `AllowAny` | Privacy-safe daily unique visitor & QR scan rollup (`204 No Content`, bot-filtered) |
| **Public** | `GET, POST /api/menu/<slug>/table/<table_number>/orders/` | `AllowAny` | Places table orders from available dishes (server-computed prices, idempotency key, anti-spam cooldowns) and returns live status for the guest's `client_token` |
| **Public** | `GET /api/menu/<slug>/table/<table_number>/events/` | `AllowAny` | Streams live SSE menu updates and table order/bill status updates for the table |

---

## Local Setup & Verification

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
uvicorn config.asgi:application --reload
# (Standard `python manage.py runserver` also streams SSE cleanly via WSGI sync fallback)
```

- When `DATABASE_URL` is blank and `DJANGO_DEBUG=True`, Django uses local SQLite (`db.sqlite3`).
- Set `DATABASE_URL` in `.env` to connect to a Neon PostgreSQL branch.

Run the automated test suite (runs cleanly against isolated test DB; pass `DATABASE_URL="" DJANGO_DEBUG=True` if testing offline without Neon network access):

```bash
python manage.py test
# Found 72 test(s) — covers accounts, core health/versioning, Redis menu cache & ETag, table ordering, billing, cooldowns, SSE Pub/Sub streaming & auth scoping, schema constraints, analytics, and tenant isolation
```

---

## Production Deployment (Render + Neon)

1. Provision a PostgreSQL database on **Neon** and copy the pooled `DATABASE_URL` (with `sslmode=require`).
2. Create a **Render Web Service** connected to this repository:
   - **Build Command:** `./build.sh`
   - **Start Command:** `gunicorn config.asgi:application -k uvicorn_worker.UvicornWorker`
3. Configure required production environment variables:
   - `DJANGO_DEBUG=False`
   - `DJANGO_SECRET_KEY=<long-random-secret>`
   - `DATABASE_URL=<neon-postgres-connection-string>`
   - `REDIS_URL=<redis-or-rediss-connection-string>` *(required when running multiple Gunicorn workers; single-worker `LocMemCache` fallback only)*
   - `DJANGO_ALLOWED_HOSTS=<your-api-domain>` (`RENDER_EXTERNAL_HOSTNAME` is also auto-added)
   - `CORS_ALLOWED_ORIGINS=https://<your-frontend-domain>`
   - `CSRF_TRUSTED_ORIGINS=https://<your-frontend-domain>`

---

## Project Status

- [x] Repository & architecture planning
- [x] Fail-closed Django environment, security headers & WhiteNoise configuration
- [x] Multi-tenant database schema (`User`, `Restaurant`, `Category`, `MenuItem`, constraints & indexes)
- [x] JWT authentication (rotating refresh tokens), staff CRUD & bulk availability endpoints
- [x] Optimized public QR menu endpoint with server-side filtering
- [x] Restaurant branding (Cloudinary), one-click open/close status, and Django Admin daily visit/QR analytics
- [x] **Table QR Ordering, Kitchen Queue & Simple-Sum Table Billing** with 6-hour anti-disturbance rejection cooldown and `table_ordering_enabled` toggle
- [x] **72 automated Django/DRF unit & integration tests** + Render `build.sh` pipeline + SemVer CI/release automation
