"""In-process ASGI fuzzing harness for DeadHook OpenAPI routes and signed webhooks.

Runs completely in-process against an isolated temporary SQLite database (no live
server required):
  1. Phase 1: Negative auth sanity checks (exact 401) + Hypothesis-driven signed
     inbound webhook fuzzing across all 5 providers (/wh/{slug}).
  2. Phase 2: Negative auth sanity checks (exact 400) + Hypothesis-driven signed
     Stripe billing webhook fuzzing (/api/billing/webhook).
  3. Phase 3: Authenticated Schemathesis v4 OpenAPI schema fuzzing across API routes
     (excluding session-destroying, external OAuth, Stripe checkout/portal, and
     maintenance routes).

Usage:
    uv run --isolated --no-project --with-editable . --with "schemathesis>=4.0.0" \
        python scripts/fuzz_openapi.py --max-examples 15
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunparse
import warnings

# Must be set before importing any app.* module so Settings() runs in DEBUG mode
# (enabling /openapi.json, skipping external email verification, and isolating DB).
_FUZZ_DB_PATH = Path(tempfile.gettempdir()) / f"deadhook_fuzz_{os.getpid()}.db"
_FUZZ_DB_URL = f"sqlite+aiosqlite:///{_FUZZ_DB_PATH.resolve().as_posix()}"
os.environ["DEBUG"] = "true"
os.environ["EMAIL_PROVIDER"] = "none"
os.environ["REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS"] = "false"
os.environ["DATABASE_URL"] = _FUZZ_DB_URL

import httpx
from hypothesis import HealthCheck, Phase, given, settings as hyp_settings, strategies as st
import schemathesis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.testclient import TestClient

from app.config import settings
import app.database as db_module
from app.database import Base, get_db
import app.main as main_module
from app.main import app
from app.models import Endpoint, EventStatus, User, WebhookEvent
from app.services.auth import create_session_token, hash_password
from app.services.limiter import TokenBucketLimiter

FUZZ_BASE_URL = "http://testserver"
FUZZ_USER_ID = "usr_fuzz_1"
FUZZ_EVENT_ID = "evt_fuzz_1"
FUZZ_BILLING_SECRET = "whsec_fuzz_billing_0123456789abcdef"

SEEDED_ENDPOINTS: tuple[dict[str, str | None], ...] = (
    {
        "id": "ep_fuzz_generic",
        "slug": "fuzz-generic",
        "provider": "generic",
        "secret_token": "fuzz_tok_generic_0123456789abcdef",
        "provider_secret": None,
    },
    {
        "id": "ep_fuzz_stripe",
        "slug": "fuzz-stripe",
        "provider": "stripe",
        "secret_token": "fuzz_tok_stripe_0123456789abcdef",
        "provider_secret": "whsec_fuzz_stripe_0123456789abcdef",
    },
    {
        "id": "ep_fuzz_github",
        "slug": "fuzz-github",
        "provider": "github",
        "secret_token": "fuzz_tok_github_0123456789abcdef",
        "provider_secret": "ghsec_fuzz_github_0123456789abcdef",
    },
    {
        "id": "ep_fuzz_shopify",
        "slug": "fuzz-shopify",
        "provider": "shopify",
        "secret_token": "fuzz_tok_shopify_0123456789abcdef",
        "provider_secret": "shsec_fuzz_shopify_0123456789abcdef",
    },
    {
        "id": "ep_fuzz_twilio",
        "slug": "fuzz-twilio",
        "provider": "twilio",
        "secret_token": "fuzz_tok_twilio_0123456789abcdef",
        "provider_secret": "twsec_fuzz_twilio_0123456789abcdef",
    },
)

SEEDED_ENDPOINTS_BY_SLUG: dict[str, dict[str, str | None]] = {
    ep["slug"]: ep for ep in SEEDED_ENDPOINTS if ep["slug"] is not None
}

EXCLUDED_OPENAPI_PATHS: frozenset[str] = frozenset(
    {
        "/auth/logout",
        "/api/auth/sessions/revoke-all",
        "/api/auth/account",
        "/api/auth/2fa/enable",
        "/api/auth/2fa/disable",
        "/auth/oauth/{provider}",
        "/auth/oauth/{provider}/callback",
        "/auth/oauth/{provider}/link",
        "/api/billing/checkout",
        "/api/billing/portal",
        "/api/retention/sweep",
        "/metrics",
    }
)


def _sqlite_async_url(db_path: Path) -> str:
    return f"sqlite+aiosqlite:///{db_path.resolve().as_posix()}"


def _serialize_body(body: Any) -> bytes:
    """Serialize any generated payload into exact raw bytes before HMAC signing."""
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8", errors="replace")
    return json.dumps(body, separators=(",", ":"), default=str).encode("utf-8")


def sign_stripe(raw_body: bytes, secret: str) -> dict[str, str]:
    ts = int(time.time())
    signed = f"{ts}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return {"Stripe-Signature": f"t={ts},v1={digest}"}


def sign_github(raw_body: bytes, secret: str) -> dict[str, str]:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={digest}"}


def sign_shopify(raw_body: bytes, secret: str) -> dict[str, str]:
    mac = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    return {"X-Shopify-Hmac-SHA256": base64.b64encode(mac).decode("utf-8")}


def sign_twilio(
    url: str,
    raw_body: bytes,
    content_type: str,
    secret: str,
) -> tuple[str, dict[str, str]]:
    """Sign a Twilio webhook request matching app.services.provider.verify_twilio_signature."""
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    is_form = media_type == "application/x-www-form-urlencoded" or (
        not media_type
        and bool(raw_body)
        and not raw_body.strip().startswith((b"{", b"["))
        and b"=" in raw_body
    )

    signed_url = url
    params: list[tuple[str, str]] = []
    if raw_body:
        if is_form:
            params = parse_qsl(
                raw_body.decode("utf-8", errors="replace"),
                keep_blank_values=True,
                max_num_fields=1000,
            )
        else:
            parsed = urlsplit(url)
            q_items = [
                (k, v)
                for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                if k != "bodySHA256"
            ]
            q_items.append(("bodySHA256", hashlib.sha256(raw_body).hexdigest()))
            signed_url = urlunparse(
                (parsed.scheme, parsed.netloc, parsed.path, "", urlencode(q_items), "")
            )

    sorted_params = sorted(params, key=lambda kv: kv[0])
    param_string = "".join(k + v for k, v in sorted_params)
    data_to_sign = (signed_url + param_string).encode("utf-8")
    mac = hmac.new(secret.encode("utf-8"), data_to_sign, hashlib.sha1).digest()
    sig = base64.b64encode(mac).decode("utf-8")
    return signed_url, {"X-Twilio-Signature": sig}


def sign_for_endpoint(
    ep: dict[str, str | None],
    url: str,
    raw_body: bytes,
    content_type: str,
) -> tuple[str, dict[str, str]]:
    provider = ep["provider"]
    secret = ep["provider_secret"]
    if not secret:
        return url, {"X-DeadHook-Secret": str(ep["secret_token"])}
    if provider == "stripe":
        return url, sign_stripe(raw_body, secret)
    if provider == "github":
        return url, sign_github(raw_body, secret)
    if provider == "shopify":
        return url, sign_shopify(raw_body, secret)
    if provider == "twilio":
        return sign_twilio(url, raw_body, content_type, secret)
    return url, {"X-DeadHook-Secret": str(ep["secret_token"])}


async def _seed_database(db_url: str) -> None:
    engine = create_async_engine(db_url, echo=False, poolclass=NullPool)
    session_factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_factory() as session:
        user = User(
            id=FUZZ_USER_ID,
            email="fuzz@example.com",
            hashed_password=hash_password("FuzzPassword123!"),
            email_verified=True,
            plan="pro",
            is_active=True,
            session_version=1,
        )
        session.add(user)
        await session.flush()

        for ep_cfg in SEEDED_ENDPOINTS:
            ep = Endpoint(
                id=ep_cfg["id"],
                user_id=FUZZ_USER_ID,
                name=f"Fuzz {ep_cfg['provider']}",
                slug=ep_cfg["slug"],
                secret_token=ep_cfg["secret_token"],
                target_url="https://fuzz-receiver.example.test/hook",
                provider=ep_cfg["provider"],
                signing_secret="fuzz_out_sign_secret_0123456789abcdef",
                is_active=True,
            )
            if ep_cfg["provider_secret"]:
                ep.provider_secret = ep_cfg["provider_secret"]
            session.add(ep)

        await session.flush()

        event = WebhookEvent(
            id=FUZZ_EVENT_ID,
            endpoint_id="ep_fuzz_generic",
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=b'{"fuzz":true}',
            content_type="application/json",
            status=EventStatus.DEAD_LETTER,
        )
        session.add(event)
        await session.commit()

    await engine.dispose()


def _format_failure(label: str, method: str, url: str, status_code: int, body: str) -> str:
    snippet = body.replace("\n", " ")[:240]
    return f"[{label}] {method} {url} -> HTTP {status_code}: {snippet}"


def _safe_json_strategy() -> st.SearchStrategy[Any]:
    scalars = st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-10**9, max_value=10**9),
        st.floats(allow_nan=False, allow_infinity=False),
        st.text(max_size=64),
    )
    return st.recursive(
        scalars,
        lambda children: st.one_of(
            st.lists(children, max_size=6),
            st.dictionaries(st.text(max_size=24), children, max_size=8),
        ),
        max_leaves=16,
    )


def _run_webhook_phase(
    client: TestClient,
    max_examples: int,
    seed: int | None,
) -> tuple[int, list[str]]:
    failures: list[str] = []
    checks = 0

    # Negative sanity checks first (closes the signed-fuzzing blind spot).
    for ep in SEEDED_ENDPOINTS:
        slug = str(ep["slug"])
        body = b'{"event":"unsigned"}'
        r_missing = client.post(
            f"/wh/{slug}",
            content=body,
            headers={"Content-Type": "application/json"},
        )
        checks += 1
        if r_missing.status_code != 401:
            failures.append(
                _format_failure(
                    "phase1-unsigned",
                    "POST",
                    f"/wh/{slug}",
                    r_missing.status_code,
                    r_missing.text,
                )
            )

        bad_headers = {"Content-Type": "application/json"}
        if ep["provider"] == "stripe":
            bad_headers["Stripe-Signature"] = f"t={int(time.time())},v1={'0' * 64}"
        elif ep["provider"] == "github":
            bad_headers["X-Hub-Signature-256"] = f"sha256={'0' * 64}"
        elif ep["provider"] == "shopify":
            bad_headers["X-Shopify-Hmac-SHA256"] = base64.b64encode(b"bad").decode("ascii")
        elif ep["provider"] == "twilio":
            bad_headers["X-Twilio-Signature"] = base64.b64encode(b"bad").decode("ascii")
        else:
            bad_headers["X-DeadHook-Secret"] = "wrong-secret"

        r_bad = client.post(f"/wh/{slug}", content=body, headers=bad_headers)
        checks += 1
        if r_bad.status_code != 401:
            failures.append(
                _format_failure(
                    "phase1-bad-sig",
                    "POST",
                    f"/wh/{slug}",
                    r_bad.status_code,
                    r_bad.text,
                )
            )

    payload_strategy = st.one_of(
        st.tuples(
            st.just("application/json"),
            _safe_json_strategy().map(_serialize_body),
        ),
        st.tuples(
            st.just("application/x-www-form-urlencoded"),
            st.dictionaries(
                st.text(min_size=1, max_size=20),
                st.text(max_size=40),
                max_size=12,
            ).map(lambda d: urlencode(d).encode("utf-8")),
        ),
        st.tuples(
            st.just("application/octet-stream"),
            st.binary(max_size=512),
        ),
        st.tuples(
            st.just("text/plain; charset=utf-8"),
            st.text(max_size=256).map(lambda s: s.encode("utf-8", errors="replace")),
        ),
    )

    extra_headers_strategy = st.dictionaries(
        st.sampled_from(
            [
                "X-Custom-Test",
                "X-Event-Id",
                "X-GitHub-Event",
                "X-Shopify-Topic",
                "Idempotency-Key",
            ]
        ),
        st.text(
            alphabet=st.characters(min_codepoint=32, max_codepoint=126),
            max_size=64,
        ),
        max_size=3,
    )

    h_kwargs: dict[str, Any] = {
        "max_examples": max_examples,
        "deadline": None,
        "suppress_health_check": [HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
        "phases": [Phase.generate],
    }
    if seed is not None:
        h_kwargs["derandomize"] = False

    for ep in SEEDED_ENDPOINTS:
        slug = str(ep["slug"])

        @hyp_settings(**h_kwargs)
        @given(payload=payload_strategy, extra_headers=extra_headers_strategy)
        def _fuzz_one(payload: tuple[str, bytes], extra_headers: dict[str, str]) -> None:
            nonlocal checks
            content_type, raw_body = payload
            base_url = f"{FUZZ_BASE_URL}/wh/{slug}"
            target_url, auth_headers = sign_for_endpoint(ep, base_url, raw_body, content_type)
            headers = {
                "Content-Type": content_type,
                **extra_headers,
                **auth_headers,
            }
            resp = client.post(
                target_url.removeprefix(FUZZ_BASE_URL),
                content=raw_body,
                headers=headers,
            )
            checks += 1
            if resp.status_code >= 500:
                failures.append(
                    _format_failure(
                        f"phase1-{ep['provider']}",
                        "POST",
                        target_url.removeprefix(FUZZ_BASE_URL),
                        resp.status_code,
                        resp.text,
                    )
                )

        _fuzz_one()

    return checks, failures


def _run_phase2_webhook_fuzz(
    client: TestClient,
    max_examples: int,
) -> tuple[int, list[str]]:
    failures: list[str] = []
    checks = 0

    body = b'{"id":"evt_billing_neg","type":"invoice.payment_succeeded"}'
    r_missing = client.post(
        "/api/billing/webhook",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    checks += 1
    if r_missing.status_code != 400:
        failures.append(
            _format_failure(
                "phase2-unsigned",
                "POST",
                "/api/billing/webhook",
                r_missing.status_code,
                r_missing.text,
            )
        )

    r_bad = client.post(
        "/api/billing/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "Stripe-Signature": f"t={int(time.time())},v1={'0' * 64}",
        },
    )
    checks += 1
    if r_bad.status_code != 400:
        failures.append(
            _format_failure(
                "phase2-bad-sig",
                "POST",
                "/api/billing/webhook",
                r_bad.status_code,
                r_bad.text,
            )
        )

    event_types = st.sampled_from(
        [
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
            "checkout.session.async_payment_failed",
            "customer.subscription.created",
            "customer.subscription.updated",
            "customer.subscription.deleted",
            "invoice.payment_failed",
            "invoice.payment_succeeded",
            "invoice.paid",
            "charge.refunded",
            "unknown.event.type",
        ]
    )
    phase2_body_strategy = st.one_of(
        st.fixed_dictionaries(
            {
                "id": st.text(min_size=1, max_size=32),
                "type": event_types,
                "created": st.one_of(st.integers(min_value=0, max_value=2_000_000_000), st.none(), st.text(max_size=12)),
                "data": st.one_of(
                    st.fixed_dictionaries({"object": _safe_json_strategy()}),
                    st.none(),
                    st.text(max_size=16),
                ),
            }
        ).map(_serialize_body),
        _safe_json_strategy().map(_serialize_body),
        st.binary(max_size=512),
    )

    @hyp_settings(
        max_examples=max_examples,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow],
        phases=[Phase.generate],
    )
    @given(raw_body=phase2_body_strategy)
    def _fuzz_phase2_webhook(raw_body: bytes) -> None:
        nonlocal checks
        sig_headers = sign_stripe(raw_body, FUZZ_BILLING_SECRET)
        resp = client.post(
            "/api/billing/webhook",
            content=raw_body,
            headers={"Content-Type": "application/json", **sig_headers},
        )
        checks += 1
        if resp.status_code not in (200, 400, 413):
            failures.append(
                _format_failure(
                    "phase2-billing",
                    "POST",
                    "/api/billing/webhook",
                    resp.status_code,
                    resp.text,
                )
            )

    _fuzz_phase2_webhook()
    return checks, failures


def _send_schemathesis_case(
    client: TestClient,
    case: Any,
    session_token: str,
    rng: random.Random,
) -> httpx.Response:
    """Adapt a Schemathesis Case to TestClient with auth, CSRF, and exact raw-byte signing."""
    path_params = dict(case.path_parameters or {})
    if "token_or_slug" in path_params:
        ep = rng.choice(SEEDED_ENDPOINTS)
        path_params["token_or_slug"] = ep["slug"]
    if "id_or_slug" in path_params and rng.random() < 0.7:
        path_params["id_or_slug"] = rng.choice(SEEDED_ENDPOINTS)["id"]
    if "endpoint_id" in path_params and rng.random() < 0.7:
        path_params["endpoint_id"] = rng.choice(SEEDED_ENDPOINTS)["id"]
    if "event_id" in path_params and rng.random() < 0.7:
        path_params["event_id"] = FUZZ_EVENT_ID

    case.path_parameters = path_params
    formatted_path = case.formatted_path
    headers = {str(k): str(v) for k, v in (case.headers or {}).items()}
    # Remove transport-managed headers that can clash with our serialized body.
    for key in list(headers):
        if key.lower() in ("content-length", "host"):
            headers.pop(key, None)
    headers.setdefault("X-Requested-With", "XMLHttpRequest")
    headers["Cookie"] = f"{settings.session_cookie_name}={session_token}"

    params = case.query or {}
    body = case.body
    has_body = not isinstance(body, type(None)) and type(body).__name__ != "NotSet"

    # Special signing paths: serialize to exact bytes before computing HMAC.
    if case.operation.path == "/wh/{token_or_slug}":
        raw_body = _serialize_body(body) if has_body else b""
        content_type = headers.get("Content-Type") or headers.get("content-type") or "application/json"
        ep = SEEDED_ENDPOINTS_BY_SLUG.get(str(path_params.get("token_or_slug", "")))
        full_url = f"{FUZZ_BASE_URL}{formatted_path}"
        if params:
            full_url = f"{full_url}?{urlencode(params, doseq=True)}"
        if ep is not None:
            full_url, sig_headers = sign_for_endpoint(ep, full_url, raw_body, content_type)
            headers.update(sig_headers)
        headers["Content-Type"] = content_type
        return client.request(
            case.method,
            full_url.removeprefix(FUZZ_BASE_URL),
            content=raw_body,
            headers=headers,
            follow_redirects=False,
        )

    if case.operation.path == "/api/billing/webhook":
        raw_body = _serialize_body(body) if has_body else b""
        headers.update(sign_stripe(raw_body, FUZZ_BILLING_SECRET))
        headers.setdefault("Content-Type", "application/json")
        return client.request(
            case.method,
            formatted_path,
            params=params,
            content=raw_body,
            headers=headers,
            follow_redirects=False,
        )

    if has_body:
        raw_body = _serialize_body(body)
        if not any(k.lower() == "content-type" for k in headers):
            if isinstance(body, (dict, list, bool, int, float)) or body is None:
                headers["Content-Type"] = "application/json"
        return client.request(
            case.method,
            formatted_path,
            params=params,
            content=raw_body,
            headers=headers,
            follow_redirects=False,
        )

    return client.request(
        case.method,
        formatted_path,
        params=params,
        headers=headers,
        follow_redirects=False,
    )


def _run_openapi_phase(
    client: TestClient,
    session_token: str,
    max_examples: int,
    seed: int | None,
) -> tuple[int, int, list[str]]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        schema = schemathesis.openapi.from_dict(app.openapi())

    rng = random.Random(seed)
    failures: list[str] = []
    checks = 0
    ops_tested = 0

    for op_result in schema.get_all_operations():
        operation = op_result.ok()
        if operation is None:
            continue
        if operation.path in EXCLUDED_OPENAPI_PATHS:
            continue

        ops_tested += 1
        strategy = operation.as_strategy()

        @hyp_settings(
            max_examples=max_examples,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
            phases=[Phase.generate],
        )
        @given(case=strategy)
        def _fuzz_operation(case: Any) -> None:
            nonlocal checks
            try:
                resp = _send_schemathesis_case(client, case, session_token, rng)
            except Exception as exc:
                checks += 1
                failures.append(
                    f"[phase3-exc] {case.method} {case.operation.path}: {type(exc).__name__}: {exc}"
                )
                return
            checks += 1
            if resp.status_code >= 500:
                failures.append(
                    _format_failure(
                        f"phase3:{operation.path}",
                        case.method,
                        str(resp.request.url.path),
                        resp.status_code,
                        resp.text,
                    )
                )

        _fuzz_operation()

    return ops_tested, checks, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="In-process DeadHook webhook & OpenAPI fuzzing harness."
    )
    parser.add_argument(
        "--max-examples",
        type=int,
        default=15,
        help="Hypothesis examples per endpoint/operation (default: 15).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional random seed for reproducible path-parameter sampling.",
    )
    parser.add_argument(
        "--skip-webhooks",
        action="store_true",
        help="Skip Phases 1 and 2 (signed inbound & billing webhooks).",
    )
    parser.add_argument(
        "--skip-openapi",
        action="store_true",
        help="Skip Phase 3 (Schemathesis OpenAPI schema fuzzing).",
    )
    args = parser.parse_args(argv)

    db_path = _FUZZ_DB_PATH
    db_url = _FUZZ_DB_URL

    orig_engine = db_module.engine
    orig_session_local = db_module.AsyncSessionLocal
    orig_get_db = app.dependency_overrides.get(get_db)
    orig_allow_private = settings.ALLOW_PRIVATE_TARGETS
    orig_cookie_secure = settings.COOKIE_SECURE
    orig_stripe_secret = settings.STRIPE_WEBHOOK_SECRET
    orig_pro_quota = settings.INGEST_DAILY_QUOTA_PRO
    orig_limiter_acquire = TokenBucketLimiter.acquire
    orig_httpx_send = httpx.AsyncClient.send
    orig_init_db = main_module.init_db
    orig_ensure_partitions = main_module.ensure_partitions_on_startup
    orig_worker_start = main_module.retry_worker.start
    orig_worker_stop = main_module.retry_worker.stop
    orig_sweeper_start = main_module.archival_sweeper.start
    orig_sweeper_stop = main_module.archival_sweeper.stop

    fuzz_engine = create_async_engine(db_url, echo=False, poolclass=NullPool)
    fuzz_session_local = async_sessionmaker(
        bind=fuzz_engine, class_=AsyncSession, expire_on_commit=False
    )

    async def _override_get_db():
        async with fuzz_session_local() as session:
            yield session

    async def _noop_limiter_acquire(self, *a, **kw):
        return True, 0.0

    async def _stub_outbound_send(self, request, *a, **kw):
        return httpx.Response(200, content=b'{"ok":true}')

    async def _noop_async(*a, **kw):
        return None

    all_failures: list[str] = []
    try:
        asyncio.run(_seed_database(db_url))

        db_module.engine = fuzz_engine
        db_module.AsyncSessionLocal = fuzz_session_local
        app.dependency_overrides[get_db] = _override_get_db

        settings.ALLOW_PRIVATE_TARGETS = True
        settings.COOKIE_SECURE = False
        settings.STRIPE_WEBHOOK_SECRET = FUZZ_BILLING_SECRET
        settings.INGEST_DAILY_QUOTA_PRO = 1_000_000

        TokenBucketLimiter.acquire = _noop_limiter_acquire  # type: ignore[method-assign]
        httpx.AsyncClient.send = _stub_outbound_send  # type: ignore[method-assign]
        main_module.init_db = _noop_async  # type: ignore[assignment]
        main_module.ensure_partitions_on_startup = _noop_async  # type: ignore[assignment]
        main_module.retry_worker.start = _noop_async  # type: ignore[method-assign]
        main_module.retry_worker.stop = _noop_async  # type: ignore[method-assign]
        main_module.archival_sweeper.start = _noop_async  # type: ignore[method-assign]
        main_module.archival_sweeper.stop = _noop_async  # type: ignore[method-assign]

        session_token = create_session_token(FUZZ_USER_ID, session_version=1)

        # Enter TestClient as a context manager so all requests share one persistent
        # AnyIO portal loop (avoiding closed-loop errors on background dispatch tasks).
        # Startup Alembic and background sweeper/retry loops are stubbed above.
        with TestClient(app, base_url=FUZZ_BASE_URL, raise_server_exceptions=False) as client:
            if not args.skip_webhooks:
                p1_checks, p1_failures = _run_webhook_phase(
                    client, args.max_examples, args.seed
                )
                print(
                    f"Phase 1 (signed inbound webhooks + negative 401): "
                    f"{p1_checks} checks, {len(p1_failures)} failure(s)"
                )
                all_failures.extend(p1_failures)

                p2_checks, p2_failures = _run_phase2_webhook_fuzz(
                    client, args.max_examples
                )
                print(
                    f"Phase 2 (signed Stripe billing webhook + negative 400): "
                    f"{p2_checks} checks, {len(p2_failures)} failure(s)"
                )
                all_failures.extend(p2_failures)

            if not args.skip_openapi:
                ops_tested, p3_checks, p3_failures = _run_openapi_phase(
                    client, session_token, args.max_examples, args.seed
                )
                print(
                    f"Phase 3 (Schemathesis OpenAPI fuzzing): "
                    f"{ops_tested} operations, {p3_checks} checks, {len(p3_failures)} failure(s)"
                )
                all_failures.extend(p3_failures)

        if all_failures:
            print(f"\nFAIL: {len(all_failures)} fuzzing failure(s):")
            for item in all_failures[:30]:
                print(f"  {item}")
            if len(all_failures) > 30:
                print(f"  ... and {len(all_failures) - 30} more")
            return 1

        print("\nPASSED: 0 fuzzing failures across all executed phases.")
        return 0
    finally:
        TokenBucketLimiter.acquire = orig_limiter_acquire  # type: ignore[method-assign]
        httpx.AsyncClient.send = orig_httpx_send  # type: ignore[method-assign]
        main_module.init_db = orig_init_db  # type: ignore[assignment]
        main_module.ensure_partitions_on_startup = orig_ensure_partitions  # type: ignore[assignment]
        main_module.retry_worker.start = orig_worker_start  # type: ignore[method-assign]
        main_module.retry_worker.stop = orig_worker_stop  # type: ignore[method-assign]
        main_module.archival_sweeper.start = orig_sweeper_start  # type: ignore[method-assign]
        main_module.archival_sweeper.stop = orig_sweeper_stop  # type: ignore[method-assign]
        settings.ALLOW_PRIVATE_TARGETS = orig_allow_private
        settings.COOKIE_SECURE = orig_cookie_secure
        settings.STRIPE_WEBHOOK_SECRET = orig_stripe_secret
        settings.INGEST_DAILY_QUOTA_PRO = orig_pro_quota
        db_module.engine = orig_engine
        db_module.AsyncSessionLocal = orig_session_local
        if orig_get_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = orig_get_db
        try:
            fuzz_engine.sync_engine.dispose(close=False)
        except Exception:
            pass
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
