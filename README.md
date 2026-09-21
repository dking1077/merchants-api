# Overview

A FastAPI backend that models the core surface of a payment processor: payment intents, refunds, a double-entry ledger, and webhook event delivery, scoped per merchant behind API key authentication. Built to practice the patterns real payment infrastructure relies on — idempotency, explicit state machines, at-least-once webhook delivery, and auditable accounting — rather than a simple "charge a card" CRUD demo.

## What it does

Merchants authenticate with an API key and create **payment intents**, which move through an explicit lifecycle (`requires_payment_method` → `requires_capture` → `succeeded`, or `canceled`) rather than a single boolean "paid" flag. Refunds follow the same pattern against an existing payment intent. Every state change is mirrored into a **double-entry ledger** so account balances stay auditable, and into **webhook dispatches** so external systems can be notified asynchronously, with delivery attempts, retry timing, and status tracked per dispatch. An admin-scoped API key tier gates risk review and flagging operations separately from normal merchant operations.

- Payment intent lifecycle: create, confirm, capture, cancel, flag/review
- Refund lifecycle: create, confirm, decline, cancel, flag/review
- Idempotency-key support on payment and refund creation
- Double-entry ledger with per-account balance and entry history
- Webhook endpoints with dispatch → delivery separation and retry metadata (`attempt_number`, `next_retry_at`)
- Merchant-scoped vs admin-scoped API key authorization
- Risk summary aggregation across merchants (admin-only)
- Request-tracking HTTP middleware and a health/metrics route

## Why these design choices

- **Idempotency keys on payment/refund creation** — retried requests (network blips, client retries) must not create duplicate charges or refunds. Accepting an idempotency key and keying creation off it is the same approach real payment APIs use to make "at-least-once" client behavior safe.
- **Explicit state machines instead of a status boolean** — a payment intent moving through `requires_payment_method → requires_capture → succeeded` (or `canceled`) makes invalid transitions easy to reject and makes the audit trail of *how* a payment resolved explicit, not just *that* it did.
- **Dispatch/delivery separation for webhooks** — a dispatch represents "this event needs to go out"; a delivery represents one attempt to send it. Splitting these lets failed deliveries retry independently (`attempt_number`, `next_retry_at`) without losing the original dispatch record, which is how at-least-once webhook delivery is handled in production systems.
- **Double-entry ledger over a single balance field** — recording postings per entry rather than mutating a balance directly means every balance is derivable from its entry history, which is the standard way to keep financial state auditable and to catch drift or bugs.
- **Admin vs merchant API key scopes** — operations like flagging a payment, reviewing risk, or viewing a cross-merchant risk summary are deliberately gated behind a separate admin key tier, so a compromised merchant key can't escalate into review/approval actions.

## Tech stack

**Backend:** Python, FastAPI, SQLAlchemy, Alembic
**Infra:** PostgreSQL, Docker / docker-compose
**Auth:** API key authentication (hashed at rest), merchant- and admin-scoped
**Testing:** pytest

## Architecture

```text
app/
├── routes/
│   ├── payments.py     # Payment intent lifecycle endpoints
│   ├── refunds.py       # Refund lifecycle endpoints
│   ├── ledger.py         # Ledger accounts, entries, balances
│   ├── webhooks.py       # Webhook endpoints, dispatches, deliveries
│   ├── risk.py            # Admin risk summary
│   ├── api_keys.py        # API key creation
│   └── timestamps.py      # created_at / updated_at lookups
├── models.py           # SQLAlchemy ORM models
├── database.py          # Engine, SessionLocal, Base, get_db dependency
└── main.py               # FastAPI app factory, middleware, health/metrics route

alembic/                # Database migration scripts
tests/                  # Pytest test suite (contracts, basic, schemas)
Dockerfile              # Container image definition
docker-compose.yml      # Local development services (API + Postgres)
```

### Request flow

1. A merchant authenticates requests using an API key, sent per-request rather than via session.
2. `main.py` registers an HTTP middleware that tracks each request from start to finish for metrics/observability.
3. Merchant-scoped routes verify the API key's merchant ID matches the resource being accessed before performing any action.
4. Admin-only routes (flag, review, risk summary) require an admin-scoped API key.
5. State-changing operations on payment intents and refunds validate the current state before transitioning (e.g. only a `requires_capture` intent can be captured).
6. Relevant state changes create ledger entries and enqueue webhook dispatches; dispatches are processed and tracked as individual delivery attempts with retry metadata.

### Payments

| Endpoint | Description |
|---|---|
| `POST /payments` | Create a payment intent (idempotency key required) |
| `GET /payments` | List payment intents (filterable by status, currency, date range) |
| `GET /payments/{id}` | Get a payment intent |
| `POST /payments/{id}/confirm` | Confirm a payment intent |
| `POST /payments/{id}/capture` | Capture a payment intent |
| `POST /payments/{id}/cancel` | Cancel a payment intent |
| `POST /payments/{id}/flag` | Flag a payment intent for review (admin) |
| `POST /payments/{id}/review` | Review a flagged payment intent (admin) |
| `GET /payments/flagged` | List flagged payment intents (admin) |
| `GET /payments/{id}/transactions` | List transactions for a payment intent |
| `GET /transactions` | List all transactions |

### Refunds

| Endpoint | Description |
|---|---|
| `POST /refunds` | Create a refund against a payment intent (idempotency key required) |
| `GET /refunds` | List refunds (filterable by payment intent, status) |
| `GET /refunds/{id}` | Get a refund |
| `POST /refunds/{id}/confirm` | Confirm a refund |
| `POST /refunds/{id}/decline` | Decline a refund |
| `POST /refunds/{id}/cancel` | Cancel a refund |
| `POST /refunds/{id}/flag` | Flag a refund for review |
| `POST /refunds/{id}/review` | Review a flagged refund (admin) |
| `GET /refunds/flagged` | List flagged refunds (admin) |

### Ledger

| Endpoint | Description |
|---|---|
| `POST /ledger/accounts` | Create a ledger account |
| `GET /ledger/accounts` | List ledger accounts for a merchant |
| `POST /ledger/entries` | Create a ledger entry (with postings) |
| `GET /ledger/accounts/{id}/balance` | Get account balance |
| `GET /ledger/accounts/{id}/entries` | List entries for an account |
| `GET /ledger/merchants/{id}/balance-sheet` | Get a merchant's balance sheet |

### Webhooks

| Endpoint | Description |
|---|---|
| `POST /webhooks/endpoints` | Register a webhook endpoint |
| `GET /webhooks/endpoints` | List webhook endpoints |
| `PATCH /webhooks/endpoints/{id}` | Update a webhook endpoint |
| `DELETE /webhooks/endpoints/{id}` | Delete a webhook endpoint |
| `GET /webhooks/endpoints/{id}/deliveries` | List deliveries for an endpoint |
| `GET /webhooks/dispatches` | List webhook dispatches (filterable by status) |
| `GET /webhooks/dispatches/{id}` | Get a dispatch and its deliveries |
| `GET /webhooks/deliveries` | List all webhook deliveries |
| `POST /webhooks/dispatches/process` | Process pending dispatches |

### Risk & API keys

| Endpoint | Description |
|---|---|
| `GET /risk/summary` | Risk summary across merchants (admin) |
| `POST /api-keys` | Create a new API key for a merchant |

### Timestamps

| Endpoint | Description |
|---|---|
| `GET /payments/{id}/created-at` | Get creation timestamp |
| `GET /payments/{id}/updated-at` | Get last-updated timestamp |

## Running locally

```bash
git clone https://github.com/dking1077/merchants-api.git
cd merchants-api
docker-compose up --build
```

`docker-compose.yml` starts the API and a PostgreSQL instance (`merchants` database), with data persisted in a named volume. Migrations run via Alembic:

```bash
alembic upgrade head
```

The API is served at `http://localhost:8000`.

## Testing

```bash
python3 -m pytest app/tests/ -v
```

Tests cover core business logic, safety guardrails, and system behavior:

- Payments & Risk: Idempotency replays, rate limits (429), high-value auto-flagging, partial captures, and thread safety.
- Refunds: Captured-funds verification and refund ceiling caps (409).
- Ledger: Duplicate prevention, balance derivations, and full payment-to-refund net-zero balance invariants.
- Webhooks: HMAC signature verification, delivery tracking, and retry backoff timing.
- Observability: /health and /metrics endpoints, request tracing, and admin risk summaries.

## Deployment

- `Dockerfile` builds the container image
- `docker-compose.yml` runs the API alongside PostgreSQL for local/dev use
