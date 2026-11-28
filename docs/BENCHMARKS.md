# DeadHook: High-Concurrency Load & Ingress Benchmark Specification

## 1. Executive Summary

DeadHook provides an asynchronous webhook ingestion gateway. The primary service level objective (SLO) is to acknowledge incoming webhooks in less than **15 milliseconds** (`HTTP 202 Accepted`) while committing payload bytes to durable storage.

This document details the performance profile, empirical benchmark measurements, database lock limits, and production sizing recommendations.

---

## 2. Benchmark Environment

| Parameter | Specification |
|---|---|
| **Operating System** | Windows 11 Pro |
| **CPU / RAM / Disk** | AMD Ryzen 5 3600 / 32 GB / 1 TB NVMe |
| **Runtime** | Python 3.12.x (64-bit) |
| **Web Framework** | FastAPI with Uvicorn ASGI Server, single process |
| **Database** | SQLite 3 (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`) |
| **Queue Broker** | Built-in in-memory async broker |
| **Payload Type** | Stripe `charge.succeeded` with authentic HMAC-SHA256 signatures |
| **Test Client** | `simulation/benchmark.py` (Async HTTPX with connection pooling) |
| **Ingress limits** | IP bucket 120/min (burst 30), endpoint bucket 60/min (burst 10) |
| **Outbound limit** | Destination dispatch 1200/min (burst 50); the run log showed 60/min rescheduling |
| **Run date** | 2026-11-05 |

---

## 3. Empirical Test Results

### 3.1 Original run (undated)

The document did not record a date for this run. The endpoint it names (`stripe-hoodie`) was created on 2026-10-29. The numbers below were produced before the ingress IP limiter and the per-endpoint limiter existed.

We conducted an unthrottled burst benchmark of 500 signed Stripe webhook requests across 25 concurrent client workers against `POST /wh/stripe-hoodie`.

| Metric | Measured Value | Target SLO | Status |
|---|---|---|---|
| **Total Requests** | 500 | 500 | Completed |
| **Concurrent Workers** | 25 | - | - |
| **HTTP 202 Accepted** | 497 (99.4%) | >= 99.0% | PASS |
| **HTTP 500 Errors** | 3 (0.6%) | 0.0% | FAIL |
| **Total Test Duration** | 25.35 seconds | - | - |
| **Achieved Throughput** | 19.72 requests/second | > 500 req/sec | FAIL |
| **Minimum Latency** | 72.82 ms | <= 15.0 ms | FAIL |
| **Mean Latency** | 1,161.92 ms | <= 15.0 ms | FAIL |
| **Median (p50) Latency** | 682.67 ms | <= 15.0 ms | FAIL |
| **75th Percentile (p75)** | 1,066.15 ms | <= 15.0 ms | FAIL |
| **90th Percentile (p90)** | 2,880.56 ms | <= 15.0 ms | FAIL |
| **95th Percentile (p95)** | 4,080.24 ms | <= 15.0 ms | FAIL |
| **99th Percentile (p99)** | 6,214.18 ms | <= 15.0 ms | FAIL |
| **Maximum Latency** | 7,706.32 ms | - | Spiked |
| **Standard Deviation** | 1,261.55 ms | - | High Jitter |

### 3.2 Re-run, 2026-11-05: unthrottled burst

Two identical runs. The ingress IP bucket and the endpoint bucket were disabled in a test wrapper, and the run used a throwaway copy of the database. Without that change, production returns 429 after the first 30 requests from one IP and 10 requests per endpoint, so the storage path is never reached.

| Metric | Run A | Run B (logged) | Target SLO |
|---|---|---|---|
| **Total Requests** | 500 | 500 | 500 |
| **Concurrent Workers** | 25 | 25 | - |
| **HTTP 202 Accepted** | 498 (99.6%) | 499 (99.8%) | >= 99.0% |
| **HTTP 500 Errors** | 2 (0.4%) | 1 (0.2%) | 0.0% |
| **Total Test Duration** | 15.30 s | 12.17 s | - |
| **Achieved Throughput** | 32.68 req/s | 41.09 req/s | > 500 req/s |
| **Minimum Latency** | 130.99 ms | 149.92 ms | <= 15.0 ms |
| **Mean Latency** | 570.42 ms | 424.45 ms | <= 15.0 ms |
| **Median (p50)** | 399.66 ms | 279.40 ms | <= 15.0 ms |
| **p95** | 1,111.76 ms | 824.76 ms | <= 15.0 ms |
| **p99** | 4,189.38 ms | 2,803.27 ms | <= 15.0 ms |
| **Maximum** | 7,245.16 ms | 6,864.20 ms | - |

### 3.3 Sequential warm path (20 requests, 1 worker)

| Metric | Measured Value | Target SLO |
|---|---|---|
| **HTTP 202 Accepted** | 20 (100%) | 20 |
| **Total Test Duration** | 1.36 s | - |
| **Minimum Latency** | 12.43 ms | <= 15.0 ms |
| **Median (p50)** | 17.02 ms | <= 15.0 ms |
| **p90** | 97.82 ms | <= 15.0 ms |
| **p95** | 128.32 ms | <= 15.0 ms |
| **Maximum** | 306.02 ms | - |

### 3.3b Sequential warm path re-run, 2026-11-28 (20 requests, 1 worker)

Same methodology as 3.2's re-run: throwaway SQLite copy, limiters bypassed,
free ingest quota raised to 5000 for the bench process only.

| Metric | Measured Value | Target SLO |
|---|---|---|
| **HTTP 202 Accepted** | 20 (100%) | 20 |
| **Total Test Duration** | 1.125 s | - |
| **Minimum Latency** | 10.36 ms | <= 15.0 ms |
| **Median (p50)** | 30.27 ms | <= 15.0 ms |
| **p95** | 76.79 ms | <= 15.0 ms |
| **Maximum** | 207.49 ms | - |

### 3.3c Unthrottled burst re-run after the performance audit, 2026-11-28

Two identical runs after Performance Audit Waves 2–4 (dispatcher 3-phase
detached dispatch, persisted `event_type`, batched per-request decrypts,
SSR hydration, externalized page scripts). Methodology identical to 3.2:
SQLite throwaway copy, ingress limiters bypassed, 500 signed Stripe
requests, 25 concurrent workers, unthrottled burst. Caveat: the free daily
quota is 1000, so two full runs exactly exhaust it — the bench server ran
with `INGEST_DAILY_QUOTA_FREE=5000`; latency is unaffected (quota is one
counted read before storage).

| Metric | Run A | Run B (logged) | Target SLO |
|---|---|---|---|
| **Total Requests** | 500 | 500 | 500 |
| **Concurrent Workers** | 25 | 25 | - |
| **HTTP 202 Accepted** | 498 (99.6%) | 499 (99.8%) | >= 99.0% |
| **HTTP 500 Errors** | 2 (0.4%) | 1 (0.2%) | 0.0% |
| **Total Test Duration** | 10.67 s | 10.01 s | - |
| **Achieved Throughput** | 46.87 req/s | 49.98 req/s | > 500 req/s |
| **Minimum Latency** | 86.68 ms | 90.29 ms | <= 15.0 ms |
| **Mean Latency** | 306.21 ms | 294.64 ms | <= 15.0 ms |
| **Median (p50)** | 160.79 ms | 164.60 ms | <= 15.0 ms |
| **p95** | 644.00 ms | 640.94 ms | <= 15.0 ms |
| **p99** | 4152.00 ms | 3453.14 ms | <= 15.0 ms |
| **Maximum** | 6873.44 ms | 7005.21 ms | - |

Comparison with 3.2 (2026-11-05, same host and methodology):

| Metric | 2026-11-05 (A/B) | 2026-11-28 (A/B) | Change |
|---|---|---|---|
| **Duration** | 15.30 / 12.17 s | 10.67 / 10.01 s | -30% / -18% |
| **Throughput** | 32.68 / 41.09 req/s | 46.87 / 49.98 req/s | +43% / +22% |
| **Median (p50)** | 399.66 / 279.40 ms | 160.79 / 164.60 ms | -60% / -41% |
| **Mean** | 570.42 / 424.45 ms | 306.21 / 294.64 ms | -46% / -31% |
| **p95** | 1111.76 / 824.76 ms | 644.00 / 640.94 ms | -42% / -22% |
| **p99** | 4189.38 / 2803.27 ms | 4152.00 / 3453.14 ms | ~flat |
| **202 rate** | 99.6 / 99.8% | 99.6 / 99.8% | unchanged |

The 15 ms SLO still fails on SQLite: the single-writer commit plus WAL
fsync on the hot path remains the floor (section 4.1). The p50 gain comes
from the audit's ingress-side work: one decrypt per request, persisted
`event_type` (no payload parse on lookup), status-filtered due-retry
queries, and detached dispatch that returns before the outbound fan-out.
The residual p99 tail is unchanged and stays bounded by SQLite write
contention, not by ingress work.

### 3.4 Reading the numbers

- The burst p50 fell from 682.67 ms to 279.40-399.66 ms. It is still 18 to 27 times over the 15 ms target. The SLO does not hold under a 500-request burst on SQLite.
- The sequential p50 is 17.02 ms. The fastest request (12.43 ms) beats 15 ms, but the median does not. Any 15 ms claim must state the condition.
- One or two requests out of 500 returned 500. The application log had no traceback for them. The commit path re-raises the error, but nothing records it. This is an open diagnosability gap.
- Outbound delivery is rate limited. The log shows `Rate limited (60 req/min). Rescheduled in 0.4s`. A 500-event burst takes more than 8 minutes to drain to one destination. This is queue behavior, not ingress loss.
- No `database is locked` lines appeared in the re-run log, unlike the original run.

---

## 4. Root Cause Analysis

The system did not meet the 15ms SLO under 25-worker unthrottled burst load. The application log showed:

```text
sqlalchemy.exc.OperationalError: (sqlite3.OperationalError) database is locked
[SQL: INSERT INTO webhook_events ...]
```

### 4.1 The SQLite Single-Writer Constraint
SQLite Write-Ahead Logging (`WAL`) mode permits multiple concurrent read operations. However, SQLite permits only **one single write transaction** at any moment across the database file.

If an insert transaction takes an average duration of $t_{\text{write}}$, the theoretical maximum write throughput is:
$$T_{\text{max}} = \frac{1000\text{ ms}}{t_{\text{write}}\text{ ms}}$$

On local disk systems with AES-256 payload encryption and indexing, $t_{\text{write}}$ averages 20 to 50 milliseconds. This establishes a theoretical maximum throughput of 20 to 50 writes per second.

### 4.2 Background Task Collision
Under the default `QUEUE_BACKEND=builtin` configuration, `ingest_webhook` triggers an immediate background task: `asyncio.create_task(dispatch_event(event_id))`.

When 500 requests arrived in rapid succession:
1. Ingress tasks attempted concurrent `INSERT INTO webhook_events`.
2. Simultaneously, 500 background dispatch tasks attempted concurrent `UPDATE webhook_events` (acquiring leases and updating delivery attempts) on the same database file.
3. Both ingress and dispatch competed for the single SQLite write lock.
4. When queue wait times exceeded `PRAGMA busy_timeout=5000` (5.0 seconds), SQLite aborted the transaction with `database is locked`, causing 3 requests to return `HTTP 500`.

---

## 5. Production Sizing & Architecture Recommendations

To guarantee low ingress latencies and meet the `< 15ms` SLO in high-traffic deployments, apply these configurations based on traffic tiers:

```
           [ Ingress Traffic ]
                   │
                   ▼
       ┌────────────────────────┐
       │   FastAPI Ingest API   │
       └───────────┬────────────┘
                   │
         Enqueue   │   Fast Return (<15ms)
                   ▼
       ┌────────────────────────┐
       │   Redis List Broker    │
       └───────────┬────────────┘
                   │
         Pull Task │   Independent Workers
                   ▼
       ┌────────────────────────┐
       │ Downstream Dispatchers │
       └────────────────────────┘
```

### Tier 1: Small Deployments (< 30 requests/second)
- **Database**: SQLite with `PRAGMA journal_mode=WAL;` on NVMe storage.
- **Queue**: Built-in in-memory broker.
- **Worker Configuration**: Single process Uvicorn worker.
- **Expected Latency**: p95 < 20ms under low concurrency (1–5 concurrent requests).

### Tier 2: Medium Volume (30 to 100 requests/second)
- **Database**: SQLite WAL mode with dedicated write connection serialization.
- **Queue**: Redis Broker (`QUEUE_BACKEND=redis`).
- **Benefit**: Redis decouples ingress from outbound delivery. Ingress tasks write the event and return immediately. Outbound dispatch workers process tasks from Redis without competing with ingress write bursts.

### Tier 3: Enterprise Scale (> 100 to 1,000+ requests/second)
- **Database**: **PostgreSQL** with multi-version concurrency control (MVCC).
  - Eliminates database-wide write locks.
  - Supports row-level concurrent writes across separate worker processes.
- **Connection Pooler**: PgBouncer for transaction connection pooling.
- **Queue**: Distributed Redis Cluster or RabbitMQ with separate horizontal dispatch workers.
- **Ingress Optimization**: Batch commit buffers for inbound events under sustained flash crowds.

---

## 6. How to Run Benchmarks

Use the benchmark CLI tool to measure ingress performance:

```bash
# Activate virtual environment
.\.venv\Scripts\activate

# 1. Run moderate test (500 requests, 25 workers, Stripe signatures)
python simulation/benchmark.py --url http://localhost:8000/wh/stripe-hoodie --requests 500 --concurrency 25 --provider stripe --output-json docs/benchmark_results.json

# 2. Run rate-paced test (50 requests/second target rate)
python simulation/benchmark.py --url http://localhost:8000/wh/stripe-hoodie --requests 500 --concurrency 25 --rate-limit 50 --provider stripe

# 3. Test Shopify HMAC signatures
python simulation/benchmark.py --url http://localhost:8000/wh/shopify-orders --requests 200 --concurrency 10 --provider shopify

# 4. Test GitHub signatures
python simulation/benchmark.py --url http://localhost:8000/wh/github-repos --requests 200 --concurrency 10 --provider github
```

### Re-run setup used on 2026-11-05

The burst test needs the rate limiters out of the way, or the first 30 requests exhaust the IP bucket and the rest return 429.

1. Copy `deadhook.db` to a throwaway file. Start the app with `DATABASE_URL` pointing at the copy.
2. Start it through a small wrapper that replaces `app.routers.ingest.ingest_ip_limiter` and `app.routers.ingest.limiter` with an allow-all object. Keep the wrapper outside the repository. Never deploy it.
3. Read the endpoint's provider secret from the copy and pass it to `--secret`. Do not print the secret.
4. Delete the copy and the wrapper after the run.

The URL uses the endpoint slug (`/wh/stripe-hoodie`), so the ingest token stays out of shell history. Signature verification still applies.
