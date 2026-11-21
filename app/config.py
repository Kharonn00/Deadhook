import os
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator, model_validator
from typing import Any, Optional, Union

INSECURE_DEFAULT_SECRET_KEY = "deadhook_insecure_default_secret_key_change_in_production"

# Render and Railway supply the public host at runtime.
# Use that host when BASE_URL is unset so links and sitemaps do not use localhost.
def _resolve_platform_origin() -> str:
    """Return the public origin from Render or Railway environment variables.

    Priority order:
    1. RENDER_EXTERNAL_URL
    2. RENDER_EXTERNAL_HOSTNAME
    3. RAILWAY_PUBLIC_DOMAIN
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
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    APP_NAME: str = "DeadHook"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    ENVIRONMENT: str = "development"  # "development", "staging", "production", or "test"
    
    # Server configuration
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    BASE_URL: str = Field(
        default_factory=lambda: _resolve_platform_origin() or "http://localhost:8000"
    )

    @field_validator("BASE_URL", mode="before")
    @classmethod
    def resolve_default_base_url(cls, v: Any) -> Any:
        if isinstance(v, str):
            val = v.strip().rstrip("/")
            if val:
                return val
            return _resolve_platform_origin() or "http://localhost:8000"
        return v

    # Database: Async SQLite for development/testing, or async PostgreSQL for production (Track 26)
    DATABASE_URL: str = "sqlite+aiosqlite:///./deadhook.db"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: float = 30.0
    DB_POOL_RECYCLE: int = 300
    DB_POOL_PRE_PING: bool = True

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def normalize_database_url(cls, v: Any) -> Any:
        if isinstance(v, str):
            val = v.strip()
            if val.startswith("postgres://"):
                return "postgresql+asyncpg://" + val[len("postgres://"):]
            if val.startswith("postgresql://") and not val.startswith("postgresql+"):
                return "postgresql+asyncpg://" + val[len("postgresql://"):]
            return val
        return v

    # Delivery & Retry Defaults
    DEFAULT_MAX_RETRIES: int = 5
    DEFAULT_TIMEOUT_SEC: float = 10.0
    DEFAULT_BASE_RETRY_DELAY_SEC: float = 5.0
    DEFAULT_MAX_RETRY_DELAY_SEC: float = 3600.0
    DEFAULT_RETRY_JITTER_RATIO: float = 0.25  # +/- 25% jitter

    # Background retry worker
    WORKER_POLL_INTERVAL_SEC: float = 1.0
    WORKER_BATCH_SIZE: int = 50
    WORKER_LEASE_DURATION_SEC: float = 510.0
    # Audit CHN-1: gate rejections (circuit open, limiter fail-closed, domain
    # cap) reschedule without a delivery attempt. Without an age ceiling such
    # rows retry forever and never dead-letter. The sweeper force-rejects
    # rows older than this ceiling.
    MAX_EVENT_RETRY_AGE_SEC: int = 86400

    # Pluggable Queue Broker Configuration
    QUEUE_BACKEND: str = "builtin"  # "builtin" or "redis"
    BUILTIN_MAX_DISPATCH_CONCURRENCY: int = 10
    # Audit RES-4: the dispatch semaphore bounds concurrency, not the number
    # of pending tasks. A burst can otherwise create unbounded task objects.
    # When the broker is at this ceiling it refuses new dispatch tasks; the
    # refused events stay due in the database and the RetryWorker sweeps them.
    BUILTIN_MAX_PENDING_TASKS: int = 5000
    REDIS_URL: Optional[str] = None  # e.g., "redis://localhost:6379/0"
    REDIS_DISPATCH_QUEUE: str = "deadhook:queue:dispatch"
    REDIS_RETRY_ZSET: str = "deadhook:queue:retries"
    REDIS_MAX_CONNECTIONS: int = 20

    # Distributed State Plane Configuration (Track 24)
    STATE_BACKEND: str = "memory"  # "memory" or "redis"

    # Process Execution Mode (Track 25: "server" unified, "api" ingest-only, or "worker" delivery daemon)
    PROCESS_MODE: str = "server"
    WEB_CONCURRENCY: int = 1

    @field_validator("WEB_CONCURRENCY", mode="before")
    @classmethod
    def parse_web_concurrency(cls, v: Any) -> int:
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
        if isinstance(v, str):
            val = v.strip().lower()
            if val in ("server", "api", "worker"):
                return val
        raise ValueError("PROCESS_MODE must be one of: 'server', 'api', 'worker'.")

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def validate_environment(cls, v: Any) -> str:
        if isinstance(v, str):
            val = v.strip().lower()
            if val in ("development", "staging", "production", "test"):
                return val
        raise ValueError("ENVIRONMENT must be one of: 'development', 'staging', 'production', 'test'.")

    # Authentication & Session Security
    SECRET_KEY: str = INSECURE_DEFAULT_SECRET_KEY
    SESSION_COOKIE_NAME: str = "deadhook_session"
    SESSION_EXPIRY_SECONDS: int = 86400 * 7  # 7 days
    COOKIE_SECURE: Optional[bool] = None  # None delegates to (not DEBUG)

    # Allowed hosts for Host/Origin header validation (F-10)
    ALLOWED_HOSTS: Union[list[str], str] = ["*"]

    @field_validator("ALLOWED_HOSTS", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            v_stripped = v.strip().strip("'\"")
            if v_stripped.startswith("[") and v_stripped.endswith("]"):
                import json
                try:
                    parsed = json.loads(v_stripped)
                    if isinstance(parsed, list):
                        return [str(h).strip().strip("'\"").lower() for h in parsed if str(h).strip().strip("'\"")]
                except Exception:
                    pass
            return [h.strip().strip("'\"").lower() for h in v_stripped.split(",") if h.strip().strip("'\"")]
        if isinstance(v, (list, tuple, set)):
            return [str(h).strip().strip("'\"").lower() for h in v if str(h).strip().strip("'\"")]
        return ["*"]

    # Client IP resolution behind a reverse proxy. The socket peer is the only
    # address a client cannot forge. Enable header trust only when a trusted
    # proxy sits in front of the app.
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
        if isinstance(v, str):
            v_stripped = v.strip().strip("'\"")
            if v_stripped.startswith("[") and v_stripped.endswith("]"):
                import json
                try:
                    parsed = json.loads(v_stripped)
                    if isinstance(parsed, list):
                        return [str(c).strip() for c in parsed if str(c).strip()]
                except Exception:
                    pass
            return [c.strip() for c in v_stripped.split(",") if c.strip()]
        if isinstance(v, (list, tuple, set)):
            return [str(c).strip() for c in v if str(c).strip()]
        return []

    @property
    def trusted_proxy_cidrs(self) -> list[str]:
        """Return the trusted proxy CIDRs as a list."""
        value = self.TRUSTED_PROXY_CIDRS
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return list(value)

    @property
    def cookie_secure(self) -> bool:
        """Return the Secure flag for session cookies.

        An explicit COOKIE_SECURE value wins. Otherwise the flag is true unless
        DEBUG is true. The production validator rejects an explicit false value.
        """
        if self.COOKIE_SECURE is not None:
            return self.COOKIE_SECURE
        return not self.DEBUG

    # At-Rest Payload Encryption (AES-256-GCM)
    ENCRYPT_PAYLOADS_AT_REST: bool = True
    PAYLOAD_ENCRYPTION_KEY: Optional[str] = None

    # Request Body Governance (F-1)
    MAX_BODY_BYTES: int = 2 * 1024 * 1024  # 2 MB default cap for API and control-plane bodies

    # Daily Per-User Ingest Quota
    INGEST_QUOTA_ENABLED: bool = True
    INGEST_DAILY_QUOTA_FREE: int = 1000
    INGEST_DAILY_QUOTA_PRO: int = 50000

    # Optional alerting for Dead Letter events (Discord, Slack, or generic webhook)
    ALERT_WEBHOOK_URL: Optional[str] = None

    # SSRF & Network Security Controls
    ALLOW_PRIVATE_TARGETS: bool = False

    # Observability & Prometheus Metrics
    METRICS_ENABLED: bool = True
    METRICS_SECRET_TOKEN: Optional[str] = None

    # Data Retention & Automated Archival Sweeper (Track 8 & Track 32)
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

    # Payload Schema Drift Detection (Track 31)
    SCHEMA_DRIFT_ENABLED: bool = True
    SCHEMA_DRIFT_INTERVAL_SEC: float = 5.0
    SCHEMA_DRIFT_BATCH_SIZE: int = 50
    SCHEMA_DRIFT_ADD_THRESHOLD: int = 2
    SCHEMA_DRIFT_DROP_THRESHOLD: int = 5
    SCHEMA_DRIFT_DROP_MIN_SEEN: int = 3
    SCHEMA_DRIFT_COOLDOWN_SEC: float = 3600.0
    SCHEMA_DRIFT_MAX_FIELDS: int = 500
    SCHEMA_DRIFT_MAX_DEPTH: int = 8
    SCHEMA_DRIFT_MAX_PAYLOAD_BYTES: int = 262144
    SCHEMA_DRIFT_LOOKBACK_DAYS: int = 7
    SCHEMA_DRIFT_RETENTION_DAYS: int = 90

    # Bulk DLQ Replay & Rate Throttling (Track 33)
    BATCH_REPLAY_DEFAULT_RATE_PER_SEC: float = 5.0
    BATCH_REPLAY_MAX_LIMIT: int = 1000
    BATCH_REPLAY_MAX_RATE_PER_SEC: float = 50.0

    # A manual replay writes a short enqueue guard instead of a delivery lease.
    # The queue consumer may claim within this window. A live delivery lease is
    # far longer and cannot be stolen.
    REPLAY_ENQUEUE_GUARD_SEC: float = 1.0

    # Stripe Billing Configuration ($19/mo SaaS Pro Plan)
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_PRO_PRICE_ID: str = ""

    # OAuth 2.0 Social Login (GitHub & Google)
    GITHUB_CLIENT_ID: Optional[str] = None
    GITHUB_CLIENT_SECRET: Optional[str] = None
    GOOGLE_CLIENT_ID: Optional[str] = None
    GOOGLE_CLIENT_SECRET: Optional[str] = None

    # Downstream Circuit Breaker & Automatic Cooldown (Track 18)
    CIRCUIT_BREAKER_ENABLED: bool = True
    CIRCUIT_FAILURE_THRESHOLD: int = 5
    CIRCUIT_RECOVERY_TIME_SEC: float = 30.0
    CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD: int = 2
    # A HALF_OPEN trial probe must report a result within this period.
    # After this period the probe is treated as abandoned and reclaimed.
    # Bound: (max_hops + 1) x max_timeout + 20s margin = 60s at defaults.
    CIRCUIT_PROBE_TIMEOUT_SEC: float = 60.0
    # Flapping protection (Track 34): rapid OPEN<->HALF_OPEN<->CLOSED
    # oscillation escalates the cooldown. A re-trip within this window after
    # the last CLOSED transition doubles the cooldown per cycle (2^flap_count),
    # capped at CIRCUIT_FLAP_MAX_COOLDOWN_SEC (the freeze ceiling). A CLOSED
    # period longer than the window resets the cycle; manual reset always
    # clears it.
    CIRCUIT_FLAP_WINDOW_SEC: float = 300.0
    CIRCUIT_FLAP_MAX_COOLDOWN_SEC: float = 1800.0

    # Dispatch bounds. These values also define the worker lease floor.
    MAX_REDIRECT_HOPS: int = 3
    MAX_ENDPOINT_TIMEOUT_SEC: float = 120.0
    LEASE_SAFETY_MARGIN_SEC: float = 30.0

    # Latency SLA Monitoring & Alerting (Track 22)
    # A target breaches when p95 >= LATENCY_SLA_P95_MS over the rolling window.
    LATENCY_SLA_ENABLED: bool = True
    LATENCY_SLA_P95_MS: float = 2000.0
    LATENCY_SLA_WINDOW_SIZE: int = 200
    LATENCY_SLA_MIN_SAMPLES: int = 20
    # One alert per target per cooldown period.
    LATENCY_SLA_COOLDOWN_SEC: float = 300.0

    # Outbound Target Throttling & DDoS Defense (Track 27)
    EGRESS_DOMAIN_THROTTLING_ENABLED: bool = True
    EGRESS_DOMAIN_RATE_LIMIT_PER_MINUTE: int = 1200
    EGRESS_DOMAIN_BURST: int = 50
    EGRESS_DOMAIN_MAX_CONCURRENT: int = 20
    EGRESS_DOMAIN_ACQUIRE_TIMEOUT_SEC: float = 2.0
    DNS_CACHE_TTL_SEC: float = 30.0
    DNS_CACHE_MAX_ENTRIES: int = 1000

    # OpenTelemetry & Structured Audit Logging (Track 28)
    OTEL_ENABLED: bool = False
    OTEL_SERVICE_NAME: str = "deadhook"
    OTEL_EXPORTER_OTLP_ENDPOINT: Optional[str] = None
    OTEL_EXPORTER_OTLP_HEADERS: Optional[str] = None
    AUDIT_LOG_ENABLED: bool = True
    AUDIT_LOG_FILE: Optional[str] = None

    # Public Brand & Support Metadata
    SUPPORT_EMAIL: Optional[str] = None

    # Transactional Email Transport (Resend HTTP API)
    EMAIL_PROVIDER: str = "none"  # "none" or "resend"
    RESEND_API_KEY: Optional[str] = None
    EMAIL_FROM: str = "DeadHook <onboarding@resend.dev>"
    EMAIL_HTTP_TIMEOUT_SEC: float = 10.0
    REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS: bool = False

    @field_validator("EMAIL_PROVIDER", mode="before")
    @classmethod
    def validate_email_provider(cls, v: Any) -> str:
        if isinstance(v, str):
            val = v.strip().lower()
            if val in ("none", "resend"):
                return val
        raise ValueError("EMAIL_PROVIDER must be one of: 'none', 'resend'.")

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        if self.MAX_BODY_BYTES > 10 * 1024 * 1024:
            raise ValueError(
                "MAX_BODY_BYTES must not exceed 10 MB (10485760 bytes)."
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
        # DEBUG=False means "not a debug run". Only the explicit test harness is
        # exempt. A development environment with DEBUG=False must still satisfy
        # production-grade safety checks. This closes the fail-open path where
        # ENVIRONMENT=development silently disabled every guard below.
        is_production = (self.ENVIRONMENT == "production") or (
            not self.DEBUG and self.ENVIRONMENT != "test"
        )
        if self.EMAIL_PROVIDER == "resend":
            if not (self.RESEND_API_KEY or "").strip():
                raise ValueError("RESEND_API_KEY must be set when EMAIL_PROVIDER='resend'.")
            if not (self.EMAIL_FROM or "").strip():
                raise ValueError("EMAIL_FROM must be set when EMAIL_PROVIDER='resend'.")
            if is_production and "onboarding@resend.dev" in self.EMAIL_FROM.lower():
                raise ValueError(
                    "Refusing to start in production environment with "
                    "EMAIL_FROM='onboarding@resend.dev'. Verify a custom sending "
                    "domain in Resend first."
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
                    "Refusing to start with DEBUG=False: COOKIE_SECURE=false removes the "
                    "Secure flag from session cookies. Unset COOKIE_SECURE to default to Secure."
                )
            if is_production and self.ALLOWED_HOSTS == ["*"]:
                raise ValueError(
                    "Refusing to start in production environment with wildcard ALLOWED_HOSTS=['*']. "
                    "Explicitly configure your production domain(s) in ALLOWED_HOSTS."
                )
            if self.STATE_BACKEND.lower() == "redis" and not self.REDIS_URL:
                raise ValueError(
                    "Refusing to start with DEBUG=False: REDIS_URL must be set when STATE_BACKEND='redis'."
                )
            if self.QUEUE_BACKEND.lower() == "redis" and not self.REDIS_URL:
                raise ValueError(
                    "Refusing to start with DEBUG=False: REDIS_URL must be set when QUEUE_BACKEND='redis'."
                )
            if (
                self.SECRET_KEY == INSECURE_DEFAULT_SECRET_KEY
                or len(self.SECRET_KEY) < 32
            ):
                raise ValueError(
                    "Refusing to start with DEBUG=False: SECRET_KEY must be overridden with a random string of at least 32 characters."
                )
            if not self.ENCRYPT_PAYLOADS_AT_REST:
                raise ValueError(
                    "Refusing to start with DEBUG=False: ENCRYPT_PAYLOADS_AT_REST must be True in production."
                )
            if not self.PAYLOAD_ENCRYPTION_KEY:
                raise ValueError(
                    "Refusing to start with DEBUG=False: PAYLOAD_ENCRYPTION_KEY must be explicitly set when ENCRYPT_PAYLOADS_AT_REST=True."
                )
            if self.PROCESS_MODE in ("api", "worker"):
                if self.QUEUE_BACKEND != "redis":
                    raise ValueError(
                        f"Refusing to start with DEBUG=False: PROCESS_MODE='{self.PROCESS_MODE}' requires QUEUE_BACKEND='redis' for inter-process message distribution."
                    )
                if self.STATE_BACKEND != "redis":
                    raise ValueError(
                        f"Refusing to start with DEBUG=False: PROCESS_MODE='{self.PROCESS_MODE}' requires STATE_BACKEND='redis' for inter-process rate limiting and broadcaster state."
                    )
            if self.ALLOW_PRIVATE_TARGETS:
                raise ValueError(
                    "Refusing to start with DEBUG=False: ALLOW_PRIVATE_TARGETS must not be enabled outside debug mode."
                )
            # Last guard: an unauthenticated /metrics endpoint is an
            # operational-data leak in any non-debug deployment (audit NET-1).
            if not self.METRICS_SECRET_TOKEN:
                raise ValueError(
                    "Refusing to start with DEBUG=False: METRICS_SECRET_TOKEN must be set to protect the /metrics endpoint (audit NET-1)."
                )
        return self


settings = Settings()
