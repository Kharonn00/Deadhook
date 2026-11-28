"""Simulated provider webhook payloads and HMAC signatures for DeadHook tests.

This module builds webhook payloads in the wire format of Stripe, Shopify,
GitHub, and Twilio. It also computes the matching signature headers, so the
DeadHook HMAC gate accepts the requests. All payload data is fake. Never
send it to a production endpoint.
"""

from urllib.parse import urlencode
import argparse
import base64
import hashlib
import hmac
import json
import time
import uuid
from typing import Any, Dict, Optional, Tuple

import httpx


def generate_stripe_event(
    event_type: str = "charge.succeeded",
    amount_cents: int = 5000,
    customer_email: str = "alex@example.com",
) -> Dict[str, Any]:
    """Generate a realistic Stripe webhook payload."""
    event_id = f"evt_sim_{uuid.uuid4().hex[:14]}"
    charge_id = f"ch_sim_{uuid.uuid4().hex[:14]}"

    return {
        "id": event_id,
        "object": "event",
        "api_version": "2023-10-16",
        "created": int(time.time()),
        "data": {
            "object": {
                "id": charge_id,
                "object": "charge",
                "amount": amount_cents,
                "amount_captured": amount_cents,
                "currency": "usd",
                "customer": f"cus_sim_{uuid.uuid4().hex[:10]}",
                "billing_details": {
                    "email": customer_email,
                    "name": "Alex Developer",
                },
                "description": "Custom DeadHook Embroidered Hoodie (Size L)",
                "paid": True,
                "status": "succeeded",
            }
        },
        "livemode": False,
        "type": event_type,
    }


def compute_stripe_signature(payload_bytes: bytes, secret: str) -> str:
    """Compute standard Stripe HMAC-SHA256 signature header value."""
    timestamp = str(int(time.time()))
    signed_payload = f"{timestamp}.".encode("utf-8") + payload_bytes
    signature = hmac.new(
        key=secret.encode("utf-8"),
        msg=signed_payload,
        digestmod=hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},v1={signature}"


def generate_shopify_event(
    topic: str = "orders/create",
    total_price: str = "149.00",
    customer_email: str = "alex@example.com",
) -> Dict[str, Any]:
    """Generate a realistic Shopify webhook payload."""
    order_id = int(time.time() * 1000)
    return {
        "id": order_id,
        "admin_graphql_api_id": f"gid://shopify/Order/{order_id}",
        "email": customer_email,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "currency": "USD",
        "current_total_price": total_price,
        "financial_status": "paid",
        "name": f"#DH-{uuid.uuid4().hex[:4].upper()}",
        "line_items": [
            {
                "id": order_id + 1,
                "title": "Custom DeadHook Embroidered Hoodie (Size L)",
                "price": total_price,
                "quantity": 1,
                "sku": "DH-HOODIE-L-BLK",
            }
        ],
        "customer": {
            "first_name": "Alex",
            "last_name": "Developer",
            "email": customer_email,
        },
    }


def compute_shopify_signature(payload_bytes: bytes, secret: str) -> str:
    """Compute standard Shopify Base64 HMAC-SHA256 signature header value."""
    mac = hmac.new(
        key=secret.encode("utf-8"),
        msg=payload_bytes,
        digestmod=hashlib.sha256,
    ).digest()
    return base64.b64encode(mac).decode("utf-8")


def generate_github_event(
    event_type: str = "push",
) -> Dict[str, Any]:
    """Generate a realistic GitHub webhook payload."""
    before_sha = uuid.uuid4().hex
    after_sha = uuid.uuid4().hex
    return {
        "ref": "refs/heads/main",
        "before": before_sha,
        "after": after_sha,
        "repository": {
            "id": 8941238,
            "name": "deadhook",
            "full_name": "deadhook/deadhook",
            "private": False,
            "owner": {"login": "deadhook-org", "type": "Organization"},
            "html_url": "https://github.com/deadhook/deadhook",
        },
        "pusher": {"name": "alex-dev", "email": "alex@example.com"},
        "sender": {"login": "alex-dev", "id": 10492},
        "commits": [
            {
                "id": after_sha[:12],
                "message": "feat: support Stripe, Shopify, and GitHub provider webhooks",
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "author": {"name": "Alex Developer", "email": "alex@example.com"},
            }
        ],
    }


def compute_github_signature(payload_bytes: bytes, secret: str) -> str:
    """Compute standard GitHub Hex HMAC-SHA256 signature header value."""
    signature = hmac.new(
        key=secret.encode("utf-8"),
        msg=payload_bytes,
        digestmod=hashlib.sha256,
    ).hexdigest()
    return f"sha256={signature}"


def generate_twilio_event(event_type: str = "completed") -> Dict[str, str]:
    """Generate a realistic Twilio voice/sms webhook form dictionary."""
    return {
        "CallSid": f"CA{uuid.uuid4().hex[:32]}",
        "AccountSid": f"AC{uuid.uuid4().hex[:32]}",
        "From": "+15551234567",
        "To": "+15557654321",
        "CallStatus": event_type,
        "Direction": "inbound",
        "ApiVersion": "2010-04-01",
    }


def compute_twilio_signature(url: str, params: Dict[str, str], secret: str) -> str:
    """Compute standard Twilio Base64 HMAC-SHA1 signature.

    Twilio signs the request URL and the sorted form parameters, not the raw
    body. The url argument must match the URL that DeadHook sees. A mismatch
    makes the target reject every request with a signature error.
    """
    sorted_params = sorted(params.items(), key=lambda kv: kv[0])
    data_to_sign = url + "".join(k + v for k, v in sorted_params)
    mac = hmac.new(secret.encode("utf-8"), data_to_sign.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(mac).decode("utf-8")


def build_webhook_request(
    provider: str,
    event_type: Optional[str],
    secret: str,
    target_url: str = "http://localhost:8000/wh/endpoint",
) -> Tuple[bytes, Dict[str, str]]:
    """Builds provider-specific payload bytes and signature headers.

    The signature covers the exact payload bytes. The caller must send those
    bytes without a re-encode step, or the HMAC gate rejects the request.

    Args:
        provider: Provider format name (twilio, shopify, github, stripe).
        event_type: Optional event type or topic override.
        secret: Shared signing secret that the target endpoint expects.
        target_url: Request URL. Twilio signatures bind to this value.

    Returns:
        Tuple of the payload bytes and the header dictionary.
    """
    if provider == "twilio":
        status_val = event_type or "completed"
        params = generate_twilio_event(event_type=status_val)
        payload_bytes = urlencode(params).encode("utf-8")
        signature = compute_twilio_signature(target_url, params, secret)
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": signature,
            "User-Agent": "TwilioProxy/1.1",
        }
        return payload_bytes, headers

    elif provider == "shopify":
        topic = event_type or "orders/create"
        event = generate_shopify_event(topic=topic)
        payload_bytes = json.dumps(event, separators=(",", ":")).encode("utf-8")
        signature = compute_shopify_signature(payload_bytes, secret)
        headers = {
            "Content-Type": "application/json",
            "X-Shopify-Topic": topic,
            "X-Shopify-Hmac-Sha256": signature,
            "X-Shopify-Shop-Domain": "deadhook-apparel.myshopify.com",
            "X-Shopify-API-Version": "2024-01",
            "User-Agent": "Shopify-Webhooks/1.0",
        }
        return payload_bytes, headers

    elif provider == "github":
        gh_event = event_type or "push"
        event = generate_github_event(event_type=gh_event)
        payload_bytes = json.dumps(event, separators=(",", ":")).encode("utf-8")
        signature = compute_github_signature(payload_bytes, secret)
        headers = {
            "Content-Type": "application/json",
            "X-GitHub-Event": gh_event,
            "X-Hub-Signature-256": signature,
            "X-GitHub-Delivery": str(uuid.uuid4()),
            "User-Agent": "GitHub-Hookshot/1.0",
        }
        return payload_bytes, headers

    else:  # default stripe
        stripe_type = event_type or "charge.succeeded"
        event = generate_stripe_event(event_type=stripe_type)
        payload_bytes = json.dumps(event, separators=(",", ":")).encode("utf-8")
        signature = compute_stripe_signature(payload_bytes, secret)
        headers = {
            "Content-Type": "application/json",
            "Stripe-Signature": signature,
            "User-Agent": "Stripe/1.0 (+https://stripe.com/docs/webhooks)",
        }
        return payload_bytes, headers


def run_generator(
    url: str,
    count: int,
    interval: float,
    secret: str,
    event_type: Optional[str],
    provider: str = "stripe",
) -> None:
    """Send simulated webhooks to the DeadHook ingest endpoint.

    The generator sends requests one at a time. Use this for functional
    checks only; benchmark.py measures throughput and latency.
    """
    print(f"=== Starting {provider.capitalize()} Webhook Traffic Generator ===")
    print(f"Target URL: {url}")
    print(f"Provider: {provider}")
    print(f"Event Count: {count}")
    print(f"Interval: {interval}s")
    print(f"Event Type: {event_type or 'default'}")
    print("--------------------------------------------------")

    success_count = 0
    fail_count = 0

    with httpx.Client(timeout=10.0) as client:
        for i in range(1, count + 1):
            payload_bytes, headers = build_webhook_request(
                provider=provider,
                event_type=event_type,
                secret=secret,
                target_url=url,
            )

            try:
                start_time = time.time()
                response = client.post(url, content=payload_bytes, headers=headers)
                latency_ms = (time.time() - start_time) * 1000

                if response.status_code == 202:
                    resp_json = response.json()
                    event_id = resp_json.get("event_id", "unknown")
                    print(
                        f"[{i}/{count}] HTTP {response.status_code} ACCEPTED "
                        f"in {latency_ms:.1f}ms | ID: {event_id}"
                    )
                    success_count += 1
                else:
                    print(
                        f"[{i}/{count}] HTTP {response.status_code} ERROR: {response.text}"
                    )
                    fail_count += 1
            except Exception as exc:
                print(f"[{i}/{count}] Connection failed: {exc}")
                fail_count += 1

            if i < count and interval > 0:
                time.sleep(interval)

    print("--------------------------------------------------")
    print(
        f"Summary: {success_count} accepted, {fail_count} failed "
        f"out of {count} events sent."
    )


def main() -> None:
    """Parse arguments and start sending simulation webhooks."""
    parser = argparse.ArgumentParser(
        description="DeadHook Multi-Provider Webhook Emitter (Stripe, Shopify, GitHub)"
    )
    parser.add_argument(
        "--url",
        type=str,
        default="http://localhost:8000/wh/stripe-hoodies",
        help="DeadHook ingest URL (e.g., http://localhost:8000/wh/<slug_or_token>)",
    )
    parser.add_argument(
        "--provider",
        type=str,
        choices=["stripe", "shopify", "github", "twilio"],
        default="stripe",
        help="Webhook provider format (choices: stripe, shopify, github, twilio; default: stripe)",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=5,
        help="Number of webhooks to send (default: 5)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="Interval between requests in seconds (default: 0.5)",
    )
    parser.add_argument(
        "--secret",
        type=str,
        default="whsec_test_simulation_secret_12345",
        help="Webhook signing secret for HMAC generation",
    )
    parser.add_argument(
        "--type",
        type=str,
        default=None,
        help="Event type / topic (default depends on provider)",
    )

    args = parser.parse_args()
    run_generator(
        url=args.url,
        count=args.count,
        interval=args.interval,
        secret=args.secret,
        event_type=args.type,
        provider=args.provider,
    )


if __name__ == "__main__":
    main()
