"""Mock downstream target with chaos modes for DeadHook delivery testing.

This FastAPI app stands in for a customer's target endpoint. It receives
deliveries from the DeadHook dispatcher and answers with a status code that
the selected chaos mode controls. Operators switch modes from the console
page or the admin endpoints. The state lives in memory and resets on every
server restart.
"""

import asyncio
from html import escape as html_escape
import logging
import os
import random
import time
from collections import deque
from enum import Enum
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [HoodieStore]: %(message)s",
)
logger = logging.getLogger("hoodie_store")


class ChaosMode(str, Enum):
    """Downstream failure classes that the mock endpoint can simulate.

    Each mode drives one dispatcher code path: 200 for delivery, 503 and 429
    for retry with backoff, a slow body for timeout handling, and 400 for
    an immediate move to the dead-letter queue.
    """

    HEALTHY = "healthy"
    REBOOTING = "rebooting"
    RATE_LIMITED = "rate_limited"
    SLOW = "slow"
    BAD_REQUEST = "bad_request"
    FLAKY = "flaky"


class StoreState:
    """Manages the in-memory state of the mock hoodie store."""

    def __init__(self, max_history: int = 500) -> None:
        self.mode: ChaosMode = ChaosMode.HEALTHY
        self.total_received: int = 0
        self.total_succeeded: int = 0
        self.total_failed: int = 0
        self.recent_orders: deque = deque(maxlen=max_history)

    def record_attempt(
        self,
        event_id: Optional[str],
        status_code: int,
        details: Dict[str, Any],
    ) -> None:
        """Record the attempt in memory."""
        self.total_received += 1
        if 200 <= status_code < 300:
            self.total_succeeded += 1
        else:
            self.total_failed += 1

        self.recent_orders.appendleft(
            {
                "timestamp": time.time(),
                "event_id": event_id,
                "status_code": status_code,
                "details": details,
            }
        )

    def reset(self) -> None:
        """Reset all counters and clear order history."""
        self.total_received = 0
        self.total_succeeded = 0
        self.total_failed = 0
        self.recent_orders.clear()


state = StoreState()

app = FastAPI(
    title="Flaky Hoodie Store Simulation",
    description="Downstream server simulation with chaos modes for DeadHook testing.",
    version="1.0.0",
)


class StateUpdateRequest(BaseModel):
    mode: ChaosMode


HTML_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
    <title>Flaky Hoodie Store</title>
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-gray-100 p-8 font-sans">
    <div class="max-w-4xl mx-auto space-y-6">
        <div class="bg-white p-6 rounded-lg shadow-md flex justify-between items-center">
            <div>
                <h1 class="text-2xl font-bold text-gray-800">👕 Flaky Hoodie Store (Downstream Mock)</h1>
                <p class="text-sm text-gray-500">Destination target for DeadHook delivery testing</p>
            </div>
            <div class="text-right">
                <span class="text-xs uppercase tracking-wide text-gray-400">Current Mode</span>
                <div class="text-xl font-extrabold text-indigo-600">__MODE__</div>
            </div>
        </div>

        <div class="grid grid-cols-3 gap-4">
            <div class="bg-white p-4 rounded-lg shadow-sm border border-gray-200">
                <div class="text-xs text-gray-500 uppercase">Total Received</div>
                <div class="text-2xl font-bold text-gray-800">__TOTAL_RECEIVED__</div>
            </div>
            <div class="bg-white p-4 rounded-lg shadow-sm border border-green-200">
                <div class="text-xs text-green-600 uppercase">Succeeded (2xx)</div>
                <div class="text-2xl font-bold text-green-700">__TOTAL_SUCCEEDED__</div>
            </div>
            <div class="bg-white p-4 rounded-lg shadow-sm border border-red-200">
                <div class="text-xs text-red-600 uppercase">Failed (4xx/5xx)</div>
                <div class="text-2xl font-bold text-red-700">__TOTAL_FAILED__</div>
            </div>
        </div>

        <div class="bg-white p-6 rounded-lg shadow-md space-y-3">
            <h2 class="text-lg font-semibold text-gray-700">Set Chaos Mode</h2>
            <div class="flex flex-wrap gap-2">
                <button onclick="setMode('healthy')" class="px-3 py-2 bg-green-600 text-white rounded text-sm hover:bg-green-700">Healthy (200 OK)</button>
                <button onclick="setMode('rebooting')" class="px-3 py-2 bg-red-600 text-white rounded text-sm hover:bg-red-700">Rebooting (503 Service Unavailable)</button>
                <button onclick="setMode('rate_limited')" class="px-3 py-2 bg-amber-600 text-white rounded text-sm hover:bg-amber-700">Rate Limited (429)</button>
                <button onclick="setMode('slow')" class="px-3 py-2 bg-blue-600 text-white rounded text-sm hover:bg-blue-700">Slow (15s Timeout)</button>
                <button onclick="setMode('bad_request')" class="px-3 py-2 bg-purple-600 text-white rounded text-sm hover:bg-purple-700">Bad Request (400 DLQ)</button>
                <button onclick="setMode('flaky')" class="px-3 py-2 bg-gray-600 text-white rounded text-sm hover:bg-gray-700">Flaky (50% Chance)</button>
                <button onclick="resetStats()" class="px-3 py-2 bg-gray-200 text-gray-700 rounded text-sm hover:bg-gray-300 ml-auto">Reset Counters</button>
            </div>
        </div>

        <div class="bg-white p-6 rounded-lg shadow-md">
            <h2 class="text-lg font-semibold text-gray-700 mb-4">Recent Webhook Deliveries</h2>
            <table class="w-full text-left border-collapse">
                <thead>
                    <tr class="border-b text-xs text-gray-400 uppercase">
                        <th class="py-2">Time</th>
                        <th class="py-2">Event ID</th>
                        <th class="py-2">Status</th>
                        <th class="py-2">Mode</th>
                    </tr>
                </thead>
                <tbody>
                    __ORDERS_ROWS__
                </tbody>
            </table>
        </div>
    </div>

    <script>
        async function setMode(mode) {
            await fetch('/admin/state?mode=' + mode, { method: 'POST' });
            window.location.reload();
        }
        async function resetStats() {
            await fetch('/admin/reset', { method: 'POST' });
            window.location.reload();
        }
    </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    """Show the current status and controls in HTML format."""
    orders_html = ""
    for order in list(state.recent_orders)[:10]:
        status_color = "green" if order["status_code"] == 200 else "red"
        event_id_str = html_escape(str(order.get('event_id') or 'N/A'))
        orders_html += f"""
        <tr class="border-b">
            <td class="py-2">{time.strftime('%H:%M:%S', time.localtime(order['timestamp']))}</td>
            <td class="py-2 font-mono text-sm">{event_id_str}</td>
            <td class="py-2"><span class="px-2 py-1 rounded text-white text-xs bg-{status_color}-600">{order['status_code']}</span></td>
            <td class="py-2 text-sm text-gray-600">{order['details'].get('mode', '')}</td>
        </tr>
        """

    rows = orders_html if orders_html else '<tr><td colspan="4" class="py-4 text-center text-gray-400">No webhooks received yet.</td></tr>'
    
    html = HTML_TEMPLATE.replace("__MODE__", state.mode.value.upper())
    html = html.replace("__TOTAL_RECEIVED__", str(state.total_received))
    html = html.replace("__TOTAL_SUCCEEDED__", str(state.total_succeeded))
    html = html.replace("__TOTAL_FAILED__", str(state.total_failed))
    html = html.replace("__ORDERS_ROWS__", rows)
    return html


@app.get("/admin/state")
async def get_state() -> Dict[str, Any]:
    """Return the current store state and recent order counts."""
    return {
        "mode": state.mode.value,
        "total_received": state.total_received,
        "total_succeeded": state.total_succeeded,
        "total_failed": state.total_failed,
        "recent_count": len(state.recent_orders),
    }


@app.post("/admin/state")
async def update_state(mode: ChaosMode) -> Dict[str, Any]:
    """Change the active chaos mode."""
    logger.info(f"Changing chaos mode from {state.mode.value} to {mode.value}")
    state.mode = mode
    return {"message": "Mode updated successfully", "current_mode": state.mode.value}


@app.post("/admin/reset")
async def reset_state() -> Dict[str, str]:
    """Reset the metrics and clear the order buffer."""
    state.reset()
    logger.info("Store state counters reset.")
    return {"message": "Store state reset."}


@app.get("/orders")
@app.get("/webhooks/stripe")
async def orders_browser_redirect():
    """Redirect browser GET visits to the interactive store console."""
    return RedirectResponse(url="/", status_code=303)


@app.post("/webhooks/stripe")
@app.post("/orders")
async def receive_stripe_webhook(request: Request) -> Response:
    """Receive and process a webhook from DeadHook.

    The x-deadhook headers come from the DeadHook dispatcher. They identify
    the event and the delivery attempt across retries. The response status
    code maps to the active chaos mode, so the caller sees one failure class
    at a time.
    """
    raw_body = await request.body()
    headers = dict(request.headers)

    deadhook_event_id = headers.get("x-deadhook-event-id")
    deadhook_attempt = headers.get("x-deadhook-delivery-attempt")
    signature = headers.get("stripe-signature")

    logger.info(
        f"Webhook received: size={len(raw_body)} bytes, "
        f"deadhook_id={deadhook_event_id}, attempt={deadhook_attempt}"
    )

    current_mode = state.mode
    if current_mode == ChaosMode.FLAKY:
        # FLAKY picks a fresh mode per request. It mimics a target that
        # recovers between retries without an operator mode change.
        current_mode = random.choice([ChaosMode.HEALTHY, ChaosMode.REBOOTING])

    if current_mode == ChaosMode.HEALTHY:
        status_code = 200
        state.record_attempt(
            deadhook_event_id,
            status_code,
            {"mode": "healthy", "attempt": deadhook_attempt},
        )
        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Hoodie order accepted and queued for production.",
                "event_id": deadhook_event_id,
            },
        )

    if current_mode == ChaosMode.REBOOTING:
        status_code = 503
        state.record_attempt(
            deadhook_event_id,
            status_code,
            {"mode": "rebooting", "attempt": deadhook_attempt},
        )
        return JSONResponse(
            status_code=503,
            content={
                "error": "Store backend is currently rebooting for deployment. Please retry."
            },
        )

    if current_mode == ChaosMode.RATE_LIMITED:
        status_code = 429
        state.record_attempt(
            deadhook_event_id,
            status_code,
            {"mode": "rate_limited", "attempt": deadhook_attempt},
        )
        return JSONResponse(
            status_code=429,
            content={"error": "Too many requests. Downstream rate limit reached."},
            headers={"Retry-After": "5"},
        )

    if current_mode == ChaosMode.SLOW:
        logger.warning("Simulating slow response (sleeping 15s to trigger DeadHook timeout)...")
        # The delay exceeds the dispatcher timeout. The delivery then fails
        # even though the store answers with a success status afterwards.
        await asyncio.sleep(15.0)
        status_code = 200
        state.record_attempt(
            deadhook_event_id,
            status_code,
            {"mode": "slow", "attempt": deadhook_attempt},
        )
        return JSONResponse(
            status_code=200,
            content={"status": "success", "message": "Delayed response completed."},
        )

    if current_mode == ChaosMode.BAD_REQUEST:
        status_code = 400
        state.record_attempt(
            deadhook_event_id,
            status_code,
            {"mode": "bad_request", "attempt": deadhook_attempt},
        )
        return JSONResponse(
            status_code=400,
            content={
                "error": "Permanent validation error. Customer currency not supported."
            },
        )

    return JSONResponse(status_code=500, content={"error": "Unknown chaos mode."})


def main() -> None:
    """Run the simulation server."""
    port = int(os.getenv("HOODIE_PORT", "8001"))
    logger.info(f"Starting Flaky Hoodie Store on port {port}...")
    uvicorn.run(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
