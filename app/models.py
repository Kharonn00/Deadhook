import enum
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Dict, Any, List, Optional
from sqlalchemy import (
    String,
    Text,
    Integer,
    Float,
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    LargeBinary,
    JSON,
    Enum as SAEnum,
    Index,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, foreign

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


logger = logging.getLogger(__name__)


def generate_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _encrypt_utf8(value: str) -> bytes:
    """Encrypts a UTF-8 string value for storage in a binary column."""
    from app.services.crypto import encrypt_payload

    return encrypt_payload(value.encode("utf-8"))


def _decrypt_utf8(blob: Optional[bytes], *, what: str) -> Optional[str]:
    """Decrypts and decodes a stored value. Returns None on failure, with a log.

    PayloadIntegrityError means the ciphertext failed authentication (a key
    change or tampering) and is logged critical. UnicodeDecodeError means the
    plaintext is not valid UTF-8 and is logged warning.
    """
    if not blob:
        return None
    from app.services.crypto import PayloadIntegrityError, decrypt_payload

    try:
        return decrypt_payload(blob).decode("utf-8")
    except PayloadIntegrityError:
        logger.critical(
            f"{what} failed authentication. "
            f"The stored value is corrupted, or the encryption key changed."
        )
        return None
    except UnicodeDecodeError:
        logger.warning(f"{what} is not valid UTF-8. The value cannot be used.")
        return None


def _encrypt_json(value: Any) -> bytes:
    """Serializes a value to JSON and encrypts it for storage in a binary column."""
    from app.services.crypto import encrypt_payload

    return encrypt_payload(json.dumps(value).encode("utf-8"))


def _decrypt_json(blob: Optional[bytes], *, what: str) -> Any:
    """Decrypts and parses a stored JSON value. Returns None on failure, with a log.

    PayloadIntegrityError is logged critical. Unicode and JSON decode errors
    are logged warning.
    """
    if not blob:
        return None
    from app.services.crypto import PayloadIntegrityError, decrypt_payload

    try:
        return json.loads(decrypt_payload(blob).decode("utf-8"))
    except PayloadIntegrityError:
        logger.critical(
            f"{what} failed authentication. "
            f"The stored value is corrupted, or the encryption key changed."
        )
        return None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning(f"{what} could not be parsed: {exc}")
        return None


class _OutboundTargetMixin:
    """Shared accessors for outbound targets (Endpoint, EndpointDestination).

    Carries only the duplicated property and setter code. The encrypted
    columns stay declared on each mapped class so CREATE TABLE column order
    is unchanged.
    """

    if TYPE_CHECKING:
        # Column attributes each concrete mapped class declares. Annotations
        # under TYPE_CHECKING never reach SQLAlchemy declarative, so they add
        # no columns; they only satisfy the type checker. The annotations use
        # the same Mapped[...] types as the mapped classes so variable
        # override invariance holds.
        id: Mapped[str]
        custom_headers_encrypted: Mapped[Optional[bytes]]
        transformation_rules: Mapped[Optional[str]]
        mtls_private_key_encrypted: Mapped[Optional[bytes]]

    @property
    def custom_headers(self) -> Dict[str, str]:
        """Returns the decrypted custom outbound headers dictionary."""
        data = _decrypt_json(
            self.custom_headers_encrypted,
            what=f"Custom headers for {type(self).__name__} {self.id}",
        )
        return data if data is not None else {}

    def decrypt_custom_headers_strict(self) -> Dict[str, str]:
        """Decrypt custom_headers, raising PayloadIntegrityError if non-empty blob fails to decrypt."""
        if not self.custom_headers_encrypted:
            return {}
        data = _decrypt_json(
            self.custom_headers_encrypted,
            what=f"Custom headers for {type(self).__name__} {self.id}",
        )
        if data is None or not isinstance(data, dict):
            from app.services.crypto import PayloadIntegrityError
            raise PayloadIntegrityError(
                f"Custom headers for {type(self).__name__} {self.id} failed integrity check"
            )
        return data

    def set_custom_headers(self, headers: Optional[Dict[str, str]]) -> None:
        """Encrypts and stores custom headers dictionary."""
        if not headers:
            self.custom_headers_encrypted = None
            return
        self.custom_headers_encrypted = _encrypt_json(headers)

    @property
    def parsed_transformation_rules(self) -> Optional[List[Dict[str, Any]]]:
        """Returns the parsed transformation rules list."""
        if not self.transformation_rules:
            return None
        try:
            val = json.loads(self.transformation_rules)
            return val if isinstance(val, list) else None
        except Exception as exc:
            logger.warning(
                f"Transformation rules for {type(self).__name__} {self.id} "
                f"could not be parsed: {exc}"
            )
            return None

    def set_transformation_rules(self, rules: Optional[List[Dict[str, Any]]]) -> None:
        """Serializes and sets transformation rules."""
        if not rules:
            self.transformation_rules = None
            return
        self.transformation_rules = json.dumps(rules)

    @property
    def mtls_private_key(self) -> Optional[str]:
        """Decrypts and returns the mTLS client private key PEM."""
        return _decrypt_utf8(
            self.mtls_private_key_encrypted,
            what=f"mTLS private key for {type(self).__name__} {self.id}",
        )

    @mtls_private_key.setter
    def mtls_private_key(self, val: Optional[str]) -> None:
        """Encrypts and stores the mTLS client private key PEM."""
        if not val or not val.strip():
            self.mtls_private_key_encrypted = None
            return
        self.mtls_private_key_encrypted = _encrypt_utf8(val)


class EventStatus(str, enum.Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    RETRYING = "retrying"
    DEAD_LETTER = "dead_letter"
    MANUALLY_RESOLVED = "manually_resolved"
    FILTERED = "filtered"


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("usr"))
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    hashed_password: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    plan: Mapped[str] = mapped_column(String(32), default="free")
    stripe_customer_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    stripe_subscription_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    subscription_status: Mapped[str] = mapped_column(String(50), default="active")
    session_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    is_totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    totp_secret_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    backup_codes_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    totp_secret_pending_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    backup_codes_pending_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    totp_last_used_step: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # Relationships
    endpoints: Mapped[List["Endpoint"]] = relationship(
        "Endpoint",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    api_keys: Mapped[List["ApiKey"]] = relationship(
        "ApiKey",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    oauth_accounts: Mapped[List["OAuthAccount"]] = relationship(
        "OAuthAccount",
        back_populates="user",
        cascade="all, delete-orphan",
    )

    @property
    def totp_secret(self) -> Optional[str]:
        """Decrypts and returns the TOTP base32 secret."""
        return _decrypt_utf8(self.totp_secret_encrypted, what=f"TOTP secret for user {self.id}")

    @totp_secret.setter
    def totp_secret(self, val: Optional[str]) -> None:
        """Encrypts and stores the TOTP secret."""
        if not val:
            self.totp_secret_encrypted = None
            return
        self.totp_secret_encrypted = _encrypt_utf8(val.strip())

    @property
    def backup_codes(self) -> List[str]:
        """Decrypts and returns the list of hashed backup codes."""
        codes = _decrypt_json(self.backup_codes_encrypted, what=f"Backup codes for user {self.id}")
        return codes if codes is not None else []

    def set_backup_codes(self, codes: Optional[List[str]]) -> None:
        """Encrypts and stores the list of hashed backup codes."""
        if not codes:
            self.backup_codes_encrypted = None
            return
        self.backup_codes_encrypted = _encrypt_json(codes)

    @property
    def totp_secret_pending(self) -> Optional[str]:
        """Decrypts and returns the pending TOTP secret generated during setup."""
        return _decrypt_utf8(
            self.totp_secret_pending_encrypted, what=f"Pending TOTP secret for user {self.id}"
        )

    @totp_secret_pending.setter
    def totp_secret_pending(self, val: Optional[str]) -> None:
        """Encrypts and stores the pending TOTP secret."""
        if not val:
            self.totp_secret_pending_encrypted = None
            return
        self.totp_secret_pending_encrypted = _encrypt_utf8(val.strip())

    @property
    def pending_backup_codes(self) -> List[str]:
        """Decrypts and returns the pending hashed backup codes generated during setup."""
        codes = _decrypt_json(
            self.backup_codes_pending_encrypted, what=f"Pending backup codes for user {self.id}"
        )
        return codes if codes is not None else []

    def set_pending_backup_codes(self, codes: Optional[List[str]]) -> None:
        """Encrypts and stores the pending hashed backup codes."""
        if not codes:
            self.backup_codes_pending_encrypted = None
            return
        self.backup_codes_pending_encrypted = _encrypt_json(codes)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("key"))
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="api_keys")


class Endpoint(_OutboundTargetMixin, Base):
    __tablename__ = "endpoints"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("ep"))
    user_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    target_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    secret_token: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: uuid.uuid4().hex)
    signing_secret: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=lambda: uuid.uuid4().hex)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    max_retries: Mapped[int] = mapped_column(Integer, default=5)
    timeout_sec: Mapped[float] = mapped_column(Float, default=10.0)
    rate_limit_per_minute: Mapped[int] = mapped_column(Integer, default=60, server_default="60")
    rate_limit_burst: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    provider: Mapped[str] = mapped_column(String(32), default="generic", server_default="generic")
    provider_secret_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    filter_events_include: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    filter_events_exclude: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    retention_days_delivered: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    retention_days_dead_letter: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    archive_cold_storage: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    custom_headers_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    transformation_rules: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mtls_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    mtls_certificate_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mtls_private_key_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    mtls_ca_cert_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    egress_proxy_url_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    deduplication_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    deduplication_window_sec: Mapped[int] = mapped_column(Integer, default=300, server_default="300")
    deduplication_header: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    deduplication_json_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    deduplication_use_payload_hash: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # Relationships
    user: Mapped[Optional["User"]] = relationship("User", back_populates="endpoints")
    destinations: Mapped[List["EndpointDestination"]] = relationship(
        "EndpointDestination",
        back_populates="endpoint",
        cascade="all, delete-orphan",
        order_by="EndpointDestination.created_at",
        lazy="selectin",
    )
    events: Mapped[List["WebhookEvent"]] = relationship(
        "WebhookEvent",
        back_populates="endpoint",
        cascade="all, delete-orphan",
        order_by="desc(WebhookEvent.created_at)",
    )

    @property
    def provider_secret_configured(self) -> bool:
        """True when a secret is stored, whether or not it can be decrypted."""
        return bool(self.provider_secret_encrypted)

    @property
    def provider_secret(self) -> Optional[str]:
        """Decrypts and returns the provider signing secret.

        A legacy plaintext value returns as written. A value that fails
        authentication returns None and logs a critical error. The raw
        ciphertext is never returned as a secret.
        """
        return _decrypt_utf8(
            self.provider_secret_encrypted,
            what=f"Provider secret for endpoint {self.id}",
        )

    @provider_secret.setter
    def provider_secret(self, val: Optional[str]) -> None:
        """Encrypts and stores the provider signing secret."""
        if not val:
            self.provider_secret_encrypted = None
            return
        from app.services.crypto import encrypt_payload
        self.provider_secret_encrypted = encrypt_payload(val.encode("utf-8"))

    @property
    def egress_proxy_url(self) -> Optional[str]:
        """Decrypts and returns the egress proxy URL."""
        if not self.egress_proxy_url_encrypted:
            return None
        from app.services.crypto import decrypt_value
        return decrypt_value(self.egress_proxy_url_encrypted)

    @egress_proxy_url.setter
    def egress_proxy_url(self, val: Optional[str]) -> None:
        """Encrypts and stores the egress proxy URL."""
        if not val or not val.strip():
            self.egress_proxy_url_encrypted = None
            return
        from app.services.crypto import encrypt_value
        self.egress_proxy_url_encrypted = encrypt_value(val.strip())


class EndpointDestination(_OutboundTargetMixin, Base):
    __tablename__ = "endpoint_destinations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("dst"))
    endpoint_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("endpoints.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    target_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    custom_headers_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    transformation_rules: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mtls_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    mtls_certificate_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mtls_private_key_encrypted: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    mtls_ca_cert_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # Relationships
    endpoint: Mapped["Endpoint"] = relationship("Endpoint", back_populates="destinations")
    events: Mapped[List["WebhookEvent"]] = relationship(
        "WebhookEvent",
        back_populates="destination",
    )


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("evt"))
    endpoint_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("endpoints.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    destination_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("endpoint_destinations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    destination_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    parent_event_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        nullable=True,
        index=True,
    )
    http_method: Mapped[str] = mapped_column(String(10), default="POST")
    headers: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    raw_payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    content_type: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    query_params: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    source_ip: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)

    status: Mapped[EventStatus] = mapped_column(
        SAEnum(
            EventStatus,
            values_callable=lambda obj: [e.value for e in obj],
            native_enum=True,
            name="eventstatus",
            validate_strings=True,
        ),
        default=EventStatus.PENDING,
        index=True,
        nullable=False,
    )
    attempts_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    manual_replay_count: Mapped[int] = mapped_column(Integer, default=0)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    schema_analyzed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    def __init__(self, **kwargs):
        if "created_at" not in kwargs or kwargs["created_at"] is None:
            kwargs["created_at"] = utcnow()
        super().__init__(**kwargs)

    # Relationships
    endpoint: Mapped["Endpoint"] = relationship("Endpoint", back_populates="events")
    destination: Mapped[Optional["EndpointDestination"]] = relationship(
        "EndpointDestination",
        back_populates="events",
        lazy="selectin",
    )
    parent_event: Mapped[Optional["WebhookEvent"]] = relationship(
        "WebhookEvent",
        remote_side="WebhookEvent.id",
        primaryjoin="foreign(WebhookEvent.parent_event_id) == WebhookEvent.id",
        back_populates="child_events",
    )
    child_events: Mapped[List["WebhookEvent"]] = relationship(
        "WebhookEvent",
        primaryjoin="WebhookEvent.id == foreign(WebhookEvent.parent_event_id)",
        back_populates="parent_event",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    attempts: Mapped[List["DeliveryAttempt"]] = relationship(
        "DeliveryAttempt",
        back_populates="event",
        cascade="all, delete-orphan",
        order_by="DeliveryAttempt.attempt_number",
    )

    @property
    def decrypted_payload(self) -> bytes:
        """Returns the decrypted payload bytes."""
        from app.services.crypto import decrypt_payload, PayloadIntegrityError
        try:
            return decrypt_payload(self.raw_payload)
        except PayloadIntegrityError:
            return b"<Integrity check failed: corrupted ciphertext>"

    @property
    def payload_text(self) -> str:
        """Returns the payload as decoded text for dashboard previews (decrypting if stored encrypted)."""
        decrypted = self.decrypted_payload
        try:
            return decrypted.decode("utf-8")
        except UnicodeDecodeError:
            return f"<Binary data: {len(decrypted)} bytes>"

    @property
    def provider(self) -> str:
        """Determines the provider from the endpoint setting or headers."""
        if self.endpoint and self.endpoint.provider and self.endpoint.provider != "generic":
            return self.endpoint.provider
        from app.services.provider import detect_provider
        return detect_provider(self.headers or {})

    @property
    def event_type(self) -> Optional[str]:
        """Extracts the event type from headers or payload."""
        from app.services.provider import extract_event_type
        return extract_event_type(self.provider, self.headers or {}, self.decrypted_payload)

    __table_args__ = (
        Index("idx_worker_poll", "status", "next_retry_at"),
        Index("idx_retention_sweep", "status", "created_at"),
        Index("idx_schema_pending", "schema_analyzed_at", "created_at"),
    )


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("att"))
    event_id: Mapped[str] = mapped_column(
        String(36),
        index=True,
        nullable=False,
    )
    event_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        index=True,
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    target_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)

    response_status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    response_headers: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    response_body: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_success: Mapped[bool] = mapped_column(Boolean, default=False)
    is_manual_replay: Mapped[bool] = mapped_column(Boolean, default=False)

    def __init__(self, **kwargs):
        if "event_created_at" not in kwargs or kwargs["event_created_at"] is None:
            kwargs["event_created_at"] = utcnow()
        super().__init__(**kwargs)

    # Relationships
    event: Mapped["WebhookEvent"] = relationship("WebhookEvent", back_populates="attempts")

    __table_args__ = (
        ForeignKeyConstraint(
            ["event_id", "event_created_at"],
            ["webhook_events.id", "webhook_events.created_at"],
            ondelete="CASCADE",
        ),
        Index("idx_delivery_attempts_event", "event_id", "event_created_at"),
    )


class EmailOtp(Base):
    __tablename__ = "email_otps"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("otp"))
    user_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    email: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempts_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, server_default="3")
    purpose: Mapped[str] = mapped_column(String(32), default="login", server_default="login")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    is_used: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    # Relationships
    user: Mapped[Optional["User"]] = relationship("User")


class OAuthAccount(Base):
    __tablename__ = "oauth_accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("oa"))
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="oauth_accounts")

    __table_args__ = (
        Index("idx_provider_user_id", "provider", "provider_user_id", unique=True),
    )


class PayloadSchemaField(Base):
    __tablename__ = "payload_schema_fields"

    endpoint_id: Mapped[str] = mapped_column(String(36), ForeignKey("endpoints.id", ondelete="CASCADE"), primary_key=True)
    field_path: Mapped[str] = mapped_column(String(512), primary_key=True)
    types: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    is_baseline: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    seen_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_streak: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class PayloadSchemaDrift(Base):
    __tablename__ = "payload_schema_drifts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: generate_id("drf"))
    endpoint_id: Mapped[str] = mapped_column(String(36), ForeignKey("endpoints.id", ondelete="CASCADE"), nullable=False, index=True)
    event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    change_type: Mapped[str] = mapped_column(String(32), nullable=False)
    field_path: Mapped[str] = mapped_column(String(512), nullable=False)
    previous_types: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    current_types: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("idx_payload_schema_drifts_cooldown", "endpoint_id", "field_path", "change_type", "detected_at"),
    )
