from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    APP_NAME: str = "DeadHook"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    
    # Server configuration
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    BASE_URL: str = "http://localhost:8000"

    # Database: Async SQLite with WAL mode by default, or async PostgreSQL
    DATABASE_URL: str = "sqlite+aiosqlite:///./deadhook.db"

    # Delivery & Retry Defaults
    DEFAULT_MAX_RETRIES: int = 5
    DEFAULT_TIMEOUT_SEC: float = 10.0
    DEFAULT_BASE_RETRY_DELAY_SEC: float = 5.0
    DEFAULT_MAX_RETRY_DELAY_SEC: float = 3600.0
    DEFAULT_RETRY_JITTER_RATIO: float = 0.25  # +/- 25% jitter

    # Background retry worker
    WORKER_POLL_INTERVAL_SEC: float = 1.0
    WORKER_BATCH_SIZE: int = 50
    WORKER_LEASE_DURATION_SEC: float = 60.0

    # Pluggable Queue Broker Configuration
    QUEUE_BACKEND: str = "builtin"  # "builtin" or "redis"
    REDIS_URL: Optional[str] = None  # e.g., "redis://localhost:6379/0"
    REDIS_DISPATCH_QUEUE: str = "deadhook:queue:dispatch"
    REDIS_RETRY_ZSET: str = "deadhook:queue:retries"
    REDIS_MAX_CONNECTIONS: int = 20

    # Authentication & Session Security
    SECRET_KEY: str = "deadhook_insecure_default_secret_key_change_in_production"
    SESSION_COOKIE_NAME: str = "deadhook_session"
    SESSION_EXPIRY_SECONDS: int = 86400 * 7  # 7 days

    # At-Rest Payload Encryption (AES-256-GCM)
    ENCRYPT_PAYLOADS_AT_REST: bool = True
    PAYLOAD_ENCRYPTION_KEY: Optional[str] = None

    # Optional alerting for Dead Letter events (Discord, Slack, or generic webhook)
    ALERT_WEBHOOK_URL: Optional[str] = None

    # SSRF & Network Security Controls
    ALLOW_PRIVATE_TARGETS: bool = False

    # Observability & Prometheus Metrics
    METRICS_ENABLED: bool = True
    METRICS_SECRET_TOKEN: Optional[str] = None

    # Stripe Billing Configuration ($19/mo SaaS Pro Plan)
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_PRO_PRICE_ID: str = ""


settings = Settings()
