"""Define application settings and production startup rules for DeadHook."""

from datetime import date
import ipaddress
import os
from urllib.parse import urlparse
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator, model_validator
from typing import Any, Optional, Union

INSECURE_DEFAULT_SECRET_KEY = (
    "deadhook_insecure_default_secret_key_change_in_production"
)
LEGAL_EFFECTIVE_DATE = date(2026, 12, 13)


def _resolve_platform_origin() -> str:
    """Return the public origin from Render or Railway environment variables.

    Use the platform host when `BASE_URL` is unset so links and sitemaps do not
    point to localhost.

    Priority order:
    1. `RENDER_EXTERNAL_URL`
    2. `RENDER_EXTERNAL_HOSTNAME`
    3. `RAILWAY_PUBLIC_DOMAIN`

    Returns:
        Normalized origin URL, or an empty string when no platform variable is set.
    """
    render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if render_url:
        return render_url

    render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip().rstrip("/")
    if render_host:
        if render_host.startswith(("http://", "https://")):
            return render_host
        return f"https://{render_host}"

    railway_domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip().rstrip("/")
    if railway_domain:
        if railway_domain.startswith(("http://", "https://")):
            return railway_domain
        return f"https://{railway_domain}"

    return ""


class Settings(BaseSettings):
    """Store typed runtime configuration for the DeadHook application.

    Read values from environment variables and `.env`, then verify production
    safety rules before the process starts.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "DeadHook"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    ENABLE_GZIP_COMPRESSION: bool = False
    # Allowed values: "development", "staging", "production", or "test".
    ENVIRONMENT: str = "development"

    # Server network binding and public origin.
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    BASE_URL: str = Field(
        default_factory=lambda: _resolve_platform_origin() or "http://localhost:8000",
    )

    @field_validator("BASE_URL", mode="before")
    @classmethod
    def resolve_default_base_url(cls, v: Any) -> Any:
        """Normalize `BASE_URL` and fall back to the platform origin when blank."""
        if isinstance(v, str):
            val = v.strip().rstrip("/")
            if val:
                parsed = urlparse(val)
                if parsed.scheme not in ("http", "https") or not parsed.netloc:
                    raise ValueError(
                        "BASE_URL must be a valid http:// or https:// URL with a host."
                    )
                return val
            return _resolve_platform_origin() or "http://localhost:8000"
        return v

    # Use async SQLite for development or tests, and async PostgreSQL in production.
    DATABASE_URL: str = "sqlite+aiosqlite:///./deadhook.db"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: float = 30.0
    DB_POOL_RECYCLE: int = 300
    DB_POOL_PRE_PING: bool = True

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def normalize_database_url(cls, v: Any) -> Any:
        """Rewrite standard PostgreSQL URL schemes to the asyncpg driver scheme.

        Args:
            v: Raw `DATABASE_URL` value from configuration input.

        Returns:
            Normalized database URL using `postgresql+asyncpg://` when applicable.
        """
        if isinstance(v, str):
            val = v.strip()
            if val.startswith("postgres://"):
                return "postgresql+asyncpg://" + val[len("postgres://"):]
            if val.startswith("postgresql://") and not val.startswith("postgresql+"):
                return "postgresql+asyncpg://" + val[len("postgresql://"):]
            return val
        return v

    # Delivery and retry defaults.
    DEFAULT_MAX_RETRIES: int = 5
    DEFAULT_TIMEOUT_SEC: float = 10.0
    DEFAULT_BASE_RETRY_DELAY_SEC: float = 5.0
    DEFAULT_MAX_RETRY_DELAY_SEC: float = 3600.0
    DEFAULT_RETRY_JITTER_RATIO: float = 0.25  # Apply +/- 25% jitter to retry delays.

    # Background retry worker settings.
    WORKER_POLL_INTERVAL_SEC: float = 1.0
    WORKER_BATCH_SIZE: int = 50
    WORKER_LEASE_DURATION_SEC: float = 510.0
    # Gate rejections delay events without running a delivery attempt.
    # The worker moves events older than this age limit to the dead-letter queue.
    MAX_EVENT_RETRY_AGE_SEC: int = 86400

    # Queue broker settings.
    QUEUE_BACKEND: str = "builtin"  # Allowed values: "builtin" or "redis".
    BUILTIN_MAX_DISPATCH_CONCURRENCY: int = 10
    # Limit queued in-process tasks because the semaphore only limits concurrency.
    # At this limit, the broker rejects new tasks and the worker claims due events.
    BUILTIN_MAX_PENDING_TASKS: int = 5000
    REDIS_URL: Optional[str] = None  # Example: "redis://localhost:6379/0".
    REDIS_DISPATCH_QUEUE: str = "deadhook:queue:dispatch"
    REDIS_RETRY_ZSET: str = "deadhook:queue:retries"
    REDIS_MAX_CONNECTIONS: int = 20

    # Distributed state backend ("memory" or "redis").
    STATE_BACKEND: str = "memory"

    # Process mode: "server" (unified), "api" (ingest only), or "worker" (delivery).
    PROCESS_MODE: str = "server"
    WEB_CONCURRENCY: int = 1

    @property
    def effective_web_concurrency(self) -> int:
        """Return the worker process count for this deployment.

        Uvicorn reads `UVICORN_WORKERS` from the environment when no
        `--workers` flag is given. Counting only `WEB_CONCURRENCY` would let
        that variable spawn several processes with process-local backends.

        Returns:
            The larger of `WEB_CONCURRENCY` and `UVICORN_WORKERS` (minimum 1).
        """
        uvicorn_workers = 1
        raw = (os.getenv("UVICORN_WORKERS") or "").strip()
        if raw:
            try:
                uvicorn_workers = max(1, int(raw))
            except ValueError:
                uvicorn_workers = 1
        return max(int(self.WEB_CONCURRENCY or 1), uvicorn_workers)

    @field_validator("QUEUE_BACKEND", mode="before")
    @classmethod
    def validate_queue_backend(cls, v: Any) -> str:
        """Normalize and validate `QUEUE_BACKEND` (`builtin` or `redis`)."""
        if isinstance(v, str):
            val = v.strip().lower()
            if val in ("builtin", "redis"):
                return val
        raise ValueError("QUEUE_BACKEND must be either 'builtin' or 'redis'.")

    @field_validator("STATE_BACKEND", mode="before")
    @classmethod
    def validate_state_backend(cls, v: Any) -> str:
        """Normalize and validate `STATE_BACKEND` (`memory` or `redis`)."""
        if isinstance(v, str):
            val = v.strip().lower()
            if val in ("memory", "redis"):
                return val
        raise ValueError("STATE_BACKEND must be either 'memory' or 'redis'.")

    @field_validator("WEB_CONCURRENCY", mode="before")
    @classmethod
    def parse_web_concurrency(cls, v: Any) -> int:
        """Parse `WEB_CONCURRENCY` and default invalid or non-positive values to 1.

        Args:
            v: Raw `WEB_CONCURRENCY` value from configuration input.

        Returns:
            Positive worker process count, defaulting to 1.
        """
        if v is None or v == "":
            return 1
        try:
            parsed = int(str(v).strip())
            return parsed if parsed >= 1 else 1
        except (ValueError, TypeError):
            return 1

    @field_validator("PROCESS_MODE", mode="before")
    @classmethod
    def validate_process_mode(cls, v: Any) -> str:
        """Verify that `PROCESS_MODE` is one of the supported runtime modes.

        Args:
            v: Raw `PROCESS_MODE` value from configuration input.

        Returns:
            Lowercase process mode string (`server`, `api`, or `worker`).

        Raises:
            ValueError: If `PROCESS_MODE` is not an allowed mode.
        """
        if isinstance(v, str):
            val = v.strip().lower()
            if val in ("server", "api", "worker"):
                return val
        raise ValueError("PROCESS_MODE must be one of: 'server', 'api', 'worker'.")

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def validate_environment(cls, v: Any) -> str:
        """Verify that `ENVIRONMENT` is one of the supported environment names.

        Args:
            v: Raw `ENVIRONMENT` value from configuration input.

        Returns:
            Lowercase environment name.

        Raises:
            ValueError: If `ENVIRONMENT` is not an allowed name.
        """
        if isinstance(v, str):
            val = v.strip().lower()
            if val in ("development", "staging", "production", "test"):
                return val
        raise ValueError(
            "ENVIRONMENT must be one of: 'development', 'staging', "
            "'production', 'test'."
        )

    # Authentication and session cookie settings.
    SECRET_KEY: str = INSECURE_DEFAULT_SECRET_KEY
    SESSION_COOKIE_NAME: str = "deadhook_session"
    SESSION_EXPIRY_SECONDS: int = 86400  # 24 hours maximum session lifetime.
    SESSION_IDLE_TIMEOUT_SECONDS: int = 3600  # 60 minutes inactivity timeout.
    SESSION_SLIDING_REFRESH_INTERVAL_SECONDS: int = 300  # Refresh idle cookie every 5 minutes.
    # Leave None to enable Secure cookies whenever DEBUG is False.
    COOKIE_SECURE: Optional[bool] = None

    # Allowed hostnames for Host and Origin header verification.
    ALLOWED_HOSTS: Union[list[str], str] = ["*"]

    @field_validator("ALLOWED_HOSTS", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, v: Any) -> list[str]:
        """Parse `ALLOWED_HOSTS` from a JSON list, CSV string, or sequence.

        Args:
            v: Raw `ALLOWED_HOSTS` value from configuration input.

        Returns:
            Normalized list of lowercase hostnames.
        """
        if isinstance(v, str):
            v_stripped = v.strip().strip("'\"")
            if v_stripped.startswith("[") and v_stripped.endswith("]"):
                import json

                try:
                    parsed = json.loads(v_stripped)
                    if isinstance(parsed, list):
                        return [
                            str(h).strip().strip("'\"").lower()
                            for h in parsed
                            if str(h).strip().strip("'\"")
                        ]
                except Exception:
                    pass
            return [
                h.strip().strip("'\"").lower()
                for h in v_stripped.split(",")
                if h.strip().strip("'\"")
            ]
        if isinstance(v, (list, tuple, set)):
            return [
                str(h).strip().strip("'\"").lower()
                for h in v
                if str(h).strip().strip("'\"")
            ]
        return ["*"]

    # Trust forwarded proxy headers only when a trusted reverse proxy connects.
    # The socket peer address is the only client address a caller cannot forge.
    TRUST_PROXY_HEADERS: bool = False
    TRUSTED_PROXY_CIDRS: Union[list[str], str] = [
        "127.0.0.1/32",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
    ]

    @field_validator("TRUSTED_PROXY_CIDRS", mode="before")
    @classmethod
    def parse_trusted_proxy_cidrs(cls, v: Any) -> list[str]:
        """Parse and validate `TRUSTED_PROXY_CIDRS` from JSON, CSV, or sequence."""
        raw_items: list[str]
        if isinstance(v, str):
            v_stripped = v.strip().strip("'\"")
            if v_stripped.startswith("[") and v_stripped.endswith("]"):
                import json

                try:
                    parsed = json.loads(v_stripped)
                    if isinstance(parsed, list):
                        raw_items = [str(c).strip() for c in parsed if str(c).strip()]
                    else:
                        raw_items = [c.strip() for c in v_stripped.split(",") if c.strip()]
                except Exception:
                    raw_items = [c.strip() for c in v_stripped.split(",") if c.strip()]
            else:
                raw_items = [c.strip() for c in v_stripped.split(",") if c.strip()]
        elif isinstance(v, (list, tuple, set)):
            raw_items = [str(c).strip() for c in v if str(c).strip()]
        else:
            raw_items = []

        for item in raw_items:
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid CIDR in TRUSTED_PROXY_CIDRS: '{item}'") from exc
        return raw_items

    @property
    def trusted_proxy_cidrs(self) -> list[str]:
        """Return the configured trusted proxy CIDRs as a list.

        Returns:
            List of trimmed CIDR strings.
        """
        value = self.TRUSTED_PROXY_CIDRS
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return list(value)

    @property
    def is_production(self) -> bool:
        """Return whether production security rules apply.

        Returns:
            `True` when `ENVIRONMENT` is `'production'` or when `DEBUG` is
            `False` outside the `'test'` environment.
        """
        return (self.ENVIRONMENT == "production") or (
            not self.DEBUG and self.ENVIRONMENT != "test"
        )

    @property
    def cookie_secure(self) -> bool:
        """Return the `Secure` flag for session cookies.

        An explicit `COOKIE_SECURE` value overrides the default. Otherwise this
        property returns `True` when `DEBUG` is `False`.

        Returns:
            `True` when session cookies require HTTPS.
        """
        if self.COOKIE_SECURE is not None:
            return self.COOKIE_SECURE
        return not self.DEBUG

    @property
    def session_cookie_name(self) -> str:
        """Return the active session cookie name.

        Uses the `__Host-` prefix whenever `Secure` cookies are active so
        compromised subdomains cannot inject or overwrite session cookies.
        """
        base = self.SESSION_COOKIE_NAME
        if self.cookie_secure and not base.startswith("__Host-"):
            return f"__Host-{base}"
        return base

    # At-rest AES-256-GCM payload encryption settings.
    ENCRYPT_PAYLOADS_AT_REST: bool = True
    PAYLOAD_ENCRYPTION_KEY: Optional[str] = None

    # Default 2 MB size limit for API and control-plane request bodies.
    MAX_BODY_BYTES: int = 2 * 1024 * 1024

    # Daily per-user inbound webhook quotas.
    INGEST_QUOTA_ENABLED: bool = True
    INGEST_DAILY_QUOTA_FREE: int = 1000
    INGEST_DAILY_QUOTA_PRO: int = 50000
    INGEST_MAX_DUPLICATE_STUBS_PER_DAY: int = 100

    # Optional webhook URL for dead-letter queue and SLA alerts.
    ALERT_WEBHOOK_URL: Optional[str] = None

    # SSRF and private-network egress controls.
    ALLOW_PRIVATE_TARGETS: bool = False

    # Prometheus metrics exposure and bearer authentication.
    METRICS_ENABLED: bool = True
    METRICS_SECRET_TOKEN: Optional[str] = None

    # Data retention, cold-storage archival, and monthly partition settings.
    RETENTION_SWEEPER_ENABLED: bool = True
    RETENTION_SWEEPER_INTERVAL_SEC: float = 3600.0
    RETENTION_SWEEPER_BATCH_SIZE: int = 500
    RETENTION_DEFAULT_DELIVERED_DAYS: int = 14
    RETENTION_DEFAULT_DEAD_LETTER_DAYS: int = 90
    RETENTION_FREE_DELIVERED_DAYS: int = 1
    RETENTION_FREE_DEAD_LETTER_DAYS: int = 7
    RETENTION_ARCHIVE_COLD_STORAGE: bool = False
    RETENTION_ARCHIVE_DIR: str = "./archives"
    PARTITION_MAINTENANCE_ENABLED: bool = True
    PARTITION_PRECREATE_MONTHS: int = 2
    PARTITION_RETENTION_MONTHS: int = 4

    # Payload schema drift analysis settings.
    SCHEMA_DRIFT_ENABLED: bool = True
    SCHEMA_DRIFT_INTERVAL_SEC: float = 5.0
    SCHEMA_DRIFT_BATCH_SIZE: int = 50
    SCHEMA_DRIFT_ADD_THRESHOLD: int = 2
    SCHEMA_DRIFT_DROP_THRESHOLD: int = 5
    SCHEMA_DRIFT_DROP_MIN_SEEN: int = 3
    SCHEMA_DRIFT_COOLDOWN_SEC: float = 3600.0
    SCHEMA_DRIFT_MAX_FIELDS: int = 500
    SCHEMA_DRIFT_MAX_TOTAL_FIELDS: int = 2000
    SCHEMA_DRIFT_MAX_DEPTH: int = 8
    SCHEMA_DRIFT_MAX_PAYLOAD_BYTES: int = 262144
    SCHEMA_DRIFT_LOOKBACK_DAYS: int = 7
    SCHEMA_DRIFT_RETENTION_DAYS: int = 90

    # Batch dead-letter queue replay rate limits.
    BATCH_REPLAY_DEFAULT_RATE_PER_SEC: float = 5.0
    BATCH_REPLAY_MAX_LIMIT: int = 1000
    BATCH_REPLAY_MAX_RATE_PER_SEC: float = 50.0

    # Manual replay sets a short queue guard instead of a delivery lease.
    # Queue consumers may claim within this window without stealing a live lease.
    REPLAY_ENQUEUE_GUARD_SEC: float = 1.0

    # Stripe billing credentials and plan price identifier.
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_PRO_PRICE_ID: str = ""
    STRIPE_AUTOMATIC_TAX: bool = False

    # OAuth 2.0 credentials for GitHub and Google login.
    GITHUB_CLIENT_ID: Optional[str] = None
    GITHUB_CLIENT_SECRET: Optional[str] = None
    GOOGLE_CLIENT_ID: Optional[str] = None
    GOOGLE_CLIENT_SECRET: Optional[str] = None

    # Target circuit breaker and cooldown settings.
    CIRCUIT_BREAKER_ENABLED: bool = True
    CIRCUIT_FAILURE_THRESHOLD: int = 5
    CIRCUIT_RECOVERY_TIME_SEC: float = 30.0
    CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD: int = 2
    # Reclaim a HALF_OPEN probe if it does not finish within this timeout.
    # Default limit covers (max_hops + 1) * max_timeout plus a 20s margin.
    CIRCUIT_PROBE_TIMEOUT_SEC: float = 60.0
    # Escalate cooldown on rapid OPEN/HALF_OPEN/CLOSED oscillation.
    # Each re-trip within this window doubles the cooldown up to the max limit.
    # A stable CLOSED period longer than the window or a manual reset clears it.
    CIRCUIT_FLAP_WINDOW_SEC: float = 300.0
    CIRCUIT_FLAP_MAX_COOLDOWN_SEC: float = 1800.0

    # Delivery timeout and redirect limits used to compute the worker lease floor.
    MAX_REDIRECT_HOPS: int = 3
    MAX_ENDPOINT_TIMEOUT_SEC: float = 120.0
    LEASE_SAFETY_MARGIN_SEC: float = 30.0

    # Latency SLA settings. Breach occurs when rolling p95 reaches the threshold.
    LATENCY_SLA_ENABLED: bool = True
    LATENCY_SLA_P95_MS: float = 2000.0
    LATENCY_SLA_WINDOW_SIZE: int = 200
    LATENCY_SLA_MIN_SAMPLES: int = 20
    # Send at most one SLA alert per target during each cooldown period.
    LATENCY_SLA_COOLDOWN_SEC: float = 300.0

    # Outbound target domain rate limits and DNS cache settings.
    EGRESS_DOMAIN_THROTTLING_ENABLED: bool = True
    EGRESS_DOMAIN_RATE_LIMIT_PER_MINUTE: int = 1200
    EGRESS_DOMAIN_BURST: int = 50
    EGRESS_DOMAIN_MAX_CONCURRENT: int = 20
    EGRESS_DOMAIN_ACQUIRE_TIMEOUT_SEC: float = 2.0
    DNS_CACHE_TTL_SEC: float = 30.0
    DNS_CACHE_MAX_ENTRIES: int = 1000

    # OpenTelemetry trace export and JSON audit logging settings.
    OTEL_ENABLED: bool = False
    OTEL_SERVICE_NAME: str = "deadhook"
    OTEL_EXPORTER_OTLP_ENDPOINT: Optional[str] = None
    OTEL_EXPORTER_OTLP_HEADERS: Optional[str] = None
    AUDIT_LOG_ENABLED: bool = True
    AUDIT_LOG_FILE: Optional[str] = None

    # Public support and legal contact addresses (email-only operator profile).
    SUPPORT_EMAIL: Optional[str] = None
    LEGAL_EMAIL: Optional[str] = None
    PRIVACY_EMAIL: Optional[str] = None
    OPERATOR_JURISDICTION: str = "United States"

    # Transactional email settings for the Resend HTTPS API.
    EMAIL_PROVIDER: str = "none"  # Allowed values: "none" or "resend".
    RESEND_API_KEY: Optional[str] = None
    EMAIL_FROM: str = "DeadHook <onboarding@resend.dev>"
    EMAIL_HTTP_TIMEOUT_SEC: float = 10.0
    REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS: bool = False

    @field_validator("EMAIL_PROVIDER", mode="before")
    @classmethod
    def validate_email_provider(cls, v: Any) -> str:
        """Verify that `EMAIL_PROVIDER` is a supported mail backend.

        Args:
            v: Raw `EMAIL_PROVIDER` value from configuration input.

        Returns:
            Lowercase provider name (`none` or `resend`).

        Raises:
            ValueError: If `EMAIL_PROVIDER` is not an allowed provider.
        """
        if isinstance(v, str):
            val = v.strip().lower()
            if val in ("none", "resend"):
                return val
        raise ValueError("EMAIL_PROVIDER must be one of: 'none', 'resend'.")

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        """Verify configuration limits and fail-closed production security rules.

        Returns:
            Verified `Settings` instance.

        Raises:
            ValueError: If any limit, backend, or production security rule fails.
        """
        if self.TRUST_PROXY_HEADERS:
            for cidr in self.trusted_proxy_cidrs:
                net = ipaddress.ip_network(cidr, strict=False)
                if net.prefixlen == 0:
                    raise ValueError(
                        "TRUSTED_PROXY_CIDRS must not contain catch-all 0.0.0.0/0 or ::/0 when TRUST_PROXY_HEADERS=True."
                    )
        if self.MAX_BODY_BYTES > 10 * 1024 * 1024:
            raise ValueError(
                "MAX_BODY_BYTES must not exceed 10 MB (10485760 bytes)."
            )
        if self.MAX_BODY_BYTES < 1024:
            raise ValueError(
                "MAX_BODY_BYTES must be at least 1024 bytes; a smaller limit refuses every request body."
            )
        if self.INGEST_DAILY_QUOTA_FREE < 1:
            raise ValueError("INGEST_DAILY_QUOTA_FREE must be at least 1.")
        if self.INGEST_DAILY_QUOTA_PRO < 1:
            raise ValueError("INGEST_DAILY_QUOTA_PRO must be at least 1.")
        if self.STATE_BACKEND.lower() not in ("memory", "redis"):
            raise ValueError("STATE_BACKEND must be either 'memory' or 'redis'.")
        if self.ENVIRONMENT == "production" and self.DEBUG:
            raise ValueError(
                "Refusing to start in production environment with DEBUG=True. "
                "DEBUG mode must be disabled in production."
            )
        # Enforce production rules whenever DEBUG is False outside tests.
        # Without this, ENVIRONMENT=development with DEBUG=False skips these guards.
        is_production = self.is_production
        if self.EMAIL_PROVIDER == "resend":
            if not (self.RESEND_API_KEY or "").strip():
                raise ValueError(
                    "RESEND_API_KEY must be set when EMAIL_PROVIDER='resend'."
                )
            if not (self.EMAIL_FROM or "").strip():
                raise ValueError(
                    "EMAIL_FROM must be set when EMAIL_PROVIDER='resend'."
                )
            if is_production and "onboarding@resend.dev" in self.EMAIL_FROM.lower():
                raise ValueError(
                    "Refusing to start in production environment with "
                    "EMAIL_FROM='onboarding@resend.dev'. Verify a custom sending "
                    "domain in Resend first."
                )
        if self.SESSION_EXPIRY_SECONDS < 300:
            raise ValueError("SESSION_EXPIRY_SECONDS must be at least 300 seconds.")
        if self.SESSION_IDLE_TIMEOUT_SECONDS < 60:
            raise ValueError(
                "SESSION_IDLE_TIMEOUT_SECONDS must be at least 60 seconds."
            )
        if self.SESSION_SLIDING_REFRESH_INTERVAL_SECONDS < 1:
            raise ValueError(
                "SESSION_SLIDING_REFRESH_INTERVAL_SECONDS must be at least 1 second."
            )
        if is_production and "sqlite" in self.DATABASE_URL.lower():
            raise ValueError(
                "Refusing to start in production environment with SQLite database. "
                "PostgreSQL is mandated for production deployments (Track 26). "
                "Set DATABASE_URL='postgresql+asyncpg://...' or run with DEBUG=True "
                "(development mode) or ENVIRONMENT='test'."
            )
        if is_production:
            if self.COOKIE_SECURE is False:
                raise ValueError(
                    "Refusing to start with DEBUG=False: COOKIE_SECURE=false "
                    "removes the Secure flag from session cookies. Unset "
                    "COOKIE_SECURE to default to Secure."
                )
            if is_production and (
                not self.ALLOWED_HOSTS or any(h == "*" for h in self.ALLOWED_HOSTS)
            ):
                raise ValueError(
                    "Refusing to start in production environment with wildcard or empty "
                    "ALLOWED_HOSTS. Explicitly configure your production "
                    "domain(s) in ALLOWED_HOSTS."
                )
            if self.STATE_BACKEND.lower() == "redis" and not self.REDIS_URL:
                raise ValueError(
                    "Refusing to start with DEBUG=False: REDIS_URL must be set "
                    "when STATE_BACKEND='redis'."
                )
            if self.QUEUE_BACKEND.lower() == "redis" and not self.REDIS_URL:
                raise ValueError(
                    "Refusing to start with DEBUG=False: REDIS_URL must be set "
                    "when QUEUE_BACKEND='redis'."
                )
            secret_key_clean = (self.SECRET_KEY or "").strip()
            if (
                secret_key_clean == INSECURE_DEFAULT_SECRET_KEY
                or secret_key_clean.lower().startswith("replace_with_")
                or len(secret_key_clean) < 32
            ):
                raise ValueError(
                    "Refusing to start with DEBUG=False: SECRET_KEY must be "
                    "overridden with a random string of at least 32 characters."
                )
            if not self.ENCRYPT_PAYLOADS_AT_REST:
                raise ValueError(
                    "Refusing to start with DEBUG=False: "
                    "ENCRYPT_PAYLOADS_AT_REST must be True in production."
                )
            enc_key_clean = (self.PAYLOAD_ENCRYPTION_KEY or "").strip()
            if (
                not enc_key_clean
                or enc_key_clean.lower().startswith("replace_with_")
                or len(enc_key_clean) < 32
            ):
                raise ValueError(
                    "Refusing to start with DEBUG=False: PAYLOAD_ENCRYPTION_KEY "
                    "must be explicitly set to at least 32 characters when "
                    "ENCRYPT_PAYLOADS_AT_REST=True."
                )
            if self.PROCESS_MODE in ("api", "worker"):
                if self.QUEUE_BACKEND != "redis":
                    raise ValueError(
                        "Refusing to start with DEBUG=False: "
                        f"PROCESS_MODE='{self.PROCESS_MODE}' requires "
                        "QUEUE_BACKEND='redis' for inter-process message "
                        "distribution."
                    )
                if self.STATE_BACKEND != "redis":
                    raise ValueError(
                        "Refusing to start with DEBUG=False: "
                        f"PROCESS_MODE='{self.PROCESS_MODE}' requires "
                        "STATE_BACKEND='redis' for inter-process rate limiting "
                        "and broadcaster state."
                    )
            if self.ALLOW_PRIVATE_TARGETS:
                raise ValueError(
                    "Refusing to start with DEBUG=False: ALLOW_PRIVATE_TARGETS "
                    "must not be enabled outside debug mode."
                )
            # Require bearer auth for /metrics outside DEBUG to prevent metric leaks.
            metrics_tok = (self.METRICS_SECRET_TOKEN or "").strip()
            if (
                not metrics_tok
                or metrics_tok.lower() == "secure_metrics_token_here"
                or metrics_tok.lower().startswith("replace_with_")
                or len(metrics_tok) < 12
            ):
                raise ValueError(
                    "Refusing to start with DEBUG=False: METRICS_SECRET_TOKEN "
                    "must be set (at least 12 characters) to protect the /metrics "
                    "endpoint (audit NET-1)."
                )
            if self.effective_web_concurrency > 1 and (
                self.QUEUE_BACKEND == "builtin" or self.STATE_BACKEND == "memory"
            ):
                raise ValueError(
                    f"Refusing to start with {self.effective_web_concurrency} worker process(es) "
                    "(WEB_CONCURRENCY / UVICORN_WORKERS) and "
                    "local memory/builtin backends. Set QUEUE_BACKEND='redis' and "
                    "STATE_BACKEND='redis' for multi-process deployments."
                )
            stripe_vars = (
                (self.STRIPE_SECRET_KEY or "").strip(),
                (self.STRIPE_PRO_PRICE_ID or "").strip(),
                (self.STRIPE_WEBHOOK_SECRET or "").strip(),
            )
            if any(stripe_vars) and not all(stripe_vars):
                raise ValueError(
                    "Refusing to start with partial Stripe configuration: "
                    "STRIPE_SECRET_KEY, STRIPE_PRO_PRICE_ID, and STRIPE_WEBHOOK_SECRET "
                    "must all be set when Stripe billing is enabled."
                )
            parsed_base = urlparse(self.BASE_URL)
            base_host = (parsed_base.hostname or "").strip().lower().rstrip(".")
            is_loopback_base = base_host in ("localhost", "localhost.localdomain")
            if not is_loopback_base and base_host:
                try:
                    base_ip = ipaddress.ip_address(base_host)
                    is_loopback_base = base_ip.is_loopback or base_ip.is_unspecified
                except ValueError:
                    is_loopback_base = False
            if parsed_base.scheme != "https" or not base_host or is_loopback_base:
                raise ValueError(
                    "Refusing to start in production environment: BASE_URL must use "
                    "https:// with a non-loopback public host."
                )
        return self


settings = Settings()
