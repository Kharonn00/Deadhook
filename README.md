# 🪝 DeadHook

> **The Resilient Webhook Buffer, Proxy, Fan-Out Gateway, and Dead-Letter Queue (DLQ).**  
> *Never lose a customer payment or mission-critical event because your downstream service took a nap.*

[![Python 3.12](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688.svg)](https://fastapi.tiangolo.com/)
[![Tests](https://img.shields.io/badge/tests-686%20passed-brightgreen.svg)]()
[![Live Service](https://img.shields.io/badge/service-live%20on%20railway-brightgreen)](https://deadhook.dev/)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0%20%2F%20Commercial-purple.svg)](LICENSE)

---

## 🌐 Live Cloud Service (Railway)

DeadHook is deployed and operational on Railway:
- **Live Application & Dashboard**: [https://deadhook.dev/](https://deadhook.dev/)
- **Interactive Developer Guide**: [https://deadhook.dev/guide](https://deadhook.dev/guide)
- **Developer Tools**: [https://deadhook.dev/tools](https://deadhook.dev/tools) (HMAC verifier, backoff calculator, payload transform playground)
- **Provider Integrations**: [https://deadhook.dev/integrations](https://deadhook.dev/integrations) (`stripe`, `shopify`, `github`, `twilio`)
- **Legal Disclosures**: [https://deadhook.dev/terms](https://deadhook.dev/terms) and [https://deadhook.dev/privacy](https://deadhook.dev/privacy)
- **API Documentation**: `/docs` (served only when the deployment runs with `DEBUG=True`; hardened production builds disable it)
- **Liveness Probe**: [https://deadhook.dev/healthz](https://deadhook.dev/healthz)
- **Readiness Probe**: [https://deadhook.dev/readyz](https://deadhook.dev/readyz) (verifies database connectivity with a 3-second timeout)

---

## ⚡ The Problem: Webhook Amnesia

When a customer completes a checkout, Stripe sends an HTTP webhook:  
`"Alex paid $50. Provision license now!"`

If your backend restarts during deployment, or if your database is locked:
1. Your server times out or drops the incoming HTTP request.
2. The third-party provider flags delivery as failed.
3. The customer paid, but the license was never provisioned.
4. Customer support tickets pile up.

---

## 🛡️ What DeadHook Does

DeadHook operates as an ultra-fast, resilient intermediary between webhook emitters and your downstream systems:

1. **Durable Ingress**: Acknowledges arrivals with `HTTP 202 Accepted` after a durable write and a queue enqueue. No fixed latency bound is claimed.
2. **Cryptographic Byte Passthrough**: Preserves raw byte streams (`LargeBinary`) so upstream HMAC signatures (`Stripe`, `Shopify`, `GitHub`, `Twilio`) remain valid.
3. **Inbound Deduplication**: Deduplicates webhooks using provider headers or SHA-256 payload hashes (`X-DeadHook-Duplicate: true`). Duplicate arrivals are logged as payload-free stub rows (the original keeps its payload), so a duplicate storm cannot amplify storage; stub rows cannot be replayed.
4. **Multi-Destination Fan-Out**: Dispatches events to multiple endpoints concurrently with independent retry loops.
5. **Declarative Payload Mutations**: Modifies outbound payloads on the fly (rename, remove, set, mask, extract root) while keeping stored raw bytes immutable.
6. **Downstream Circuit Breaker**: Halts dispatches to broken backends (`CLOSED` -> `OPEN` -> `HALF_OPEN`) to stop cascading downstream failure.
7. **Auto-Retry with Full Jitter**: Retries transient downstream failures (`5xx`, `429`, timeouts) using exponential backoff with randomized jitter.
8. **Dead-Letter Queue (DLQ)**: Routes non-transient failures (`4xx`) and exhausted retries to the DLQ and posts operator alerts to `ALERT_WEBHOOK_URL`.
9. **Enterprise Egress Security**: Supports mutual TLS (mTLS), static egress proxy routing, AES-256-GCM encryption at rest, and DNS pinning against SSRF attacks.
10. **Developer CLI & Tunneling**: Streams webhooks directly to local development environments (`localhost:3000`) via the `deadhook` CLI.

---

## 🌟 Key Features

### 🔀 Multi-Destination Fan-Out & Routing
- **Atomic Secondary Routing**: Concurrently dispatches incoming events to multiple targets without duplicating payload storage.
- **Isolated Retry Schedules**: Failures on secondary analytics pipelines do not block primary application delivery.
- **Per-Destination Auth & Headers**: Independent custom outbound headers and mTLS client certificates per destination. Outbound rate limits and token buckets apply per egress domain.

### 🔄 Declarative Payload Transformations
- **Mutation Engine**: Pre-dispatch rules (`extract_root`, `rename`, `remove`, `delete`, `set`, `insert`, `mask`), capped at 32 rules per endpoint.
- **Path Resolution**: Supports nested dot-syntax (`user.profile.email`) and bracket array indexing (`items[0].sku`).
- **Storage Immutability**: Transforms apply only at outbound dispatch; raw incoming bytes remain unmodified in the database.
- **Live Preview API**: Validate rules against sample JSON payloads with real-time preview and latency metrics.

### △ Payload Schema Drift
- **Root-Event Analysis**: The worker reads a bounded batch of root events, so fan-out child copies do not inflate the counts.
- **Structure Only**: Stores field paths and JSON/form type names. It never stores field values.
- **Change Types**: `field_added`, `field_removed`, `field_readded`, and `type_changed`.
- **Tenant View**: The endpoints page shows a seven-day change badge and a schema modal with fields and recent changes.
- **Limits**: JSON and form-encoded payloads; 256 KB cap, 500 fields, depth 8; 7-day lookback and 90-day drift retention.

### 🛡️ Downstream Protection & Reliability
- **Circuit Breaker**: Stops requests after 5 consecutive failures, enters cooldown (30s), probes with canary traffic, and automatically resets. Repeat flapping within the stability window escalates the cooldown per cycle, up to a 30-minute freeze; a manual reset clears it.
- **Egress Domain Throttling**: Restricts outbound delivery to 1200 requests/minute per destination domain (burst: 50, concurrency cap: 20).
- **Worker Leases**: High-concurrency worker leases using `SELECT ... FOR UPDATE SKIP LOCKED` on PostgreSQL to prevent double-delivery.
- **Bounded Dispatch Backlog**: Pending in-process dispatch tasks are capped (`BUILTIN_MAX_PENDING_TASKS`, default 5000). At the ceiling the broker refuses new tasks; refused events stay due in the database and the retry worker sweeps them.
- **Retry Window Ceiling**: Events older than `MAX_EVENT_RETRY_AGE_SEC` (default 24h) are dead-lettered with an explicit reason instead of retrying forever when delivery gates (open circuit, throttling) keep rescheduling them.
- **Daily Ingest Quotas & Retention**: Enforces per-user UTC daily ingest limits (`1,000` Free / `50,000` Pro) with `429` responses and `X-DeadHook-Quota-*` headers, and releases quota on duplicate webhooks. Retention keeps `14d` delivered / `90d` DLQ events for Pro (`1d` / `7d` for Free).

### 🔒 Enterprise Security & Network Boundaries
- **Mutual TLS (mTLS)**: Authenticates downstream servers using client certificates and private keys encrypted at rest with AES-256-GCM.
- **Static Egress Proxy**: Dispatches webhooks through static forward proxies with credential masking in logs.
- **SSRF Hardening**: Resolves DNS before dispatch and pins target IP addresses to eliminate DNS rebinding attacks. Blocks private and cloud metadata networks, rejects control characters and out-of-range ports, and requires an HTTPS egress proxy URL when the proxy URL embeds credentials outside debug mode.
- **Outbound Request Signing**: An endpoint `signing_secret` adds `X-DeadHook-Signature: t=<timestamp>,v1=<hmac-sha256>` to outbound deliveries. Inbound provider signatures are verified in constant time against the raw request bytes.
- **Header Stripping**: Inbound `authorization`, `cookie`, `set-cookie`, `x-api-key`, `forwarded`/`x-forwarded-*`, `cf-connecting-ip`, `x-deadhook-secret`, and `accept-encoding` headers are never forwarded to targets.
- **Multi-Factor, Email & OAuth**: RFC 6238 TOTP authentication with backup codes, Resend HTTPS email transport (`EMAIL_PROVIDER=resend`) for email verification, password reset, and login OTP, GitHub/Google OAuth sign-in and account linking/unlinking, clickwrap `terms_accepted` audit persistence, and instant `session_version` / `POST /api/auth/sessions/revoke-all` invalidation. Public OAuth sign-in never auto-links a provider to an existing verified account (password or passwordless); linking requires a signed-in user.
- **Browser & Header Hardening**: Enforces `script-src 'self'` CSP on HTML responses (all executable scripts are external versioned assets — zero inline JavaScript), `Cache-Control: no-store` on authenticated routes and JSON 404s, full security headers on HTML/JSON `404`/`500` error responses, `Host` header validation on HTTP and WebSocket scopes, and CSRF Origin checks that compare both hostname and port.
- **Login Throttling**: Per-IP and per-account token buckets on `/auth/login` resist both single-source and distributed password spraying.

### ⚡ Distributed State & Process Decoupling
- **Decoupled Roles**: Run dedicated processes for ingress (`deadhook api`), background retries (`deadhook worker`), or development (`deadhook server`).
- **Redis State Plane**: Optional distributed Redis backend (`STATE_BACKEND=redis`) for distributed token buckets, circuit breaker states, and retry promotion.
- **Ingress Burst Absorption**: In-memory 30-second TTL cache for endpoint lookups eliminates datastore load spikes during webhook floods.

### 🌍 Multi-Language Interface & Discovery
- **4 Locales**: Full UI coverage in English, Spanish, French, and Dutch (`en`, `es`, `fr`, `nl`) across 16 namespaces with CI-gated translation-key parity (`python scripts/check_i18n_parity.py`).
- **Path-Locked Public URLs**: Tier-1 public routes (`/`, `/guide`, `/tools/*`, `/integrations/*`, `/privacy`, `/terms`, `/register`) resolve locale from the URL path (e.g., `/fr/terms`, `/es/guide`), emit canonical/hreflang alternates across all 56 sitemap URLs, and stay cacheable with ETags.
- **Discovery & Locale Resolution**: Serves `/robots.txt`, `/sitemap.xml`, `/llms.txt`, `/llms-full.txt`, `/.well-known/security.txt`, and `/site.webmanifest`. Authenticated routes honor `?lang=`, the locale cookie, then `Accept-Language`; a CSRF-protected preferences endpoint persists the choice.

### 📊 Observability & Compliance
- **W3C Distributed Tracing**: Propagates `traceparent` headers across all dispatches and exports spans via non-blocking OTLP JSON.
- **Latency SLA Alerts**: Computes rolling p50/p95 latency and triggers alerts when downstream services breach response budgets.
- **Immutable Audit Logging**: Records operational events (API key generation, replays, configuration updates) to an append-only JSON audit trail.
- **Prometheus Metrics**: Detailed `/metrics` endpoint for delivery rates, retry counts, latency percentiles, and DLQ status.

---

## 📐 Architecture & State Flow

```mermaid
flowchart TD
    Emitter["Webhook Emitters (Stripe, Shopify, GitHub, Twilio)"] -->|POST/PUT/PATCH/DELETE| Ingest["Ingest Gateway"]
    Ingest -->|Check Cache & Dedup| Dedup{"Duplicate Check"}
    Dedup -->|Duplicate| FlagDedup["Tag Header (X-DeadHook-Duplicate: true)"]
    Dedup -->|Unique| CommitDB
    FlagDedup --> CommitDB["Commit Raw Bytes (LargeBinary, AES-256-GCM)"]
    CommitDB --> QueueBroker["Pluggable Broker (Builtin / Redis)"]

    subgraph DispatchPipeline ["Dispatch & Security Boundary"]
        QueueBroker -->|Dequeue| Dispatcher["Dispatcher Engine"]
        Dispatcher --> FilterCheck{"Event Filters"}
        FilterCheck -->|Exclude| Filtered["FILTERED (0 Attempts)"]
        FilterCheck -->|Include| TransformCheck{"Transforms?"}
        TransformCheck -->|Yes| ApplyTransform["Apply Rules (app/services/transform.py)"]
        TransformCheck -->|No| CircuitCheck
        ApplyTransform --> CircuitCheck{"Circuit Breaker"}
        CircuitCheck -->|OPEN| HoldRetry["Queue Backoff Retry"]
        CircuitCheck -->|CLOSED / HALF-OPEN| EgressLimiter{"Domain Token Bucket"}
        EgressLimiter --> SecurityCheck["DNS Pinning & SSRF Validation"]
        SecurityCheck --> OutboundMode{"Delivery Path"}
        OutboundMode -->|Tunnel| CLIListener["Developer CLI (deadhook listen)"]
        OutboundMode -->|Proxy / mTLS| DownstreamTarget["Downstream Target Server"]
    end

    DownstreamTarget -->|2xx Success| Delivered["DELIVERED"]
    DownstreamTarget -->|5xx / 429 / Timeout| RetryEngine["Exponential Backoff + Full Jitter"]
    RetryEngine --> Sweeper["Retry Worker (SKIP LOCKED Leases)"]
    Sweeper --> Dispatcher

    DownstreamTarget -->|Non-transient 4xx / Max Retries| DLQ["DEAD LETTER QUEUE (DLQ)"]
    DLQ --> Alerts["Operator Alert Webhook (ALERT_WEBHOOK_URL)"]
    DLQ --> Replay["1-Click & Batch Replay Engine"]
    Replay --> Dispatcher
```

---

## 🚀 Quickstart

### 1. Installation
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

### 2. Apply Database Migrations
```bash
deadhook db upgrade
```

### 3. Launch DeadHook

#### Development Mode (Unified Server)
```bash
deadhook server --port 8000 --reload
```

#### Production Mode (Decoupled Services)
```bash
# 1. Start stateless ingest and management API
deadhook api --host 0.0.0.0 --port 8000 --workers 4

# 2. Start autonomous retry worker daemon
deadhook worker --batch-size 50 --poll-interval 1.0 --metrics-port 9100
```

- **Dashboard**: [http://localhost:8000/](http://localhost:8000/)
- **Developer Guide**: [http://localhost:8000/guide](http://localhost:8000/guide)
- **API Documentation**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **Health Check**: [http://localhost:8000/healthz](http://localhost:8000/healthz)
- **Readiness Check**: [http://localhost:8000/readyz](http://localhost:8000/readyz)

### 4. Production Deployment (Docker & Railway)

DeadHook ships with a two-stage [Dockerfile](Dockerfile) (`node:22-slim` Tailwind CSS + `deadhook.min.css` build and `python:3.12-slim` non-root runtime pinned by `@sha256:` digest, installing hash-locked dependencies from `requirements.lock`, running uvicorn with `--workers ${WEB_CONCURRENCY:-1}` and `--no-proxy-headers`) and [railway.toml](railway.toml) (`healthcheckPath = "/readyz"`):
- Set `PROCESS_MODE=server` for a single-replica monolith with PostgreSQL, or run `PROCESS_MODE=worker` on a separate worker service (clear the healthcheck path in Railway settings for worker-only services).
- Production startup (`ENVIRONMENT=production` or `DEBUG=False`) fails closed if `DATABASE_URL` is not PostgreSQL, `COOKIE_SECURE=false`, `ENCRYPT_PAYLOADS_AT_REST=false`, `ALLOWED_HOSTS` is empty or holds `"*"`, `SECRET_KEY` or `PAYLOAD_ENCRYPTION_KEY` is weak/unset, `BASE_URL` is not `https://` on a public host, `ALLOW_PRIVATE_TARGETS=true`, `PROCESS_MODE` is `api`/`worker` with memory or builtin backends, `METRICS_SECRET_TOKEN` is unset, the effective worker count (the larger of `WEB_CONCURRENCY` and `UVICORN_WORKERS`) is above 1 with local queue/state backends, or Stripe billing env vars (`STRIPE_SECRET_KEY`, `STRIPE_PRO_PRICE_ID`, `STRIPE_WEBHOOK_SECRET`) are only partially configured (`STRIPE_AUTOMATIC_TAX` defaults `false` opt-in). `MAX_BODY_BYTES` must be between 1024 bytes and 10 MB.
- Create consistent PostgreSQL backups with `scripts/backup_prod_db.py`:

```bash
python scripts/backup_prod_db.py <dsn-file> [--out-dir DIR] [--keep N]
```

---

## 💻 Developer CLI Reference

```bash
# Verify CLI installation
deadhook --version

# Ping DeadHook server latency
deadhook ping --server http://localhost:8000

# Stream production webhooks directly to a local development server
deadhook listen -e <endpoint_slug> -f http://localhost:3000/webhook -k <your_api_key>

# Passively monitor incoming webhooks in real time
deadhook tail -e <endpoint_slug> -k <your_api_key>

# Run database schema migrations
deadhook db upgrade
deadhook db current
```

---

## 🔌 API Reference

| Category | Method | Route | Description |
|---|---|---|---|
| **System** | `GET` | `/healthz` | Liveness probe |
| | `GET` | `/readyz` | Readiness probe (`SELECT 1` DB check, 3s timeout) |
| | `GET` | `/api/stats` | System metrics and daily user ingest quota usage |
| **Ingress** | `POST/PUT/PATCH/DELETE` | `/wh/{token_or_slug}` | Webhook ingress gateway (durable ACK) |
| **Endpoints** | `POST` | `/api/endpoints` | Register a new webhook endpoint |
| | `GET` | `/api/endpoints` | List all registered endpoints |
| | `GET` | `/api/endpoints/{id_or_slug}` | Get endpoint details and statistics |
| | `PUT` | `/api/endpoints/{id_or_slug}` | Update targets, filters, headers, retention, and proxy rules |
| | `DELETE` | `/api/endpoints/{id_or_slug}` | Delete endpoint and buffered event logs |
| | `POST` | `/api/endpoints/{id_or_slug}/rotate-signing-secret` | Rotate inbound signing secret |
| **Payload Schema** | `GET` | `/api/endpoints/{id_or_slug}/schema` | Read the payload schema baseline |
| | `GET` | `/api/endpoints/{id_or_slug}/schema/drifts` | List recent schema changes |
| | `POST` | `/api/endpoints/{id_or_slug}/schema/reset` | Reset the baseline and keep drift history |
| **Circuit & SLA** | `GET` | `/api/endpoints/{id_or_slug}/circuit` | Inspect downstream circuit breaker status |
| | `POST` | `/api/endpoints/{id_or_slug}/circuit/reset` | Manually reset open circuit breaker |
| | `GET` | `/api/endpoints/{id_or_slug}/latency` | Query rolling p50/p95 latency SLA metrics |
| | `GET` | `/api/endpoints/telemetry` | Batched circuit-breaker and latency telemetry for all endpoints |
| **Fan-Out** | `GET` | `/api/endpoints/{id}/destinations` | List secondary fan-out destinations |
| | `POST` | `/api/endpoints/{id}/destinations` | Add secondary fan-out target with SSRF checks |
| | `PUT` | `/api/endpoints/{id}/destinations/{dst_id}` | Update secondary target configuration |
| | `DELETE` | `/api/endpoints/{id}/destinations/{dst_id}` | Remove secondary fan-out target |
| **Events & DLQ** | `GET` | `/api/events` | List captured webhooks with filters |
| | `GET` | `/api/events/{id}` | Inspect raw payload, headers, and attempts timeline |
| | `POST` | `/api/events/{id}/replay` | **1-Click Replay** single webhook event |
| | `POST` | `/api/events/batch-replay` | **Bulk Replay** all dead-letter webhooks |
| **Testing & Rules** | `POST` | `/api/transform/test` | Test JSON transformation rules on sample payloads |
| | `POST` | `/api/mtls/validate` | Test and validate client certificates and keys |
| | `POST` | `/api/retention/sweep` | Trigger data retention sweep and JSONL export |
| **Auth & Security** | `POST` | `/auth/register` | Register a new user account |
| | `POST` | `/auth/login` | Authenticate with email and password |
| | `POST` | `/auth/2fa` | Complete pending TOTP or backup-code 2FA login |
| | `POST` | `/auth/logout` | Invalidate session and disconnect active WebSockets |
| | `POST` | `/api/auth/sessions/revoke-all` | Bump `session_version`, close active WebSockets, and rotate caller cookie |
| | `DELETE` | `/api/auth/account` | Self-service account deletion (cancels Stripe subscription) |
| | `GET` | `/auth/me` | Return current authenticated user profile |
| | `POST` | `/auth/verify-email` | Verify account email with OTP code |
| | `POST` | `/auth/verify-email/resend` | Resend email verification OTP |
| | `POST` | `/auth/password-reset/request` | Request password reset OTP email |
| | `POST` | `/auth/password-reset/confirm` | Confirm password reset and rotate session version |
| | `POST` | `/auth/otp/request` | Request email OTP (503 until a mail transport is configured) |
| | `POST` | `/auth/otp/verify` | Verify email OTP and establish session |
| | `GET` | `/auth/oauth/{provider}` | Start GitHub or Google OAuth sign-in |
| | `POST` | `/auth/oauth/{provider}/link` | Link GitHub or Google OAuth to current account |
| | `POST` | `/api/auth/oauth/{provider}/unlink` | Unlink OAuth provider (guarded against lockout) |
| | `POST` | `/api/auth/2fa/setup` | Generate TOTP secret and recovery codes |
| | `POST` | `/api/auth/2fa/enable` | Confirm and activate TOTP 2FA |
| | `POST` | `/api/auth/2fa/disable` | Disable TOTP 2FA |
| | `GET` | `/api/keys` | List active developer API keys |
| | `POST` | `/api/keys` | Generate a new hashed API key |
| | `DELETE` | `/api/keys/{key_id}` | Revoke an API key |
| **Preferences** | `POST` | `/api/preferences/locale` | Persist UI locale preference (CSRF-protected) |
| **Billing & Metrics** | `POST` | `/api/billing/checkout` | Create Stripe checkout session for Pro upgrade |
| | `POST` | `/api/billing/portal` | Access Stripe customer billing portal |
| | `POST` | `/api/billing/webhook` | Handle Stripe billing webhook events |
| | `GET` | `/metrics` | Prometheus metrics scrape endpoint |
| **WebSockets** | `WS` | `/api/ws/tunnel/{endpoint}` | CLI developer forwarding tunnel |
| | `WS` | `/api/ws/events` | Live console real-time event feed |

---

## 🧪 Simulation Harness

Test failure recovery, backoff schedules, and chaos behaviors using the simulation scripts:

```bash
# 1. Start the chaos mock store
python simulation/hoodie_store.py
# Chaos control panel at: http://localhost:8001/

# 2. Emit realistic provider traffic
python simulation/traffic_generator.py --provider stripe --url http://localhost:8000/wh/<slug> --count 5
python simulation/traffic_generator.py --provider shopify --url http://localhost:8000/wh/<slug> --count 3
python simulation/traffic_generator.py --provider github --url http://localhost:8000/wh/<slug> --count 3
```

---

## 🧪 Automated Testing & Asset Checks (686 Tests)

DeadHook maintains comprehensive automated test coverage across 72 test modules, plus Tailwind CSS / minified stylesheet and 4-locale i18n parity checks:

```bash
npm run build
python scripts/check_i18n_parity.py
pytest -v
```

Current baseline: **686 passed, 4 skipped** (the 4 skips are environment-gated: 3 Redis Lua tests need `DEADHOOK_REDIS_TEST_URL`, 1 PostgreSQL test needs `DEADHOOK_PG_TEST_URL`).

| Test Module | Coverage Scope |
|---|---|
| `test_core.py` | Ingestion latency, backoff jitter, retries, DLQ, replay |
| `test_advanced.py` | Dashboard SSR, HMAC passthrough, 400 DLQ, batch replay, glob filtering |
| `test_circuit_breaker.py` | Failure threshold tripping, cooldown periods, probe requests, manual resets, cooldown-unit contract tests |
| `test_circuit_breaker_redis.py` | Redis Lua circuit-breaker scripts (env-gated: `DEADHOOK_REDIS_TEST_URL`) |
| `test_egress_proxy.py` | Static forward proxy routing, credential masking, proxy auth headers |
| `test_egress_throttling.py` | Domain-level outbound token buckets and concurrency limits |
| `test_mtls.py` | Mutual TLS client certificate context builder and encrypted key handling |
| `test_deduplication.py` | Provider headers, SHA-256 fallback, duplicate event flags, stub rows, capacity eviction |
| `test_process_decoupling.py` | Standalone CLI process modes (`api`, `worker`, `server`) |
| `test_worker_lease.py` | PostgreSQL `SKIP LOCKED` worker leases and lease expiration safety |
| `test_phase4_lease_ownership.py` | Single-owner dispatch leases, sweeper force-rejection of stale events |
| `test_batch_replay.py` | Rate-paced bulk replay of dead-lettered events |
| `test_datastore_mandate.py` | Production datastore validation (PostgreSQL requirement) |
| `test_latency_sla.py` | Rolling latency metrics and SLA breach threshold alerts |
| `test_tracing.py` | W3C `traceparent` context propagation and OTLP exporter payload formatting |
| `test_audit_logging.py` | Append-only immutable JSON audit trails |
| `test_audit_remediation.py` | Security audit remediation checks (F-01 through F-20, U-01 through U-05) |
| `test_audit_api_billing.py` to `test_audit_redis_state.py` | Independent audit remediation across API/billing, auth, config/data, egress/crypto, frontend, ingest/worker, and Redis state |
| `test_security_audit_p0.py` to `test_security_audit_p3.py` | P0–P3 security & reliability audit regression coverage (SSRF, crypto, OAuth, leases, partition locks, IP parsing) |
| `test_audit_round2.py` & `test_audit_round3.py` | External audit rounds 2–3 remediation (Stripe billing/tax lifecycle, OAuth/2FA `?next=` & `?plan=pro`, `500`/`404` handlers, modals/redesign, CSP, UI parity) |
| `test_security_round4_auth.py` to `test_security_round4_network.py` | Audit round 4 regression coverage (OAuth/2FA, ingest data caps, egress/redirect stripping, WS origin and delivery rules) |
| `test_security_round5.py` | Audit round 5 regression coverage (raw-body outbound reads, OAuth no auto-link, bounded tunnel writes, replay aging, Stripe fail-closed state, DLQ alert cooldown, partition locks, FIFO Redis queue, audit writer thread, CSRF port check, SSRF proxy/port rules) |
| `test_seo_aeo_growth.py` | Public `/guide`, `/tools/*`, `/integrations/*`, sitemap, `robots.txt`, `llms.txt`, JSON-LD, and SEO headers |
| `test_session_security.py` | Session cookie flags (`__Host-`), idle/sliding expiry, `revoke-all`, and WS disconnect |
| `test_legal_compliance.py` & `test_compliance_fixes.py` | `/privacy` & `/terms` disclosures, effective dates, jurisdiction localization, and `terms_accepted` clickwrap |
| `test_tailwind_build.py` | Compiled `tailwind.css` & `deadhook.min.css` sync, hidden-state guards, and template `dh-*` class coverage |
| `test_ingest_quota.py` | Daily per-user ingest quota enforcement, duplicate release, and cold-start seeding |
| `test_railway_prep.py` | Railway container config, `RAILWAY_PUBLIC_DOMAIN`, and Resend email settings |
| `test_step3_launch_blockers.py` | Email verification, password reset, billing fail-closed guards, and legal pages |
| `test_secret_handling.py` | Secret generation, masking, and rotation handling |
| `test_ssrf_resolution.py` | DNS pre-resolution and IP pinning (`resolve_and_validate`) |
| `test_custom_headers.py` | AES-256-GCM encryption and cross-origin redirect stripping |
| `test_fanout.py` | Multi-destination fan-out, atomic child event creation, SSRF checks |
| `test_transform.py` | Declarative payload mutations and path indexing |
| `test_payload_schema_drift.py` | Root-event schema extraction, drift classification, lookback windows |
| `test_schema_extractor.py` | JSON/form schema field-path extraction rules |
| `test_schema_drift.py` | Alembic migration parity against ORM models (throwaway-DB replay) |
| `test_partitioning.py` | Monthly PostgreSQL partition creation and constraints |
| `test_tunnel.py` | WebSocket forwarding tunnel and authentication |
| `test_broadcaster.py` | Live console WebSocket streaming and event filtering |
| `test_queue.py` | In-memory and Redis broker failovers, bounded pending-task backlog |
| `test_archival.py` | Retention sweeps, cold storage JSONL export, WAL checkpoints |
| `test_cli.py` | CLI commands (`server`, `api`, `worker`, `ping`, `listen`, `tail`, `db`) |
| `test_guide.py` | Developer guide access and contextual anchor tooltips |
| `test_i18n.py` | Locale catalogs, tier-1 path-locked routing, Accept-Language resolution, client bundles |
| `test_status_normalization.py` | Legacy status value normalization |
| `test_backup_prod_db.py` | Production backup script behavior |
| `test_phase1_security.py` to `test_phase7_hygiene.py` | Security boundaries, ingest hardening, signing, lease ownership, commercial billing, client IP resolution, and code hygiene |
| `test_phase1_hardening.py`, `test_phase2_ingest_hardening.py`, `test_phase2_security.py`, `test_phase3_signing.py`, `test_phase4_commercial.py`, `test_phase5_client_ip.py`, `test_phase6_endpoint_delete.py` | Focused phase regressions: host header guards, ingest caps, provider signing, billing entitlements, trusted-proxy IP resolution, and endpoint deletion cleanup |

---

## 📄 License

DeadHook is dual-licensed:

1. **Open Source (`AGPL-3.0-only`)**: You may copy, modify, and run DeadHook under the terms of the [GNU Affero General Public License v3.0](LICENSE). If you modify DeadHook or run a modified version as a network service (SaaS), you must disclose your source code under `AGPL-3.0-only`.
2. **Commercial License**: If you want to use DeadHook in a closed-source product or offer a proprietary hosted service without disclosing your source code, contact [support@deadhook.dev](mailto:support@deadhook.dev) for a commercial license.

External contributions require a signed Contributor License Agreement (CLA). See [CONTRIBUTING.md](CONTRIBUTING.md) for details.
