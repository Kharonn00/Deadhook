"""High-Concurrency Load and Ingress Benchmark Tool for DeadHook.

This module measures the ingress throughput and latency profile of DeadHook.
It tests compliance with the service level objective (< 15ms response time).
"""

import argparse
import asyncio
import json
import math
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

# Ensure repository root is on Python path
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from simulation.traffic_generator import (
    build_webhook_request,
    compute_github_signature,
    compute_shopify_signature,
    compute_stripe_signature,
    generate_github_event,
    generate_shopify_event,
    generate_stripe_event,
)


@dataclass
class RequestRecord:
    """Store the result of one HTTP request."""

    index: int
    status_code: int
    latency_ms: float
    error: Optional[str] = None


@dataclass
class BenchmarkSummary:
    """Store the calculated metrics of the benchmark run."""

    target_url: str
    provider: str
    total_requests: int
    concurrency: int
    target_rate_rps: Optional[float]
    elapsed_seconds: float
    achieved_rps: float
    status_counts: Dict[str, int]
    error_counts: Dict[str, int]
    latency_min_ms: float
    latency_mean_ms: float
    latency_median_ms: float
    latency_p75_ms: float
    latency_p90_ms: float
    latency_p95_ms: float
    latency_p99_ms: float
    latency_p999_ms: float
    latency_max_ms: float
    latency_stddev_ms: float
    slo_threshold_ms: float
    slo_compliant_count: int
    slo_compliance_rate_pct: float
    slo_passed: bool


def calculate_percentile(sorted_values: List[float], percentile: float) -> float:
    """Calculate the value at a specified percentile using linear interpolation.

    Args:
        sorted_values: List of numbers sorted in ascending order.
        percentile: Float between 0.0 and 100.0.

    Returns:
        Interpolated percentile value.
    """
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]

    k = (len(sorted_values) - 1) * (percentile / 100.0)
    floor_idx = math.floor(k)
    ceil_idx = math.ceil(k)

    if floor_idx == ceil_idx:
        return sorted_values[int(k)]

    weight = k - floor_idx
    return (1.0 - weight) * sorted_values[floor_idx] + weight * sorted_values[ceil_idx]


def compute_statistics(
    records: List[RequestRecord],
    target_url: str,
    provider: str,
    concurrency: int,
    target_rate_rps: Optional[float],
    elapsed_seconds: float,
    slo_threshold_ms: float,
) -> BenchmarkSummary:
    """Compute performance metrics from collected request records.

    Args:
        records: List of all recorded request results.
        target_url: URL evaluated.
        provider: Provider payload type.
        concurrency: Concurrency worker count.
        target_rate_rps: Target rate limit.
        elapsed_seconds: Total wall clock duration.
        slo_threshold_ms: Target maximum latency in milliseconds.

    Returns:
        Populated BenchmarkSummary instance.
    """
    total = len(records)
    if total == 0 or elapsed_seconds <= 0:
        return BenchmarkSummary(
            target_url=target_url,
            provider=provider,
            total_requests=0,
            concurrency=concurrency,
            target_rate_rps=target_rate_rps,
            elapsed_seconds=elapsed_seconds,
            achieved_rps=0.0,
            status_counts={},
            error_counts={},
            latency_min_ms=0.0,
            latency_mean_ms=0.0,
            latency_median_ms=0.0,
            latency_p75_ms=0.0,
            latency_p90_ms=0.0,
            latency_p95_ms=0.0,
            latency_p99_ms=0.0,
            latency_p999_ms=0.0,
            latency_max_ms=0.0,
            latency_stddev_ms=0.0,
            slo_threshold_ms=slo_threshold_ms,
            slo_compliant_count=0,
            slo_compliance_rate_pct=0.0,
            slo_passed=False,
        )

    status_counts: Dict[str, int] = {}
    error_counts: Dict[str, int] = {}
    latencies: List[float] = []
    slo_compliant_count = 0

    for r in records:
        key = str(r.status_code) if r.status_code > 0 else "CONNECTION_ERROR"
        status_counts[key] = status_counts.get(key, 0) + 1

        if r.error:
            error_counts[r.error] = error_counts.get(r.error, 0) + 1

        latencies.append(r.latency_ms)

        # SLO requires HTTP 202 Accepted and response time <= slo_threshold_ms
        if r.status_code == 202 and r.latency_ms <= slo_threshold_ms:
            slo_compliant_count += 1

    latencies.sort()
    count = len(latencies)
    mean_val = sum(latencies) / count
    variance = sum((x - mean_val) ** 2 for x in latencies) / count
    stddev_val = math.sqrt(variance)

    achieved_rps = total / elapsed_seconds
    compliance_pct = (slo_compliant_count / total) * 100.0
    p95_val = calculate_percentile(latencies, 95.0)
    slo_passed = (p95_val <= slo_threshold_ms) and (status_counts.get("202", 0) / total >= 0.99)

    return BenchmarkSummary(
        target_url=target_url,
        provider=provider,
        total_requests=total,
        concurrency=concurrency,
        target_rate_rps=target_rate_rps,
        elapsed_seconds=elapsed_seconds,
        achieved_rps=achieved_rps,
        status_counts=status_counts,
        error_counts=error_counts,
        latency_min_ms=latencies[0],
        latency_mean_ms=mean_val,
        latency_median_ms=calculate_percentile(latencies, 50.0),
        latency_p75_ms=calculate_percentile(latencies, 75.0),
        latency_p90_ms=calculate_percentile(latencies, 90.0),
        latency_p95_ms=p95_val,
        latency_p99_ms=calculate_percentile(latencies, 99.0),
        latency_p999_ms=calculate_percentile(latencies, 99.9),
        latency_max_ms=latencies[-1],
        latency_stddev_ms=stddev_val,
        slo_threshold_ms=slo_threshold_ms,
        slo_compliant_count=slo_compliant_count,
        slo_compliance_rate_pct=compliance_pct,
        slo_passed=slo_passed,
    )


def print_summary_table(summary: BenchmarkSummary) -> None:
    """Print the benchmark report to the console using a structured text table.

    Args:
        summary: Computed summary metrics.
    """
    line = "=" * 70
    subline = "-" * 70

    print("\n" + line)
    print(" DEADHOOK INGRESS LOAD & LATENCY BENCHMARK REPORT")
    print(line)
    print(f" Target Endpoint URL : {summary.target_url}")
    print(f" Webhook Provider     : {summary.provider.upper()}")
    print(f" Total Requests Sent  : {summary.total_requests:,}")
    print(f" Concurrency Workers  : {summary.concurrency}")
    if summary.target_rate_rps:
        print(f" Target Rate Limit    : {summary.target_rate_rps:,.1f} req/sec")
    else:
        print(" Target Rate Limit    : Uncapped (Maximum Concurrency)")
    print(f" Total Test Duration  : {summary.elapsed_seconds:.3f} seconds")
    print(f" Achieved Throughput  : {summary.achieved_rps:,.2f} req/sec")

    print(subline)
    print(" HTTP RESPONSE STATUS CODES")
    print(subline)
    for code, cnt in sorted(summary.status_counts.items()):
        pct = (cnt / summary.total_requests) * 100.0 if summary.total_requests else 0.0
        label = "Accepted (Buffered)" if code == "202" else "Other"
        if code == "429":
            label = "Rate Limited"
        elif code == "401":
            label = "Unauthorized (HMAC Failure)"
        elif code == "CONNECTION_ERROR":
            label = "Connection Dropped"
        print(f"  HTTP {code:<18} : {cnt:>6,}  ({pct:>5.1f}%)  [{label}]")

    if summary.error_counts:
        print(subline)
        print(" CLIENT EXCEPTIONS")
        print(subline)
        for err_name, cnt in summary.error_counts.items():
            print(f"  {err_name:<23} : {cnt:>6,}")

    print(subline)
    print(" LATENCY DISTRIBUTION (INGRESS ACKNOWLEDGEMENT)")
    print(subline)
    print(f"  Minimum Latency    : {summary.latency_min_ms:>8.2f} ms")
    print(f"  Mean Latency       : {summary.latency_mean_ms:>8.2f} ms")
    print(f"  Median (p50)       : {summary.latency_median_ms:>8.2f} ms")
    print(f"  75th Percentile    : {summary.latency_p75_ms:>8.2f} ms")
    print(f"  90th Percentile    : {summary.latency_p90_ms:>8.2f} ms")
    print(f"  95th Percentile    : {summary.latency_p95_ms:>8.2f} ms")
    print(f"  99th Percentile    : {summary.latency_p99_ms:>8.2f} ms")
    print(f"  99.9th Percentile  : {summary.latency_p999_ms:>8.2f} ms")
    print(f"  Maximum Latency    : {summary.latency_max_ms:>8.2f} ms")
    print(f"  Standard Deviation : {summary.latency_stddev_ms:>8.2f} ms")

    print(subline)
    print(f" SERVICE LEVEL OBJECTIVE (SLO: p95 <= {summary.slo_threshold_ms:.1f} ms)")
    print(subline)
    print(f"  Target Threshold   : <= {summary.slo_threshold_ms:.1f} ms")
    print(f"  Compliant Requests : {summary.slo_compliant_count:,} / {summary.total_requests:,}")
    print(f"  Compliance Rate    : {summary.slo_compliance_rate_pct:.2f}%")

    if summary.slo_passed:
        verdict = "[PASS] INGRESS MEETS < 15MS SLO"
    else:
        verdict = "[FAIL] INGRESS EXCEEDED SLO OR EXPERIENCED LOSS"

    print(f"  Verdict            : {verdict}")
    print(line + "\n")


async def execute_request(
    client: httpx.AsyncClient,
    url: str,
    payload_bytes: bytes,
    headers: Dict[str, str],
    index: int,
) -> RequestRecord:
    """Send one webhook request and record timing accurately.

    Args:
        client: HTTP client instance with keep-alive pooling.
        url: Destination ingest endpoint URL.
        payload_bytes: Raw payload byte content.
        headers: Request headers including signature.
        index: Request index number.

    Returns:
        Populated RequestRecord.
    """
    t0 = time.perf_counter()
    try:
        response = await client.post(url, content=payload_bytes, headers=headers)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return RequestRecord(
            index=index,
            status_code=response.status_code,
            latency_ms=latency_ms,
            error=None,
        )
    except httpx.TimeoutException:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return RequestRecord(
            index=index,
            status_code=0,
            latency_ms=latency_ms,
            error="Timeout",
        )
    except httpx.ConnectError:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return RequestRecord(
            index=index,
            status_code=0,
            latency_ms=latency_ms,
            error="ConnectError",
        )
    except Exception as exc:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return RequestRecord(
            index=index,
            status_code=0,
            latency_ms=latency_ms,
            error=type(exc).__name__,
        )


async def worker_loop(
    worker_id: int,
    queue: asyncio.Queue,
    client: httpx.AsyncClient,
    url: str,
    provider: str,
    secret: str,
    event_type: Optional[str],
    records: List[RequestRecord],
    progress_interval: int,
    total_requests: int,
    pacer_queue: Optional[asyncio.Queue] = None,
) -> None:
    """Worker task that consumes requests from the task queue.

    Args:
        worker_id: Numerical worker identifier.
        queue: Work queue containing request index integers.
        client: Shared HTTP client instance.
        url: Target URL.
        provider: Provider name.
        secret: Cryptographic signature secret.
        event_type: Event type string.
        records: Destination list for request measurements.
        progress_interval: Step count for console progress updates.
        total_requests: Total planned requests.
        pacer_queue: Optional token queue for rate limiting.
    """
    while True:
        try:
            req_idx = queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        # If rate pacing is active, wait for a token
        if pacer_queue is not None:
            await pacer_queue.get()
            pacer_queue.task_done()

        # Build fresh payload and signature
        # A fresh payload gives every event a unique ID. Reuse could make the
        # target treat two requests as the same event.
        payload_bytes, headers = build_webhook_request(
            provider=provider,
            event_type=event_type,
            secret=secret,
        )

        record = await execute_request(
            client=client,
            url=url,
            payload_bytes=payload_bytes,
            headers=headers,
            index=req_idx,
        )
        records.append(record)
        queue.task_done()

        completed = len(records)
        if completed % progress_interval == 0 or completed == total_requests:
            pct = (completed / total_requests) * 100.0
            print(f"  [Progress] {completed:>6,} / {total_requests:,} requests completed ({pct:>5.1f}%)")


async def rate_pacer(
    pacer_queue: asyncio.Queue,
    target_rps: float,
    total_tokens: int,
) -> None:
    """Produce rate limiter tokens at a constant rate.

    Args:
        pacer_queue: Destination queue for tokens.
        target_rps: Target tokens per second.
        total_tokens: Total tokens to emit.
    """
    interval = 1.0 / target_rps
    start_time = time.perf_counter()

    for i in range(total_tokens):
        await pacer_queue.put(True)
        # The pacer schedules each token against absolute time. A delay behind
        # the schedule shortens the next sleep, so load bursts cause no drift.
        expected_time = start_time + (i + 1) * interval
        now = time.perf_counter()
        sleep_duration = expected_time - now
        if sleep_duration > 0.0005:
            await asyncio.sleep(sleep_duration)


async def run_benchmark(
    url: str,
    total_requests: int,
    concurrency: int,
    rate_limit_rps: Optional[float],
    provider: str,
    secret: str,
    event_type: Optional[str],
    timeout_sec: float,
    slo_threshold_ms: float,
    output_json_path: Optional[str] = None,
) -> BenchmarkSummary:
    """Execute the benchmark suite and compute metrics.

    Args:
        url: Webhook ingest endpoint URL.
        total_requests: Total number of requests.
        concurrency: Number of concurrent worker coroutines.
        rate_limit_rps: Optional rate cap in requests per second.
        provider: Provider identifier (stripe, shopify, github, generic).
        secret: Signing secret token.
        event_type: Optional specific event type string.
        timeout_sec: Request timeout in seconds.
        slo_threshold_ms: Maximum latency target for the SLO.
        output_json_path: Optional file path to export JSON metrics.

    Returns:
        BenchmarkSummary containing performance metrics.
    """
    print("\n" + "=" * 70)
    print(" INITIALIZING DEADHOOK HIGH-CONCURRENCY BENCHMARK")
    print("=" * 70)
    print(f" Target URL       : {url}")
    print(f" Provider         : {provider}")
    print(f" Total Requests   : {total_requests:,}")
    print(f" Concurrency      : {concurrency}")
    if rate_limit_rps and rate_limit_rps > 0:
        print(f" Rate Pacing      : {rate_limit_rps:,.1f} requests/second")
    else:
        print(" Rate Pacing      : None (Burst Mode)")
    print(f" Per-Req Timeout  : {timeout_sec:.1f}s")
    print(f" SLO Threshold    : <= {slo_threshold_ms:.1f}ms")
    print("=" * 70)

    # Prepare request queue
    queue: asyncio.Queue = asyncio.Queue()
    for i in range(total_requests):
        queue.put_nowait(i)

    # Optional rate pacer queue
    pacer_queue: Optional[asyncio.Queue] = None
    pacer_task: Optional[asyncio.Task] = None
    if rate_limit_rps and rate_limit_rps > 0:
        # The bounded token queue makes the pacer wait when workers fall
        # behind. The queue then never holds more than two tokens per worker.
        pacer_queue = asyncio.Queue(maxsize=concurrency * 2)
        pacer_task = asyncio.create_task(
            rate_pacer(pacer_queue, rate_limit_rps, total_requests)
        )

    records: List[RequestRecord] = []
    progress_interval = max(1, total_requests // 10)

    # Create connection pool limits to avoid client socket exhaustion
    pool_limits = httpx.Limits(
        max_connections=concurrency + 50,
        max_keepalive_connections=concurrency + 50,
        keepalive_expiry=30.0,
    )
    timeout = httpx.Timeout(timeout_sec, connect=5.0)

    t_start = time.perf_counter()

    async with httpx.AsyncClient(limits=pool_limits, timeout=timeout) as client:
        # Launch workers
        # One worker per queued request caps the task count. It also prevents
        # idle workers when the request total is below the concurrency limit.
        worker_count = min(concurrency, total_requests)
        workers = [
            asyncio.create_task(
                worker_loop(
                    worker_id=w_id,
                    queue=queue,
                    client=client,
                    url=url,
                    provider=provider,
                    secret=secret,
                    event_type=event_type,
                    records=records,
                    progress_interval=progress_interval,
                    total_requests=total_requests,
                    pacer_queue=pacer_queue,
                )
            )
            for w_id in range(worker_count)
        ]

        await asyncio.gather(*workers)

    elapsed = time.perf_counter() - t_start

    # Workers drain the token queue before they stop. A cancel here only
    # reaches a pacer that still holds tokens after an early worker failure.
    if pacer_task is not None and not pacer_task.done():
        pacer_task.cancel()

    # Calculate summary metrics
    summary = compute_statistics(
        records=records,
        target_url=url,
        provider=provider,
        concurrency=concurrency,
        target_rate_rps=rate_limit_rps,
        elapsed_seconds=elapsed,
        slo_threshold_ms=slo_threshold_ms,
    )

    print_summary_table(summary)

    # Export JSON if requested
    if output_json_path:
        out_file = Path(output_json_path).resolve()
        out_file.parent.mkdir(parents=True, exist_ok=True)
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(asdict(summary), f, indent=2)
        print(f" [Export] Metrics saved to: {out_file}\n")

    return summary


def parse_arguments() -> argparse.Namespace:
    """Parse command line parameters."""
    parser = argparse.ArgumentParser(
        description="DeadHook High-Concurrency Load and Ingress Latency Benchmark"
    )
    parser.add_argument(
        "--url",
        type=str,
        default="http://localhost:8000/wh/stripe-hoodie",
        help="Target ingest endpoint URL (default: http://localhost:8000/wh/stripe-hoodie)",
    )
    parser.add_argument(
        "--requests",
        "-n",
        type=int,
        default=500,
        help="Total number of requests to execute (default: 500)",
    )
    parser.add_argument(
        "--concurrency",
        "-c",
        type=int,
        default=50,
        help="Number of concurrent worker coroutines (default: 50)",
    )
    parser.add_argument(
        "--rate-limit",
        "-r",
        type=float,
        default=0.0,
        help="Target requests per second (default: 0 = unthrottled burst)",
    )
    parser.add_argument(
        "--provider",
        type=str,
        default="stripe",
        choices=["stripe", "shopify", "github", "generic"],
        help="Webhook payload provider type (default: stripe)",
    )
    parser.add_argument(
        "--secret",
        type=str,
        default="whsec_test_secret_12345",
        help="HMAC signing secret (default: whsec_test_secret_12345)",
    )
    parser.add_argument(
        "--event-type",
        type=str,
        default=None,
        help="Optional webhook event type (e.g. charge.succeeded, orders/create)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Per-request timeout in seconds (default: 10.0)",
    )
    parser.add_argument(
        "--slo-ms",
        type=float,
        default=15.0,
        help="Target Service Level Objective latency in milliseconds (default: 15.0)",
    )
    parser.add_argument(
        "--output-json",
        type=str,
        default=None,
        help="Optional path to output raw JSON metrics summary",
    )
    return parser.parse_args()


def main() -> None:
    """Entry point for command line execution."""
    args = parse_arguments()
    # A rate limit of 0 means uncapped, so the run passes no pacer task.
    rate_limit = args.rate_limit if args.rate_limit > 0 else None

    asyncio.run(
        run_benchmark(
            url=args.url,
            total_requests=args.requests,
            concurrency=args.concurrency,
            rate_limit_rps=rate_limit,
            provider=args.provider,
            secret=args.secret,
            event_type=args.event_type,
            timeout_sec=args.timeout,
            slo_threshold_ms=args.slo_ms,
            output_json_path=args.output_json,
        )
    )


if __name__ == "__main__":
    main()
