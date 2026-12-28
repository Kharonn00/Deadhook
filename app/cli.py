"""Provide the DeadHook command-line interface for servers, workers, and tunnels.

This module starts API and worker processes, runs database migrations, verifies
server connectivity, and sends webhook payloads over WebSocket tunnels.
"""

import argparse
import asyncio
import base64
import ipaddress
import json
import logging
import os
import signal
import ssl
import sys
import time
from typing import Optional
from urllib.parse import quote, urlparse

import httpx
import websockets

from app import __version__
from app.services.response_body import read_raw_limited

# Hop-by-hop framing headers that must not be forwarded to the local target (L-18).
_CLI_HOP_BY_HOP_HEADERS = frozenset({
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
})

# Allowed HTTP methods when forwarding tunnel frames to the local target (L-18).
_CLI_ALLOWED_HTTP_METHODS = frozenset({
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "OPTIONS",
})

# Accommodates 1 MiB webhook payloads after base64 expansion (~1.33 MiB + JSON).
_CLI_WS_MAX_SIZE = 2 * 1024 * 1024


def _is_loopback_host(hostname: Optional[str]) -> bool:
    """Return True when hostname refers to a local loopback address."""
    if not hostname:
        return False
    h = hostname.strip().lower().strip("[]")
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _build_tunnel_ws_url(
    server_url: str,
    endpoint: str,
    mode: str,
    *,
    allow_insecure: bool = False,
) -> tuple[str, str]:
    """Build a safe WebSocket tunnel URL from a CLI --server argument.

    Defaults scheme-less non-localhost hosts to ``wss://`` and refuses plaintext
    ``ws://`` connections to non-loopback hosts unless ``allow_insecure=True``.

    Returns:
        Tuple of ``(ws_scheme, ws_url)``.
    """
    raw = (server_url or "").strip()
    if not raw:
        raise ValueError("Server URL must not be empty.")

    if "://" in raw:
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https", "ws", "wss"):
            raise ValueError(f"Unsupported tunnel server scheme: '{scheme}'.")
        ws_scheme = "wss" if scheme in ("https", "wss") else "ws"
        host = parsed.hostname
        ws_netloc = parsed.netloc
    else:
        parsed = urlparse(f"//{raw}")
        host = parsed.hostname
        ws_netloc = parsed.netloc
        ws_scheme = "ws" if _is_loopback_host(host) else "wss"

    if not ws_netloc or not host:
        raise ValueError(f"Invalid tunnel server URL: '{server_url}'.")

    if ws_scheme == "ws" and not _is_loopback_host(host) and not allow_insecure:
        raise ValueError(
            f"Refusing plaintext ws:// connection to non-loopback host '{host}'. "
            "Use https:// or wss://, or pass --insecure to override."
        )

    encoded_endpoint = quote(endpoint, safe="")
    ws_url = f"{ws_scheme}://{ws_netloc}/api/ws/tunnel/{encoded_endpoint}?mode={mode}"
    return ws_scheme, ws_url

# ANSI escape codes for terminal output.
CLR_RESET = "\033[0m"
CLR_BOLD = "\033[1m"
CLR_GREEN = "\033[32m"
CLR_YELLOW = "\033[33m"
CLR_RED = "\033[31m"
CLR_CYAN = "\033[36m"
CLR_GRAY = "\033[90m"


def print_banner(
    server_url: str,
    endpoint: str,
    forward_to: Optional[str],
    mode: str,
):
    """Print the tunnel CLI startup banner to stdout.

    Args:
        server_url: Base URL of the DeadHook server.
        endpoint: Target endpoint slug or identifier.
        forward_to: Local target URL, or None in monitor mode.
        mode: Tunnel operating mode (`forward` or `monitor`).
    """
    print(
        f"\n{CLR_BOLD}{CLR_CYAN}"
        f"================================================================="
        f"{CLR_RESET}"
    )
    print(f"{CLR_BOLD}🪝 DeadHook Developer Tunnel CLI v1.0{CLR_RESET}")
    print(
        f"{CLR_CYAN}"
        f"================================================================="
        f"{CLR_RESET}"
    )
    print(f"  {CLR_BOLD}Target Endpoint :{CLR_RESET} {endpoint}")
    print(f"  {CLR_BOLD}Tunnel Server   :{CLR_RESET} {server_url}")
    if forward_to:
        print(
            f"  {CLR_BOLD}Forwarding To   :{CLR_RESET} "
            f"{CLR_GREEN}{forward_to}{CLR_RESET}"
        )
    print(f"  {CLR_BOLD}Operating Mode  :{CLR_RESET} {mode.upper()}")
    print(
        f"{CLR_CYAN}"
        f"================================================================="
        f"{CLR_RESET}\n"
    )


def format_status(code: Optional[int]) -> str:
    """Format an HTTP status code with ANSI color codes.

    Args:
        code: HTTP status code, or None when delivery failed without a response.

    Returns:
        ANSI-colored status label string.
    """
    if code is None:
        return f"{CLR_RED}ERR{CLR_RESET}"
    if 200 <= code < 300:
        return f"{CLR_GREEN}HTTP {code}{CLR_RESET}"
    if 400 <= code < 500:
        return f"{CLR_YELLOW}HTTP {code}{CLR_RESET}"
    return f"{CLR_RED}HTTP {code}{CLR_RESET}"


async def forward_webhook(
    client: httpx.AsyncClient,
    forward_to: str,
    frame: dict,
    timeout_sec: float = 10.0,
) -> dict:
    """Send a received webhook payload to a local target server.

    Args:
        client: Reusable async HTTP client.
        forward_to: Local HTTP URL that receives the payload.
        frame: Decoded WebSocket event frame from the DeadHook server.
        timeout_sec: Request timeout limit in seconds.

    Returns:
        Delivery result frame dictionary for the DeadHook tunnel server.
    """
    delivery_id = frame.get("delivery_id")
    event_id = frame.get("event_id")
    http_method = str(frame.get("http_method", "POST") or "POST").strip().upper()
    if http_method not in _CLI_ALLOWED_HTTP_METHODS:
        return {
            "type": "delivery_result",
            "delivery_id": delivery_id,
            "status_code": None,
            "response_body": None,
            "error": f"Disallowed HTTP method: {http_method}",
            "latency_ms": 0.0,
        }

    raw_headers = frame.get("headers") or {}
    connection_nominated: set[str] = set()
    for k, v in raw_headers.items():
        if str(k).lower() == "connection" and isinstance(v, str):
            for tok in v.split(","):
                t_clean = tok.strip().lower()
                if t_clean:
                    connection_nominated.add(t_clean)

    # Delete hop-by-hop framing headers case-insensitively so the local server
    # reads its own host and recomputes body length.
    headers = {
        k: v
        for k, v in raw_headers.items()
        if str(k).lower() not in _CLI_HOP_BY_HOP_HEADERS
        and str(k).lower() not in connection_nominated
        and str(k).lower() != "accept-encoding"
    }
    # The response body is read raw, so ask the local server for no compression.
    headers["accept-encoding"] = "identity"
    query_params = dict(frame.get("query_params", {}))
    raw_b64 = frame.get("payload_base64", "")
    raw_payload = base64.b64decode(raw_b64) if raw_b64 else b""

    ts = time.strftime("%H:%M:%S")
    size_bytes = len(raw_payload)
    print(
        f"[{CLR_GRAY}{ts}{CLR_RESET}] {CLR_BOLD}Incoming:{CLR_RESET} "
        f"{CLR_CYAN}{event_id}{CLR_RESET} ({http_method}, {size_bytes} bytes)"
    )

    start_perf = time.perf_counter()
    status_code: Optional[int] = None
    resp_body: Optional[str] = None
    error_msg: Optional[str] = None

    try:
        async with client.stream(
            method=http_method,
            url=forward_to,
            headers=headers,
            params=query_params,
            content=raw_payload,
            timeout=timeout_sec,
        ) as response:
            status_code = response.status_code
            # Read raw bytes only. aiter_bytes() would decode an untrusted
            # Content-Encoding without a size limit.
            resp_bytes = await read_raw_limited(response, 4096)
            elapsed_ms = round((time.perf_counter() - start_perf) * 1000, 2)
            resp_body = resp_bytes.decode("utf-8", errors="replace") if resp_bytes else None
            print(
                f"           {CLR_BOLD}-> Local Target:{CLR_RESET} "
                f"{format_status(status_code)} in {elapsed_ms:.1f}ms"
            )
    except httpx.TimeoutException:
        elapsed_ms = round((time.perf_counter() - start_perf) * 1000, 2)
        error_msg = f"Local forward target timed out after {timeout_sec}s"
        print(
            f"           {CLR_BOLD}-> Local Target:{CLR_RESET} "
            f"{CLR_RED}TIMED OUT ({elapsed_ms:.1f}ms){CLR_RESET}"
        )
    except httpx.ConnectError as exc:
        elapsed_ms = round((time.perf_counter() - start_perf) * 1000, 2)
        error_msg = f"Connection refused by {forward_to}: {exc}"
        print(
            f"           {CLR_BOLD}-> Local Target:{CLR_RESET} "
            f"{CLR_RED}CONN REFUSED ({elapsed_ms:.1f}ms){CLR_RESET}"
        )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - start_perf) * 1000, 2)
        error_msg = f"Forwarding error: {str(exc)}"
        print(
            f"           {CLR_BOLD}-> Local Target:{CLR_RESET} "
            f"{CLR_RED}ERROR: {str(exc)}{CLR_RESET}"
        )

    return {
        "type": "delivery_result",
        "delivery_id": delivery_id,
        "status_code": status_code,
        "response_body": resp_body,
        "error": error_msg,
        "latency_ms": elapsed_ms,
    }


async def run_tunnel(
    server_url: str,
    endpoint: str,
    api_key: str,
    forward_to: Optional[str] = None,
    mode: str = "forward",
    timeout_sec: float = 10.0,
    verify_tls: bool = True,
    concurrency: int = 8,
):
    """Connect to the tunnel WebSocket stream and process incoming frames.

    Reconnects with exponential backoff on transient failures, and exits on
    authentication or policy rejections.

    Args:
        server_url: Base HTTP or WebSocket URL of the DeadHook server.
        endpoint: Endpoint slug or identifier to bind.
        api_key: DeadHook API key sent in the `X-API-Key` header.
        forward_to: Optional local target URL for `forward` mode.
        mode: Tunnel operating mode (`forward` or `monitor`).
        timeout_sec: Timeout limit in seconds for local delivery requests.
        verify_tls: Whether to verify TLS certificates for server and target calls.
    """
    # Convert the server base URL into a validated WebSocket tunnel URL (L-18).
    ws_scheme, ws_url = _build_tunnel_ws_url(
        server_url,
        endpoint,
        mode,
        allow_insecure=not verify_tls,
    )

    print_banner(server_url, endpoint, forward_to, mode)
    print(f"Connecting to DeadHook tunnel stream...")

    reconnect_delay = 1.0
    max_reconnect_delay = 15.0

    ws_connect_kwargs: dict = {
        "additional_headers": {"X-API-Key": api_key},
        "ping_interval": 20,
        "ping_timeout": 20,
        "open_timeout": 10,
        "max_size": _CLI_WS_MAX_SIZE,
    }
    # Disable TLS certificate verification only when the caller passes --insecure.
    if ws_scheme == "wss" and not verify_tls:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        ws_connect_kwargs["ssl"] = ssl_ctx

    async with httpx.AsyncClient(verify=verify_tls) as http_client:
        while True:
            try:
                async with websockets.connect(
                    ws_url,
                    **ws_connect_kwargs,
                ) as ws:
                    # Reset backoff delay after each successful connection.
                    reconnect_delay = 1.0
                    print(
                        f"{CLR_GREEN}✓ Connected successfully!{CLR_RESET} "
                        "Waiting for webhooks... (Press Ctrl+C to quit)\n"
                    )

                    _forward_sem = asyncio.Semaphore(max(1, min(int(concurrency), 50)))
                    _in_flight: set[asyncio.Task] = set()
                    _ws_send_lock = asyncio.Lock()

                    try:
                        async for message in ws:
                            try:
                                frame = json.loads(message)
                            except Exception:
                                continue

                            msg_type = frame.get("type")

                            if msg_type == "connected":
                                # Ignore the initial server handshake frame.
                                pass

                            elif msg_type == "webhook_event":
                                if forward_to and mode == "forward":
                                    async def _handle_forward(evt_frame: dict) -> None:
                                        async with _forward_sem:
                                            result_frame = await forward_webhook(
                                                http_client,
                                                forward_to,
                                                evt_frame,
                                                timeout_sec=timeout_sec,
                                            )
                                            async with _ws_send_lock:
                                                try:
                                                    await ws.send(json.dumps(result_frame))
                                                except Exception as send_exc:
                                                    print(
                                                        f"{CLR_YELLOW}Failed to send delivery result "
                                                        f"(tunnel closed: {send_exc}){CLR_RESET}"
                                                    )

                                    task = asyncio.create_task(_handle_forward(frame))
                                    _in_flight.add(task)
                                    task.add_done_callback(_in_flight.discard)

                            elif msg_type == "event_monitored":
                                ts = time.strftime("%H:%M:%S")
                                data = frame.get("data", {})
                                evt_id = data.get("event_id")
                                status = data.get("status")
                                code = data.get("status_code")
                                lat = data.get("latency_ms", 0)
                                print(
                                    f"[{CLR_GRAY}{ts}{CLR_RESET}] "
                                    f"{CLR_CYAN}[MONITOR]{CLR_RESET} "
                                    f"Event {evt_id}: {status} "
                                    f"({format_status(code)}, {lat:.1f}ms)"
                                )
                    finally:
                        for task in list(_in_flight):
                            task.cancel()
                        if _in_flight:
                            await asyncio.gather(*_in_flight, return_exceptions=True)

                    # An ended iteration with close code 1000 means the server
                    # replaced this session with a newer one. Reconnecting
                    # would evict the newer session in an endless loop.
                    if getattr(ws, "close_code", None) == 1000:
                        print(
                            f"\n{CLR_YELLOW}Tunnel session closed by server (WS 1000): "
                            f"{getattr(ws, 'close_reason', '') or 'Replaced by new tunnel session'}"
                            f"{CLR_RESET}"
                        )
                        return

            except websockets.exceptions.ConnectionClosedOK as err:
                rcvd = getattr(err, "rcvd", None)
                if rcvd is not None and rcvd.code == 1000:
                    print(
                        f"\n{CLR_YELLOW}Tunnel session closed by server (WS 1000): "
                        f"{rcvd.reason or 'Replaced by new tunnel session'}"
                        f"{CLR_RESET}"
                    )
                    return
                print(
                    f"{CLR_YELLOW}Tunnel connection lost. "
                    f"Reconnecting in {reconnect_delay:.1f}s...{CLR_RESET}"
                )
            except websockets.exceptions.InvalidStatus as err:
                status_code = getattr(getattr(err, "response", None), "status_code", None)
                if status_code in (401, 403, 404, 4003, 4004):
                    print(
                        f"\n{CLR_RED}Authentication or Permission Error "
                        f"(HTTP {status_code}){CLR_RESET}"
                    )
                    print("Check your DeadHook API key and endpoint slug.")
                    return
                print(
                    f"{CLR_YELLOW}Connection rejected (HTTP {status_code}). "
                    f"Retrying in {reconnect_delay:.1f}s...{CLR_RESET}"
                )
            except websockets.exceptions.InvalidStatusCode as err:
                # Legacy websockets<14 fallback
                if err.status_code in (401, 403, 404, 4003, 4004):
                    print(
                        f"\n{CLR_RED}Authentication or Permission Error "
                        f"(HTTP {err.status_code}){CLR_RESET}"
                    )
                    print("Check your DeadHook API key and endpoint slug.")
                    return
                print(
                    f"{CLR_YELLOW}Connection rejected (HTTP {err.status_code}). "
                    f"Retrying in {reconnect_delay:.1f}s...{CLR_RESET}"
                )
            except (
                websockets.exceptions.ConnectionClosedError,
                ConnectionResetError,
            ) as err:
                # Exit without retrying on WebSocket close 1008 to avoid reconnecting
                # with invalid credentials.
                if (
                    isinstance(err, websockets.exceptions.ConnectionClosedError)
                    and getattr(err, "rcvd", None)
                    and err.rcvd.code == 1008
                ):
                    reason = (
                        err.rcvd.reason
                        or "Policy violation / authentication failed"
                    )
                    print(
                        f"\n{CLR_RED}Authentication or Policy Error (WS 1008): "
                        f"{reason}{CLR_RESET}"
                    )
                    print("Check your DeadHook API key and endpoint slug.")
                    return
                print(
                    f"{CLR_YELLOW}Tunnel connection lost. "
                    f"Reconnecting in {reconnect_delay:.1f}s...{CLR_RESET}"
                )
            except Exception as exc:
                print(
                    f"{CLR_YELLOW}Tunnel disconnected ({exc}). "
                    f"Reconnecting in {reconnect_delay:.1f}s...{CLR_RESET}"
                )

            # Wait and apply exponential backoff (1.5x) up to the 15-second limit.
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 1.5, max_reconnect_delay)


async def ping_server(server_url: str) -> bool:
    """Verify connectivity and latency to a DeadHook server.

    Args:
        server_url: Base URL of the DeadHook server.

    Returns:
        True when the server returns HTTP 200; otherwise False.
    """
    url = f"{server_url.rstrip('/')}/healthz"
    print(f"Pinging DeadHook server at {CLR_CYAN}{url}{CLR_RESET}...")
    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
            async with client.stream("GET", url) as resp:
                latency_ms = (time.perf_counter() - start) * 1000
                if resp.status_code == 200:
                    print(
                        f"{CLR_GREEN}DeadHook server online{CLR_RESET} "
                        f"(HTTP {resp.status_code}, {latency_ms:.1f}ms)"
                    )
                    return True
                print(
                    f"{CLR_YELLOW}DeadHook server returned "
                    f"HTTP {resp.status_code}{CLR_RESET} ({latency_ms:.1f}ms)"
                )
                return False
    except Exception as exc:
        print(f"{CLR_RED}DeadHook server unreachable: {exc}{CLR_RESET}")
        return False


def _resolve_default_port() -> int:
    """Return the default listen port from environment variables or fallback.

    Reads `PORT` first, then `APP_PORT`, and falls back to `8000`.

    Returns:
        Valid TCP port number between 1 and 65535.
    """
    # Prioritize platform PORT over APP_PORT, and ignore non-numeric or invalid ports.
    for env_name in ("PORT", "APP_PORT"):
        raw = os.getenv(env_name, "").strip()
        if not raw:
            continue
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            continue
    return 8000


def build_cli_parser() -> argparse.ArgumentParser:
    """Create the DeadHook CLI argument parser with all subcommands.

    Returns:
        Configured `argparse.ArgumentParser` instance.
    """
    default_port = _resolve_default_port()
    parser = argparse.ArgumentParser(
        prog="deadhook",
        description="DeadHook Developer CLI: Tunnel live webhooks to localhost.",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"deadhook {__version__}",
        help="Show DeadHook version and exit.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcommand: listen
    listen_p = subparsers.add_parser(
        "listen",
        help="Forward live webhooks to a local URL.",
    )
    listen_p.add_argument(
        "-e",
        "--endpoint",
        required=True,
        help="Endpoint slug or ID.",
    )
    listen_p.add_argument(
        "-f",
        "--forward-to",
        required=True,
        help="Local URL (e.g. http://localhost:3000/webhook).",
    )
    listen_p.add_argument(
        "-k",
        "--key",
        default=os.getenv("DEADHOOK_API_KEY"),
        help="API Key (or env DEADHOOK_API_KEY).",
    )
    listen_p.add_argument(
        "-s",
        "--server",
        default=os.getenv("DEADHOOK_SERVER_URL", "http://localhost:8000"),
        help="DeadHook Server URL.",
    )
    listen_p.add_argument(
        "-t",
        "--timeout",
        type=float,
        default=10.0,
        help="Local request timeout in seconds.",
    )
    listen_p.add_argument(
        "--insecure",
        action="store_true",
        help="Allow untrusted or self-signed TLS certificates.",
    )
    listen_p.add_argument(
        "-c",
        "--concurrency",
        type=int,
        default=8,
        help="Maximum concurrent local forwarding requests (default: 8).",
    )

    # Subcommand: tail
    tail_p = subparsers.add_parser(
        "tail",
        help="Monitor live webhooks without forwarding.",
    )
    tail_p.add_argument(
        "-e",
        "--endpoint",
        required=True,
        help="Endpoint slug or ID.",
    )
    tail_p.add_argument(
        "-k",
        "--key",
        default=os.getenv("DEADHOOK_API_KEY"),
        help="API Key (or env DEADHOOK_API_KEY).",
    )
    tail_p.add_argument(
        "-s",
        "--server",
        default=os.getenv("DEADHOOK_SERVER_URL", "http://localhost:8000"),
        help="DeadHook Server URL.",
    )
    tail_p.add_argument(
        "--insecure",
        action="store_true",
        help="Allow untrusted or self-signed TLS certificates.",
    )

    # Subcommand: server
    server_p = subparsers.add_parser(
        "server",
        help="Start the DeadHook API and web console server (unified mode).",
    )
    server_p.add_argument(
        "-H",
        "--host",
        default="0.0.0.0",
        help="Host interface to bind (default: 0.0.0.0).",
    )
    server_p.add_argument(
        "-p",
        "--port",
        type=int,
        default=default_port,
        help="Port to bind (default: PORT, APP_PORT, or 8000).",
    )
    server_p.add_argument(
        "-r",
        "--reload",
        action="store_true",
        help="Enable automatic file reload.",
    )
    server_p.add_argument(
        "-w",
        "--workers",
        type=int,
        default=1,
        help="Number of worker processes (default: 1).",
    )

    # Subcommand: api
    api_p = subparsers.add_parser(
        "api",
        help=(
            "Start the DeadHook API and ingest server "
            "(decoupled, no background workers)."
        ),
    )
    api_p.add_argument(
        "-H",
        "--host",
        default="0.0.0.0",
        help="Host interface to bind (default: 0.0.0.0).",
    )
    api_p.add_argument(
        "-p",
        "--port",
        type=int,
        default=default_port,
        help="Port to bind (default: PORT, APP_PORT, or 8000).",
    )
    api_p.add_argument(
        "-r",
        "--reload",
        action="store_true",
        help="Enable automatic file reload.",
    )
    api_p.add_argument(
        "-w",
        "--workers",
        type=int,
        default=1,
        help="Number of web concurrency processes (default: 1).",
    )

    # Subcommand: worker
    worker_p = subparsers.add_parser(
        "worker",
        help="Start the DeadHook background delivery worker daemon.",
    )
    worker_p.add_argument(
        "-b",
        "--batch-size",
        type=int,
        default=None,
        help="Batch size for queue dequeue and retry sweep.",
    )
    worker_p.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help="Worker polling interval in seconds.",
    )
    worker_p.add_argument(
        "--metrics-port",
        type=int,
        default=None,
        help="Expose worker Prometheus metrics on this port.",
    )

    # Subcommand: ping
    ping_p = subparsers.add_parser(
        "ping",
        help="Check connectivity to a DeadHook server.",
    )
    ping_p.add_argument(
        "-s",
        "--server",
        default=os.getenv("DEADHOOK_SERVER_URL", "http://localhost:8000"),
        help="DeadHook Server URL.",
    )

    # Subcommand: db
    db_p = subparsers.add_parser("db", help="Manage database schema migrations.")
    db_sub = db_p.add_subparsers(dest="db_action", required=True)
    db_sub.add_parser("upgrade", help="Run pending database migrations to head.")
    db_sub.add_parser(
        "current",
        help="Display the current database migration revision.",
    )

    return parser


def main(args: Optional[list[str]] = None):
    """Parse CLI arguments and run the selected DeadHook subcommand.

    Args:
        args: Optional list of command-line arguments. Defaults to `sys.argv[1:]`.
    """
    parser = build_cli_parser()
    parsed_args = parser.parse_args(args)

    if parsed_args.command in ("server", "api"):
        import uvicorn

        # Export process-mode variable before Uvicorn imports app.main.
        process_mode = "server" if parsed_args.command == "server" else "api"
        os.environ["PROCESS_MODE"] = process_mode

        title = (
            "DeadHook unified server (API + Worker)"
            if process_mode == "server"
            else "DeadHook API server (ingest only)"
        )
        print(
            f"\n{CLR_BOLD}{CLR_CYAN}Starting {title} on "
            f"http://{parsed_args.host}:{parsed_args.port}...{CLR_RESET}\n"
        )
        uvicorn_kwargs = {
            "host": parsed_args.host,
            "port": parsed_args.port,
            "reload": parsed_args.reload,
            "ws_max_size": 65536,
            "proxy_headers": False,
        }
        # Omit workers when reload is enabled because Uvicorn rejects both together.
        if parsed_args.workers and parsed_args.workers > 1 and not parsed_args.reload:
            os.environ["WEB_CONCURRENCY"] = str(parsed_args.workers)
            uvicorn_kwargs["workers"] = parsed_args.workers
        uvicorn.run("app.main:app", **uvicorn_kwargs)
        return

    if parsed_args.command == "worker":
        os.environ["PROCESS_MODE"] = "worker"
        from app.services.worker import run_worker_daemon

        print(
            f"\n{CLR_BOLD}{CLR_CYAN}"
            f"Starting DeadHook background worker daemon...{CLR_RESET}\n"
        )
        try:
            asyncio.run(
                run_worker_daemon(
                    batch_size=parsed_args.batch_size,
                    poll_interval=parsed_args.poll_interval,
                    metrics_port=parsed_args.metrics_port,
                )
            )
        except KeyboardInterrupt:
            print(f"\n{CLR_BOLD}DeadHook worker daemon stopped. Goodbye!{CLR_RESET}")
            sys.exit(0)
        return

    if parsed_args.command == "ping":
        success = asyncio.run(ping_server(parsed_args.server))
        if not success:
            sys.exit(1)
        return

    if parsed_args.command == "db":
        from alembic.config import Config
        from alembic import command
        from pathlib import Path

        ini_path = Path(__file__).resolve().parent.parent / "alembic.ini"
        cfg = Config(str(ini_path))
        if parsed_args.db_action == "upgrade":
            print(f"\n{CLR_BOLD}{CLR_CYAN}Running database migrations...{CLR_RESET}")
            command.upgrade(cfg, "head")
            print(f"{CLR_BOLD}{CLR_GREEN}Database schema is up to date.{CLR_RESET}\n")
        elif parsed_args.db_action == "current":
            command.current(cfg)
        return

    api_key = parsed_args.key
    if not api_key:
        print(f"{CLR_RED}Error: API key is required.{CLR_RESET}")
        print(
            "Provide --key <dh_live_...> or set DEADHOOK_API_KEY environment variable."
        )
        sys.exit(1)

    mode = "forward" if parsed_args.command == "listen" else "monitor"
    forward_to = getattr(parsed_args, "forward_to", None)
    timeout_sec = getattr(parsed_args, "timeout", 10.0)

    tunnel_kwargs = {
        "server_url": parsed_args.server,
        "endpoint": parsed_args.endpoint,
        "api_key": api_key,
        "forward_to": forward_to,
        "mode": mode,
        "timeout_sec": timeout_sec,
    }
    if getattr(parsed_args, "insecure", False):
        tunnel_kwargs["verify_tls"] = False
    if parsed_args.command == "listen" and getattr(parsed_args, "concurrency", 8) != 8:
        tunnel_kwargs["concurrency"] = parsed_args.concurrency

    try:
        asyncio.run(run_tunnel(**tunnel_kwargs))
    except ValueError as exc:
        print(f"{CLR_RED}Error: {exc}{CLR_RESET}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{CLR_BOLD}DeadHook tunnel closed. Goodbye!{CLR_RESET}")
        sys.exit(0)


if __name__ == "__main__":
    main()
