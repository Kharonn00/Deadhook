# DeadHook: High-Concurrency Load & Ingress Benchmark Specification

## 1. Executive Summary

DeadHook provides an asynchronous webhook ingestion gateway. The primary service level objective (SLO) is to acknowledge incoming webhooks in less than **15 milliseconds** (`HTTP 202 Accepted`) while committing payload bytes to durable storage.

This document details the performance profile, empirical benchmark measurements, database lock limits, and production sizing recommendations.

---

## 2. Benchmark Environment

| Parameter | Specification |
|---|---|
| **Operating System** | Microsoft Windows 11 Pro |
| **Runtime** | Python 3.12.x (64-bit) |
| **Web Framework** | FastAPI with Uvicorn ASGI Server |
| **Database** | SQLite 3 (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`) |
| **Queue Broker** | Built-in in-memory async broker |
| **Payload Type** | Stripe `charge.succeeded` with authentic HMAC-SHA256 signatures |
| **Test Client** | `simulation/benchmark.py` (Async HTTPX with connection pooling) |

---

## 3. Empirical Test Results

We conducted an unthrottled burst benchmark of 500 signed Stripe webhook requests across 25 concurrent client workers against `POST /wh/stripe-hoodie`.

### 3.1 Metrics Summary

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
