"""Request and response models of the HTTP API (the contract the web UI is built against).

Timestamps are ISO-8601 UTC; ids are 32-character hex strings.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

LeadSort = Literal["commercial_score", "confidence_score", "name", "updated_at"]
PitchMode = Literal["dry_run", "live"]
CallOutcomeName = Literal["reached", "no_answer", "interested", "not_interested", "do_not_contact"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------------------------------------ leads
class LeadOut(BaseModel):
    id: str
    slug: str
    name: str
    city: str | None
    region: str | None
    postcode: str | None
    phone: str | None
    email: str | None
    listed_website: str | None
    state: str
    reason_code: str | None
    website_status: str
    confidence_score: int | None
    commercial_score: int | None
    #: Absolute URL of the latest QA-passed preview, or null.
    preview_url: str | None
    updated_at: datetime


class LeadPage(BaseModel):
    total: int
    items: list[LeadOut]


class LeadDetailLead(LeadOut):
    street: str | None
    country: str | None
    lat: float | None
    lon: float | None
    socials: list[str]
    operating_status: str | None
    sources: list[str]


class TransitionOut(BaseModel):
    from_state: str | None
    to_state: str
    reason_code: str | None
    detail: dict[str, Any]
    at: datetime


class EvidenceOut(BaseModel):
    kind: str
    source: str
    subject: str | None
    outcome: str
    detail: dict[str, Any]
    latency_ms: int | None
    cost_usd: float
    created_at: datetime


class PreviewOut(BaseModel):
    version: int
    template: str
    copy_source: str
    qa_passed: bool
    qa_summary: dict[str, Any]
    url: str | None
    screenshot_desktop_url: str | None
    screenshot_mobile_url: str | None
    created_at: datetime


class ConversionOut(BaseModel):
    kind: str
    intent: str | None
    source: str
    created_at: datetime


class MessageOut(BaseModel):
    id: str
    lead_id: str
    lead_name: str | None
    channel: str
    to_address: str
    subject: str | None
    body: str
    variant: str | None
    touch: int
    status: str
    dry_run: bool
    provider: str | None
    error: str | None
    scheduled_at: datetime | None
    sent_at: datetime | None
    created_at: datetime


class MessagePage(BaseModel):
    total: int
    items: list[MessageOut]


class LeadDetail(BaseModel):
    lead: LeadDetailLead
    transitions: list[TransitionOut]
    evidence: list[EvidenceOut]
    previews: list[PreviewOut]
    messages: list[MessageOut]
    conversions: list[ConversionOut]


class QueuedOut(BaseModel):
    queued: bool


# ------------------------------------------------------------------------------------------------ campaigns
class SourceOut(BaseModel):
    status: str
    found: int
    requests: int
    cost_usd: float


class CampaignOut(BaseModel):
    id: str
    name: str
    region_query: str
    region_label: str | None
    #: [min_lon, min_lat, max_lon, max_lat] or null until the region is geocoded.
    bbox: list[float] | None
    profession: str
    profession_label: str
    status: str
    dry_run: bool
    limits: dict[str, Any]
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    #: Leads currently in each state.
    funnel: dict[str, int]
    #: Leads that ever reached discovered / active_no_site / preview_built / pitched.
    stages: dict[str, int]
    disqualified_by_reason: dict[str, int]
    sources: dict[str, SourceOut] | None
    messages: dict[str, int]
    cost_usd: float


class CampaignDetail(CampaignOut):
    leads: LeadPage


class CampaignList(BaseModel):
    items: list[CampaignOut]


class CampaignCreate(_In):
    region: str = Field(max_length=500)
    profession: str = Field(max_length=100)
    name: str | None = Field(default=None, max_length=200)
    dry_run: bool = True
    limits: dict[str, Any] | None = None


class PitchIn(_In):
    mode: PitchMode
    approve: bool = False
    lead_ids: list[str] | None = Field(default=None, max_length=10_000)


class PitchOut(BaseModel):
    mode: str
    queued: int
    approved: int
    sent: int
    sent_dry_run: int
    call_tasks: int
    held: dict[str, int]


# ------------------------------------------------------------------------------------------------ messages
class ApproveIn(_In):
    ids: list[str] = Field(max_length=10_000)


class ApproveOut(BaseModel):
    approved: int


class ResolveIn(_In):
    outcome: Literal["delivered", "not_delivered"]


class CallOutcomeIn(_In):
    outcome: CallOutcomeName
    note: str | None = Field(default=None, max_length=2000)


# ------------------------------------------------------------------------------------------------ system
class HealthOut(BaseModel):
    ok: bool
    #: Database backend name ("sqlite", "postgresql"); ``ok`` says whether it answered.
    db: str
    queue: str
    dry_run: bool
    version: str


class ProfessionOut(BaseModel):
    key: str
    label: str
    family: str


class ProvidersOut(BaseModel):
    google_places: bool
    serper: bool
    brave: bool
    llm: str | None
    hunter: bool
    resend: bool
    smtp: bool
    twilio: bool
    stripe: bool
    cloudflare: bool


class ConfigOut(BaseModel):
    dry_run: bool
    require_approval: bool
    professions: list[ProfessionOut]
    providers: ProvidersOut
    live_ready: bool
    live_blockers: list[str]


class ErrorOut(BaseModel):
    detail: Any


class LiveBlockedOut(BaseModel):
    detail: str
    blockers: list[str]
