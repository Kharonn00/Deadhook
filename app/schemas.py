from pydantic import BaseModel, Field, ConfigDict, field_validator
from typing import Dict, Any, List, Optional
from datetime import datetime
from app.models import EventStatus


# --- Endpoint Schemas ---

class EndpointBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=120, examples=["Stripe Hoodie Payments"])
    slug: str = Field(..., min_length=1, max_length=100, pattern="^[a-zA-Z0-9_-]+$", examples=["stripe-hoodies"])
    target_url: str = Field(..., examples=["https://api.myhoodiestore.com/webhooks/stripe"])
    description: Optional[str] = Field(None, max_length=500)
    is_active: bool = True
    max_retries: int = Field(5, ge=0, le=20)
    timeout_sec: float = Field(10.0, ge=1.0, le=120.0)
    rate_limit_per_minute: int = Field(60, ge=1, le=10000, description="Max delivery attempts per minute to target")
    rate_limit_burst: int = Field(10, ge=1, le=1000, description="Max burst allowance for simultaneous deliveries")
    provider: str = Field("generic", description="Webhook provider preset (generic, stripe, shopify, github, twilio)")
    provider_secret: Optional[str] = Field(None, max_length=255, description="Provider signing secret")
    filter_events_include: Optional[str] = Field(None, max_length=500, description="Comma-separated event patterns to forward (e.g. 'payment_intent.*, push')")
    filter_events_exclude: Optional[str] = Field(None, max_length=500, description="Comma-separated event patterns to drop (e.g. 'charge.updated, ping')")
    retention_days_delivered: Optional[int] = Field(None, ge=1, le=3650, description="Retention window for delivered events in days")
    retention_days_dead_letter: Optional[int] = Field(None, ge=1, le=3650, description="Retention window for dead letter events in days")
    archive_cold_storage: Optional[bool] = Field(None, description="Export records to JSONL prior to database deletion")
    custom_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Optional custom headers for downstream delivery (e.g. {'Authorization': 'Bearer ...'})",
    )
    transformation_rules: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Declarative payload transformation rules applied before dispatch",
    )

    @field_validator("custom_headers")
    @classmethod
    def validate_custom_headers(cls, v: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        if not v:
            return v
        disallowed = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "upgrade", "te", "trailers"}
        for key in v.keys():
            k_lower = key.lower()
            if k_lower in disallowed:
                raise ValueError(f"Custom header '{key}' is prohibited (hop-by-hop framing header)")
            if k_lower.startswith("x-deadhook-"):
                raise ValueError(f"Custom header prefix 'X-DeadHook-' is reserved for system tracing")
        return v

    @field_validator("transformation_rules")
    @classmethod
    def validate_rules(cls, v: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
        if not v:
            return v
        valid_actions = {"extract_root", "rename", "remove", "delete", "set", "insert", "mask"}
        for rule in v:
            if not isinstance(rule, dict):
                raise ValueError("Each transformation rule must be an object")
            action = str(rule.get("action", "")).lower().strip()
            if action not in valid_actions:
                raise ValueError(f"Unknown transformation action '{action}'. Valid actions: {', '.join(sorted(valid_actions))}")
            if action == "extract_root" and not rule.get("path"):
                raise ValueError("Action 'extract_root' requires 'path'")
            elif action == "rename" and (not rule.get("from_path") or not rule.get("to_path")):
                raise ValueError("Action 'rename' requires 'from_path' and 'to_path'")
            elif action in ("remove", "delete") and not rule.get("path"):
                raise ValueError("Action 'remove' requires 'path'")
            elif action in ("set", "insert") and not rule.get("path"):
                raise ValueError("Action 'set' requires 'path'")
            elif action == "mask" and not rule.get("path"):
                raise ValueError("Action 'mask' requires 'path'")
        return v


class EndpointCreate(EndpointBase):
    pass


class EndpointUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    target_url: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None
    max_retries: Optional[int] = Field(None, ge=0, le=20)
    timeout_sec: Optional[float] = Field(None, ge=1.0, le=120.0)
    rate_limit_per_minute: Optional[int] = Field(None, ge=1, le=10000)
    rate_limit_burst: Optional[int] = Field(None, ge=1, le=1000)
    provider: Optional[str] = Field(None, description="Webhook provider preset (generic, stripe, shopify, github, twilio)")
    provider_secret: Optional[str] = Field(None, max_length=255, description="Provider signing secret")
    filter_events_include: Optional[str] = Field(None, max_length=500)
    filter_events_exclude: Optional[str] = Field(None, max_length=500)
    retention_days_delivered: Optional[int] = Field(None, ge=1, le=3650)
    retention_days_dead_letter: Optional[int] = Field(None, ge=1, le=3650)
    archive_cold_storage: Optional[bool] = None
    custom_headers: Optional[Dict[str, str]] = None
    transformation_rules: Optional[List[Dict[str, Any]]] = None

    @field_validator("custom_headers")
    @classmethod
    def validate_custom_headers(cls, v: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        if not v:
            return v
        disallowed = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "upgrade", "te", "trailers"}
        for key in v.keys():
            k_lower = key.lower()
            if k_lower in disallowed:
                raise ValueError(f"Custom header '{key}' is prohibited (hop-by-hop framing header)")
            if k_lower.startswith("x-deadhook-"):
                raise ValueError(f"Custom header prefix 'X-DeadHook-' is reserved for system tracing")
        return v

    @field_validator("transformation_rules")
    @classmethod
    def validate_rules(cls, v: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
        if not v:
            return v
        valid_actions = {"extract_root", "rename", "remove", "delete", "set", "insert", "mask"}
        for rule in v:
            if not isinstance(rule, dict):
                raise ValueError("Each transformation rule must be an object")
            action = str(rule.get("action", "")).lower().strip()
            if action not in valid_actions:
                raise ValueError(f"Unknown transformation action '{action}'. Valid actions: {', '.join(sorted(valid_actions))}")
            if action == "extract_root" and not rule.get("path"):
                raise ValueError("Action 'extract_root' requires 'path'")
            elif action == "rename" and (not rule.get("from_path") or not rule.get("to_path")):
                raise ValueError("Action 'rename' requires 'from_path' and 'to_path'")
            elif action in ("remove", "delete") and not rule.get("path"):
                raise ValueError("Action 'remove' requires 'path'")
            elif action in ("set", "insert") and not rule.get("path"):
                raise ValueError("Action 'set' requires 'path'")
            elif action == "mask" and not rule.get("path"):
                raise ValueError("Action 'mask' requires 'path'")
        return v


class EndpointResponse(EndpointBase):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: Optional[str] = None
    secret_token: str
    ingest_url: str
    has_active_tunnel: bool = False
    destinations: List["DestinationResponse"] = []
    created_at: datetime
    updated_at: datetime


# --- Endpoint Destination Schemas ---

class DestinationBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=100, examples=["Analytics Service"])
    target_url: str = Field(..., examples=["https://analytics.myapp.com/webhooks"])
    is_active: bool = True
    custom_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Optional custom headers for this destination",
    )
    transformation_rules: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Optional per-destination payload transformation rules applied before dispatch",
    )

    @field_validator("custom_headers")
    @classmethod
    def validate_custom_headers(cls, v: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        if not v:
            return v
        disallowed = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "upgrade", "te", "trailers"}
        for key in v.keys():
            k_lower = key.lower()
            if k_lower in disallowed:
                raise ValueError(f"Custom header '{key}' is prohibited (hop-by-hop framing header)")
            if k_lower.startswith("x-deadhook-"):
                raise ValueError(f"Custom header prefix 'X-DeadHook-' is reserved for system tracing")
        return v

    @field_validator("transformation_rules")
    @classmethod
    def validate_rules(cls, v: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
        if not v:
            return v
        valid_actions = {"extract_root", "rename", "remove", "delete", "set", "insert", "mask"}
        for rule in v:
            if not isinstance(rule, dict):
                raise ValueError("Each transformation rule must be an object")
            action = str(rule.get("action", "")).lower().strip()
            if action not in valid_actions:
                raise ValueError(f"Unknown transformation action '{action}'. Valid actions: {', '.join(sorted(valid_actions))}")
            if action == "extract_root" and not rule.get("path"):
                raise ValueError("Action 'extract_root' requires 'path'")
            elif action == "rename" and (not rule.get("from_path") or not rule.get("to_path")):
                raise ValueError("Action 'rename' requires 'from_path' and 'to_path'")
            elif action in ("remove", "delete") and not rule.get("path"):
                raise ValueError("Action 'remove' requires 'path'")
            elif action in ("set", "insert") and not rule.get("path"):
                raise ValueError("Action 'set' requires 'path'")
            elif action == "mask" and not rule.get("path"):
                raise ValueError("Action 'mask' requires 'path'")
        return v


class DestinationCreate(DestinationBase):
    pass


class DestinationUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    target_url: Optional[str] = None
    is_active: Optional[bool] = None
    custom_headers: Optional[Dict[str, str]] = None
    transformation_rules: Optional[List[Dict[str, Any]]] = None

    @field_validator("custom_headers")
    @classmethod
    def validate_custom_headers(cls, v: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        if not v:
            return v
        disallowed = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "upgrade", "te", "trailers"}
        for key in v.keys():
            k_lower = key.lower()
            if k_lower in disallowed:
                raise ValueError(f"Custom header '{key}' is prohibited (hop-by-hop framing header)")
            if k_lower.startswith("x-deadhook-"):
                raise ValueError(f"Custom header prefix 'X-DeadHook-' is reserved for system tracing")
        return v

    @field_validator("transformation_rules")
    @classmethod
    def validate_rules(cls, v: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
        if not v:
            return v
        valid_actions = {"extract_root", "rename", "remove", "delete", "set", "insert", "mask"}
        for rule in v:
            if not isinstance(rule, dict):
                raise ValueError("Each transformation rule must be an object")
            action = str(rule.get("action", "")).lower().strip()
            if action not in valid_actions:
                raise ValueError(f"Unknown transformation action '{action}'. Valid actions: {', '.join(sorted(valid_actions))}")
            if action == "extract_root" and not rule.get("path"):
                raise ValueError("Action 'extract_root' requires 'path'")
            elif action == "rename" and (not rule.get("from_path") or not rule.get("to_path")):
                raise ValueError("Action 'rename' requires 'from_path' and 'to_path'")
            elif action in ("remove", "delete") and not rule.get("path"):
                raise ValueError("Action 'remove' requires 'path'")
            elif action in ("set", "insert") and not rule.get("path"):
                raise ValueError("Action 'set' requires 'path'")
            elif action == "mask" and not rule.get("path"):
                raise ValueError("Action 'mask' requires 'path'")
        return v


class DestinationResponse(DestinationBase):
    model_config = ConfigDict(from_attributes=True)

    id: str
    endpoint_id: str
    created_at: datetime
    updated_at: datetime


# --- Delivery Attempt Schemas ---

class DeliveryAttemptResponse(BaseModel):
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


# --- Event Schemas ---

class EventResponse(BaseModel):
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
    provider: str = "generic"
    event_type: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class EventDetailResponse(EventResponse):
    model_config = ConfigDict(from_attributes=True)

    headers: Dict[str, Any]
    query_params: Dict[str, Any]
    payload_preview: str
    attempts: List[DeliveryAttemptResponse] = []


# --- Replay Schemas ---

class ReplayResponse(BaseModel):
    event_id: str
    status: str
    message: str


class BatchReplayRequest(BaseModel):
    endpoint_id: Optional[str] = None
    status: Optional[EventStatus] = EventStatus.DEAD_LETTER

    @field_validator("status")
    @classmethod
    def validate_dead_letter_only(cls, v: Optional[EventStatus]) -> EventStatus:
        if v is not None and v != EventStatus.DEAD_LETTER:
            raise ValueError("Batch replay is strictly restricted to dead_letter events")
        return EventStatus.DEAD_LETTER


class BatchReplayResponse(BaseModel):
    replayed_count: int
    message: str


# --- Stats Schema ---

class SystemStatsResponse(BaseModel):
    total_events: int
    delivered_events: int
    retrying_events: int
    dead_letter_events: int
    pending_events: int
    filtered_events: int = 0
    success_rate_percent: float
    avg_latency_ms: float
    total_endpoints: int


# --- User & Auth Schemas ---

class UserRegister(BaseModel):
    email: str = Field(..., max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    full_name: Optional[str] = Field(None, max_length=100)


class UserLogin(BaseModel):
    email: str
    password: str


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: Optional[str] = None
    email: Optional[str] = None
    full_name: Optional[str] = None
    plan: Optional[str] = None
    subscription_status: Optional[str] = None
    is_totp_enabled: bool = False
    requires_2fa: bool = False
    created_at: Optional[datetime] = None


class ApiKeyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)


class ApiKeyCreatedResponse(BaseModel):
    id: str
    name: str
    key_prefix: str
    secret_key: str
    created_at: datetime


class ApiKeyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    key_prefix: str
    is_active: bool
    created_at: datetime
    last_used_at: Optional[datetime] = None


class RetentionSweepResponse(BaseModel):
    total_scanned: int
    total_deleted: int
    total_archived: int
    archive_files: List[str]
    elapsed_ms: float
    dry_run: bool
    message: str


# --- Payload Transformation Schemas ---

class TransformTestRequest(BaseModel):
    payload: Any = Field(..., description="Sample JSON payload (object, array, or string)")
    rules: List[Dict[str, Any]] = Field(..., description="List of declarative transformation rules")

    @field_validator("rules")
    @classmethod
    def validate_rules(cls, v: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        valid_actions = {"extract_root", "rename", "remove", "delete", "set", "insert", "mask"}
        for rule in v:
            if not isinstance(rule, dict):
                raise ValueError("Each transformation rule must be an object")
            action = str(rule.get("action", "")).lower().strip()
            if action not in valid_actions:
                raise ValueError(f"Unknown transformation action '{action}'. Valid actions: {', '.join(sorted(valid_actions))}")
            if action == "extract_root" and not rule.get("path"):
                raise ValueError("Action 'extract_root' requires 'path'")
            elif action == "rename" and (not rule.get("from_path") or not rule.get("to_path")):
                raise ValueError("Action 'rename' requires 'from_path' and 'to_path'")
            elif action in ("remove", "delete") and not rule.get("path"):
                raise ValueError("Action 'remove' requires 'path'")
            elif action in ("set", "insert") and not rule.get("path"):
                raise ValueError("Action 'set' requires 'path'")
            elif action == "mask" and not rule.get("path"):
                raise ValueError("Action 'mask' requires 'path'")
        return v


class TransformTestResponse(BaseModel):
    success: bool
    transformed_payload: Any
    was_modified: bool
    error: Optional[str] = None
    latency_ms: float


# --- Two-Factor & OTP Authentication Schemas ---

class TwoFactorSetupResponse(BaseModel):
    secret: str
    otpauth_uri: str
    backup_codes: List[str]


class TwoFactorEnableRequest(BaseModel):
    secret: str = Field(..., min_length=16, max_length=64)
    code: str = Field(..., min_length=6, max_length=6)
    backup_codes: List[str] = Field(default_factory=list)


class TwoFactorVerifyRequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=16)


class TwoFactorDisableRequest(BaseModel):
    password: str = Field(..., min_length=1)
    code: str = Field(..., min_length=6, max_length=16)


class OtpRequest(BaseModel):
    email: EmailStr


class OtpVerifyRequest(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=6, max_length=6)

