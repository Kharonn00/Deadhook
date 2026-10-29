# 🪝 DeadHook

> **The Smart Webhook Buffer, Proxy, and Dead-Letter Queue (DLQ).**  
> *Never lose a customer order because your server took a nap.*

[![Python 3.12](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688.svg)](https://fastapi.tiangolo.com/)
[![Tests](https://img.shields.io/badge/tests-18%20passed-brightgreen.svg)]()
[![Live Demo](https://img.shields.io/badge/demo-live%20on%20render-brightgreen)](https://deadhook.onrender.com/)
[![License](https://img.shields.io/badge/license-MIT-purple.svg)]()

---

## 🌐 Live Demo

DeadHook is deployed and running live on Render:
- **Live Application & Dashboard**: [https://deadhook.onrender.com/](https://deadhook.onrender.com/)
- **Interactive API Documentation**: [https://deadhook.onrender.com/docs](https://deadhook.onrender.com/docs)
- **Health Check**: [https://deadhook.onrender.com/healthz](https://deadhook.onrender.com/healthz)

> [!NOTE]
> On the Render free tier, the server sleeps after 15 minutes of inactivity. Please allow 30 to 50 seconds for the initial wake-up on first visit.

---

## ⚡ The Problem: Webhook Amnesia

When a customer buys an item on your store, Stripe sends a webhook:  
`"Alex just paid $50. Deliver the hoodie!"`

Your server might reboot during a code deploy. Your database might lock for twenty seconds.

When this happens, your server drops the webhook. Stripe marks the delivery as failed. Alex pays for the item, but your store never creates the order.

---

## 🛡️ What DeadHook Does

DeadHook sits between webhook emitters and your application server:

1. **Instant Sign-off (`< 15ms`)**: DeadHook acknowledges webhooks instantly with `HTTP 202 Accepted`. It saves raw bytes to durable storage.
2. **Cryptographic Passthrough**: DeadHook preserves exact payload bytes. HMAC signatures from Stripe, Shopify, and GitHub remain completely valid.
3. **Immediate Forwarding**: DeadHook dispatches the webhook to your application server immediately.
4. **Auto-Retry with Jitter**: If your server fails, DeadHook retries with exponential backoff and randomized jitter. This prevents server overload.
5. **Dead-Letter Queue (DLQ)**: If retries exhaust or permanent errors occur (`400 Bad Request`), DeadHook moves the event to DLQ.
6. **1-Click & Batch Replay**: Fix your application bug. Then replay single webhooks or release all dead letters with one click.

---

## 🌟 Key Features

### 🚀 Production Hardening
- **Token Bucket Rate Limiting**: Protect downstream servers against traffic spikes. Configure limits per endpoint.
- **AES-256-GCM Payload Encryption**: Encrypt sensitive webhook data at rest. Uses unique 96-bit nonces with transparent decryption.
- **Atomic Worker Leases**: Eliminate duplicate delivery across clustered worker processes using atomic database leases.

### 🔌 Multi-Provider Support
- **Stripe**: Built-in support for timestamped HMAC signatures (`Stripe-Signature`).
- **Shopify**: Built-in verification for Base64 HMAC-SHA256 signatures (`X-Shopify-Hmac-SHA256`).
- **GitHub**: Built-in verification for Hex HMAC-SHA256 signatures (`X-Hub-Signature-256`).
- **Generic**: Works with any standard webhook emitter.

### 💼 Commercial SaaS Ready
- **Multi-Tenancy**: Isolated accounts with scrypt password hashing and HMAC-signed session cookies.
- **Developer API Keys**: Generate SHA-256 hashed API keys for programmatic access.
- **Stripe Billing Integration**: Native checkout flows, customer portal, and tier management ($0 Free vs $19/mo Pro).

### ⚡ High-Throughput Distributed Architecture
- **Pluggable Queue Broker**: Switch seamlessly between zero-dependency in-process tasks (`builtin`) and high-throughput Redis queues (`redis`).
- **Redis List & ZSET Retries**: Fast FIFO dispatch with `LPUSH`/`LPOP` and atomic Lua-promoted timestamped retry sorted sets (`ZSET`).
- **Automatic Broker Failover**: Automatically falls back to in-memory dispatch and durable database sweeper leases if Redis becomes unavailable.

### 🎯 Webhook Event Filtering
- **Pre-Dispatch Rule Engine**: Filter webhooks by event type using glob include/exclude patterns (e.g., `payment_intent.*`, `!customer.created`) before dispatching.
- **Header Fast-Paths**: Instant filtering via `X-GitHub-Event` and `X-Shopify-Topic` headers, plus JSON payload inspection for Stripe and generic webhooks.
- **Non-Mutating Evaluation**: Preserves 100% of raw bytes and cryptographic signatures, with operator manual replay bypass support.

### 📊 Observability & Prometheus Metrics
- **Prometheus Scrape Endpoint**: Dedicated `/metrics` endpoint with optional Bearer token authorization.
- **Real-Time SLO Tracking**: Ingestion latency histograms (<15ms SLO), delivery duration, rate-limit throttles, DLQ counts, and worker sweeps.

### 🎮 Flaky Store Simulation Harness
- **Downstream Mock Store**: Includes a test server with chaos modes (`healthy`, `rebooting`, `rate_limited`, `slow`, `bad_request`).
- **Multi-Provider Traffic Emitter**: Sends realistic Stripe charges, Shopify orders, and GitHub push events with real HMAC signatures.

---

## 📐 Architecture & State Flow

```mermaid
flowchart TD
    Emitter["Webhook Emitters (Stripe, Shopify, GitHub)"] -->|POST /wh/:endpoint| Ingest["DeadHook Ingest Gateway (<15ms)"]
    Ingest -->|Raw Bytes & Nonce| DB[(Encrypted Database Storage)]
    Ingest -->|Enqueue Event ID| Queue["Pluggable Broker (Builtin / Redis)"]
    Queue -->|Consume Event| Dispatcher["Dispatcher Engine"]
    Dispatcher --> FilterCheck{"Event Filter Rules"}
    FilterCheck -->|Filtered Drop| Filtered["FILTERED (0 attempts)"]
    FilterCheck -->|Allowed / Replay| RateCheck{"Token Bucket Rate Limit"}
    RateCheck -->|Allowed| Forward["Forward to App Server"]
    RateCheck -->|Rate Limited| Sweeper["Retry Worker with Leases"]
    Forward -->|2xx OK| Delivered["DELIVERED"]
    Forward -->|5xx / 429 / Timeout| RetrySchedule["Exponential Backoff + Jitter"]
    RetrySchedule --> Queue
    RetrySchedule --> Sweeper
    Sweeper --> Dispatcher
    Forward -->|4xx Client Error / Max Retries| DLQ["DEAD LETTER QUEUE (DLQ)"]
    DLQ --> Alert["Discord / Slack Webhook Alerts"]
    DLQ --> Replay["1-Click & Batch Replay Engine"]
    Replay --> Dispatcher
```

---

## 🚀 Quickstart

### 1. Prerequisites
- Python 3.12 or newer.

### 2. Setup & Installation
```bash
# Clone the repository
git clone https://github.com/Kharonn00/Deadhook.git
cd Deadhook

# Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\activate      # Windows
# source .venv/bin/activate   # Linux / macOS

# Install dependencies
pip install -r requirements.txt
```

### 3. Launch DeadHook Server
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

- **Developer Dashboard**: [http://localhost:8000/](http://localhost:8000/)
- **API Documentation**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **Health Check**: [http://localhost:8000/healthz](http://localhost:8000/healthz)

---

## 🧪 Simulation Harness

DeadHook includes a complete simulation suite to test failure recovery.

### 1. Start the Flaky Hoodie Store
In a separate terminal, launch the mock server:
```bash
python simulation/hoodie_store.py
```
Access the mock store chaos console at: [http://localhost:8001/](http://localhost:8001/)

### 2. Emit Simulated Webhook Traffic
Send signed webhooks to your DeadHook endpoint:

```bash
# Emit Stripe charge webhooks
python simulation/traffic_generator.py --provider stripe --url http://localhost:8000/wh/stripe-hoodies --count 5

# Emit Shopify order webhooks
python simulation/traffic_generator.py --provider shopify --url http://localhost:8000/wh/shopify-orders --count 3

# Emit GitHub push webhooks
python simulation/traffic_generator.py --provider github --url http://localhost:8000/wh/github-repos --count 3
```

---

## 🔌 API Summary

| Method | Route | Description |
|---|---|---|
| `POST` | `/wh/{token_or_slug}` | High-speed webhook ingress gateway (`< 15ms` ACK) |
| `GET` | `/api/stats` | Delivery rates, active retries, DLQ count, and latency |
| `POST` | `/api/endpoints` | Register a new destination endpoint with filters & rate limits |
| `GET` | `/api/endpoints` | List registered endpoints and ingress URLs |
| `PUT` | `/api/endpoints/{id}` | Update endpoint target, filters (`include`/`exclude`), and limits |
| `GET` | `/api/events` | List captured webhooks with status filters |
| `GET` | `/api/events/{id}` | Inspect exact payload, headers, and attempt timeline |
| `POST` | `/api/events/{id}/replay` | **1-Click Replay** single webhook event (bypasses filter rules) |
| `POST` | `/api/events/batch-replay` | **Bulk Replay** all dead-letter webhooks |
| `POST` | `/api/keys` | Create a hashed developer API key |
| `POST` | `/api/billing/checkout` | Create Stripe checkout session for Pro upgrade |
| `GET` | `/metrics` | Prometheus metrics scrape endpoint (optional Bearer token) |

---

## ⚙️ Configuration (`.env`)

Copy `.env.example` to `.env` to configure your environment:

```ini
APP_NAME=DeadHook
APP_PORT=8000
BASE_URL=http://localhost:8000
SECRET_KEY=change-this-to-a-secure-random-secret-key

# Database (SQLite WAL or PostgreSQL)
DATABASE_URL=sqlite+aiosqlite:///./deadhook.db

# Security & Encryption
ENCRYPT_PAYLOADS_AT_REST=true
PAYLOAD_ENCRYPTION_KEY=

# Queue Broker Architecture (builtin or redis)
QUEUE_BACKEND=builtin
REDIS_URL=redis://localhost:6379/0
REDIS_DISPATCH_QUEUE=deadhook:dispatch
REDIS_RETRY_ZSET=deadhook:retries:due
REDIS_MAX_CONNECTIONS=20

# Prometheus Observability
METRICS_SECRET_TOKEN=

# Concurrency & Leases
WORKER_LEASE_DURATION_SEC=150.0

# Retry Policy
DEFAULT_MAX_RETRIES=5
DEFAULT_BASE_RETRY_DELAY_SEC=5.0
DEFAULT_MAX_RETRY_DELAY_SEC=3600.0
DEFAULT_RETRY_JITTER_RATIO=0.25

# Alerts
ALERT_WEBHOOK_URL=
```

---

## 🧪 Testing

DeadHook maintains rigorous test coverage with both fast in-memory unit/integration tests and a live end-to-end chaos recovery harness.

### 1. Automated Test Suite (18 Passing Tests)

Run the automated async test suite with `pytest`:

```bash
pytest -v
```

```text
tests/test_advanced.py::test_dashboard_pages PASSED                      [  5%]
tests/test_advanced.py::test_hmac_signature_verification_passthrough PASSED [ 11%]
tests/test_advanced.py::test_non_retryable_400_moves_straight_to_dlq PASSED [ 16%]
tests/test_advanced.py::test_batch_replay_dlq PASSED                     [ 22%]
tests/test_advanced.py::test_filter_engine_pure_logic PASSED             [ 27%]
tests/test_advanced.py::test_filter_dispatcher_integration PASSED        [ 33%]
tests/test_core.py::test_health_check PASSED                             [ 38%]
tests/test_core.py::test_create_and_list_endpoint PASSED                 [ 44%]
tests/test_core.py::test_ingest_exact_raw_payload PASSED                 [ 50%]
tests/test_core.py::test_calculate_next_backoff PASSED                   [ 55%]
tests/test_core.py::test_dispatcher_successful_delivery PASSED           [ 61%]
tests/test_core.py::test_dispatcher_retries_and_dlq PASSED               [ 66%]
tests/test_core.py::test_replay_dead_letter_event PASSED                 [ 72%]
tests/test_queue.py::test_builtin_queue_broker PASSED                    [ 77%]
tests/test_queue.py::test_redis_queue_broker_lifecycle_and_operations PASSED [ 83%]
tests/test_queue.py::test_redis_queue_broker_fallback_on_failure PASSED  [ 88%]
tests/test_queue.py::test_ingest_gateway_enqueues_via_broker PASSED      [ 94%]
tests/test_queue.py::test_worker_queue_consumer_loop PASSED              [100%]
============================= 18 passed in 7.50s ==============================
```

#### Test Modules Breakdown
- **[`tests/test_core.py`](tests/test_core.py)**: Validates health checks, endpoint registration, raw-byte ingestion (`<15ms`), exponential backoff calculation with jitter, successful deliveries, max retry DLQ transitions, and 1-click dead-letter recovery.
- **[`tests/test_advanced.py`](tests/test_advanced.py)**: Validates SSR dashboard views, cryptographic HMAC signature passthrough, immediate DLQ routing for permanent downstream client errors (`400 Bad Request`), multi-event batch DLQ recovery, pure glob pattern filtering logic, and pre-dispatch filter integration.
- **[`tests/test_queue.py`](tests/test_queue.py)**: Validates pluggable queue broker operations: builtin background tasks, Redis list dispatch, timestamp-scored sorted sets (`ZSET`), Lua script retry promotions, automatic failover to in-memory dispatch on Redis disconnects, and background consumer task loops.

### 2. End-to-End Live Chaos & Recovery Suite (8 Live Scenarios)

The live simulation harness tests real-time network interactions between DeadHook (`:8000`) and the Mock Downstream Store (`:8001`):

```bash
# Terminal 1: Start DeadHook
uvicorn app.main:app --port 8000

# Terminal 2: Start Mock Hoodie Store
python simulation/hoodie_store.py

# Terminal 3: Run Live E2E Harness
python simulation/test_e2e_live.py
```

#### Scenarios Verified
1. **Cryptographic HMAC Signature Gate**: Rejects forged webhooks with `401 Unauthorized` and accepts valid signatures with `202 Accepted` in `<15ms`.
2. **Healthy End-to-End Delivery**: Verifies immediate 200 OK delivery downstream and raw byte preservation.
3. **Downstream 503 Crash & Retry Scheduling**: Downstream store simulates server reboots; DeadHook enters exponential backoff retry scheduling with randomized jitter.
4. **Downstream 400 Bad Request Routing**: Downstream store rejects bad payload; DeadHook bypasses wasteful retries and routes immediately to DLQ.
5. **1-Click DLQ Replay**: Fixes downstream issue and replays the dead letter to verify successful delivery.
6. **Batch DLQ Recovery**: Releases multiple dead-lettered events simultaneously.
7. **SSR Developer Console Inspection**: Validates HTML rendering of KPI metric cards, webhook activity tables, and byte-exact attempt inspector.
8. **Real-Time Webhook Event Filtering**: Configures endpoint glob rules (`include="payment_intent.*,charge.*"`, `exclude="*.refunded"`), verifies allowed delivery, confirms pre-dispatch dropping of filtered events with 0 delivery attempts, and verifies operator manual replay bypass.

---

## 📄 License

This project is open-source under the MIT License.
