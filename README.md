# 🪝 DeadHook

> **The Resilient Webhook Buffer, Proxy, Fan-Out Gateway, and Dead-Letter Queue (DLQ).**  
> *Never lose a customer payment or mission-critical event because your downstream service took a nap.*

[![Python 3.12](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688.svg)](https://fastapi.tiangolo.com/)
[![Tests](https://img.shields.io/badge/tests-58%20passed-brightgreen.svg)]()
[![Live Demo](https://img.shields.io/badge/demo-live%20on%20render-brightgreen)](https://deadhook.onrender.com/)
[![License](https://img.shields.io/badge/license-MIT-purple.svg)]()

---

## 🌐 Live Demo & Cloud Service

DeadHook is deployed and available live on Render:
- **Live Application & Dashboard**: [https://deadhook.onrender.com/](https://deadhook.onrender.com/)
- **Interactive API Documentation**: [https://deadhook.onrender.com/docs](https://deadhook.onrender.com/docs)
- **Health Latency Probe**: [https://deadhook.onrender.com/healthz](https://deadhook.onrender.com/healthz)

> [!NOTE]
> On the free tier, the server sleeps after 15 minutes of inactivity. Please allow 30 to 50 seconds for the initial wake-up on your first visit.

---

## ⚡ The Problem: Webhook Amnesia

When a customer completes a checkout, Stripe sends an HTTP webhook:  
`"Alex paid $50. Provision license now!"`

If your backend is restarting during a deployment or your database is locked:
1. Your server drops or times out the incoming HTTP request.
2. The third-party provider flags the delivery as failed.
3. The customer paid, but the license was never provisioned.
4. Customer support tickets pile up.

---

## 🛡️ What DeadHook Does

DeadHook acts as an ultra-fast, resilient intermediary between webhook emitters and your application infrastructure:

1. **Lightning Ingress (`< 15ms`)**: DeadHook signs off immediately with `HTTP 202 Accepted` and durably commits raw payload bytes.
2. **Cryptographic Raw Byte Passthrough**: Preserves exact byte streams (`LargeBinary`) so cryptographic HMAC signatures (`Stripe-Signature`, `X-Hub-Signature-256`, `X-Shopify-Hmac-SHA256`) remain 100% valid.
3. **Multi-Destination Fan-Out**: Atomically duplicates events to secondary targets (e.g., analytics pipelines, staging environments, data warehouses) with isolated retry loops.
4. **Declarative Payload Mutations**: Modifies outbound payloads on the fly (rename, remove, set, mask, extract root) while keeping raw bytes immutable in storage.
5. **Auto-Retry with Full Jitter**: Retries transient downstream failures (`5xx`, `429`, timeouts) using exponential backoff with randomized jitter to avoid thundering herds.
6. **Dead-Letter Queue (DLQ)**: Flags permanent downstream validation errors (`400`, `401`, `403`, `404`) and exhausted retries to the DLQ with Discord/Slack alert integration.
7. **1-Click & Bulk Replay**: Fix your downstream bug, then replay single events or bulk-release thousands of dead letters via web UI or REST API.
8. **Developer CLI & Tunneling**: Forward production webhooks directly to `localhost:3000` during local development using the built-in `deadhook` CLI.

---

## 🌟 Key Features

### 🔀 Multi-Destination Fan-Out
- **Atomic Secondary Routing**: Concurrently dispatches incoming webhooks to multiple targets without duplicating raw byte storage.
- **Isolated Retry Schedules**: Failures on secondary analytics pipelines never block or affect primary application deliveries.
- **Per-Destination Rate Limiting & Auth**: Independent token buckets and custom outbound authentication headers per destination.

### 🔄 Payload Transformations & Field Mapping
- **Declarative Mutation Engine**: Apply pre-dispatch rules (`extract_root`, `rename`, `remove`, `set`, `mask`).
- **Deep Path Resolution**: Supports nested dot-syntax (`user.profile.email`) and bracket array indexing (`items[0].sku`).
- **Durable Storage Immutability**: Transforms apply only at outbound dispatch; raw incoming bytes remain untampered in DB.
- **Live Rule Runner & Test API**: Test rules against sample JSON payloads with real-time preview and latency metrics.

### 💻 Developer CLI & Webhook Tunneling
- **Standalone Package**: Distributed via standard PEP 517/621 console script (`deadhook`).
- **Local Forwarding Tunnel**: Stream live production webhooks directly to local servers (`deadhook listen -e <slug> -f http://localhost:3000/webhook`).
- **Passive Event Tail**: Stream and inspect webhook headers and bodies live from your terminal (`deadhook tail -e <slug>`).
- **Server Runner & Latency Probe**: Run instances (`deadhook server`) or test latency (`deadhook ping`).

### 📡 Real-Time Live Console Stream
- **WebSocket Event Gateway**: Broadcasts arrivals, attempts, and state transitions to active browser tabs in real time.
- **Zero-Refresh DOM Updates**: Highlights newly ingested webhooks, dynamically updates KPI metrics, and maintains a bounded 50-row view.
- **Resilient Fallback**: Automatically falls back to background polling during network interruptions.

### 🧹 Automated Data Retention & Cold Archiving
- **Configurable Retention Policies**: Separate retention windows for delivered events (e.g. 7 days) and dead letters (e.g. 30 days).
- **Cold Storage JSONL Export**: Automatically exports decrypted payloads and attempt histories before database deletion.
- **Non-Blocking WAL Sweeps**: Bounded batch deletions that yield SQLite locks between batches and trigger passive WAL checkpoints.

### 🔑 Outbound Authentication & Custom Headers
- **Zero-Trust Encryption**: Configured headers (`Authorization: Bearer ...`, `X-Api-Key`) are encrypted at rest using AES-256-GCM.
- **Framing Protection**: Prohibits overriding hop-by-hop framing headers (`Host`, `Content-Length`, `Connection`).
- **Cross-Origin Redirect Security**: Strips sensitive outbound credentials if the target server redirects across domains.

### 🎯 Webhook Event Filtering
- **Glob Pattern Matching**: Include or exclude event types (e.g., `payment_intent.*`, `!customer.created`) before dispatch.
- **Header Fast-Paths**: Fast-path inspection via `X-GitHub-Event` and `X-Shopify-Topic` headers without JSON parsing overhead.
- **Manual Replay Bypass**: Operators can manually force delivery of filtered events.

### ⚡ Distributed Queue Broker
- **Pluggable Architecture**: Zero-dependency in-process queues (`builtin`) or distributed Redis queues (`redis`).
- **Atomic Lua Retry Promotion**: Uses Redis sorted sets (`ZSET`) and Lua scripts to promote due retries atomically.
- **Automatic Broker Failover**: Falls back to in-memory dispatch and database leases if Redis disconnects.

### 🔒 Enterprise Security & Multi-Tenancy
- **User Authentication**: Secure scrypt password hashing and HMAC-signed session cookies.
- **Developer API Keys**: SHA-256 hashed API keys for programmatic integration.
- **SSRF Protection**: Blocks loopback (`127.0.0.1`), link-local (`169.254.169.254`), and private RFC 1918 networks.
- **Stripe Billing Integration**: Native checkout flows and customer portal ($0 Free vs $19/mo Pro).

---

## 📐 Architecture & State Flow

```mermaid
flowchart TD
    Emitter["Webhook Emitters (Stripe, Shopify, GitHub)"] -->|POST /wh/:slug| Ingest["Ingest Gateway (<15ms)"]
    Ingest -->|Raw Bytes & Nonce| DB[(Encrypted Database Storage)]
    Ingest -->|Enqueue Event IDs| Queue["Pluggable Broker (Builtin / Redis)"]
    
    subgraph FanOut ["Multi-Destination Fan-Out Engine"]
        Ingest -.->|Atomic Child Events| Child1["Primary Target"]
        Ingest -.->|Atomic Child Events| Child2["Secondary Analytics Target"]
    end
    
    Queue -->|Consume Event| Dispatcher["Dispatcher Engine"]
    Dispatcher --> FilterCheck{"Event Filter Rules"}
    FilterCheck -->|Match Exclude| Filtered["FILTERED (0 Attempts)"]
    FilterCheck -->|Allowed| TransformCheck{"Transform Rules?"}
    
    TransformCheck -->|Yes| Mutate["Apply JSON Mutations (app/services/transform.py)"]
    TransformCheck -->|No| RateCheck{"Token Bucket Rate Limit"}
    Mutate --> RateCheck
    
    RateCheck -->|Tunnel Forwarder| Tunnel["Developer CLI (deadhook listen)"]
    RateCheck -->|Direct HTTP| AppServer["Downstream Target Server"]
    
    AppServer -->|2xx OK| Delivered["DELIVERED"]
    AppServer -->|5xx / 429 / Timeout| RetrySchedule["Exponential Backoff + Full Jitter"]
    RetrySchedule --> Sweeper["Retry Worker with Atomic Leases"]
    Sweeper --> Dispatcher
    
    AppServer -->|4xx Client Error / Exhausted| DLQ["DEAD LETTER QUEUE (DLQ)"]
    DLQ --> Alert["Discord / Slack Webhook Alerts"]
    DLQ --> Replay["1-Click & Batch Replay Engine"]
    Replay --> Dispatcher
```

---

## 🚀 Quickstart

### 1. Prerequisites
- Python 3.12 or newer.

### 2. Installation
```bash
# Clone the repository
git clone https://github.com/Kharonn00/Deadhook.git
cd Deadhook

# Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\activate      # Windows
# source .venv/bin/activate   # Linux / macOS

# Install package in editable mode with CLI entry point
pip install -e .
```

### 3. Launch DeadHook
```bash
# Launch via standalone CLI
deadhook server --port 8000 --reload

# Or launch via Uvicorn directly
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

- **Developer Dashboard**: [http://localhost:8000/](http://localhost:8000/)
- **API Documentation**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **Health Check**: [http://localhost:8000/healthz](http://localhost:8000/healthz)

---

## 💻 DeadHook Developer CLI

DeadHook includes a built-in command line interface for local forwarding, monitoring, and server lifecycle:

```bash
# Verify CLI installation
deadhook --version

# Ping DeadHook server latency
deadhook ping --server http://localhost:8000

# Stream production webhooks directly to local development port
deadhook listen -e stripe-hoodies -f http://localhost:3000/webhook -k <your_api_key>

# Passively tail and inspect incoming webhooks in real time
deadhook tail -e stripe-hoodies -k <your_api_key>

# Launch the server in production mode
deadhook server --host 0.0.0.0 --port 8000 --workers 4
```

---

## 🔌 API Reference

| Method | Route | Description |
|---|---|---|
| `POST` | `/wh/{token_or_slug}` | High-speed webhook ingress gateway (`< 15ms` ACK) |
| `GET` | `/api/stats` | Delivery rates, active retries, DLQ count, and latency |
| `POST` | `/api/endpoints` | Register a new destination endpoint with filters, limits, and transforms |
| `GET` | `/api/endpoints` | List registered endpoints and ingress URLs |
| `PUT` | `/api/endpoints/{id}` | Update endpoint target, filters, headers, retention, and transform rules |
| `DELETE` | `/api/endpoints/{id}` | Delete endpoint and buffered event logs |
| `GET` | `/api/endpoints/{id}/destinations` | List secondary fan-out destinations |
| `POST` | `/api/endpoints/{id}/destinations` | Add secondary fan-out destination with SSRF validation |
| `PUT` | `/api/endpoints/{id}/destinations/{dst_id}` | Update secondary fan-out target URL, headers, or transforms |
| `DELETE` | `/api/endpoints/{id}/destinations/{dst_id}` | Remove secondary fan-out destination |
| `POST` | `/api/transform/test` | Dry-run testing of JSON transformation rules on sample payloads |
| `POST` | `/api/retention/sweep` | Trigger data retention sweep and JSONL cold-storage archiving |
| `GET` | `/api/events` | List captured webhooks with status and destination filters |
| `GET` | `/api/events/{id}` | Inspect raw payload, transformed payload, headers, and attempt timeline |
| `POST` | `/api/events/{id}/replay` | **1-Click Replay** single webhook event |
| `POST` | `/api/events/batch-replay` | **Bulk Replay** all dead-letter webhooks |
| `POST` | `/api/keys` | Generate a hashed developer API key |
| `POST` | `/api/billing/checkout` | Create Stripe checkout session for Pro upgrade |
| `GET` | `/metrics` | Prometheus metrics scrape endpoint (optional Bearer token) |
| `WS` | `/api/ws/tunnel/{endpoint}` | Developer CLI WebSocket forwarding tunnel |
| `WS` | `/api/ws/events` | Web console real-time live event streaming feed |

---

## 🧪 Simulation Harness

DeadHook includes a complete simulation suite to test failure recovery and chaos states.

### 1. Start Mock Store
```bash
python simulation/hoodie_store.py
# Chaos console at: http://localhost:8001/
```

### 2. Emit Realistic Webhook Traffic
```bash
# Emit Stripe charge webhooks
python simulation/traffic_generator.py --provider stripe --url http://localhost:8000/wh/stripe-hoodies --count 5

# Emit Shopify order webhooks
python simulation/traffic_generator.py --provider shopify --url http://localhost:8000/wh/shopify-orders --count 3

# Emit GitHub push webhooks
python simulation/traffic_generator.py --provider github --url http://localhost:8000/wh/github-repos --count 3
```

---

## 🧪 Testing Suite (58 Automated Tests)

DeadHook maintains comprehensive automated test coverage across 10 specialized test modules:

```bash
pytest -v
```

```text
tests/test_advanced.py          # Dashboard SSR, HMAC passthrough, 400 DLQ, batch replay, glob filtering (6 tests)
tests/test_archival.py          # Data retention sweep, in-flight safety, dry-run, JSONL export (3 tests)
tests/test_broadcaster.py       # Live WebSocket broadcaster, tenant isolation, dynamic DOM sync (4 tests)
tests/test_cli.py              # CLI packaging, version flags, server runner, ping, listen/tail (10 tests)
tests/test_core.py             # Ingestion <15ms, backoff jitter, retries, DLQ, 1-click replay (7 tests)
tests/test_custom_headers.py    # Custom headers, AES-256-GCM encryption, redirect security (4 tests)
tests/test_fanout.py            # Multi-destination fan-out, atomic child events, SSRF checks (6 tests)
tests/test_queue.py             # Builtin broker, Redis list/zset, failover, worker consumer (5 tests)
tests/test_transform.py         # Declarative mutations, path resolution, test runner, dispatcher (6 tests)
tests/test_tunnel.py            # WebSocket tunnel manager, local routing, auth rejection (7 tests)
============================== 58 passed in 12.4s ==============================
```

---

## 📄 License

This project is open-source under the MIT License.
