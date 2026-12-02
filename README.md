# Smart Menu — Backend

Backend API for **Smart Menu**, a QR-based daily menu system built for restaurants so customers always know what is actually available before they order.

## Why I'm Building This

At a lot of local restaurants and student food spots, the menu on the table stays the same all year, even though the kitchen runs out of certain dishes or only serves specific items on a given day. Customers end up asking the staff what's available, or ordering something only to find out it's sold out.

My goal with Smart Menu is to fix that small, everyday friction in a simple way:

- **For customers:** Scan a QR code on the table to immediately see today's available dishes first, plus the full restaurant menu below—no app install, no PDF zooming, no guessing.
- **For staff:** Open a simple staff dashboard (from a phone or laptop) where restaurant staff can add menu items and toggle which dishes are available for the day in a few seconds.

I'm building this as a real, production-ready product for an actual client, while keeping the codebase clean and well-structured.

## Tech Stack

- **Backend Framework:** Python & Django
- **Database:** PostgreSQL (hosted on [Neon](https://neon.tech))
- **Deployment:** [Render](https://render.com)
- **Frontend:** Separate repository ([smartmenu-forntend](https://github.com/Dhrubaraj-Roy/smartmenu-forntend))

### Why this stack?
- **Django** gives a solid foundation out of the box—clean data modeling, migrations, authentication, and an admin interface that fits a restaurant workflow well.
- **PostgreSQL on Neon** keeps the data reliable and synced across every staff and customer device, without worrying about Render's ephemeral local storage wiping data on redeploys.
- **Render** keeps deployment straightforward with environment-based configuration (`DATABASE_URL`, secret keys kept out of git).

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py runserver
```

By default, local development uses SQLite when `DATABASE_URL` is empty. Set `DATABASE_URL` in `.env` to connect to your Neon PostgreSQL branch.

## API Overview

- **System:** `GET /api/health/` (database connectivity check)
- **Authentication:** `POST /api/auth/login/`, `POST /api/auth/refresh/`, `GET, PATCH /api/auth/me/`, `POST /api/auth/change-password/`
- **Staff Portal (`/api/staff/`, Bearer JWT):**
  - `GET /api/staff/restaurants/` — assigned restaurants (managed by superuser in `/admin/`)
  - `/api/staff/categories/` & `/api/staff/items/` — CRUD + filters
  - `PATCH /api/staff/items/{id}/availability/` & `POST /api/staff/items/bulk-availability/` — toggle daily availability
- **Public QR Menu (`AllowAny`):**
  - `GET /api/menu/<slug>/` — returns `available_today` and `all_dishes` grouped by category (supports `?dietary_type=`, `?is_special=`, `?search=`)

## Project Status

- [x] Repository & project planning
- [x] Django project setup & environment configuration
- [x] Database schema (staff, restaurants, categories, menu items, daily availability)
- [x] Authentication & staff admin endpoints
- [x] Public QR menu endpoint for customers
- [ ] Deployment to Render with Neon PostgreSQL
