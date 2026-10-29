from pydantic import BaseModel, Field, ConfigDict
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
    provider: str = Field("generic", description="Webhook provider preset (generic, stripe, shopify, github)")
    provider_secret: Optional[str] = Field(None, max_length=255, description="Provider signing secret")
    filter_events_include: Optional[str] = Field(None, max_length=500, description="Comma-separated event patterns to forward (e.g. 'payment_intent.*, push')")
    filter_events_exclude: Optional[str] = Field(None, max_length=500, description="Comma-separated event patterns to drop (e.g. 'charge.updated, ping')")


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
    provider: Optional[str] = Field(None, description="Webhook provider preset (generic, stripe, shopify, github)")
    provider_secret: Optional[str] = Field(None, max_length=255, description="Provider signing secret")
    filter_events_include: Optional[str] = Field(None, max_length=500)
    filter_events_exclude: Optional[str] = Field(None, max_length=500)


class EndpointResponse(EndpointBase):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: Optional[str] = None
    secret_token: str
    ingest_url: str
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

    id: str
    email: str
    full_name: Optional[str]
    plan: str
    subscription_status: str
    created_at: datetime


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
    last_used_at: Optional[datetime]
