# DeadHook: API Contract & Data Model Specification

## 1. System Overview
DeadHook acts as a resilient buffer, proxy, and dead-letter queue (DLQ) between external webhook emitters (e.g., Stripe, Shopify, GitHub, Twilio) and destination application servers.

### Core Objectives:
1. **Sub-20ms Ingress Acknowledgment**: Accept and persist inbound payloads into durable storage immediately and return `HTTP 202 Accepted` to satisfy provider timeout SLAs.
2. **Cryptographic Signature Preservation**: Pass raw byte streams untouched to ensure HMAC signatures (e.g., `Stripe-Signature`, `X-Hub-Signature-256`) remain cryptographically valid.
3. **Automated Resilient Dispatching**: Immediate initial delivery with truncated exponential backoff and randomized jitter on transient failures (`5xx`, `429`, timeouts, network drops).
4. **Dead-Letter Management & 1-Click Replay**: Transition exhausted events into DLQ state, send alerts, and enable granular inspection and 1-click single/batch replay.

---

## 2. Database Schema & Data Models

### 2.1 Entity Relationship Diagram

```mermaid
erDiagram
    ENDPOINT ||--o{ WEBHOOK_EVENT : receives
    WEBHOOK_EVENT ||--o{ DELIVERY_ATTEMPT : tracks

    ENDPOINT {
        string id PK "ep_{uuid16}"
        string name "Descriptive Name"
        string slug UK "URL-friendly identifier"
        string target_url "Downstream application webhook URL"
        string secret_token UK "Cryptographic token for ingress URL"
        string description "Optional notes"
        boolean is_active "Active flag"
        int max_retries "Default: 5"
        float timeout_sec "Default: 10.0s"
        datetime created_at
        datetime updated_at
    }

    WEBHOOK_EVENT {
        string id PK "evt_{uuid16}"
        string endpoint_id FK "References endpoints.id"
        string http_method "POST, PUT, etc."
        json headers "Inbound headers map"
        blob raw_payload "Exact binary payload"
        string content_type "e.g., application/json"
        json query_params "Inbound URL query params"
        string source_ip "Sender IP address"
        enum status "pending | delivered | retrying | dead_letter | manually_resolved | filtered"
        int attempts_count "Total attempts executed"
        datetime next_retry_at "Scheduled time for next retry"
        string last_error "Error message snippet"
        int last_status_code "HTTP status code of latest attempt"
        int manual_replay_count "Number of manual replays"
        datetime created_at "Indexed"
        datetime updated_at
    }

    DELIVERY_ATTEMPT {
        string id PK "att_{uuid16}"
        string event_id FK "References webhook_events.id"
        int attempt_number "1, 2, 3..."
        string target_url "URL attempted (secret query values redacted)"
        datetime started_at
        datetime finished_at
        float latency_ms "Execution duration in ms"
        int response_status_code "Downstream HTTP code"
        json response_headers "Downstream response headers"
        text response_body "First 4KB of response"
        text error_message "Connection/Timeout/HTTP error"
        boolean is_success "True if 2xx"
        boolean is_manual_replay "True if triggered manually"
    }
```

### 2.2 Storage & Concurrency Optimization
- **SQLite Engine**: Running in **Write-Ahead Logging (WAL)** mode with `PRAGMA synchronous=NORMAL;` and `PRAGMA busy_timeout=5000;`. This permits concurrent reads while writes occur without database locking.
- **PostgreSQL Ready**: The SQLAlchemy model layer is 100% agnostic and can switch to PostgreSQL simply by updating `DATABASE_URL`.
- **Compound Worker Index**: `idx_worker_poll` on `(status, next_retry_at)` guarantees $O(\log N)$ polling speed for due retries.

---

## 3. Cryptographic Signature Passthrough Specification

### 3.1 Raw Body Preservation
Downstream servers verify webhook legitimacy via HMAC SHA-256 signatures:
$$\text{Signature} = \text{HMAC-SHA256}(\text{Secret}, \text{RawBytes})$$
To prevent invalidating HMAC signatures:
1. DeadHook captures the raw bytes via `await request.body()`.
2. Payloads are persisted as `BLOB` (binary exact).
3. Payloads are forwarded using `httpx.AsyncClient.request(..., content=event.raw_payload)`.

### 3.2 Header Sanitization & Tracing
Hop-by-hop, auth, and spoofable headers are removed before forwarding to prevent protocol errors and credential leaks:
- Stripped: `host`, `content-length`, `connection`, `keep-alive`, `proxy-authenticate`, `proxy-authorization`, `authorization`, `cookie`, `set-cookie`, `te`, `trailer`, `trailers`, `transfer-encoding`, `upgrade`, `x-api-key`, `x-amz-security-token`, `x-forwarded-for`, `x-forwarded-host`, `x-forwarded-proto`, `x-real-ip`, `forwarded`, `cf-connecting-ip`, `true-client-ip`, `x-client-ip`, `via`, `x-deadhook-secret`, and `accept-encoding` (the dispatcher requests `Accept-Encoding: identity` and reads the response body raw).
- Injected DeadHook Tracing Headers:
  - `X-DeadHook-Event-ID`: Unique event tracking ID (e.g. `evt_9f2...`).
  - `X-DeadHook-Attempt`: Attempt number (e.g. `1`, `2`).
  - `X-DeadHook-Delivery`: Delivery mode (`live` vs `manual_replay`).
- Injected Outbound Signature: `X-DeadHook-Signature` is an HMAC-SHA256 signature over the timestamp and delivery body, computed with the endpoint `signing_secret` (never the ingest `secret_token`).

---

## 4. Retry Policy & State Machine

### 4.1 State Machine Lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING : Ingested (202 Accepted)
    PENDING --> DELIVERED : Forwarded (2xx OK)
    PENDING --> RETRYING : Transient Error (5xx, 429, Timeout)
    PENDING --> DEAD_LETTER : Non-retryable (400, 401, 403, 404)
    
    RETRYING --> DELIVERED : Retry Succeeds (2xx)
    RETRYING --> RETRYING : Retries Left (attempts < max_retries)
    RETRYING --> DEAD_LETTER : Retries Exhausted (attempts >= max_retries)
    
    DEAD_LETTER --> PENDING : Manual Replay (1-Click or Batch)
    DELIVERED --> [*]
```

### 4.2 Exponential Backoff with Full Jitter Formula
$$t_{\text{backoff}} = \min(t_{\text{max}}, t_{\text{base}} \times 2^{\text{attempt} - 1})$$
$$t_{\text{delay}} = \max\left(1.0, t_{\text{backoff}} + \text{random}(-j, j)\right)$$
where $j = t_{\text{backoff}} \times \text{jitter\_ratio}$.

Default parameters:
- $t_{\text{base}} = 5.0\text{s}$
- $t_{\text{max}} = 3600.0\text{s}$ (1 hour)
- $\text{jitter\_ratio} = 0.25$ ($\pm 25\%$)

### 4.3 HTTP Status Code Classification Matrix

| Status Code / Condition | Classification | Action |
|---|---|---|
| `200` - `299` | Success | Mark `DELIVERED`, clear retry schedule |
| `301`, `302`, `303`, `307`, `308` | Redirect | Re-validate each hop (SSRF check, egress limits); strip credentials on cross-origin or https-to-http hops; stop at the redirect hop limit |
| Other `3xx` | Not a success | Treated like a failed response (retry per the codes above) |
| `400`, `401`, `403`, `404`, `422` | Permanent Client Error | Mark `DEAD_LETTER` immediately (prevents thrashing) |
| `429 Too Many Requests` | Downstream Throttled | Mark `RETRYING` with exponential backoff |
| `500`, `502`, `503`, `504` | Server Fault | Mark `RETRYING` with exponential backoff |
| Connect Timeout / Socket Error | Network Fault | Mark `RETRYING` with exponential backoff |

---

## 5. REST API Contract

### Ingress Gateway
```http
POST /wh/{token_or_slug}
Host: deadhook.domain.com
Content-Type: application/json
Stripe-Signature: t=...,v1=...

{ ...webhook payload... }
```
- **Authentication:** the URL carries the endpoint `secret_token` or `slug`; when the endpoint has a `provider`, the matching provider signature header (e.g. `Stripe-Signature`, `X-Hub-Signature-256`, `X-Shopify-Hmac-Sha256`, `X-Twilio-Signature`) is verified in constant time.
- **Limits:** the raw request body is capped at 1 MB (`413` when exceeded). Per-endpoint rate limits and the daily quota return `429`.
- **Duplicates:** a duplicate event returns `202` with `X-DeadHook-Duplicate: true` and stores no new row.

**Response: `202 Accepted` (< 15ms latency)**
```json
{
  "status": "accepted",
  "event_id": "evt_4b8f06e23fa7b12d",
  "endpoint": "stripe-hoodies",
  "message": "Webhook received, buffered, and queued for delivery"
}
```

### System Health & Stats
- `GET /healthz`: Health status and worker status.
- `GET /api/stats`: Real-time KPIs (Total, Delivered, Retrying, DLQ, Success Rate %, Avg Latency).

### Endpoints API
- `POST /api/endpoints`: Create endpoint.
- `GET /api/endpoints`: List all endpoints.
- `GET /api/endpoints/{id_or_slug}`: Retrieve endpoint details.
- `PUT /api/endpoints/{id_or_slug}`: Update target URL, max retries, timeout.
- `DELETE /api/endpoints/{id_or_slug}`: Remove endpoint and cascaded events.

### Events & DLQ API
- `GET /api/events`: List events with optional filters (`endpoint_id`, `status`, pagination).
- `GET /api/events/{event_id}`: Full payload preview, headers, and delivery attempt timeline.
- `POST /api/events/{event_id}/replay`: 1-Click Replay for single event.
- `POST /api/events/batch-replay`: Bulk replay all events in DLQ state.
