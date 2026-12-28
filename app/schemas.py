"""Define Pydantic request and response schemas for the DeadHook API.

This module verifies inbound payloads, custom HTTP headers, and transformation rules,
and defines typed API response models.
"""

import json
import re
from pydantic import AfterValidator, BaseModel, Field, ConfigDict, field_serializer, field_validator, model_validator
from pydantic_core import PydanticCustomError
from typing import Annotated, Dict, Any, List, Optional, Literal
from datetime import datetime, timezone
from app.models import EventStatus
from app.services.redaction import redact_headers, redact_query_params, redact_url_query
from app.services.transform import TransformValidationError, parse_path

_EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _validate_email(value: str) -> str:
    """Verify email syntax and length limits.

    Args:
        value: Raw email address string.

    Returns:
        Trimmed email address string.

    Raises:
        PydanticCustomError: When the email is empty, too long, or malformed.
    """
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 254 or not _EMAIL_REGEX.match(cleaned):
        raise PydanticCustomError("dh_invalid_email", "Invalid email address format")
    return cleaned


def _validate_non_blank_text(v: Optional[str]) -> Optional[str]:
    """Trim text and reject whitespace-only values.

    Args:
        v: Optional input text string.

    Returns:
        Trimmed text string, or None when input is None.

    Raises:
        PydanticCustomError: When the trimmed text is empty.
    """
    if v is None:
        return None
    cleaned = v.strip()
    if not cleaned:
        raise PydanticCustomError("dh_blank_field", "Field cannot be blank")
    return cleaned


EmailStr = Annotated[str, AfterValidator(_validate_email)]


_HEADER_CONTROL_CHARS_REGEX = re.compile(r"[\r\n\x00-\x1f\x7f]")
_HEADER_TOKEN_NAME_REGEX = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _validate_custom_headers(
    v: Optional[Dict[str, str]],
) -> Optional[Dict[str, str]]:
    """Verify custom HTTP header names and values for security constraints.

    Rejects control characters, hop-by-hop framing headers, and reserved
    `X-DeadHook-*` tracing headers.

    Args:
        v: Optional mapping of custom HTTP header names to values.

    Returns:
        Mapping with trimmed header keys, or the original falsy value.

    Raises:
        PydanticCustomError: When a header violates type, control-character,
            hop-by-hop, or reserved-prefix rules.
    """
    if not v:
        return v
    # Reject hop-by-hop framing headers to prevent request smuggling.
    disallowed = {
        "host",
        "content-length",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "upgrade",
        "te",
        "trailer",
        "trailers",
        "proxy-authorization",
        "proxy-authenticate",
    }
    cleaned_headers: Dict[str, str] = {}
    for key, value in v.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise PydanticCustomError(
                "dh_header_must_be_string",
                "Custom header keys and values must be strings",
            )
        k_clean = key.strip()
        if not k_clean:
            raise PydanticCustomError(
                "dh_header_key_empty",
                "Custom header key cannot be empty",
            )
        # Reject CR, LF, and control characters to prevent HTTP header injection.
        if _HEADER_CONTROL_CHARS_REGEX.search(k_clean) or not _HEADER_TOKEN_NAME_REGEX.match(k_clean):
            raise PydanticCustomError(
                "dh_header_key_control_chars",
                "Custom header key '{key}' contains invalid characters",
                {"key": k_clean},
            )
        if _HEADER_CONTROL_CHARS_REGEX.search(value):
            raise PydanticCustomError(
                "dh_header_value_control_chars",
                "Custom header value for '{key}' contains invalid control characters",
                {"key": k_clean},
            )
        k_lower = k_clean.lower()
        if k_lower in disallowed:
            raise PydanticCustomError(
                "dh_header_prohibited",
                "Custom header '{key}' is prohibited (hop-by-hop framing header)",
                {"key": k_clean},
            )
        # Reject reserved prefixes to protect internal DeadHook tracing headers.
        if k_lower.startswith("x-deadhook-"):
            raise PydanticCustomError(
                "dh_header_reserved_prefix",
                "Custom header prefix 'X-DeadHook-' is reserved for system tracing",
            )
        cleaned_headers[k_clean] = value
    return cleaned_headers


def _validate_transformation_rules(
    v: Optional[List[Dict[str, Any]]],
) -> Optional[List[Dict[str, Any]]]:
    """Verify declarative payload transformation rules and path limits.

    Limits each target to 32 rules and verifies path depth and list index limits at
    write time.

    Args:
        v: Optional list of transformation rule dictionaries.

    Returns:
        Verified list of transformation rules, or the original falsy value.

    Raises:
        PydanticCustomError: When rule count exceeds 32, an action is unknown,
            required keys are missing, or a path fails syntax or limit checks.
    """
    if not v:
        return v
    if len(v) > 32:
        raise PydanticCustomError(
            "dh_transform_max_rules",
            "Transformation rules count ({count}) exceeds maximum allowed limit of 32",
            {"count": len(v)},
        )
    valid_actions = {
        "extract_root",
        "rename",
        "remove",
        "delete",
        "set",
        "insert",
        "mask",
    }
    for rule in v:
        if not isinstance(rule, dict):
            raise PydanticCustomError(
                "dh_transform_rule_not_object",
                "Each transformation rule must be an object",
            )
        action = str(rule.get("action", "")).lower().strip()
        if action not in valid_actions:
            raise PydanticCustomError(
                "dh_transform_unknown_action",
                "Unknown transformation action '{action}'. Valid actions: {valid_actions}",
                {
                    "action": action,
                    "valid_actions": ", ".join(sorted(valid_actions)),
                },
            )
        if action == "extract_root" and not rule.get("path"):
            raise PydanticCustomError(
                "dh_transform_requires_path",
                "Action '{action}' requires 'path'",
                {"action": "extract_root"},
            )
        elif action == "rename" and (
            not rule.get("from_path") or not rule.get("to_path")
        ):
            raise PydanticCustomError(
                "dh_transform_rename_requires_paths",
                "Action 'rename' requires 'from_path' and 'to_path'",
            )
        elif action in ("remove", "delete") and not rule.get("path"):
            raise PydanticCustomError(
                "dh_transform_requires_path",
                "Action '{action}' requires 'path'",
                {"action": "remove"},
            )
        elif action in ("set", "insert") and not rule.get("path"):
            raise PydanticCustomError(
                "dh_transform_requires_path",
                "Action '{action}' requires 'path'",
                {"action": "set"},
            )
        elif action == "mask" and not rule.get("path"):
            raise PydanticCustomError(
                "dh_transform_requires_path",
                "Action '{action}' requires 'path'",
                {"action": "mask"},
            )

        # Verify path depth and list index limits before storing rules.
        for key in ("path", "from_path", "to_path"):
            if rule.get(key):
                try:
                    parse_path(str(rule[key]))
                except TransformValidationError as exc:
                    if exc.code == "errors.validation.dh_transform_path_index_max":
                        raise PydanticCustomError(
                            "dh_transform_path_index_max",
                            "Path index {index} exceeds maximum of {max_index}",
                            {
                                "index": exc.params["index"],
                                "max_index": exc.params["max_index"],
                            },
                        ) from exc
                    if exc.code == "errors.validation.dh_transform_path_depth_max":
                        raise PydanticCustomError(
                            "dh_transform_path_depth_max",
                            "Path exceeds maximum depth of {max_depth}",
                            {"max_depth": exc.params["max_depth"]},
                        ) from exc
                    raise
    return v


# --- Endpoint Schemas ---

ProviderPreset = Literal["generic", "stripe", "shopify", "github", "twilio"]


class EndpointBase(BaseModel):
    """Define shared fields and rules for webhook endpoints."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=120,
        examples=["Stripe Hoodie Payments"],
    )
    slug: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern="^[a-zA-Z0-9_-]+$",
        examples=["stripe-hoodies"],
    )
    target_url: str = Field(
        ...,
        examples=["https://api.myhoodiestore.com/webhooks/stripe"],
    )
    description: Optional[str] = Field(None, max_length=500)
    is_active: bool = True
    max_retries: int = Field(5, ge=0, le=20)
    timeout_sec: float = Field(10.0, ge=1.0, le=120.0)
    rate_limit_per_minute: int = Field(
        60,
        ge=1,
        le=10000,
        description="Max delivery attempts per minute to target",
    )
    rate_limit_burst: int = Field(
        10,
        ge=1,
        le=1000,
        description="Max burst allowance for simultaneous deliveries",
    )
    provider: ProviderPreset = Field(
        "generic",
        description=(
            "Webhook provider preset (generic, stripe, shopify, github, twilio)"
        ),
    )
    provider_secret: Optional[str] = Field(
        None,
        max_length=255,
        description="Provider signing secret",
    )
    signing_secret: Optional[str] = Field(
        None,
        max_length=64,
        description="Outbound signature signing secret",
    )
    filter_events_include: Optional[str] = Field(
        None,
        max_length=500,
        description=(
            "Comma-separated event patterns to forward (e.g. 'payment_intent.*, push')"
        ),
    )
    filter_events_exclude: Optional[str] = Field(
        None,
        max_length=500,
        description=(
            "Comma-separated event patterns to drop (e.g. 'charge.updated, ping')"
        ),
    )
    retention_days_delivered: Optional[int] = Field(
        None,
        ge=1,
        le=3650,
        description="Retention window for delivered events in days",
    )
    retention_days_dead_letter: Optional[int] = Field(
        None,
        ge=1,
        le=3650,
        description="Retention window for dead letter events in days",
    )
    archive_cold_storage: Optional[bool] = Field(
        None,
        description="Export records to JSONL prior to database deletion",
    )
    custom_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description=(
            "Optional custom headers for downstream delivery "
            "(e.g. {'Authorization': 'Bearer ...'})"
        ),
    )
    transformation_rules: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description=(
            "Declarative payload transformation rules applied before dispatch"
        ),
    )
    mtls_enabled: bool = Field(
        default=False,
        description="Enable Mutual TLS client certificate presentation",
    )
    mtls_certificate_pem: Optional[str] = Field(
        default=None,
        max_length=65536,
        description="Client X.509 certificate chain (PEM format)",
    )
    mtls_private_key: Optional[str] = Field(
        default=None,
        max_length=65536,
        description="Client private key (PEM format)",
    )
    mtls_ca_cert_pem: Optional[str] = Field(
        default=None,
        max_length=65536,
        description="Optional custom CA certificate bundle (PEM format)",
    )
    egress_proxy_url: Optional[str] = Field(
        default=None,
        max_length=2048,
        description=(
            "Encrypted static egress proxy URL for outbound delivery "
            "(e.g. http://proxy.corp:8080)"
        ),
    )
    deduplication_enabled: bool = Field(
        default=False,
        description="Enable inbound webhook deduplication",
    )
    deduplication_window_sec: int = Field(
        default=300,
        ge=1,
        le=86400,
        description="Deduplication sliding window in seconds",
    )
    deduplication_header: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Custom HTTP header for idempotency key",
    )
    deduplication_json_path: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Dot-notation JSON path for idempotency key",
    )
    deduplication_use_payload_hash: bool = Field(
        default=False,
        description="Fallback to SHA-256 payload digest if no key is found",
    )

    @field_validator("custom_headers")
    @classmethod
    def validate_custom_headers(
        cls, v: Optional[Dict[str, str]]
    ) -> Optional[Dict[str, str]]:
        """Verify custom HTTP headers against security rules.

        Args:
            v: Optional custom header mapping.

        Returns:
            Cleaned header mapping, or the original falsy value.
        """
        return _validate_custom_headers(v)

    @field_validator("transformation_rules")
    @classmethod
    def validate_rules(
        cls, v: Optional[List[Dict[str, Any]]]
    ) -> Optional[List[Dict[str, Any]]]:
        """Verify payload transformation rules and path limits.

        Args:
            v: Optional list of transformation rule dictionaries.

        Returns:
            Verified transformation rule list, or the original falsy value.
        """
        return _validate_transformation_rules(v)


class EndpointCreate(EndpointBase):
    """Define the request payload to create a webhook endpoint."""

    signing_secret: Optional[str] = Field(
        None,
        min_length=32,
        max_length=64,
        description="Outbound signature signing secret",
    )

    @field_validator("name", mode="after")
    @classmethod
    def validate_name_non_blank(cls, v: str) -> str:
        """Trim the endpoint name and reject blank values.

        Args:
            v: Endpoint name string.

        Returns:
            Trimmed non-empty endpoint name.
        """
        return _validate_non_blank_text(v) or ""

    @field_validator("target_url", mode="after")
    @classmethod
    def validate_target_url_non_blank(cls, v: str) -> str:
        """Trim target_url and reject empty or whitespace-only values."""
        return _validate_non_blank_text(v) or ""


_ENDPOINT_NON_NULLABLE_FIELDS = {
    "name",
    "target_url",
    "is_active",
    "max_retries",
    "timeout_sec",
    "rate_limit_per_minute",
    "rate_limit_burst",
    "provider",
    "mtls_enabled",
    "deduplication_enabled",
    "deduplication_window_sec",
    "deduplication_use_payload_hash",
}


class EndpointUpdate(BaseModel):
    """Define the partial update payload for a webhook endpoint."""

    name: Optional[str] = Field(None, min_length=1, max_length=120)
    target_url: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None
    max_retries: Optional[int] = Field(None, ge=0, le=20)
    timeout_sec: Optional[float] = Field(None, ge=1.0, le=120.0)
    rate_limit_per_minute: Optional[int] = Field(None, ge=1, le=10000)
    rate_limit_burst: Optional[int] = Field(None, ge=1, le=1000)
    provider: Optional[ProviderPreset] = Field(
        None,
        description=(
            "Webhook provider preset (generic, stripe, shopify, github, twilio)"
        ),
    )
    provider_secret: Optional[str] = Field(
        None,
        max_length=255,
        description="Provider signing secret",
    )
    signing_secret: Optional[str] = Field(
        None,
        min_length=32,
        max_length=64,
        description="Outbound signature signing secret",
    )
    filter_events_include: Optional[str] = Field(None, max_length=500)
    filter_events_exclude: Optional[str] = Field(None, max_length=500)
    retention_days_delivered: Optional[int] = Field(None, ge=1, le=3650)
    retention_days_dead_letter: Optional[int] = Field(None, ge=1, le=3650)
    archive_cold_storage: Optional[bool] = None
    custom_headers: Optional[Dict[str, str]] = None
    transformation_rules: Optional[List[Dict[str, Any]]] = None
    mtls_enabled: Optional[bool] = None
    mtls_certificate_pem: Optional[str] = Field(None, max_length=65536)
    mtls_private_key: Optional[str] = Field(None, max_length=65536)
    mtls_ca_cert_pem: Optional[str] = Field(None, max_length=65536)
    egress_proxy_url: Optional[str] = Field(
        None,
        max_length=2048,
        description="Encrypted static egress proxy URL",
    )
    deduplication_enabled: Optional[bool] = None
    deduplication_window_sec: Optional[int] = Field(None, ge=1, le=86400)
    deduplication_header: Optional[str] = Field(None, max_length=100)
    deduplication_json_path: Optional[str] = Field(None, max_length=255)
    deduplication_use_payload_hash: Optional[bool] = None

    @field_validator("custom_headers")
    @classmethod
    def validate_custom_headers(
        cls, v: Optional[Dict[str, str]]
    ) -> Optional[Dict[str, str]]:
        """Verify custom HTTP headers against security rules.

        Args:
            v: Optional custom header mapping.

        Returns:
            Cleaned header mapping, or the original falsy value.
        """
        return _validate_custom_headers(v)

    @field_validator("transformation_rules")
    @classmethod
    def validate_rules(
        cls, v: Optional[List[Dict[str, Any]]]
    ) -> Optional[List[Dict[str, Any]]]:
        """Verify payload transformation rules and path limits.

        Args:
            v: Optional list of transformation rule dictionaries.

        Returns:
            Verified transformation rule list, or the original falsy value.
        """
        return _validate_transformation_rules(v)

    @field_validator("name", mode="after")
    @classmethod
    def validate_name_non_blank(cls, v: Optional[str]) -> Optional[str]:
        """Trim the optional endpoint name and reject blank values.

        Args:
            v: Optional endpoint name string.

        Returns:
            Trimmed endpoint name, or None when omitted.
        """
        return _validate_non_blank_text(v)

    @field_validator("target_url", mode="after")
    @classmethod
    def validate_target_url_non_blank(cls, v: Optional[str]) -> Optional[str]:
        """Trim the optional target_url and reject empty or whitespace-only values."""
        return _validate_non_blank_text(v)

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "EndpointUpdate":
        """Reject explicit null values for non-nullable endpoint fields.

        Returns:
            Verified endpoint update payload.

        Raises:
            ValueError: If any non-nullable field is explicitly set to None.
        """
        # Reject explicit nulls so partial PATCH requests cannot clear required fields.
        for field in _ENDPOINT_NON_NULLABLE_FIELDS:
            if field in self.model_fields_set and getattr(self, field) is None:
                raise PydanticCustomError(
                    "dh_field_cannot_be_null",
                    "Field '{field}' cannot be null",
                    {"field": field},
                )
        return self


class EndpointResponse(BaseModel):
    """Define the API response model for a webhook endpoint (decoupled from write validators)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: Optional[str] = None
    name: str
    slug: str
    target_url: str
    description: Optional[str] = None
    is_active: bool = True
    max_retries: int = 5
    timeout_sec: float = 10.0
    rate_limit_per_minute: int = 60
    rate_limit_burst: int = 10
    provider: str = "generic"
    provider_secret: Optional[str] = None
    signing_secret: Optional[str] = None
    filter_events_include: Optional[str] = None
    filter_events_exclude: Optional[str] = None
    retention_days_delivered: Optional[int] = None
    retention_days_dead_letter: Optional[int] = None
    archive_cold_storage: Optional[bool] = None
    custom_headers: Optional[Dict[str, str]] = None
    transformation_rules: Optional[List[Dict[str, Any]]] = None
    mtls_enabled: bool = False
    mtls_certificate_pem: Optional[str] = None
    mtls_private_key: Optional[str] = Field(default=None, exclude=True)
    mtls_ca_cert_pem: Optional[str] = None
    egress_proxy_url: Optional[str] = None
    deduplication_enabled: bool = False
    deduplication_window_sec: int = 300
    deduplication_header: Optional[str] = None
    deduplication_json_path: Optional[str] = None
    deduplication_use_payload_hash: bool = False
    secret_token: str
    ingest_url: str
    has_active_tunnel: bool = False
    has_mtls_certificate: bool = False
    has_mtls_private_key: bool = False
    has_mtls_ca_cert: bool = False
    destinations: List["DestinationResponse"] = []
    created_at: datetime
    updated_at: datetime


# --- Endpoint Destination Schemas ---


class DestinationBase(BaseModel):
    """Define shared fields and rules for fan-out destinations."""

    name: str = Field(..., min_length=1, max_length=100, examples=["Analytics Service"])
    target_url: str = Field(..., examples=["https://analytics.myapp.com/webhooks"])
    is_active: bool = True
    custom_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Optional custom headers for this destination",
    )
    transformation_rules: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description=(
            "Optional per-destination payload transformation rules applied before"
            " dispatch"
        ),
    )
    mtls_enabled: bool = Field(
        default=False,
        description="Enable Mutual TLS client certificate presentation",
    )
    mtls_certificate_pem: Optional[str] = Field(
        default=None,
        max_length=65536,
        description="Client X.509 certificate chain (PEM format)",
    )
    mtls_private_key: Optional[str] = Field(
        default=None,
        max_length=65536,
        description="Client private key (PEM format)",
    )
    mtls_ca_cert_pem: Optional[str] = Field(
        default=None,
        max_length=65536,
        description="Optional custom CA certificate bundle (PEM format)",
    )

    @field_validator("custom_headers")
    @classmethod
    def validate_custom_headers(
        cls, v: Optional[Dict[str, str]]
    ) -> Optional[Dict[str, str]]:
        """Verify custom HTTP headers against security rules.

        Args:
            v: Optional custom header mapping.

        Returns:
            Cleaned header mapping, or the original falsy value.
        """
        return _validate_custom_headers(v)

    @field_validator("transformation_rules")
    @classmethod
    def validate_rules(
        cls, v: Optional[List[Dict[str, Any]]]
    ) -> Optional[List[Dict[str, Any]]]:
        """Verify payload transformation rules and path limits.

        Args:
            v: Optional list of transformation rule dictionaries.

        Returns:
            Verified transformation rule list, or the original falsy value.
        """
        return _validate_transformation_rules(v)


class DestinationCreate(DestinationBase):
    """Define the request payload to create a fan-out destination."""

    @field_validator("name", mode="after")
    @classmethod
    def validate_name_non_blank(cls, v: str) -> str:
        """Trim the destination name and reject blank values.

        Args:
            v: Destination name string.

        Returns:
            Trimmed non-empty destination name.
        """
        return _validate_non_blank_text(v) or ""

    @field_validator("target_url", mode="after")
    @classmethod
    def validate_target_url_non_blank(cls, v: str) -> str:
        """Trim target_url and reject empty or whitespace-only values."""
        return _validate_non_blank_text(v) or ""


_DESTINATION_NON_NULLABLE_FIELDS = {"name", "target_url", "is_active", "mtls_enabled"}


class DestinationUpdate(BaseModel):
    """Define the partial update payload for a fan-out destination."""

    name: Optional[str] = Field(None, min_length=1, max_length=100)
    target_url: Optional[str] = None
    is_active: Optional[bool] = None
    custom_headers: Optional[Dict[str, str]] = None
    transformation_rules: Optional[List[Dict[str, Any]]] = None
    mtls_enabled: Optional[bool] = None
    mtls_certificate_pem: Optional[str] = Field(None, max_length=65536)
    mtls_private_key: Optional[str] = Field(None, max_length=65536)
    mtls_ca_cert_pem: Optional[str] = Field(None, max_length=65536)

    @field_validator("custom_headers")
    @classmethod
    def validate_custom_headers(
        cls, v: Optional[Dict[str, str]]
    ) -> Optional[Dict[str, str]]:
        """Verify custom HTTP headers against security rules.

        Args:
            v: Optional custom header mapping.

        Returns:
            Cleaned header mapping, or the original falsy value.
        """
        return _validate_custom_headers(v)

    @field_validator("transformation_rules")
    @classmethod
    def validate_rules(
        cls, v: Optional[List[Dict[str, Any]]]
    ) -> Optional[List[Dict[str, Any]]]:
        """Verify payload transformation rules and path limits.

        Args:
            v: Optional list of transformation rule dictionaries.

        Returns:
            Verified transformation rule list, or the original falsy value.
        """
        return _validate_transformation_rules(v)

    @field_validator("name", mode="after")
    @classmethod
    def validate_name_non_blank(cls, v: Optional[str]) -> Optional[str]:
        """Trim the optional destination name and reject blank values.

        Args:
            v: Optional destination name string.

        Returns:
            Trimmed destination name, or None when omitted.
        """
        return _validate_non_blank_text(v)

    @field_validator("target_url", mode="after")
    @classmethod
    def validate_target_url_non_blank(cls, v: Optional[str]) -> Optional[str]:
        """Trim the optional target_url and reject empty or whitespace-only values."""
        return _validate_non_blank_text(v)

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "DestinationUpdate":
        """Reject explicit null values for non-nullable destination fields.

        Returns:
            Verified destination update payload.

        Raises:
            ValueError: If any non-nullable field is explicitly set to None.
        """
        # Reject explicit nulls so partial PATCH requests cannot clear required fields.
        for field in _DESTINATION_NON_NULLABLE_FIELDS:
            if field in self.model_fields_set and getattr(self, field) is None:
                raise PydanticCustomError(
                    "dh_field_cannot_be_null",
                    "Field '{field}' cannot be null",
                    {"field": field},
                )
        return self


class DestinationResponse(BaseModel):
    """Define the API response model for a fan-out destination (decoupled from write validators)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    endpoint_id: str
    name: str
    target_url: str
    is_active: bool = True
    custom_headers: Optional[Dict[str, str]] = None
    transformation_rules: Optional[List[Dict[str, Any]]] = None
    mtls_enabled: bool = False
    mtls_certificate_pem: Optional[str] = None
    mtls_private_key: Optional[str] = Field(default=None, exclude=True)
    mtls_ca_cert_pem: Optional[str] = None
    has_mtls_certificate: bool = False
    has_mtls_private_key: bool = False
    has_mtls_ca_cert: bool = False
    created_at: datetime
    updated_at: datetime


# --- Delivery Attempt Schemas ---


class DeliveryAttemptResponse(BaseModel):
    """Define the API response model for a single delivery attempt."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    attempt_number: int
    target_url: str
    started_at: datetime
    finished_at: Optional[datetime]
    latency_ms: float
    response_status_code: Optional[int]
    response_headers: Optional[Dict[str, Any]]
    response_body: Optional[str]
    error_message: Optional[str]
    is_success: bool
    is_manual_replay: bool

    @field_serializer("target_url")
    def _redact_target_url(self, value: str) -> str:
        """Mask secret query values, including rows stored before redaction."""
        return redact_url_query(value) if value else value


# --- Event Schemas ---


class EventResponse(BaseModel):
    """Define the summary API response model for a stored event."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    endpoint_id: str
    destination_id: Optional[str] = None
    destination_name: Optional[str] = None
    parent_event_id: Optional[str] = None
    http_method: str
    content_type: Optional[str]
    status: EventStatus
    attempts_count: int
    next_retry_at: Optional[datetime]
    last_error: Optional[str]
    last_status_code: Optional[int]
    manual_replay_count: int
    idempotency_key: Optional[str] = None
    is_duplicate: bool = False
    provider: str = "generic"
    event_type: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class EventDetailResponse(EventResponse):
    """Define the detailed API response model for a stored event."""

    model_config = ConfigDict(from_attributes=True)

    headers: Dict[str, Any]
    query_params: Dict[str, Any]
    payload_preview: str
    payload_truncated: bool = False
    payload_total_bytes: Optional[int] = None
    attempts: List[DeliveryAttemptResponse] = []

    @field_serializer("headers")
    def serialize_headers(self, value: Dict[str, Any]) -> Dict[str, Any]:
        """Mask credential-bearing headers in API responses."""
        return redact_headers(value)

    @field_serializer("query_params")
    def serialize_query_params(self, value: Dict[str, Any]) -> Dict[str, Any]:
        """Mask credential-bearing query parameters in API responses.

        Args:
            value: Stored query parameter mapping.

        Returns:
            Query parameter mapping with sensitive values masked.
        """
        return redact_query_params(value)


# --- Replay Schemas ---


class ReplayResponse(BaseModel):
    """Define the API response returned after queueing a manual replay."""

    event_id: str
    status: str
    message: str


class BatchReplayRequest(BaseModel):
    """Define filters and pacing limits for a dead-letter batch replay."""

    endpoint_id: Optional[str] = None
    destination_id: Optional[str] = None
    status: Optional[EventStatus] = EventStatus.DEAD_LETTER
    from_date: Optional[datetime] = None
    to_date: Optional[datetime] = None
    limit: int = Field(default=100, ge=1, le=1000)
    rate_limit_per_second: Optional[float] = Field(default=None, ge=0.1, le=50.0)

    @field_validator("status")
    @classmethod
    def validate_dead_letter_only(cls, v: Optional[EventStatus]) -> EventStatus:
        """Reject any event status other than `DEAD_LETTER`.

        Args:
            v: Optional event status filter.

        Returns:
            `EventStatus.DEAD_LETTER`.

        Raises:
            ValueError: If a non-dead-letter status is provided.
        """
        if v is not None and v != EventStatus.DEAD_LETTER:
            raise PydanticCustomError(
                "dh_batch_replay_dead_letter_only",
                "Batch replay is strictly restricted to dead_letter events",
            )
        return EventStatus.DEAD_LETTER

    @field_validator("from_date", "to_date", mode="after")
    @classmethod
    def ensure_utc_timezone(cls, v: Optional[datetime]) -> Optional[datetime]:
        """Normalize date filters to timezone-aware UTC timestamps.

        Args:
            v: Optional datetime boundary.

        Returns:
            UTC-aware datetime, or None when omitted.
        """
        if v is not None:
            if v.tzinfo is None:
                return v.replace(tzinfo=timezone.utc)
            return v.astimezone(timezone.utc)
        return v

    @model_validator(mode="after")
    def validate_time_window(self) -> "BatchReplayRequest":
        """Verify that `from_date` does not exceed `to_date`.

        Returns:
            Verified batch replay request.

        Raises:
            PydanticCustomError: When `from_date` is later than `to_date`.
        """
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise PydanticCustomError(
                "dh_batch_replay_time_window",
                "from_date must not be greater than to_date",
            )
        return self


class BatchReplayResponse(BaseModel):
    """Define the API response returned after queueing a batch replay."""

    replayed_count: int
    message: str
    scheduled_window_sec: float = 0.0
    rate_per_sec: float = 0.0


# --- Stats Schema ---


class EndpointTelemetryEntry(BaseModel):
    """Define primary-target circuit and latency state for one endpoint."""

    circuit: Dict[str, Any]
    latency: Dict[str, Any]


class EndpointsTelemetryResponse(BaseModel):
    """Define the batched circuit and latency telemetry response.

    Collapses the per-endpoint `/circuit` + `/latency` polling fan-out on the
    endpoints page into one request. Only primary-target state is included;
    destination detail stays on the per-endpoint routes.
    """

    endpoints: Dict[str, EndpointTelemetryEntry]


class SystemStatsResponse(BaseModel):
    """Define aggregate delivery metrics and daily quota status."""

    total_events: int
    delivered_events: int
    retrying_events: int
    dead_letter_events: int
    pending_events: int
    filtered_events: int = 0
    success_rate_percent: float
    avg_latency_ms: float
    total_endpoints: int
    plan: str = "free"
    daily_ingest_used: int = 0
    daily_ingest_limit: int = 1000
    daily_quota_resets_at: Optional[datetime] = None


# --- User & Auth Schemas ---


class UserRegister(BaseModel):
    """Define the request payload for new account registration."""

    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    full_name: Optional[str] = Field(None, max_length=100)
    terms_accepted: bool = False


class UserLogin(BaseModel):
    """Define the credential payload for password login."""

    email: str
    password: str
    remember_me: bool = False


class AccountDeleteRequest(BaseModel):
    """Define the request payload for self-service account deletion."""

    confirm_email: EmailStr
    password: Optional[str] = Field(None, max_length=128)
    totp_code: Optional[str] = Field(None, max_length=16)


class UserResponse(BaseModel):
    """Define the API response model for an authenticated user."""

    model_config = ConfigDict(from_attributes=True)

    id: Optional[str] = None
    email: Optional[str] = None
    email_verified: bool = False
    full_name: Optional[str] = None
    plan: Optional[str] = None
    subscription_status: Optional[str] = None
    is_totp_enabled: bool = False
    requires_2fa: bool = False
    created_at: Optional[datetime] = None


class ApiKeyCreate(BaseModel):
    """Define the request payload to create an API key."""

    name: str = Field(..., min_length=1, max_length=100)

    @field_validator("name", mode="after")
    @classmethod
    def validate_name_non_blank(cls, v: str) -> str:
        """Trim the API key name and reject blank values.

        Args:
            v: API key name string.

        Returns:
            Trimmed non-empty API key name.
        """
        return _validate_non_blank_text(v) or ""


class ApiKeyCreatedResponse(BaseModel):
    """Define the one-time API response containing a new secret key."""

    id: str
    name: str
    key_prefix: str
    secret_key: str
    created_at: datetime


class ApiKeyResponse(BaseModel):
    """Define the API response model for an existing API key."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    key_prefix: str
    is_active: bool
    created_at: datetime
    last_used_at: Optional[datetime] = None


class RetentionSweepResponse(BaseModel):
    """Define summary counts from a data retention sweep."""

    total_scanned: int
    total_deleted: int
    total_archived: int
    archive_files: List[str]
    elapsed_ms: float
    dry_run: bool
    message: str


# --- Payload Transformation Schemas ---


class TransformTestRequest(BaseModel):
    """Define the request payload to test transformation rules."""

    payload: Any = Field(
        ...,
        description="Sample JSON payload (object, array, or string)",
    )
    rules: List[Dict[str, Any]] = Field(
        ...,
        description="List of declarative transformation rules",
    )

    @field_validator("payload")
    @classmethod
    def validate_payload_size(cls, v: Any) -> Any:
        """Limit transform test payloads to 256 KB.

        Args:
            v: Sample JSON payload or string.

        Returns:
            Verified sample payload.

        Raises:
            ValueError: If the UTF-8 payload size exceeds 262144 bytes.
        """
        # Enforce the 256 KB limit to prevent memory exhaustion during test runs.
        if isinstance(v, str):
            raw_len = len(v.encode("utf-8"))
        else:
            raw_len = len(json.dumps(v).encode("utf-8"))
        if raw_len > 262144:
            raise PydanticCustomError(
                "dh_transform_payload_too_large",
                "Transform test payload exceeds maximum size of 256 KB (262144 bytes)",
            )
        return v

    @field_validator("rules")
    @classmethod
    def validate_rules(cls, v: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Verify transformation rules for the test request.

        Args:
            v: List of transformation rule dictionaries.

        Returns:
            Verified list of transformation rules.
        """
        return _validate_transformation_rules(v) or []


class TransformTestResponse(BaseModel):
    """Define the result returned after testing transformation rules."""

    success: bool
    transformed_payload: Any
    was_modified: bool
    error: Optional[str] = None
    latency_ms: float


# --- Two-Factor & OTP Authentication Schemas ---


class TwoFactorSetupResponse(BaseModel):
    """Define the TOTP secret, URI, and backup codes for 2FA setup."""

    secret: str
    otpauth_uri: str
    backup_codes: List[str]


class TwoFactorEnableRequest(BaseModel):
    """Define the payload to verify and enable two-factor authentication."""

    secret: Optional[str] = Field(None, min_length=16, max_length=64)
    code: str = Field(..., min_length=6, max_length=6)
    password: Optional[str] = None


class TwoFactorVerifyRequest(BaseModel):
    """Define the code payload to verify a 2FA login challenge."""

    code: str = Field(..., min_length=6, max_length=16)


class TwoFactorDisableRequest(BaseModel):
    """Define the credentials required to disable two-factor authentication."""

    password: str = Field(..., min_length=1)
    code: str = Field(..., min_length=6, max_length=16)


class OtpRequest(BaseModel):
    """Define the email payload to request a one-time login code."""

    email: EmailStr


class OtpVerifyRequest(BaseModel):
    """Define the email and code payload to verify a login OTP."""

    email: EmailStr
    code: str = Field(..., min_length=6, max_length=6)
    remember_me: bool = False


class EmailVerifyRequest(BaseModel):
    """Define the token payload to verify a user email address."""

    token: str = Field(..., min_length=16, max_length=256)


class PasswordResetRequest(BaseModel):
    """Define the email payload to request a password reset."""

    email: EmailStr


class PasswordResetConfirmRequest(BaseModel):
    """Define the token and new password to complete a password reset."""

    token: str = Field(..., min_length=16, max_length=256)
    new_password: str = Field(..., min_length=8, max_length=128)


# --- Circuit Breaker Schemas ---


class CircuitBreakerStatus(BaseModel):
    """Define circuit breaker state and counters for a single target."""

    key: str
    target_name: str
    target_url: str
    state: str
    failure_count: int
    failure_threshold: int
    success_count: int
    success_threshold: int
    cooldown_remaining_sec: float
    is_active: bool
    flap_count: int = 0
    is_flapping: bool = False


class EndpointCircuitResponse(BaseModel):
    """Define circuit breaker status for an endpoint and its destinations."""

    endpoint_id: str
    slug: str
    primary_target: CircuitBreakerStatus
    destinations: List[CircuitBreakerStatus] = Field(default_factory=list)


class CircuitResetResponse(BaseModel):
    """Define the API response returned after resetting a circuit breaker."""

    success: bool
    message: str
    key: str
    state: str


# --- Latency SLA Schemas ---


class LatencySlaStatus(BaseModel):
    """Define latency percentiles and SLA state for a target."""

    key: str
    target_name: str
    target_url: str
    state: str
    p50_ms: float
    p95_ms: float
    samples: int
    threshold_ms: float
    min_samples: int
    breach_count: int
    cooldown_remaining_sec: float


class EndpointLatencyResponse(BaseModel):
    """Define latency SLA status for an endpoint and its destinations."""

    endpoint_id: str
    slug: str
    sla_enabled: bool
    primary_target: LatencySlaStatus
    destinations: List[LatencySlaStatus] = Field(default_factory=list)


# --- Mutual TLS (mTLS) Schemas ---


class MTLSValidateRequest(BaseModel):
    """Define PEM certificate inputs to verify mutual TLS."""

    certificate_pem: str = Field(
        ...,
        max_length=65536,
        description="Client X.509 certificate PEM",
    )
    private_key_pem: str = Field(
        ...,
        max_length=65536,
        description="Client private key PEM",
    )
    ca_cert_pem: Optional[str] = Field(
        None,
        max_length=65536,
        description="Optional custom CA certificate PEM",
    )


class MTLSValidateResponse(BaseModel):
    """Define the API response returned after verifying mutual TLS."""

    valid: bool
    error: Optional[str] = None
    message: str


# --- Payload Schema Drift Schemas ---


class PayloadSchemaFieldResponse(BaseModel):
    """Define tracking metadata for one observed payload field."""

    path: str
    types: List[str]
    is_baseline: bool
    first_seen: datetime
    last_seen: datetime
    seen_count: int
    missing_streak: int
    is_active: bool


class EndpointSchemaResponse(BaseModel):
    """Define the observed payload schema summary for an endpoint."""

    endpoint_id: str
    field_count: int
    active_field_count: int
    last_observed_at: Optional[datetime] = None
    fields: List[PayloadSchemaFieldResponse]
    recent_drifts: Optional[List["PayloadSchemaDriftResponse"]] = None


class PayloadSchemaDriftResponse(BaseModel):
    """Define one detected schema drift entry for an endpoint."""

    id: str
    endpoint_id: str
    event_id: str
    change_type: str
    field_path: str
    previous_types: List[str]
    current_types: List[str]
    detected_at: datetime
    notified_at: Optional[datetime] = None


class SchemaResetResponse(BaseModel):
    """Define the API response returned after resetting an endpoint schema."""

    deleted_fields: int
    message: str
