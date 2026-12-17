# Overview

A FastAPI backend that models the core surface of a payment processor: payment intents, refunds, a double-entry ledger, and webhook event delivery, scoped per merchant behind API key authentication. Built to practice the patterns real payment infrastructure relies on — idempotency, explicit state machines, at-least-once webhook delivery, risk controls, auditable accounting, and production observability.

## What it does

Merchants authenticate with an API key and create **payment intents**, which move through an explicit lifecycle (`requires_payment_method` → `requires_capture` → `succeeded`, or `canceled`) rather than a single boolean "paid" flag. Refunds follow the same pattern against an existing payment intent. Every state change is mirrored into a **double-entry ledger** so account balances stay auditable, and into **webhook dispatches** so external systems can be notified asynchronously, with delivery attempts, retry timing, and status tracked per dispatch. A risk layer auto-flags high-value payments and rate-limits bursts of activity per merchant, and an admin-scoped API key tier gates review operations separately from normal merchant operations.

- Payment intent lifecycle: create, confirm, capture (including partial), cancel, flag/review
- Refund lifecycle: create, confirm, decline, cancel, flag/review
- Optional `Idempotency-Key` header on payment and refund creation
- Risk controls: high-value auto-flagging and per-merchant velocity limiting (HTTP 429)
- Double-entry ledger with per-account balance, entry history, and merchant balance sheets
- Webhook endpoints with HMAC-SHA256 signed payloads, dispatch → delivery separation, and retry metadata (`attempt_number`, `next_retry_at`)
- Merchant-scoped vs admin-scoped API key authorization
- Cursor-style pagination (`limit` / `starting_after`) on list endpoints
- Request IDs, structured request logging, and a Prometheus-format `/metrics` endpoint
- Database-checked `/health` endpoint
- Environment-driven, validated configuration (Pydantic settings)

## Why these design choices

- **Idempotency keys on payment/refund creation** — retried requests (network blips, client retries) must not create duplicate charges or refunds. Accepting an `Idempotency-Key` header and looking up existing records by merchant and key is the same approach real payment APIs use to make "at-least-once" client behavior safe.
- **Explicit state machines instead of a status boolean** — a payment intent moving through `requires_payment_method → requires_capture → succeeded` (or `canceled`) makes invalid transitions easy to reject (HTTP 409) and makes the audit trail of *how* a payment resolved explicit, not just *that* it did.
- **Dispatch/delivery separation for webhooks** — a dispatch represents "this event needs to go out"; a delivery represents one attempt to send it. Splitting these lets failed deliveries retry independently (up to 3 attempts, 5 minutes apart) without losing the original dispatch record, which is how at-least-once webhook delivery is handled in production systems.
- **Signed webhook payloads** — each delivery carries an `X-Webhook-Signature: sha256=...` HMAC computed with the endpoint's secret over a canonical JSON body, so receivers can verify authenticity and integrity.
- **Double-entry ledger over a single balance field** — recording postings per entry rather than mutating a balance directly means every balance is derivable from its entry history, which is the standard way to keep financial state auditable and to catch drift or bugs.
- **Risk controls in the payment path** — payments above a configurable threshold are flagged for manual review automatically, and a rolling-window velocity limit stops a runaway or abusive client before it creates a pile of intents.
- **Admin vs merchant API key scopes** — operations like flagging, reviewing, or viewing a cross-merchant risk summary are gated behind a separate admin key tier, so a compromised merchant key can't escalate into review/approval actions. Keys are stored as SHA-256 hashes and the raw key is shown only once at creation.
- **Hand-rolled Prometheus exposition** — request, error, and latency metrics are rendered in the Prometheus text format from an in-process store, with configurable histogram buckets validated at startup, so the service is scrapeable without extra dependencies.
- **Settings validated at startup** — thresholds, velocity limits, and metric buckets come from environment variables and are checked on boot, so a bad configuration fails fast instead of misbehaving at runtime.

## Tech stack

**Backend:** Python, FastAPI, SQLAlchemy, Alembic, Pydantic settings, httpx
**Infra:** PostgreSQL (SQLite fallback for local development), Docker / docker-compose, Uvicorn
**Auth:** API key authentication (SHA-256 hashed at rest), merchant- and admin-scoped
**Observability:** Request ID middleware, structured request logging, Prometheus-format metrics
**Testing / CI:** pytest, pytest-cov, GitHub Actions (Python 3.12), Makefile targets

## Architecture

```text
app/
├── api/
│   └── routes/
│       ├── payments.py     # Payment intent lifecycle endpoints
│       ├── refunds.py      # Refund lifecycle endpoints
│       ├── ledger.py       # Ledger accounts, entries, balances
│       ├── webhooks.py     # Webhook endpoints, dispatches, deliveries
│       ├── risk.py         # Admin risk summary
│       ├── api_keys.py     # API key creation
│       └── timestamps.py   # created_at / updated_at lookups
├── auth/
│   └── dependencies.py    # require_api_key / require_admin_api_key
├── core/
│   ├── config.py          # Validated settings (env-driven)
│   ├── exceptions.py      # Domain exceptions mapped to HTTP errors
│   └── observability.py   # Request ID context, logging, Prometheus metrics store
├── db/
│   ├── database.py        # Engine, SessionLocal, Base, get_db dependency
│   └── models/            # SQLAlchemy ORM models
├── schemas/               # Pydantic request/response models
├── services/
│   ├── payment_service.py   # Payment intent state machine and idempotency
│   ├── refunds_service.py   # Refund state machine
│   ├── ledger_service.py    # Double-entry posting logic
│   ├── risk_service.py      # Velocity limit and risk scoring
│   ├── events.py            # Domain event creation
│   ├── dispatch.py          # Event → webhook dispatch fan-out
│   ├── delivery.py          # Signed delivery, retries, backoff
│   └── timestamp_service.py
├── tests/                 # Pytest test suite
└── main.py                # FastAPI app, middleware, /health, /metrics, router wiring

alembic/                # Database migration scripts
.github/workflows/      # GitHub Actions CI
Dockerfile              # Container image (non-root user)
docker-compose.yaml     # Local development services (API + Postgres)
Makefile                # test / test-cov targets
requirements.txt        # Runtime dependencies
requirements-dev.txt    # Test and coverage dependencies
```

### Request flow

1. A merchant authenticates each request with an API key in the `Authorization` header, sent per-request rather than via session.
2. `main.py` registers an HTTP middleware that assigns an `X-Request-ID`, times the request, records metrics keyed by method and route template, and logs the result.
3. Merchant-scoped routes verify the API key's merchant ID matches the resource being accessed before performing any action.
4. Admin-only routes (flag, review, risk summary) require an admin-scoped API key.
5. Payment creation checks the idempotency key, enforces the merchant velocity limit, and auto-flags payments above the high-value threshold.
6. State-changing operations on payment intents and refunds validate the current state before transitioning (e.g. only a `requires_capture` intent can be captured).
7. State changes create ledger entries and domain events; events fan out to active webhook endpoints as dispatches, which are processed and tracked as individual signed delivery attempts with retry metadata.

All resource routes are versioned under `/v1`.

### Payments (`/v1/payment_intents`)

| Endpoint | Description |
|---|---|
| `POST /v1/payment_intents` | Create a payment intent (optional `Idempotency-Key` header) |
| `GET /v1/payment_intents/` | List payment intents (filter by status, currency, date range; paginated) |
| `GET /v1/payment_intents/{id}` | Get a payment intent |
| `POST /v1/payment_intents/{id}/confirm` | Confirm a payment intent |
| `POST /v1/payment_intents/{id}/capture` | Capture a payment intent |
| `POST /v1/payment_intents/{id}/cancel` | Cancel a payment intent |
| `GET /v1/payment_intents/{id}/transactions` | List transactions for a payment intent |
| `GET /v1/payment_intents/transactions` | List all transactions |
| `POST /v1/payment_intents/admin/{id}/flag` | Flag a payment intent for review (admin) |
| `POST /v1/payment_intents/admin/{id}/review` | Review a flagged payment intent (admin) |
| `GET /v1/payment_intents/admin/flagged` | List flagged payment intents (admin) |

### Refunds (`/v1/refunds`)

| Endpoint | Description |
|---|---|
| `POST /v1/refunds/payment_intents/{payment_intent_id}/refunds` | Create a refund against a payment intent (optional `Idempotency-Key` header) |
| `GET /v1/refunds` | List refunds (filter by payment intent, status; paginated) |
| `GET /v1/refunds/{id}` | Get a refund |
| `POST /v1/refunds/{id}/confirm` | Confirm a refund |
| `POST /v1/refunds/{id}/decline` | Decline a refund |
| `POST /v1/refunds/{id}/cancel` | Cancel a refund |
| `POST /v1/refunds/{id}/flag` | Flag a refund for review |
| `POST /v1/refunds/admin/{id}/review` | Review a flagged refund (admin) |
| `GET /v1/refunds/admin/flagged` | List flagged refunds (admin) |

### Ledger (`/v1`)

| Endpoint | Description |
|---|---|
| `POST /v1/accounts` | Create a ledger account |
| `GET /v1/accounts` | List ledger accounts for a merchant |
| `POST /v1/entries` | Create a ledger entry (with postings) |
| `GET /v1/accounts/{id}/balance` | Get account balance |
| `GET /v1/accounts/{id}/entries` | List entries for an account |
| `GET /v1/merchant/{merchant_id}/balance_sheet` | Get a merchant's balance sheet |

### Webhooks (`/v1/webhooks`)

| Endpoint | Description |
|---|---|
| `POST /v1/webhooks/endpoints` | Register a webhook endpoint |
| `GET /v1/webhooks/endpoints` | List webhook endpoints |
| `PUT /v1/webhooks/endpoints/{id}` | Update a webhook endpoint |
| `DELETE /v1/webhooks/endpoints/{id}` | Delete a webhook endpoint |
| `GET /v1/webhooks/endpoints/{id}/deliveries` | List deliveries for an endpoint |
| `GET /v1/webhooks/dispatches` | List webhook dispatches (filter by status) |
| `GET /v1/webhooks/dispatches/{id}` | Get a dispatch and its deliveries |
| `GET /v1/webhooks/deliveries` | List all webhook deliveries |
| `POST /v1/webhooks/dispatches/process` | Process pending dispatches |

Deliveries are sent with a 5s timeout, signed in the `X-Webhook-Signature` header, and retried up to 3 attempts, 5 minutes apart.

### Risk, API keys & timestamps

| Endpoint | Description |
|---|---|
| `GET /v1/summary` | Risk summary across merchants (admin) |
| `POST /v1/api_keys` | Create a new API key for a merchant (raw key returned once) |
| `GET /v1/timestamps/{payment_intent_id}/created_at` | Get creation timestamp |
| `GET /v1/timestamps/{payment_intent_id}/updated_at` | Get last-updated timestamp |

### Operational endpoints

| Endpoint | Description |
|---|---|
| `GET /` | Basic liveness message |
| `GET /health` | Checks database connectivity; returns 503 if unreachable |
| `GET /metrics` | Prometheus text-format metrics |

## Observability

Every request gets a UUID `X-Request-ID` response header, and that ID is attached to every log line via a context variable. The `/metrics` endpoint exposes:

| Metric | Type | Labels | Purpose |
|--------|------|--------|---------|
| `merchants_api_requests_total` | Counter | `method`, `path` | Requests per route |
| `merchants_api_errors_total` | Counter | `method`, `path` | Responses with status ≥ 400 |
| `merchants_api_request_latency_seconds_sum` / `_count` | Counter | `method`, `path` | Total latency and request count |
| `merchants_api_request_latency_seconds_bucket` | Histogram | `method`, `path`, `le` | Latency distribution |

Metrics are keyed by route template (e.g. `/v1/payment_intents/{payment_intent_id}`) to keep label cardinality bounded. Metrics are held in process memory, so they reset on restart and are per-instance.

## Configuration

Settings are read from environment variables or a `.env` file and validated on startup:

| Variable | Default | Purpose |
|----------|---------|---------|
| `DATABASE_URL` | local SQLite file | Database connection string |
| `HIGH_VALUE_PAYMENT_THRESHOLD` | `100000` | Amounts above this are auto-flagged for review |
| `MERCHANT_VELOCITY_WINDOW_SECONDS` | `60` | Rolling window for velocity limiting |
| `MERCHANT_VELOCITY_LIMIT` | `10` | Max payment intents per window per merchant |
| `METRICS_LATENCY_BUCKETS` | `0.01,0.05,0.1,0.25,0.5,1,2.5,5` | Histogram buckets (comma-delimited or JSON array, strictly increasing) |

## Running locally

```bash
git clone https://github.com/dking1077/merchants-api.git
cd merchants-api
docker-compose up --build
```

`docker-compose.yaml` starts the API and a PostgreSQL 16 instance (`merchants` database, with a health check and data persisted in a named volume). The API container runs migrations and then starts Uvicorn with auto-reload:

```bash
alembic upgrade head
```

The API is served at `http://localhost:8000`, with interactive docs at `/docs`.

## Testing

```bash
make test        # pytest app/tests -q
make test-cov    # with coverage report
```

Tests cover core business logic, safety guardrails, and system behavior:

- Payments & Risk: Idempotency replays, velocity rate limits (429), high-value auto-flagging, partial captures, and state transitions.
- Refunds: Captured-funds verification and refund ceiling caps (409).
- Ledger: Duplicate prevention, balance derivations, and full payment-to-refund net-zero balance invariants.
- Webhooks: HMAC signature verification, delivery tracking, and retry backoff timing.
- Configuration: Metrics bucket parsing (JSON and comma-delimited) and validation of non-numeric or non-increasing values.

## CI/CD

GitHub Actions (`.github/workflows/ci.yml`) runs on pull requests and pushes to `main`: it sets up Python 3.12, installs `requirements-dev.txt`, and runs `make test-cov`.

## Deployment

- `Dockerfile` builds a `python:3.12-slim` image that runs Uvicorn as an unprivileged user (UID 10001)
- `docker-compose.yaml` runs the API alongside PostgreSQL for local/dev use
- `/health` can be used as a container or load balancer health check, and `/metrics` as a Prometheus scrape target