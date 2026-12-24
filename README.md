# Scalable E-Commerce Platform

FastAPI e-commerce backend, work in progress, with:

- JWT auth with refresh tokens and RBAC
- PostgreSQL with async SQLAlchemy 2.0 and Alembic migrations
- Redis caching and webhook idempotency
- Razorpay and Stripe payment scaffolding
- RabbitMQ-backed async notifications
- Prometheus metrics, JSON logging, and Nginx edge config
- GitHub Actions pipeline: CI runs the tests against Postgres and Redis (not RabbitMQ) and builds the Docker image as a build check; the image is not pushed anywhere. On pushes to main (and manual runs from main), when the three AWS secrets exist, an SSH step checks out the tested commit on the host with git and runs `docker compose -f docker-compose.prod.yml up -d --build`. The host needs a git clone, `.env.prod` and certificates first. This deploy step has not been run on a real host yet.

## Project Structure

```text
app/        FastAPI source code
tests/      Pytest suite
alembic/    Database migrations
nginx/      Reverse proxy and static asset config
```

## Tech Stack

- FastAPI
- PostgreSQL 15
- SQLAlchemy 2.0 async
- Alembic
- Redis
- RabbitMQ
- Razorpay / Stripe
- Prometheus
- Nginx
- Docker Compose
- GitHub Actions

## Quick Start

### 1. Configure environment

Copy `.env.example` values into `.env` and update secrets as needed.

Important variables:

- `JWT_SECRET_KEY`
- `JWT_REFRESH_SECRET_KEY`
- `REDIS_URL`
- `RABBITMQ_URL`
- `RAZORPAY_KEY_ID`
- `RAZORPAY_KEY_SECRET`
- `RAZORPAY_WEBHOOK_SECRET`
- `STRIPE_SECRET_KEY`
- `STRIPE_PUBLISHABLE_KEY`
- `STRIPE_WEBHOOK_SECRET`

### 2. Run with Docker Compose

```bash
docker compose up --build
```

App endpoints:

- API: `http://localhost:8000`
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`
- RabbitMQ UI: `http://localhost:15672`

### 3. Run Alembic migrations

If you are running migrations manually inside the app container:

```bash
alembic upgrade head
```

Migration `20261212_0009` runs `CREATE EXTENSION IF NOT EXISTS pg_trgm` for the product search indexes, so the database role that runs the migrations needs permission to create that extension (not tested on any managed provider).

## Local Development

Install dependencies:

```bash
pip install -e ".[dev]"
```

Run the API:

```bash
uvicorn app.main:app --reload
```

Run the worker:

```bash
python -m app.worker
```

## Testing

The suite needs a throwaway PostgreSQL and Redis on non-default ports. The default ports (5432 and 6379) belong to development containers, and the tests refuse to use them outside CI.

Start them, for example:

```bash
docker run -d --name scratch-pg -p 127.0.0.1:54320:5432 \
  -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=ecommerce_test postgres:15
docker run -d --name scratch-redis -p 127.0.0.1:63790:6379 redis:7-alpine
```

Tell the tests where they are, then run the full suite:

```bash
export TEST_PG_PORT=54320
export TEST_REDIS_URL=redis://localhost:63790/5
pytest
```

`tests/conftest.py` reads these variables (defaults in brackets):

- `TEST_PG_HOST` [`localhost`]
- `TEST_PG_PORT` [`5432`]
- `TEST_PG_USER` [`postgres`]
- `TEST_PG_PASSWORD` [`postgres`]
- `TEST_PG_DB` [`ecommerce_test`]
- `TEST_REDIS_URL` [`redis://localhost:6379/5`]

The defaults for the two ports are refused, so `TEST_PG_PORT` and `TEST_REDIS_URL` must always be set. Before the app loads, these values are copied into the app's own `POSTGRES_SERVER`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` and `REDIS_URL` settings, so the database and Redis values in `.env` are ignored. Every other setting is still read from `.env`, if it exists. Outside CI the whole run stops with a clear message when:

- the Postgres or Redis port is the default (5432 or 6379)
- a host is not `localhost`, `127.0.0.1` or `::1`
- the database name does not contain `test`

The regression tests (`tests/test_regressions.py`) run `DROP SCHEMA public CASCADE` in `TEST_PG_DB` and flush the Redis database in `TEST_REDIS_URL`. Never point these variables at a database you care about.

In CI, GitHub sets `CI`, the workflow sets the `TEST_*` values, and the service containers use the default ports. The checks above are skipped there.

Coverage is enforced through `pyproject.toml` with:

- `--cov=app`
- `--cov-report=term-missing`
- `--cov-fail-under` (the minimum total coverage; its value is set in `pyproject.toml`)

A `pytest` run fails when total coverage is below that minimum.
The CI test job runs `pytest` with the same setting.

## Core API Areas

### Auth

- `POST /api/v1/auth/register`
- `POST /api/v1/auth/login`
- `POST /api/v1/auth/refresh`
- `POST /api/v1/auth/logout`
- `POST /api/v1/auth/logout-all`
- `GET /api/v1/auth/google/login` (planned, not finished)
- `POST /api/v1/auth/google/callback` (planned, not finished)
- `GET /api/v1/auth/me`

Login and register each allow 10 requests a minute per client IP (`AUTH_RATE_LIMIT_PER_MINUTE`). A limit of 30 requests a minute per client IP applies to `/refresh`, `/logout` and `/logout-all`. Past the limit the answer is 429 with `{"detail": "Too many requests. Try again later."}` and a `Retry-After` header in seconds. People behind one NAT share the allowance.

#### Refresh, logout and logout-all

- `/refresh` revokes the refresh token it is given and returns a new access and refresh token pair, so a refresh token works once. A second use of the same token gets 401 "Refresh token was already used." An expired token gets 401 "Invalid refresh token." (tested when the stored row has expired; from reading when the token itself is past its expiry). Refresh does not call Redis to claim the token (tested: the Redis call is never made).
- `/logout` revokes the refresh token in the request body and answers 204, also when that token is already revoked. It needs no `Authorization` header. If it answers 401, the server did not accept the token (for example it has expired): the client should clear its local tokens anyway.
- `/logout-all` needs a Bearer access token. It revokes the refresh tokens of that user that exist and are not revoked when it runs. A refresh that is running at the same moment can leave one new refresh token that stays valid (from reading, not tested).
- Logout is not instant: access tokens are not stored, so one that was already issued stays valid until it expires, 15 minutes by default (`ACCESS_TOKEN_EXPIRE_MINUTES`). This holds after `/logout` and after `/logout-all`, including the access token used to call `/logout-all` (tested).

### Products

- `GET /api/v1/products`
- `GET /api/v1/products/{id}`
- `GET /api/v1/products/search`
- `POST /api/v1/products`
- `PUT /api/v1/products/{id}`
- `DELETE /api/v1/products/{id}`

Admin-only product mutations are protected by RBAC.

`GET /api/v1/products` returns one page of products, newest first (ties broken by id), as an envelope: `{"items": [...], "next_cursor": "..." | null}`. **This is a breaking change:** the response used to be a bare array of all matching products. `limit` is 1 to 100 (default 20); `search`, `category_id`, `min_price` and `max_price` filter as before and combine with paging. To get the next page, pass the response's `next_cursor` as `cursor` (null on the last page; an invalid cursor is 422). Only the first page (no `cursor`) is cached in Redis; creating, updating or deleting a product clears the cached lists.

`GET /api/v1/products/search` is unchanged: a bare array of every matching product, with no limit and no cursor.

### Cart

- `GET /api/v1/cart`
- `POST /api/v1/cart/items`
- `PUT /api/v1/cart/items/{product_id}`
- `DELETE /api/v1/cart/items/{product_id}`

Login is required and the cart is always the caller's own. The cart shows the product's current price and server-computed totals, and a line holds 1 to 99 units. The stock check when adding or changing a line is only a check: nothing is reserved until checkout (`POST /api/v1/orders`). Checkout charges each product's current price, reserves the stock in the same transaction as the order, and answers 409 naming the items that are short, creating no order. It does not clear the cart.

### Payments

- `GET /api/v1/orders`
- `GET /api/v1/orders/{order_id}`
- `PATCH /api/v1/orders/{order_id}/status` (admin only)
- `POST /api/v1/orders`
- `POST /api/v1/payments/webhooks/{provider}`

Orders are marked `PAID` only after verified webhook processing.

`GET /api/v1/orders` lists the caller's own orders, newest first, without line items. `limit` is 1 to 100 (default 20), `status` keeps one order state, and the response's `next_cursor` is passed back as `cursor` for the next page (null on the last page; an invalid cursor is 422). The `order` object of `POST /api/v1/orders` includes `created_at`.

`GET /api/v1/orders/{order_id}` returns one of the caller's own orders with its line items (`product_id`, `quantity`, `unit_price`), in any status. An order that does not exist and an order that belongs to someone else both give the same 404; an id outside 1 to 2147483647 or not a number is 422.

`PATCH /api/v1/orders/{order_id}/status` with `{"status": "SHIPPED"}` or `{"status": "CANCELLED"}` is for admins only and works on any user's order. Only PAID to SHIPPED and PENDING to CANCELLED are allowed, and a cancel gives the reserved stock back. Every other change, the same status included, is 409 with the current status in the detail; an unknown status is 422 and an unknown order is 404.

`POST /api/v1/orders` accepts an optional `Idempotency-Key` header (8 to 64 characters: letters, digits, `-` and `_`; anything else is 422). Use a new key for each checkout attempt.

- The same key with the same provider and shipping address returns the original order with the response header `Idempotent-Replayed: true`, and reserves no stock again. This holds even if the cart, the stock or the prices changed since, because the earlier order is returned: reusing a key replays that order even when the cart is different. The order is shown as it is now (for example `PAID` or `CANCELLED`).
- The same key with a different provider or address is 409.
- A request that fails (provider error, not enough stock, empty cart) stores nothing, so the same key can be used again.
- Keys belong to the user who sent them. The expiry job (below) deletes keys older than 24 hours when it runs.
- Without the header every request creates an order, so submitting checkout twice reserves the stock twice.
- For a Stripe order that is still `PENDING`, a replay asks Stripe for the `client_secret`, because it is not stored. That call has not been tried against the real Stripe API.

#### Expiring unpaid orders

`python -m app.cli expire_orders --minutes 30` cancels every `PENDING` order older than `--minutes` (default 30) through the same `cancel_order` service, so the stock each order reserved is returned. Then it deletes old `Idempotency-Key` rows, then expired refresh-token rows. It prints one line: `expired=N skipped=M failed=K keys_deleted=D tokens_deleted=T`.

- When the job runs, keys older than 24 hours are deleted. Refresh-token rows whose `expires_at` has passed are deleted too, revoked or not. A row that is revoked but not expired yet stays, so a second use of that token still gets "Refresh token was already used." This only happens when the job runs. The cron line below is documented only, not installed, so no rows are deleted until the job is run.
- Exit code 0 means nothing failed, 1 means an order, the key cleanup or the token cleanup failed (each failure is logged), 2 means the arguments were rejected. A failed order stays `PENDING` and is tried again on the next run.
- An order paid while the job runs stays `PAID` and is counted as skipped. Overlapping runs are safe: each order is cancelled once and its stock returned once (tested).
- A payment that arrives after the job cancelled the order is recorded, not applied: the webhook stores the provider payment id and `paid_at` (the first payment only), logs an ERROR, and the order stays `CANCELLED`. The refund is manual; `CANCELLED` orders with `paid_at` set are the ones to refund. The job does not cancel the order at the provider, so it can still be paid. Tested with Razorpay webhooks only.
- `PENDING` orders created before checkout started reserving stock (commit a6fcf7b) hold no reservation, so cancelling them would add stock that was never taken. Check them by hand before the first run. A fresh database has none.

A cron line for every 5 minutes (documented only, not installed):

```
*/5 * * * * cd /opt/scalable-ecommerce-platform && docker compose --env-file .env.prod -f docker-compose.prod.yml exec -T app python -m app.cli expire_orders --minutes 30
```

It has not been run on a real host yet.

## Caching and Messaging

### Redis

Used for:

- product list/detail caching
- cache invalidation on admin product writes
- webhook idempotency protection

### RabbitMQ

Used for:

- publishing `order paid` notification messages
- consuming notification events in a background worker
- logging email-send placeholders asynchronously

## Observability

### Metrics

Prometheus-compatible metrics are exposed at:

```text
/metrics
```

### Logging

Application logs are JSON formatted and ready for ELK-style ingestion.

Every response carries an `X-Request-ID` header: the incoming one if it is 1 to 64 letters, digits, `.`, `_` or `-`, otherwise a new one. The API writes one access line per request with `request_id`, `method`, `path`, `status`, `duration_ms` and `client_ip`, and its log records written during the request carry the same `request_id`. The access line has no query string, headers or body. Successful `/health` and `/metrics` requests are logged at `DEBUG`.

### Nginx

The reverse proxy config is in [nginx/nginx.conf](nginx/nginx.conf).

To enable the edge profile:

```bash
docker compose --profile edge up --build
```

Before enabling HTTPS, place certificates at:

- `nginx/certs/fullchain.pem`
- `nginx/certs/privkey.pem`

## CI/CD

GitHub Actions workflow:

- [deploy.yml](.github/workflows/deploy.yml)

Pipeline stages:

- install dependencies
- run pytest with coverage gate
- build Docker image (a build check; the image is not pushed)
- on main, optionally update an EC2 host over SSH: check out the tested commit, then run `docker compose up -d --build`

### Required GitHub Secrets

Only the EC2 deploy step uses secrets. Without all three, the step is skipped:

- `AWS_EC2_HOST`
- `AWS_EC2_USERNAME`
- `AWS_EC2_SSH_KEY`

## Deployment Notes

The production stack is [docker-compose.prod.yml](docker-compose.prod.yml). Its settings go in `.env.prod`: copy [.env.prod.example](.env.prod.example) and use URL-safe secrets (for example `openssl rand -hex 24`).

- nginx is the only service that publishes ports (80 and 443). Postgres, Redis and RabbitMQ are on an internal Docker network.
- A one-shot `migrate` service runs `alembic upgrade head` before the app and worker start.
- migrate runs on every deploy (alembic upgrade head) and applies nothing when there are no new migrations. A migration runs while the old app is still serving, so it must work with the old code.
- The app refuses to start with `APP_ENV=production` while a secret is empty or still a default.
- `/metrics` returns 403 through nginx. There is no Prometheus in the compose file; it would have to scrape `app:8000/metrics` inside the Docker network.
- App logs are JSON on stdout. The compose file sets a Docker log limit of 3 files of 10 MB on every service except migrate (set in the file, not checked in a running container).

Before the first deploy, the host needs:

- Docker Engine with the Compose plugin, and git
- a full clone of this repository at `/opt/scalable-ecommerce-platform`, with `origin` set, owned by (or writable by) the SSH user; a read-only deploy key if the repository is private
- `.env.prod`, filled in
- `fullchain.pem` and `privkey.pem` in `nginx/certs/`
- the SSH user in the `docker` group, and ports 22, 80 and 443 reachable

The deploy step stops if tracked files on the host have local changes, checks out the exact commit that passed the tests, checks that the host is on that commit, then runs `docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build`. It builds the image on the host.

It does not roll back, and it is not a zero-downtime deploy: the app restarts. None of it has been run on a real host yet.

## Next Improvements

- real email provider integration
- a cancel endpoint (the `cancel_order` service exists and the expiry CLI uses it, but no route calls it). An abandoned `PENDING` order keeps its stock until the expiry job cancels it. Submitting checkout twice also reserves twice, unless both submits carry the same `Idempotency-Key`
- order history endpoints
- background retry / dead-letter queue strategy
- Terraform or ECS deployment automation
