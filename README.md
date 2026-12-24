<p>
  <a href="https://smart-menu-backend-zkob.onrender.com/api/health/">
    <img alt="Smart Menu API — Django 6, DRF, ASGI SSE, Redis Pub/Sub & PostgreSQL" src="./assets/readme/banner.jpg" width="900">
  </a>
</p>

# Real-Time Restaurant Menu & Kitchen API.

[![Backend CI](https://github.com/Dhrubaraj-Roy/Smart-menu-backend/actions/workflows/ci.yml/badge.svg)](https://github.com/Dhrubaraj-Roy/Smart-menu-backend/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.13%2B-9fe0cf?labelColor=034F46&logo=python&logoColor=white)](#architecture--tech-stack)
[![Django](https://img.shields.io/badge/Django-6.1-9fe0cf?labelColor=034F46&logo=django&logoColor=white)](#architecture--tech-stack)
[![DRF](https://img.shields.io/badge/DRF-3.18-EFEADF?labelColor=034F46&logo=django&logoColor=white)](#api-overview)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Neon-EFEADF?labelColor=034F46&logo=postgresql&logoColor=white)](#production-deployment-render--neon)
[![Redis](https://img.shields.io/badge/Redis-Cache_%26_SSE-EFEADF?labelColor=034F46&logo=redis&logoColor=white)](#why-this-api-exists)
[![Live API](https://img.shields.io/badge/health-ok-9fe0cf?labelColor=034F46&logo=render&logoColor=white)](https://smart-menu-backend-zkob.onrender.com/api/health/)
[![Tests](https://img.shields.io/badge/tests-72_passing-9fe0cf?labelColor=034F46&logo=pytest&logoColor=white)](#local-setup--verification)
[![License: MIT](https://img.shields.io/badge/license-MIT-9fe0cf?labelColor=034F46)](LICENSE)

Multi-tenant Django 6 REST & ASGI Server-Sent Events API powering Smart Menu.

- **Live Demo:** [trysmartmenu.in](https://trysmartmenu.in) · **[Try Table 1 Ordering](https://trysmartmenu.in/menu/demo-restaurant/table/1)** (no sign-up required)
- **Staff Portal Demo:** [trysmartmenu.in/staff/login](https://trysmartmenu.in/staff/login) — Username: `Testuser` · Password: `Testing111@`
- **Health Probe:** [smart-menu-backend-zkob.onrender.com/api/health/](https://smart-menu-backend-zkob.onrender.com/api/health/)
- **Frontend Repository:** [Dhrubaraj-Roy/smartmenu-forntend](https://github.com/Dhrubaraj-Roy/smartmenu-forntend)

**Smart Menu API** serves cached, ETag-revalidated public QR menus with zero database hits on cache warm, enforces strict multi-tenant staff isolation with rotating JWTs, computes server-trusted table orders and simple-sum bills inside row-locked transactions, and streams live kitchen updates over ASGI Server-Sent Events (`SSE`) backed by Redis Pub/Sub.

**Built for** fast, predictable restaurant operations—fail-closed in production, zero-config SQLite in local dev, and tested end-to-end across 72 automated Django & DRF tests.

<p align="center">
  <img src="./assets/readme/api-health.png" alt="Live /api/health/ response returning status ok, database connected, version 1.3.0, and commit 4653fe5." width="720">
</p>

## System Architecture

<p align="center">
  <img src="./assets/readme/system-architecture.jpg" alt="Smart Menu Backend System Architecture connecting Guest Phones, Staff Portal, and Django Admin through Render Edge Gunicorn + Uvicorn ASGI (Django 6.1 + DRF 3.18) to Redis, PostgreSQL (Neon), Cloudinary, and Sentry with Live SSE Push." width="900">
</p>

## Quick Start (60-second setup)

### 1. Run locally

<details open>
<summary><strong>Local Development</strong> (Python 3.13+, SQLite zero-config, ASGI + WSGI SSE)</summary>

```bash
git clone https://github.com/Dhrubaraj-Roy/Smart-menu-backend.git && cd Smart-menu-backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
uvicorn config.asgi:application --reload
```

- When `DATABASE_URL` is blank and `DJANGO_DEBUG=True`, Django automatically uses local SQLite (`db.sqlite3`) and `LocMemCache` for caching/SSE.
- Standard `python manage.py runserver` also streams SSE cleanly via the built-in WSGI sync fallback.
- Set `DATABASE_URL` in `.env` if you want to test directly against a Neon PostgreSQL branch.

</details>

<details>
<summary><strong>Production Deployment</strong> (Render + Neon PostgreSQL + Redis)</summary>

1. Provision a PostgreSQL database on **[Neon](https://neon.tech)** and copy the pooled `DATABASE_URL` (`sslmode=require`).
2. Create a **Render Web Service** connected to this repository:
   - **Build Command:** `./build.sh`
   - **Start Command:** `gunicorn config.asgi:application -k uvicorn_worker.UvicornWorker`
3. Configure required production environment variables:

```env
DJANGO_DEBUG=False
DJANGO_SECRET_KEY=<long-random-secret>
DATABASE_URL=<neon-postgres-connection-string>
REDIS_URL=<redis-or-rediss-connection-string>
DJANGO_ALLOWED_HOSTS=<your-api-domain>
CORS_ALLOWED_ORIGINS=https://trysmartmenu.in
CSRF_TRUSTED_ORIGINS=https://trysmartmenu.in
```

> `REDIS_URL` is required when running multiple Gunicorn workers (single-worker falls back to `LocMemCache`). `RENDER_EXTERNAL_HOSTNAME` is auto-added to allowed hosts.

</details>

### 2. Run the automated test suite

```bash
# Runs cleanly against an isolated test DB (pass DATABASE_URL="" DJANGO_DEBUG=True offline)
python manage.py test
# Found 72 test(s) — covers accounts, health/versioning, Redis menu cache & ETag,
# table ordering, billing, cooldowns, SSE Pub/Sub & auth scoping, and tenant isolation
```

### 3. Staging & Preview Environment (`dev` branch)

Every change lands on `dev` first and deploys to an isolated **Render** ASGI staging service paired with a copy-on-write **Neon PostgreSQL `dev` branch** and **Cloudflare Workers Preview** frontend.
Schema migrations, Django Admin updates, and CORS/CSRF rules are verified end-to-end without touching production data before promoting `dev` → `production`.

## Why This API Exists

### #1: Zero-DB-Query Public QR Menus Under Dinner-Rush Traffic

> "A guest scanning a QR code at Table 4 shouldn't wake up the database for the fiftieth time that minute."

**The Problem**: Hundreds of diners scanning table QR codes simultaneously can saturate relational database connections if every menu read runs nested category and item queries.

**The Fix** is a cache-aside Redis layer on `GET /api/menu/<slug>/`:

- **ETag Revalidation (`304 Not Modified`)**: Returning diners get instant conditional responses with minimal payload transfer.
- **Singleflight Stampede Lock**: Prevents cache-miss thundering herds when a menu refreshes, with fail-open DB fallback if Redis is unavailable.
- **Post-Commit Signal Invalidation**: Editing a dish, category, or bulk availability triggers transaction-safe invalidation (`signals.py`) and clamps TTLs against trial/plan expiry.

### #2: Multi-Tenant Isolation & Platform Provisioning

> "Staff at Cafe A should never see, mutate, or leak data belonging to Bistro B."

**The Problem**: Multi-restaurant SaaS APIs fail when authorization relies only on frontend hiding rather than server-enforced object scoping.

**The Fix** enforces defense in depth across every layer:

- **Default-Deny DRF Permissions**: Every endpoint defaults to `IsAuthenticated` + `JWTAuthentication` (rotating refresh tokens, username-or-email login, `AUTH_PASSWORD_VALIDATORS` on password changes).
- **Object-Level Scoping**: `IsRestaurantStaff` permission checks, user-scoped `get_queryset()`, and `_AssignedChoicesMixin` serializer validation block cross-tenant IDORs.
- **Django Admin Control Plane (`/admin/`)**: Superusers provision restaurants, assign multi-restaurant staff accounts, inspect `TableOrder` / `TableBill` records, and review `RestaurantDailyStats`.

<p align="center">
  <img src="./assets/readme/django-admin.jpg" alt="Django Administration panel for Smart Menu showing Accounts, Authentication and Authorization, and Menu models including Categories, Menu items, Restaurant daily stats, Restaurants, Table bills, and Table orders." width="900">
</p>

### #3: Real-Time Kitchen SSE Without Polling Loops

> "Polled APIs waste battery and bandwidth; kitchens need instant push the moment an order lands."

**The Problem**: Naive `setInterval` polling every 2 seconds burns worker threads and adds unnecessary database load during quiet hours.

**The Fix** is async **Server-Sent Events (`text/event-stream`)** over ASGI (`uvicorn`):

- **Shared Redis Pub/Sub Connection**: One Pub/Sub connection per worker pushes post-commit `order_created`, `order_updated`, `bill_paid`, and `menu_updated` events to kitchen tablets and guest phones with zero DB polling inside the stream loop.
- **Graceful Sync Fallback**: Works identically on `uvicorn` ASGI in production and WSGI `runserver` locally via the in-process broker fallback.

### #4: Server-Trusted Table Orders, Cooldowns & Atomic Billing

> "Never trust client prices, and never let table spam flood the kitchen."

**The Problem**: Unauthenticated table QR endpoints are exposed to duplicate taps, stale prices, or abusive orders—while kitchens still need simple, error-free billing.

**The Fix** handles integrity atomically on the server:

- **Server-Priced `TableOrder`**: Prices and availability are resolved from live `MenuItem` records at order time, protected by idempotency keys and pending caps.
- **Anti-Disturbance Cooldown**: `client_token` + `(IP + table)` 6-hour rejection cooldown blocks repeat spam after rejections without penalizing other guests on shared restaurant Wi-Fi.
- **Row-Locked `TableBill` Aggregation**: Advancing orders (`pending` → `preparing`/`rejected` → `ready` → `served`) atomically syncs the table's single open simple-sum bill.

## Reference

### API Overview

| Scope | Method & Endpoint | Auth | Purpose |
| :--- | :--- | :--- | :--- |
| **System** | `GET /api/health/` | `AllowAny` | Verifies API and live database connectivity (`200` ok / `503` unavailable) + version/commit |
| **Auth** | `POST /api/auth/login/` | `AllowAny` | Authenticates by username or case-insensitive email; returns user + JWT pair |
| **Auth** | `POST /api/auth/refresh/` | `AllowAny` | Rotates refresh token and issues a new 60-minute access token |
| **Auth** | `GET, PATCH /api/auth/me/` | `Bearer JWT` | Reads or updates authenticated staff profile (`username` immutable) |
| **Auth** | `POST /api/auth/change-password/` | `Bearer JWT` | Verifies current password and enforces `AUTH_PASSWORD_VALIDATORS` |
| **Staff** | `GET, PATCH /api/staff/restaurants/` | `Bearer JWT` | Lists or updates assigned restaurant profile (`description`, `currency`, `banner_alt`, `is_open`, `table_ordering_enabled`) |
| **Staff** | `PATCH, POST /api/staff/restaurants/{id}/status/` | `Bearer JWT` | One-click toggle or explicit update of `is_open` (row-locked) |
| **Staff** | `POST, PATCH, DELETE /api/staff/restaurants/{id}/branding/...` | `Bearer JWT` | Signed Cloudinary upload signatures, asset commit, and removal |
| **Staff** | `CRUD /api/staff/categories/` | `Bearer JWT` | Manages categories within assigned restaurants; dynamically annotates `is_active` |
| **Staff** | `CRUD /api/staff/items/` | `Bearer JWT` | Manages dishes with `restaurant`, `category`, `is_available_today`, `is_active`, `dietary_type`, `is_special`, and `search` filters |
| **Staff** | `PATCH, POST /api/staff/items/{id}/availability/` | `Bearer JWT` | Sets or flips `is_available_today` on a single dish (`update_fields` scoped) |
| **Staff** | `POST /api/staff/items/bulk-availability/` | `Bearer JWT` | Bulk-updates `is_available_today` across assigned items in a single SQL `UPDATE` |
| **Staff** | `GET /api/staff/orders/` & `/summary/` | `Bearer JWT` | Lists kitchen orders (bounded 48h history + `?page=` pagination) and unread summary counts |
| **Staff** | `PATCH, POST /api/staff/orders/{id}/status/` | `Bearer JWT` | Advances orders (`pending` → `preparing`/`rejected` → `ready` → `served`) while syncing the table's open `TableBill` |
| **Staff** | `GET /api/staff/bills/` & `POST .../mark-paid/` | `Bearer JWT` | Lists open/paid table bills (simple sum, no GST) and marks open bills paid while closing settled order sessions |
| **Staff** | `GET /api/staff/events/` | `Bearer JWT` | Streams real-time SSE kitchen (`order_created`, `order_updated`, `bill_paid`) and menu (`menu_updated`) updates |
| **Public** | `GET /api/menu/<slug>/` | `AllowAny` | Returns `is_open`, `table_ordering_enabled`, `available_today`, and `all_dishes` grouped by category (`?dietary_type=`, `?is_special=`, `?search=`) |
| **Public** | `GET /api/menu/<slug>/events/` | `AllowAny` | Streams live SSE `menu_updated` events when dishes or open status change |
| **Public** | `POST /api/menu/<slug>/visit/` | `AllowAny` | Privacy-safe daily unique visitor & QR scan rollup (`204 No Content`, bot-filtered) |
| **Public** | `GET, POST /api/menu/<slug>/table/<table_number>/orders/` | `AllowAny` | Places table orders from available dishes and returns live status for the guest's `client_token` |
| **Public** | `GET /api/menu/<slug>/table/<table_number>/events/` | `AllowAny` | Streams live SSE menu updates and table order/bill status updates for the table |

<details>
<summary><strong>Engineering Pillars & Hardening Details</strong></summary>

| Engineering Pillar | How It Is Implemented in This Repo | Primary Evidence |
| :--- | :--- | :--- |
| **Fail-Closed Production Config** | `DJANGO_DEBUG` defaults to `False`. Startup aborts with `ImproperlyConfigured` if `DJANGO_SECRET_KEY` or `DATABASE_URL` is missing when `DEBUG=False`, and automatically disables the DRF Browsable API renderer. | [config/settings.py](config/settings.py) |
| **TLS, Cookie & HSTS Hardening** | Behind Render's TLS proxy (`DEBUG=False`), enforces `SECURE_PROXY_SSL_HEADER`, `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, 1-year HSTS (`INCLUDE_SUBDOMAINS`, `PRELOAD`), and `X-Content-Type-Options: nosniff`. | [config/settings.py](config/settings.py) |
| **Database Integrity & Query Optimization** | Composite index `menu_item_public_idx` on `(restaurant, is_active, is_available_today)`, `UniqueConstraint`s per restaurant/category, `Prefetch` N+1 elimination, SQL `Exists` annotations for `Category.is_active`, and single-query `UPDATE` for bulk toggles. | [menu/models.py](menu/models.py), [menu/views.py](menu/views.py) |
| **Connection Pooling & Health Probes** | PostgreSQL via `psycopg` 3 + `dj-database-url` with `conn_max_age=600`, `conn_health_checks=True`, and enforced SSL in production; `GET /api/health/` verifies live DB connectivity (`200` / `503`). | [config/settings.py](config/settings.py), [core/views.py](core/views.py) |
| **Deterministic Build & Versioning** | Fail-fast `build.sh` (`set -o errexit`) installs pinned dependencies, collects WhiteNoise compressed static assets, runs migrations, and injects SemVer `X-App-Version` / `X-App-Commit` headers via middleware. | [build.sh](build.sh), [core/versioning.py](core/versioning.py) |

</details>

<details>
<summary><strong>Architecture & Tech Stack</strong></summary>

- **Modular Django Apps:**
  - `core/` — Shared `TimeStampedModel` abstract base (`created_at`, `updated_at`), SemVer release middleware (`versioning.py`), Sentry initialization, and `/api/health/` readiness probe.
  - `accounts/` — Custom `User` model (`phone_number` + `AbstractUser`), username/email JWT login, throttling, profile management, and password change flow.
  - `menu/` — `Restaurant`, `Category`, `MenuItem`, `TableOrder`, `TableOrderItem`, and `TableBill` domain logic, tenant permissions, Redis menu cache, and SSE Pub/Sub views.
- **Database:** PostgreSQL hosted on [Neon](https://neon.tech) in production (`DATABASE_URL` with SSL + connection health checks); automatic SQLite fallback in local `DEBUG=True` mode.
- **Caching & Streaming:** Django native `RedisCache` + Redis Pub/Sub via `REDIS_URL` in production (`LocMemCache` + in-process broker fallback locally).
- **App Server & Hosting:** ASGI via `gunicorn config.asgi:application -k uvicorn_worker.UvicornWorker` (`uvicorn`) on [Render](https://render.com), with `whitenoise` serving compressed manifest static files.

</details>

<details>
<summary><strong>Project Status</strong></summary>

- [x] Repository & architecture planning
- [x] Fail-closed Django environment, security headers & WhiteNoise configuration
- [x] Multi-tenant database schema (`User`, `Restaurant`, `Category`, `MenuItem`, constraints & indexes)
- [x] JWT authentication (rotating refresh tokens), staff CRUD & bulk availability endpoints
- [x] Optimized public QR menu endpoint with Redis cache-aside, ETag revalidation & server-side filtering
- [x] Restaurant branding (Cloudinary), one-click open/close status, and Django Admin daily visit/QR analytics
- [x] **Table QR Ordering, Kitchen Queue & Simple-Sum Table Billing** with 6-hour anti-disturbance rejection cooldown and `table_ordering_enabled` toggle
- [x] **72 automated Django/DRF unit & integration tests** + Render `build.sh` pipeline + SemVer CI/release automation

</details>

## License

[MIT](LICENSE) © [Dhrubaraj Roy](https://github.com/Dhrubaraj-Roy) · Powers [trysmartmenu.in](https://trysmartmenu.in)
