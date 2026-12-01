# Smart Menu — Backend

Backend API for **Smart Menu**, a QR-based daily menu system built for restaurants so customers always know what is actually available before they order.

## Why I'm Building This

At a lot of local restaurants and student food spots, the menu on the table stays the same all year, even though the kitchen runs out of certain dishes or only serves specific items on a given day. Customers end up asking the staff what's available, or ordering something only to find out it's sold out.

My goal with Smart Menu is to fix that small, everyday friction in a simple way:

- **For customers:** Scan a QR code on the table and immediately see today's available food items—no app install, no PDF zooming, no guessing.
- **For staff & owners:** Open a simple admin panel (from a phone or laptop) where a waiter or the restaurant founder can toggle which dishes are available for the day in a few seconds.

I'm building this as a real, production-ready product for an actual client, while keeping the codebase clean and well-structured.

## Tech Stack

- **Backend Framework:** Python & Django
- **Database:** PostgreSQL (hosted on [Neon](https://neon.tech))
- **Deployment:** [Render](https://render.com)
- **Frontend:** Separate repository ([smartmenu-forntend](https://github.com/Dhrubaraj-Roy/smartmenu-forntend))

### Why this stack?
- **Django** gives a solid foundation out of the box—clean data modeling, migrations, authentication, and an admin interface that fits a restaurant workflow well.
- **PostgreSQL on Neon** keeps the data reliable and synced across every waiter and customer device, without worrying about Render's ephemeral local storage wiping data on redeploys.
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

## Project Status

Currently setting up the backend foundation:

- [x] Repository & project planning
- [x] Django project setup & environment configuration
- [ ] Database schema (menu items, categories, daily availability, staff roles)
- [ ] Authentication & admin endpoints for waiters/owners
- [ ] Public QR menu endpoint for customers
- [ ] Deployment to Render with Neon PostgreSQL
