"""Define SQLAlchemy ORM models for DeadHook tables and encrypted fields.

This module declares tables for users, API keys, OAuth accounts, email OTPs,
endpoints, fan-out destinations, events, delivery attempts, and schema drift.
`WebhookEvent` uses a composite primary key `(id, created_at)` to support
monthly range partitioning on PostgreSQL. `DeliveryAttempt` references both
key columns so partition deletes cascade cleanly.
"""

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
    text,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Mapped, mapped_column, relationship, foreign

from app.database import Base


def utcnow() -> datetime:
    """Return the current timezone-aware UTC timestamp.

    Returns:
        Current UTC datetime with timezone info set to `timezone.utc`.
    """
    return datetime.now(timezone.utc)


logger = logging.getLogger(__name__)


def generate_id(prefix: str) -> str:
    """Create a prefixed unique identifier using 16 random hex characters.

    Args:
        prefix: Short entity prefix such as `usr`, `ep`, or `evt`.

    Returns:
        Prefixed identifier formatted as `<prefix>_<16-hex-chars>`.
    """
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _encrypt_utf8(value: str, *, purpose: Optional[str] = None) -> bytes:
    """Encrypt a UTF-8 string for storage in a binary column.

    Args:
        value: Plaintext string to encrypt.
        purpose: Domain-separation label for key derivation.

    Returns:
        Encrypted byte payload ready for database storage.
    """
    from app.services.crypto import encrypt_payload

    return encrypt_payload(value.encode("utf-8"), purpose=purpose)


def _decrypt_utf8(
    blob: Optional[bytes],
    *,
    what: str,
    purpose: Optional[str] = None,
) -> Optional[str]:
    """Decrypt and decode a stored UTF-8 value.

    This helper logs a critical error on `PayloadIntegrityError` and a warning
    on `UnicodeDecodeError`. Both failure paths return `None` instead of
    returning raw ciphertext.

    Args:
        blob: Encrypted bytes read from a binary column, or `None`.
        what: Context label included in error log entries.
        purpose: Domain-separation label for key derivation.

    Returns:
        Decoded UTF-8 string, or `None` when empty or unreadable.
    """
    if not blob:
        return None
    from app.services.crypto import PayloadIntegrityError, decrypt_payload

    try:
        return decrypt_payload(blob, purpose=purpose).decode("utf-8")
    except PayloadIntegrityError:
        logger.critical(
            f"{what} failed authentication. "
            f"The stored value is corrupted, or the encryption key changed."
        )
        return None
    except UnicodeDecodeError:
        logger.warning(f"{what} is not valid UTF-8. The value cannot be used.")
        return None


def _encrypt_json(value: Any, *, purpose: Optional[str] = None) -> bytes:
    """Serialize a Python object to JSON and encrypt the bytes.

    Args:
        value: JSON-serializable object to store in a binary column.
        purpose: Domain-separation label for key derivation.

    Returns:
        Encrypted UTF-8 JSON bytes.
    """
    from app.services.crypto import encrypt_payload

    return encrypt_payload(json.dumps(value).encode("utf-8"), purpose=purpose)


def _decrypt_json(
    blob: Optional[bytes],
    *,
    what: str,
    purpose: Optional[str] = None,
) -> Any:
    """Decrypt and parse a stored JSON value.

    This helper logs a critical error on `PayloadIntegrityError` and a warning
    on UTF-8 or JSON parse errors.

    Args:
        blob: Encrypted JSON bytes read from a binary column, or `None`.
        what: Context label included in error log entries.
        purpose: Domain-separation label for key derivation.

    Returns:
        Parsed JSON value, or `None` when empty or unreadable.
    """
    if not blob:
        return None
    from app.services.crypto import PayloadIntegrityError, decrypt_payload

    try:
        return json.loads(decrypt_payload(blob, purpose=purpose).decode("utf-8"))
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
    """Provide shared encrypted field accessors for outbound webhook targets.

    `Endpoint` and `EndpointDestination` inherit these properties and setters.
    Each concrete model declares its own columns to preserve table column
    order across migrations.
    """

    if TYPE_CHECKING:
        # Declare column stubs only for static analysis so SQLAlchemy does not
        # add duplicate mapped columns on concrete subclasses.
        id: Mapped[str]
        custom_headers_encrypted: Mapped[Optional[bytes]]
        transformation_rules: Mapped[Optional[str]]
        mtls_private_key_encrypted: Mapped[Optional[bytes]]

    @property
    def custom_headers(self) -> Dict[str, str]:
        """Decrypt and return the custom outbound headers mapping.

        Returns:
            Decrypted header dictionary, or an empty dictionary on failure.
        """
        data = _decrypt_json(
            self.custom_headers_encrypted,
            what=f"Custom headers for {type(self).__name__} {self.id}",
            purpose="custom_headers",
        )
        return data if data is not None else {}

    def decrypt_custom_headers_strict(self) -> Dict[str, str]:
        """Decrypt custom outbound headers and fail closed on corruption.

        Returns:
            Decrypted header dictionary, or an empty dictionary when unset.

        Raises:
            PayloadIntegrityError: If stored ciphertext fails decryption or
                does not decode to a dictionary.
        """
        if not self.custom_headers_encrypted:
            return {}
        data = _decrypt_json(
            self.custom_headers_encrypted,
            what=f"Custom headers for {type(self).__name__} {self.id}",
            purpose="custom_headers",
        )
        # Fail closed when configured headers cannot decrypt so callers do not
        # send requests without required authentication headers.
        if data is None or not isinstance(data, dict):
            from app.services.crypto import PayloadIntegrityError

            raise PayloadIntegrityError(
                f"Custom headers for {type(self).__name__} {self.id} "
                "failed integrity check"
            )
        return data

    def set_custom_headers(self, headers: Optional[Dict[str, str]]) -> None:
        """Encrypt and store custom outbound headers.

        Args:
            headers: Header mapping to store, or `None`/empty to clear it.
        """
        if not headers:
            self.custom_headers_encrypted = None
            return
        self.custom_headers_encrypted = _encrypt_json(headers, purpose="custom_headers")

    @property
    def parsed_transformation_rules(self) -> Optional[List[Dict[str, Any]]]:
        """Parse and return the stored payload transformation rules.

        Returns:
            List of transformation rule dictionaries, or `None` when unset or
            invalid.
        """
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
        """Serialize and store payload transformation rules as JSON.

        Args:
            rules: Rule list to store, or `None`/empty to clear stored rules.
        """
        if not rules:
            self.transformation_rules = None
            return
        self.transformation_rules = json.dumps(rules)

    @property
    def mtls_private_key(self) -> Optional[str]:
        """Decrypt and return the mTLS client private key in PEM format.

        Returns:
            PEM-encoded private key string, or `None` when unset or unreadable.
        """
        return _decrypt_utf8(
            self.mtls_private_key_encrypted,
            what=f"mTLS private key for {type(self).__name__} {self.id}",
            purpose="mtls_private_key",
        )

    @mtls_private_key.setter
    def mtls_private_key(self, val: Optional[str]) -> None:
        """Encrypt and store the mTLS client private key in PEM format.

        Args:
            val: PEM-encoded private key string, or blank/`None` to clear it.
        """
        if not val or not val.strip():
            self.mtls_private_key_encrypted = None
            return
        self.mtls_private_key_encrypted = _encrypt_utf8(val, purpose="mtls_private_key")


class EventStatus(str, enum.Enum):
    """Define lifecycle states for a stored webhook event.

    Values stay lowercase to match the PostgreSQL `eventstatus` native enum.
    """

    PENDING = "pending"
    DELIVERED = "delivered"
    RETRYING = "retrying"
    DEAD_LETTER = "dead_letter"
    MANUALLY_RESOLVED = "manually_resolved"
    FILTERED = "filtered"


class User(Base):
    """Represent a registered account with billing and two-factor state.

    Each user owns endpoints, API keys, and linked OAuth accounts. Encrypted
    columns store active and pending TOTP secrets and hashed backup codes.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("usr"),
    )
    email: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        index=True,
        nullable=False,
    )
    email_verified: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )
    hashed_password: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    plan: Mapped[str] = mapped_column(String(32), default="free")
    stripe_customer_id: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
        index=True,
    )
    stripe_subscription_id: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
    )
    subscription_status: Mapped[str] = mapped_column(String(50), default="active")
    session_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    is_totp_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )
    totp_secret_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    backup_codes_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    totp_secret_pending_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    backup_codes_pending_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    totp_last_used_step: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    terms_accepted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    terms_version: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
    )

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
        """Decrypt and return the active TOTP base32 secret.

        Returns:
            Base32 secret string, or `None` when unset or unreadable.
        """
        return _decrypt_utf8(
            self.totp_secret_encrypted,
            what=f"TOTP secret for user {self.id}",
            purpose="totp_secret",
        )

    @totp_secret.setter
    def totp_secret(self, val: Optional[str]) -> None:
        """Encrypt and store the active TOTP base32 secret.

        Args:
            val: Base32 secret string, or `None`/empty to clear it.
        """
        if not val:
            self.totp_secret_encrypted = None
            return
        self.totp_secret_encrypted = _encrypt_utf8(val.strip(), purpose="totp_secret")

    @property
    def backup_codes(self) -> List[str]:
        """Decrypt and return the active hashed backup codes.

        Returns:
            List of hashed backup codes, or an empty list when unset or
            unreadable.
        """
        codes = _decrypt_json(
            self.backup_codes_encrypted,
            what=f"Backup codes for user {self.id}",
            purpose="backup_codes",
        )
        return codes if codes is not None else []

    def set_backup_codes(self, codes: Optional[List[str]]) -> None:
        """Encrypt and store the active hashed backup codes.

        Args:
            codes: Hashed backup codes to store, or `None`/empty to clear them.
        """
        if not codes:
            self.backup_codes_encrypted = None
            return
        self.backup_codes_encrypted = _encrypt_json(codes, purpose="backup_codes")

    @property
    def totp_secret_pending(self) -> Optional[str]:
        """Decrypt and return the pending TOTP secret created during setup.

        Returns:
            Pending base32 secret string, or `None` when unset or unreadable.
        """
        return _decrypt_utf8(
            self.totp_secret_pending_encrypted,
            what=f"Pending TOTP secret for user {self.id}",
            purpose="totp_secret",
        )

    @totp_secret_pending.setter
    def totp_secret_pending(self, val: Optional[str]) -> None:
        """Encrypt and store the pending TOTP secret.

        Args:
            val: Pending base32 secret string, or `None`/empty to clear it.
        """
        if not val:
            self.totp_secret_pending_encrypted = None
            return
        self.totp_secret_pending_encrypted = _encrypt_utf8(val.strip(), purpose="totp_secret")

    @property
    def pending_backup_codes(self) -> List[str]:
        """Decrypt and return pending hashed backup codes created during setup.

        Returns:
            List of pending hashed backup codes, or an empty list when unset
            or unreadable.
        """
        codes = _decrypt_json(
            self.backup_codes_pending_encrypted,
            what=f"Pending backup codes for user {self.id}",
            purpose="backup_codes",
        )
        return codes if codes is not None else []

    def set_pending_backup_codes(self, codes: Optional[List[str]]) -> None:
        """Encrypt and store the pending hashed backup codes.

        Args:
            codes: Pending hashed backup codes, or `None`/empty to clear them.
        """
        if not codes:
            self.backup_codes_pending_encrypted = None
            return
        self.backup_codes_pending_encrypted = _encrypt_json(codes, purpose="backup_codes")


class ApiKey(Base):
    """Represent a hashed bearer credential owned by a user.

    DeadHook stores only the SHA-256 hash and a display prefix so the raw API
    key never appears in the database.
    """

    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("key"),
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    key_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
        nullable=False,
    )
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
    )
    last_used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    user: Mapped["User"] = relationship("User", back_populates="api_keys")


class Endpoint(_OutboundTargetMixin, Base):
    """Represent a registered inbound webhook endpoint and its delivery policy.

    An endpoint receives requests on a unique token path and verifies optional
    provider signatures. It then applies filters and deduplication before
    sending events to its primary target URL or fan-out destinations.
    """

    __tablename__ = "endpoints"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("ep"),
    )
    user_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(
        String(100),
        unique=True,
        index=True,
        nullable=False,
    )
    target_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    secret_token: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
        default=lambda: uuid.uuid4().hex,
    )
    _signing_secret_legacy: Mapped[Optional[str]] = mapped_column(
        "signing_secret",
        String(64),
        nullable=True,
    )
    signing_secret_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    max_retries: Mapped[int] = mapped_column(Integer, default=5)
    timeout_sec: Mapped[float] = mapped_column(Float, default=10.0)
    rate_limit_per_minute: Mapped[int] = mapped_column(
        Integer,
        default=60,
        server_default="60",
    )
    rate_limit_burst: Mapped[int] = mapped_column(
        Integer,
        default=10,
        server_default="10",
    )
    provider: Mapped[str] = mapped_column(
        String(32),
        default="generic",
        server_default="generic",
    )
    provider_secret_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    filter_events_include: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    filter_events_exclude: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    retention_days_delivered: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
    )
    retention_days_dead_letter: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
    )
    archive_cold_storage: Mapped[Optional[bool]] = mapped_column(
        Boolean,
        nullable=True,
    )
    custom_headers_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    transformation_rules: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mtls_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )
    mtls_certificate_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mtls_private_key_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    mtls_ca_cert_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    egress_proxy_url_encrypted: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )
    deduplication_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )
    deduplication_window_sec: Mapped[int] = mapped_column(
        Integer,
        default=300,
        server_default="300",
    )
    deduplication_header: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
    )
    deduplication_json_path: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )
    deduplication_use_payload_hash: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
    )

    user: Mapped[Optional["User"]] = relationship("User", back_populates="endpoints")
    # Loaded explicitly with `selectinload(Endpoint.destinations)` at every
    # call site; model-level eager loading forced a second query on every
    # endpoint read, including cache and poll paths that never touch it.
    destinations: Mapped[List["EndpointDestination"]] = relationship(
        "EndpointDestination",
        back_populates="endpoint",
        cascade="all, delete-orphan",
        order_by="EndpointDestination.created_at",
    )
    events: Mapped[List["WebhookEvent"]] = relationship(
        "WebhookEvent",
        back_populates="endpoint",
        cascade="all, delete-orphan",
        order_by="desc(WebhookEvent.created_at)",
    )

    def __init__(self, **kwargs):
        """Create the endpoint and generate an encrypted signing secret by default."""
        if (
            "signing_secret" not in kwargs
            and "signing_secret_encrypted" not in kwargs
            and "_signing_secret_legacy" not in kwargs
        ):
            kwargs["signing_secret"] = uuid.uuid4().hex
        super().__init__(**kwargs)

    @property
    def signing_secret_configured(self) -> bool:
        """Return whether an outbound signing secret is stored."""
        return bool(self.signing_secret_encrypted or self._signing_secret_legacy)

    @property
    def signing_secret(self) -> Optional[str]:
        """Decrypt and return the outbound HMAC signing secret."""
        if self.signing_secret_encrypted is not None:
            return _decrypt_utf8(
                self.signing_secret_encrypted,
                what=f"Signing secret for endpoint {self.id}",
                purpose="signing_secret",
            )
        return self._signing_secret_legacy

    @signing_secret.setter
    def signing_secret(self, val: Optional[str]) -> None:
        """Encrypt and store the outbound HMAC signing secret."""
        if not val:
            self.signing_secret_encrypted = None
            self._signing_secret_legacy = None
            return
        self.signing_secret_encrypted = _encrypt_utf8(val, purpose="signing_secret")
        self._signing_secret_legacy = None

    @property
    def provider_secret_configured(self) -> bool:
        """Return whether an encrypted provider secret is stored.

        Returns:
            `True` when `provider_secret_encrypted` is non-empty, even if
            decryption fails.
        """
        return bool(self.provider_secret_encrypted)

    @property
    def provider_secret(self) -> Optional[str]:
        """Decrypt and return the provider signing secret.

        Legacy plaintext values return as stored. Values that fail
        authentication log a critical error and return `None` instead of raw
        ciphertext.

        Returns:
            Provider signing secret string, or `None` when unset or unreadable.
        """
        return _decrypt_utf8(
            self.provider_secret_encrypted,
            what=f"Provider secret for endpoint {self.id}",
            purpose="provider_secret",
        )

    @provider_secret.setter
    def provider_secret(self, val: Optional[str]) -> None:
        """Encrypt and store the provider signing secret.

        Args:
            val: Provider signing secret string, or `None`/empty to clear it.
        """
        if not val:
            self.provider_secret_encrypted = None
            return
        from app.services.crypto import encrypt_payload

        self.provider_secret_encrypted = encrypt_payload(val.encode("utf-8"), purpose="provider_secret")

    @property
    def egress_proxy_url(self) -> Optional[str]:
        """Decrypt and return the egress proxy URL.

        Returns:
            Decrypted proxy URL string, or `None` when unset.
        """
        if not self.egress_proxy_url_encrypted:
            return None
        from app.services.crypto import decrypt_value

        return decrypt_value(self.egress_proxy_url_encrypted, purpose="egress_proxy_url")

    @egress_proxy_url.setter
    def egress_proxy_url(self, val: Optional[str]) -> None:
        """Encrypt and store the egress proxy URL.

        Args:
            val: Proxy URL string, or blank/`None` to clear it.
        """
        if not val or not val.strip():
            self.egress_proxy_url_encrypted = None
            return
        from app.services.crypto import encrypt_value

        self.egress_proxy_url_encrypted = encrypt_value(val.strip(), purpose="egress_proxy_url")


class EndpointDestination(_OutboundTargetMixin, Base):
    """Represent a fan-out delivery destination attached to an endpoint.

    Each destination defines its own target URL, custom headers, payload
    transformation rules, and optional mTLS credentials.
    """

    __tablename__ = "endpoint_destinations"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("dst"),
    )
    endpoint_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("endpoints.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    target_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    custom_headers_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    transformation_rules: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mtls_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )
    mtls_certificate_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mtls_private_key_encrypted: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    mtls_ca_cert_pem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
    )

    endpoint: Mapped["Endpoint"] = relationship(
        "Endpoint",
        back_populates="destinations",
    )
    events: Mapped[List["WebhookEvent"]] = relationship(
        "WebhookEvent",
        back_populates="destination",
    )


class WebhookEvent(Base):
    """Represent a buffered webhook event and its delivery lifecycle state.

    This table uses a composite primary key `(id, created_at)` so PostgreSQL
    can range-partition rows by month. `raw_payload` stores original bytes (or
    their AES-256-GCM ciphertext) to prevent JSON re-serialization drift.
    """

    __tablename__ = "webhook_events"

    # Part of the composite primary key `(id, created_at)` for monthly
    # range partitioning on PostgreSQL.
    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("evt"),
    )
    endpoint_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("endpoints.id", ondelete="CASCADE"),
        nullable=False,
    )
    destination_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("endpoint_destinations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    destination_name: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
    )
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

    # Serialize enum values in lowercase to match the PostgreSQL
    # `eventstatus` type instead of SQLAlchemy's default member-name casing.
    status: Mapped[EventStatus] = mapped_column(
        SAEnum(
            EventStatus,
            values_callable=lambda obj: [e.value for e in obj],
            native_enum=True,
            name="eventstatus",
            validate_strings=True,
        ),
        default=EventStatus.PENDING,
        nullable=False,
    )
    attempts_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    manual_replay_count: Mapped[int] = mapped_column(Integer, default=0)
    # Set on manual replay. `updated_at` bumps on every lease claim, so it
    # cannot age a replayed event out of the retry window.
    last_replayed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
        index=True,
    )
    is_duplicate: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )
    schema_analyzed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Persist the provider event type at ingest so list queries and dispatch
    # filters skip repeated payload JSON parsing. Stored as a private attribute
    # because the public name is a computed property with a legacy fallback.
    _event_type: Mapped[Optional[str]] = mapped_column(
        "event_type",
        String(128),
        nullable=True,
    )

    # Partition key paired with `id` in the composite primary key so
    # PostgreSQL routes inserts and retention deletes to monthly partitions.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        primary_key=True,
        default=utcnow,
        index=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
    )

    def __init__(self, **kwargs):
        """Create the event and assign `created_at` before database flush.

        Assigning `created_at` eagerly supplies the full composite primary key
        `(id, created_at)` before SQLAlchemy flushes the row.

        Args:
            **kwargs: Column and relationship values for the event.
        """
        if "created_at" not in kwargs or kwargs["created_at"] is None:
            kwargs["created_at"] = utcnow()
        super().__init__(**kwargs)

    endpoint: Mapped["Endpoint"] = relationship("Endpoint", back_populates="events")
    # Loaded explicitly with `selectinload(WebhookEvent.destination)` where
    # dispatch and the event drawer need it.
    destination: Mapped[Optional["EndpointDestination"]] = relationship(
        "EndpointDestination",
        back_populates="events",
    )
    # Join fan-out rows without a DB FK because PostgreSQL requires the full
    # composite key `(id, created_at)` for foreign keys.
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
    )
    attempts: Mapped[List["DeliveryAttempt"]] = relationship(
        "DeliveryAttempt",
        back_populates="event",
        cascade="all, delete-orphan",
        order_by="DeliveryAttempt.attempt_number",
    )

    @property
    def decrypted_payload(self) -> bytes:
        """Decrypt and return the raw payload bytes.

        Returns:
            Decrypted payload bytes, or an error placeholder on integrity
            failure.
        """
        from app.services.crypto import decrypt_payload, PayloadIntegrityError

        try:
            return decrypt_payload(self.raw_payload, purpose="webhook_payload")
        except PayloadIntegrityError:
            return b"<Integrity check failed: corrupted ciphertext>"

    @property
    def payload_text(self) -> str:
        """Decode the decrypted payload as UTF-8 text for UI display.

        Returns:
            UTF-8 payload text, or a byte-length placeholder for binary bodies.
        """
        decrypted = self.decrypted_payload
        try:
            return decrypted.decode("utf-8")
        except UnicodeDecodeError:
            return f"<Binary data: {len(decrypted)} bytes>"

    @property
    def provider(self) -> str:
        """Identify the webhook provider from the endpoint setting or headers.

        Returns:
            Normalized provider identifier such as `stripe`, `github`, or
            `generic`.
        """
        if (
            self.endpoint
            and self.endpoint.provider
            and self.endpoint.provider != "generic"
        ):
            return self.endpoint.provider
        from app.services.provider import detect_provider

        return detect_provider(self.headers or {})

    @property
    def event_type(self) -> Optional[str]:
        """Return the stored event type, or extract it from stored fields.

        Prefer the persisted `event_type` column written at ingest. Legacy rows
        fall back to header and payload parsing. The fallback reads
        `raw_payload` only when it is already loaded; a deferred BLOB must not
        trigger an implicit lazy load inside an async session
        (`MissingGreenlet`), so header-only extraction uses an empty payload.
        The provider lookup follows the same rule for the `endpoint`
        relationship.

        Returns:
            Event type string, or `None` when the provider supplies none.
        """
        if self._event_type is not None:
            return self._event_type

        from app.services.provider import detect_provider, extract_event_type

        state = sa_inspect(self)
        payload = (
            self.decrypted_payload
            if "raw_payload" in state.dict
            else b""
        )
        if "endpoint" in state.dict:
            provider = self.provider
        else:
            provider = detect_provider(self.headers or {})
        return extract_event_type(provider, self.headers or {}, payload)

    @event_type.setter
    def event_type(self, val: Optional[str]) -> None:
        """Store the event type and truncate it to the column limit.

        Args:
            val: Event type string, or `None` to clear the stored value.
        """
        self._event_type = None if val is None else str(val)[:128]

    __table_args__ = (
        # Composite indexes replace the redundant single-column
        # `endpoint_id` and `status` indexes dropped in 0018.
        Index("idx_webhook_events_ep_created", "endpoint_id", "created_at"),
        Index("idx_webhook_events_ep_status_created", "endpoint_id", "status", "created_at"),
        # Partial indexes on PostgreSQL only. The `WHERE` clauses match the
        # worker poll and schema-drift scans; SQLite ignores the dialect
        # clause and keeps the full indexes created by 0012 and 0014.
        Index(
            "idx_worker_poll",
            "status",
            "next_retry_at",
            postgresql_where=text("status IN ('pending', 'retrying')"),
        ),
        Index("idx_retention_sweep", "status", "created_at"),
        Index(
            "idx_schema_pending",
            "schema_analyzed_at",
            "created_at",
            postgresql_where=text(
                "schema_analyzed_at IS NULL "
                "AND parent_event_id IS NULL "
                "AND is_duplicate = false"
            ),
        ),
    )


class DeliveryAttempt(Base):
    """Represent one outbound HTTP delivery attempt for a webhook event.

    This table references the composite key `(event_id, event_created_at)` of
    `WebhookEvent` so PostgreSQL cascades deletes across monthly partitions.
    """

    __tablename__ = "delivery_attempts"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("att"),
    )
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
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)

    response_status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    response_headers: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSON,
        nullable=True,
    )
    response_body: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_success: Mapped[bool] = mapped_column(Boolean, default=False)
    is_manual_replay: Mapped[bool] = mapped_column(Boolean, default=False)

    def __init__(self, **kwargs):
        """Create the attempt and assign `event_created_at` before flush.

        Assigning `event_created_at` eagerly populates the composite foreign
        key to `webhook_events(id, created_at)` when callers omit it.

        Args:
            **kwargs: Column and relationship values for the delivery attempt.
        """
        if "event_created_at" not in kwargs or kwargs["event_created_at"] is None:
            kwargs["event_created_at"] = utcnow()
        super().__init__(**kwargs)

    event: Mapped["WebhookEvent"] = relationship(
        "WebhookEvent",
        back_populates="attempts",
    )

    # Reference both composite primary key columns so PostgreSQL enforces
    # cascading deletes on the partitioned `webhook_events` table.
    __table_args__ = (
        ForeignKeyConstraint(
            ["event_id", "event_created_at"],
            ["webhook_events.id", "webhook_events.created_at"],
            ondelete="CASCADE",
        ),
        Index("idx_delivery_attempts_event", "event_id", "event_created_at"),
        # Covers success-rate lookups per event. `latency_ms` rides the index
        # leaf on PostgreSQL only (`INCLUDE`), keeping the payload off the key.
        Index(
            "idx_delivery_attempts_event_success",
            "event_id",
            "event_created_at",
            "is_success",
            postgresql_include=["latency_ms"],
        ),
    )


class EmailOtp(Base):
    """Represent a single-use email verification or login code.

    DeadHook stores only the hashed code and enforces attempt limits and
    expiration windows before marking `is_used` atomically.
    """

    __tablename__ = "email_otps"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("otp"),
    )
    user_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    email: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempts_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        default=3,
        server_default="3",
    )
    purpose: Mapped[str] = mapped_column(
        String(32),
        default="login",
        server_default="login",
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
        nullable=False,
    )
    is_used: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
    )

    user: Mapped[Optional["User"]] = relationship("User")

    # Composite index for the atomic `UPDATE ... WHERE is_used=false` OTP
    # claims: code lookup first, then purpose, then claim state and expiry.
    __table_args__ = (
        Index(
            "idx_email_otps_code_purpose",
            "code_hash",
            "purpose",
            "is_used",
            "expires_at",
        ),
    )


class OAuthAccount(Base):
    """Represent an external OAuth identity linked to a local user.

    A unique index on `(provider, provider_user_id)` prevents linking the same
    external identity to multiple accounts.
    """

    __tablename__ = "oauth_accounts"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("oa"),
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
    )

    user: Mapped["User"] = relationship("User", back_populates="oauth_accounts")

    __table_args__ = (
        Index("idx_provider_user_id", "provider", "provider_user_id", unique=True),
        Index("idx_oauth_user_provider", "user_id", "provider", unique=True),
    )


class PayloadSchemaField(Base):
    """Represent an observed JSON or form field path for an endpoint.

    Workers update observation counts and missing streaks on each analyzed
    root event to detect payload schema drift.
    """

    __tablename__ = "payload_schema_fields"

    endpoint_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("endpoints.id", ondelete="CASCADE"),
        primary_key=True,
    )
    field_path: Mapped[str] = mapped_column(String(512), primary_key=True)
    types: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    is_baseline: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    first_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    seen_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_streak: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class PayloadSchemaDrift(Base):
    """Represent a detected payload schema drift for an endpoint.

    Each row stores the field path, drift type, previous and current types,
    and alert timestamp for cooldown limits.
    """

    __tablename__ = "payload_schema_drifts"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: generate_id("drf"),
    )
    endpoint_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("endpoints.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Omit a foreign key so drift rows survive event retention deletes.
    event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    change_type: Mapped[str] = mapped_column(String(32), nullable=False)
    field_path: Mapped[str] = mapped_column(String(512), nullable=False)
    previous_types: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    current_types: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    notified_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    __table_args__ = (
        Index(
            "idx_payload_schema_drifts_cooldown",
            "endpoint_id",
            "field_path",
            "change_type",
            "detected_at",
        ),
        # Covers the endpoint drift-history listing ordered by detection time.
        Index(
            "idx_payload_schema_drifts_ep_detected",
            "endpoint_id",
            "detected_at",
        ),
    )
