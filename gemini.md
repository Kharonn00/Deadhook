# 🪝 DeadHook — Project Memory & Development Journey

> **Purpose of this document**: This file serves as the single source of truth (context memory) for LLM sessions and developers collaborating on **DeadHook**. Read this document to instantly understand the system architecture, design decisions, completed milestones, file locations, and pending roadmap items.

---

## 📖 1. Project Overview & The Core Problem

### The Pitch: "The Webhook Amnesia Problem"
Imagine you run an online store that sells custom hoodies and uses Stripe to handle payments. When someone buys a hoodie, Stripe sends an automated webhook saying:
> *"Alex just paid $50. Start making the hoodie!"*

**The Problem**: Servers reboot during code deployments, hit connection glitches, or crash for 20 seconds. If your server is offline when Stripe knocks, the webhook bounces and is lost. Alex's card was charged, but your database has no record of the order.

### What DeadHook Does: "The Smart Mailbox"
DeadHook is an asynchronous, resilient webhook buffer, proxy, and dead-letter queue (DLQ) sitting between third-party webhook emitters (Stripe, Shopify, GitHub, Twilio) and destination application servers:
1. **Instant Sign-off (`< 15ms`)**: Ingests incoming webhooks immediately, commits raw bytes to durable storage, and responds `HTTP 202 Accepted` to prevent provider timeouts.
2. **Cryptographic Passthrough**: Passes raw payload bytes untouched so HMAC signatures (`Stripe-Signature`, `X-Hub-Signature-256`) remain 100% cryptographically valid.
3. **Immediate Forwarding**: Asynchronously dispatches the webhook to the destination application server.
4. **Auto-Retry with Jitter**: If the destination responds with `5xx`, `429`, or connection timeouts, DeadHook retries using exponential backoff with full jitter to avoid the "Thundering Herd Problem".
5. **Dead-Letter Queue (DLQ) & Alerts**: If all retries are exhausted, or if the server permanently rejects the payload (e.g., `400 Bad Request`), the event moves to DLQ and alerts Discord/Slack.
6. **1-Click & Batch Replay**: Offers an embedded UI and REST API for single-event or bulk replay of dead letters once application bugs are resolved.

---

## 🏗️ 2. Architectural Principles & Critical Decisions

| Design Choice | Rationale |
|---|---|
| **Raw Byte Stream Preservation** | JSON parsing (`json.loads()`) reorders dictionary keys and alters whitespace. When re-serialized, this invalidates HMAC signatures. DeadHook stores `LargeBinary (BLOB)` and forwards `content=event.raw_payload`. |
| **SQLite WAL Mode (`WAL`)** | Configured with `PRAGMA journal_mode=WAL;`, `PRAGMA synchronous=NORMAL;`, and `PRAGMA busy_timeout=5000;`. Enables high-concurrency async read/write without table locking. Fully compatible with PostgreSQL. |
| **Exponential Backoff with Full Jitter** | Formula: $t = \min(t_{\text{max}}, t_{\text{base}} \times 2^{\text{attempt}}) \pm \text{jitter}$. Prevents crashing a recovered server when thousands of retries fire at once. |
| **Smart Status Code Classification** | `2xx` = Delivered; `5xx`, `429`, Timeouts = Retryable; `400`, `401`, `403`, `404` = Non-retryable (moves immediately to DLQ to avoid pointlessly hammering the downstream server). |
| **Embedded Developer Console** | No separate Node/React build pipeline needed. Jinja2 + Tailwind CSS runs directly on FastAPI, delivering live metrics, webhook inspection, and replay controls out of the box. |

---

## 🗺️ 3. Codebase Structure & Key Files

```
Deadhook/
├── app/
│   ├── __init__.py
│   ├── config.py              # Pydantic Settings (.env, timeouts, retry policy, alerts)
│   ├── database.py            # Async engine, SQLite WAL pragmas, session lifecycle
│   ├── models.py              # SQLAlchemy models: Endpoint, WebhookEvent, DeliveryAttempt
│   ├── schemas.py             # Pydantic v2 schemas for request validation & responses
│   ├── main.py                 # FastAPI application, CORS, lifespan startup/shutdown
│   ├── services/
│   │   ├── dispatcher.py      # Core delivery engine, HMAC forwarding, backoff calculation
│   │   ├── worker.py          # Async background loop sweeping due retries with atomic leases
│   │   ├── limiter.py         # Token bucket rate limiting engine per endpoint
│   │   ├── crypto.py          # At-rest AES-256-GCM payload encryption & transparent decryption
│   │   ├── alert.py           # Discord / Slack / custom webhook DLQ alert notifications
│   │   ├── auth.py            # Cryptographic password hashing (scrypt), HMAC sessions, API keys
│   │   └── billing.py         # Lightweight Stripe Checkout, Customer Portal & webhook handler
│   ├── routers/
│   │   ├── ingest.py          # /wh/{token_or_slug} high-speed ingest gateway (<15ms ACK)
│   │   ├── api.py             # REST API for endpoints, events, stats, and 1-click replay
│   │   ├── dashboard.py       # SSR views: Marketing landing page, live console, auth pages
│   │   ├── auth.py            # /auth/register, /auth/login, /auth/logout, /api/keys
│   │   └── billing.py         # /api/billing/checkout, /api/billing/portal, /api/billing/webhook
│   └── templates/
│       ├── base.html          # Dark-mode Tailwind layout, auth state, billing triggers
│       ├── landing.html       # Public marketing page ("The Server Takes a Nap" problem & pricing)
│       ├── login.html         # Dark-mode authentication view
│       ├── register.html      # Account creation view
│       ├── index.html         # Main dashboard with live KPI metric cards and webhook table
│       ├── event_detail.html  # Byte-exact payload preview, headers inspector, attempt timeline
│       └── endpoints.html     # Endpoint registration, copyable ingest URLs & API key manager
├── docs/
│   └── API_CONTRACT.md        # Formal OpenAPI 3.1 & Data Model specification
├── simulation/
│   ├── __init__.py
│   ├── hoodie_store.py        # Downstream mock store with dynamic chaos controls
│   └── traffic_generator.py   # Realistic Stripe webhook emitter with HMAC-SHA256
├── tests/
│   ├── conftest.py            # Isolated async test engine & ASGI test client fixture
│   ├── test_core.py           # Ingestion, backoff math, retries, DLQ transitions, replay
│   └── test_advanced.py       # Dashboard routes, HMAC signature passthrough, batch replay
├── .env.example               # Environment variables reference
├── pytest.ini                 # Pytest configuration
├── requirements.txt           # Python dependencies (FastAPI, SQLAlchemy, HTTPX, etc.)
├── README.md                  # Comprehensive user quickstart guide
└── gemini.md                  # This persistent project memory document
```

---

## 📊 4. Database Schema Summary

- **`users`**:
  - `id`: `usr_{uuid16}` (Primary Key)
  - `email`: String (Unique, Indexed)
  - `hashed_password`: String (scrypt hash)
  - `full_name`: String (Optional)
  - `plan`: String (`free` or `pro`)
  - `stripe_customer_id`: String (Nullable)
  - `stripe_subscription_id`: String (Nullable)
  - `subscription_status`: String (`active`, `canceled`)
- **`api_keys`**:
  - `id`: `key_{uuid16}` (Primary Key)
  - `user_id`: Foreign Key (`users.id`)
  - `name`: String
  - `key_hash`: String (SHA-256 hash, Unique, Indexed)
  - `key_prefix`: String (Preview, e.g. `dh_live_abcd...`)
  - `is_active`: Boolean
  - `last_used_at`: DateTime (Nullable)
- **`endpoints`**:
  - `id`: `ep_{uuid16}` (Primary Key)
  - `user_id`: Foreign Key (`users.id`, Nullable for backwards compatibility)
  - `name`: String (e.g., "Stripe Hoodie Payments")
  - `slug`: String (Unique, e.g., "stripe-hoodies")
  - `target_url`: String (Downstream server URL)
  - `secret_token`: String (Unique crypto token for `/wh/{secret_token}`)
  - `max_retries`: Integer (Default 5)
  - `timeout_sec`: Float (Default 10.0s)
  - `rate_limit_per_minute`: Integer (Default 60)
  - `rate_limit_burst`: Integer (Default 10)
  - `provider`: String (generic, stripe, shopify, github)
  - `provider_secret`: String (255) (Nullable, stores provider signing secret)
  - `is_active`: Boolean
- **`webhook_events`**:
  - `id`: `evt_{uuid16}` (Primary Key)
  - `endpoint_id`: Foreign Key (`endpoints.id`)
  - `http_method`: String (POST, PUT, etc.)
  - `headers`: JSON dict
  - `raw_payload`: LargeBinary (Exact raw bytes)
  - `status`: Enum (`pending`, `delivered`, `retrying`, `dead_letter`, `manually_resolved`)
  - `attempts_count`: Integer
  - `next_retry_at`: DateTime (Indexed with status for fast worker polling)
  - `last_error`: Text
  - `last_status_code`: Integer
  - `manual_replay_count`: Integer
- **`delivery_attempts`**:
  - `id`: `att_{uuid16}` (Primary Key)
  - `event_id`: Foreign Key (`webhook_events.id`)
  - `attempt_number`: Integer (1, 2, 3...)
  - `latency_ms`: Float
  - `response_status_code`: Integer
  - `response_headers`: JSON dict
  - `response_body`: Text (first 4KB snippet)
  - `is_success`: Boolean
  - `is_manual_replay`: Boolean

---

## ✅ 5. Milestones Completed

- [x] **Project initialization** with Python 3.12 virtual environment.
- [x] **Async database layer** with SQLite WAL mode and safe concurrency pragmas.
- [x] **Data models & schemas** for Endpoints, WebhookEvents, and DeliveryAttempts.
- [x] **High-speed Ingest Gateway** (`POST /wh/{token_or_slug}`) returning `202 Accepted` in `< 15ms`.
- [x] **Dispatcher Engine** preserving exact HMAC signature payloads, custom headers, and injecting `X-DeadHook-*` trace headers.
- [x] **Exponential Backoff with Full Jitter** algorithm to prevent thundering herd crashes.
- [x] **Background Retry Sweeper** task running via FastAPI lifespan.
- [x] **Dead-Letter Queue (DLQ)** with automated alerting for exhausted or permanently rejected webhooks.
- [x] **Replay Engine**: 1-Click single event replay (`POST /api/events/{id}/replay`) and DLQ bulk release (`POST /api/events/batch-replay`).
- [x] **Interactive Dashboard UI**: Jinja2 + Tailwind CSS console with live KPIs, payload inspector, and endpoint creator.
- [x] **Formal API Contract & Data Model Specification**: Written in [`docs/API_CONTRACT.md`](docs/API_CONTRACT.md).
- [x] **Comprehensive Test Suite**: 11 out of 11 async tests passing in pytest covering HMAC preservation, retries, and UI rendering.
- [x] **Flaky Hoodie Store Simulation Harness (Track 1)**: Downstream mock store (`simulation/hoodie_store.py`) with dynamic chaos states (`503`, `429`, `400`, `timeout`, `flaky`) and realistic Stripe webhook emitter with HMAC-SHA256 signatures (`simulation/traffic_generator.py`).
- [x] **Commercial SaaS Platform (Track 2)**:
  - Multi-tenancy with User accounts, scrypt cryptographic password hashing, and HMAC-signed session cookies.
  - Tenant-scoped endpoint, event inspection, and replay controls.
  - Developer API key system with SHA-256 storage, generation modal, single-reveal secret copy, and revocation.
  - Public marketing landing page explaining "The Server Takes a Nap Problem" with visual comparison and $0 vs $19/mo pricing.
  - Native Stripe billing integration using `httpx` (Checkout Sessions, Customer Portal, and webhook event handling).
- [x] **Production Hardening & Scalability (Track 3)**:
  - **Token Bucket Rate Limiting per Endpoint**: Configurable request-per-minute and burst allowance to protect downstream servers against webhook flash mobs.
  - **AES-256-GCM Payload Encryption at Rest**: Encrypts sensitive customer PII using a 96-bit unique nonce per event, with transparent on-the-fly decryption and legacy fallback.
  - **Atomic Worker Leases**: Row-level atomic lease acquisition (`WORKER_LEASE_DURATION_SEC`) eliminating race conditions and duplicate dispatches across clustered worker processes.
- [x] **Provider Presets & Integrations (Track 4)**:
  - **Multi-Provider Support**: Dedicated schemas and models for `generic`, `stripe`, `shopify`, and `github`.
  - **Cryptographic Verification**: Native verification helpers for `X-Shopify-Hmac-SHA256` (Base64) and `X-Hub-Signature-256` (Hex) with timing attack prevention.
  - **Developer UI Presets**: Provider dropdown selector, brand badges on endpoint cards, activity tables, and event inspection view.
  - **Multi-Provider Simulation CLI**: Extended `simulation/traffic_generator.py` supporting realistic Stripe charges, Shopify orders, and GitHub push events.
- [x] **Adversarial Security Audit & Production Hardening (Track 5)**:
  - **Authentication & Tenant Isolation**: Replaced optional auth with strict `get_current_user` across all `/api/*` management routes. Enforced unconditional scoping on all database queries.
  - **Provider Signature Verification at Ingest**: Cryptographic HMAC verification for Stripe, Shopify, and GitHub with 300s timestamp tolerance. Forged webhooks rejected with `HTTP 401`.
  - **SSRF Protection & Redirect Validation**: Implemented `validate_target_url` blocking loopback, RFC 1918, and cloud metadata (`169.254.0.0/16`). Replaced automatic redirects with per-hop IP validation.
  - **Fail-Closed Security Primitives**: Prevented cleartext persistence on encryption error and prevented forwarding ciphertext downstream on decryption tampering (`PayloadIntegrityError`). Fail-closed billing webhooks in production.
  - **CORS & DoS Hardening**: Explicit CORS origin allowlist. Enforced 1 MB streaming ingress body cap (`HTTP 413`) and truncated response streaming reads to 4096 bytes.
  - **Atomic Replay & Lease Expansion**: Row-level atomic claims on single and batch replay endpoints. Extended worker lease duration to 150 seconds.
  - **Automated SQLite Schema Migration**: Startup inspection auto-backfills missing columns on existing databases without data loss.
  - **11/11 Async Test Suite Passing**: Verified test coverage across multi-tenant isolation, cryptographic verification, and DLQ workflows.
- [x] **End-to-End Live Integration & Chaos Recovery Suite**:
  - Live harness in `simulation/test_e2e_live.py` verifying full pipeline across both servers (DeadHook on port 8000 and Hoodie Store on port 8001).
  - Validates Cryptographic HMAC signature gate (401 on forged signature, 202 in <15ms on valid).
  - Validates immediate 200 OK downstream delivery and byte-exact passthrough.
  - Validates 503 downstream crash backoff scheduling with jitter.
  - Validates 400 Bad Request DLQ routing.
  - Validates 1-click single replay and multi-event batch DLQ recovery.
  - Validates Server-Side Rendered (SSR) Dashboard, Endpoint Manager, and Event Inspector views.

---

## 🎯 6. Roadmap & Next Steps

When continuing this project in future sessions, pick from these priority tracks:

### Track 1: Flaky Hoodie Store Simulation Harness [COMPLETED]
- Downstream mock server and Stripe traffic generator created and verified.

### Track 2: Commercial SaaS Features ($19/mo Product) [COMPLETED]
- Complete multi-tenancy, authentication, API keys, marketing landing page, and Stripe billing.

### Track 3: Production Hardening & Scalability [COMPLETED]
- Token bucket rate limiting, AES-256-GCM payload encryption, and atomic worker leases implemented and verified.

### Track 4: Provider Presets & Integrations (Shopify & GitHub) [COMPLETED]
- Provider presets, cryptographic signature verification, UI brand badges, and multi-provider simulation emitter implemented and verified.

### Track 5: Adversarial Security & Ingress Hardening [COMPLETED]
- Multi-tenant API authentication, fail-closed crypto, SSRF guard, ingest signature verification, and atomic replay claims.

### Track 6: Distributed Queue & Cloud Observability (Future Roadmap)
- **Redis / Celery / Arq Queue Backend**: Optional pluggable Redis broker for ultra-high-throughput deployments (> 10,000 req/sec).
- **OpenTelemetry & Prometheus Metrics**: `/metrics` exporter endpoint for Grafana monitoring dashboards.
- **Webhook Payload Transformation / Filter Rules**: User-defined regex or JSONPath filtering to drop noisy events before hitting destination servers.

---

## ⚡ 7. Quick Commands

```bash
# Activate environment (Windows)
.\.venv\Scripts\activate

# Run server
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# Run mock hoodie store (simulation)
python simulation/hoodie_store.py

# Send simulated webhooks (Stripe, Shopify, GitHub)
python simulation/traffic_generator.py --provider stripe --url http://localhost:8000/wh/stripe-hoodies --count 5
python simulation/traffic_generator.py --provider shopify --url http://localhost:8000/wh/shopify-orders --count 3
python simulation/traffic_generator.py --provider github --url http://localhost:8000/wh/github-repos --count 3

# Run test suite
pytest -v

# Run live end-to-end integration & chaos recovery suite
python simulation/test_e2e_live.py

# Access Dashboard
# UI: http://localhost:8000/
# Simulation UI: http://localhost:8001/
# Swagger: http://localhost:8000/docs
```
