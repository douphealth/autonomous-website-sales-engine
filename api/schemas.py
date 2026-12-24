"""Request and response models of the HTTP API (the contract the web UI is built against).

Timestamps are ISO-8601 UTC; ids are 32-character hex strings.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

LeadSort = Literal["commercial_score", "confidence_score", "name", "updated_at"]
PitchMode = Literal["dry_run", "live"]
CallOutcomeName = Literal["reached", "no_answer", "interested", "not_interested", "do_not_contact"]
#: How a "no website" verdict was reached: ``web_search`` (a completed search found none, every probe a definitive
#: negative), ``free_checks_only`` (the free checks alone: a review priority, never proof of absence) or
#: ``not_applicable`` (the lead is not a no-website lead).
AbsenceCheck = Literal["web_search", "free_checks_only", "not_applicable"]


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
    absence_check: AbsenceCheck = "not_applicable"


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
    #: An outdated site's audit (POOR_SITE leads): ``url``, ``score``, ``issues`` and ``checked_at``.
    website_audit: dict[str, Any] | None = None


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
    #: What the prospect wrote (their own text, quoted history removed, trimmed) for a reply or opt-out, or the
    #: owner's note for an outcome recorded by hand; null when there is none.
    text: str | None = None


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


class SameBusinessOut(BaseModel):
    """Another campaign's lead of the same real-world business (:mod:`wse.app.registry`)."""

    lead_id: str
    campaign_id: str
    campaign_name: str | None
    state: str
    reason_code: str | None
    state_changed_at: datetime | None


class LeadDetail(BaseModel):
    lead: LeadDetailLead
    absence_check: AbsenceCheck = "not_applicable"
    transitions: list[TransitionOut]
    evidence: list[EvidenceOut]
    previews: list[PreviewOut]
    messages: list[MessageOut]
    conversions: list[ConversionOut]
    #: The same business's leads in other campaigns, oldest first (an opt-out or contact there covers this lead).
    same_business: list[SameBusinessOut] = []


class QueuedOut(BaseModel):
    queued: bool


class WorkLeadOut(LeadOut):
    """A lead of any campaign, as the work lists show it."""

    campaign_id: str
    campaign_name: str | None
    profession: str
    profession_label: str
    #: The campaign is a practice run: nothing is sent.
    dry_run: bool


class MarksOut(BaseModel):
    """The owner's own notes on a lead (``POST /api/leads/{id}/mark``); they change nothing else."""

    seen_at: datetime | None = None
    called_at: datetime | None = None


class MarkIn(_In):
    #: seen, called: a note with the time; none: takes both back; not_interested: never pitch this business again.
    mark: Literal["seen", "called", "not_interested", "none"]


class TodayItem(BaseModel):
    rank: int
    lead: WorkLeadOut
    #: call: a phone number is known; write: only an e-mail address; none: no contact yet.
    action: Literal["call", "write", "none"]
    #: Plain sentences, facts only, the most important first.
    why: list[str]
    #: The newest letter or call script written for it (waiting, or from a practice run), or null.
    message: MessageOut | None = None
    marks: MarksOut = MarksOut()


class TodayOut(BaseModel):
    items: list[TodayItem]
    #: All businesses that are ready and not contacted yet.
    total: int
    #: Businesses waiting in ``GET /api/leads/to-check``.
    to_check: int


class ToCheckItem(BaseModel):
    lead: WorkLeadOut
    campaign_name: str | None
    #: What the checks could not settle.
    why: str
    #: A web search for the business, to open by hand (the engine never opens it).
    search_url: str
    #: Sites the engine saw but could not judge.
    maybe: list[str]


class ToCheckOut(BaseModel):
    items: list[ToCheckItem]
    total: int


class SiteCheckIn(_In):
    #: What you found when you looked the business up yourself.
    result: Literal["no_website", "has_website"]
    #: Their website (optional, for the record).
    url: str | None = Field(default=None, max_length=2048)


class SiteCheckOut(BaseModel):
    ok: bool
    state: str
    #: False when the same answer was recorded already.
    changed: bool
    #: Its preview is being built.
    queued: bool


# ------------------------------------------------------------------------------------------------ campaigns
class SourceOut(BaseModel):
    status: str
    found: int
    requests: int
    cost_usd: float


class SettlingOut(BaseModel):
    """A running campaign that went through all its businesses and only repeats checks that could not finish."""

    #: Businesses still waiting for another try.
    count: int
    #: Businesses ready for their pitch now.
    ready: int
    #: When the next try is due.
    next_at: datetime | None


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
    settling: SettlingOut | None = None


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


class SelfTestIn(_In):
    """Start a self-test (wse.app.selftest): the owner's own details for the pretend business."""
    business_name: str = Field(min_length=2, max_length=120)
    profession: str = Field(max_length=100)
    city: str = Field(min_length=1, max_length=120)
    region: str = Field(min_length=1, max_length=60)
    email: str = Field(min_length=3, max_length=320)
    phone: str | None = Field(default=None, max_length=40)


class SelfTestReplyIn(_In):
    kind: Literal["interested", "question"]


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
    #: This engine accepts pairing codes (``POST /api/pair``); older engines lack the field.
    pairing: bool = True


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
    #: What this engine serves beyond the first version, so that the dashboard never asks an older one for it.
    features: list[str] = []


class ErrorOut(BaseModel):
    detail: Any


class LiveBlockedOut(BaseModel):
    detail: str
    blockers: list[str]


# ------------------------------------------------------------------------------------------------ settings (phase 7)
SettingType = Literal["text", "textarea", "email", "url", "number", "bool", "select", "secret"]
SettingSource = Literal["dashboard", "environment", "default"]
SettingRequirement = Literal["live", "email", "payments", "better_leads", "alerts"]


class SettingOptionOut(BaseModel):
    value: str
    label: str


class SettingFieldOut(BaseModel):
    key: str
    label: str
    type: SettingType
    #: The effective value; always null for a secret (secrets are write-only).
    value: str | int | float | bool | None
    configured: bool
    source: SettingSource
    help: str
    placeholder: str
    options: list[SettingOptionOut] | None
    required_for: list[SettingRequirement]


class SettingGroupOut(BaseModel):
    key: str
    title: str
    description: str
    fields: list[SettingFieldOut]


class EncryptionOut(BaseModel):
    ready: bool
    key_source: Literal["env", "file"]


class SettingsOut(BaseModel):
    groups: list[SettingGroupOut]
    encryption: EncryptionOut


class SettingsPatch(_In):
    #: ``{KEY: value}``; null (or "") removes the dashboard value, so the environment's or the default applies.
    values: dict[str, str | int | float | bool | None]


SetupStatus = Literal["done", "todo", "optional", "warning"]


class SetupItemOut(BaseModel):
    key: str
    title: str
    status: SetupStatus
    why: str
    how: str
    settings: list[str]
    link: str | None


class SetupOut(BaseModel):
    #: ``score`` (0-100), ``done`` and ``total`` count the steps that apply: an optional step the owner has not
    #: started (status "optional") is left out, so ``total - done`` is the number of steps still needing the owner.
    score: int
    done: int
    total: int
    #: True when nothing but the practice-mode switch stands between the owner and live outreach.
    live_ready: bool
    #: What still blocks live outreach, practice mode itself not listed.
    live_blockers: list[str]
    items: list[SetupItemOut]


# ------------------------------------------------------------------------------------------------ autopilot
AutopilotState = Literal["off", "idle", "running", "waiting", "blocked"]
AutopilotHistoryKind = Literal["started", "completed", "failed", "pitched", "blocked", "budget", "paused", "resumed"]


class AutopilotTodayOut(BaseModel):
    campaigns_started: int
    leads_found: int
    previews_built: int
    messages_sent: int
    messages_sent_dry_run: int
    cost_usd: float


class AutopilotStatusOut(BaseModel):
    state: AutopilotState
    message: str
    next_run_at: datetime | None
    running_campaign_ids: list[str]
    last_run_at: datetime | None
    today: AutopilotTodayOut


class AutopilotQueueItemOut(BaseModel):
    region: str
    profession: str
    profession_label: str
    last_run_at: datetime | None
    next_due_at: datetime | None
    last_campaign_id: str | None
    last_status: str | None


class AutopilotHistoryOut(BaseModel):
    at: datetime
    kind: AutopilotHistoryKind
    message: str
    campaign_id: str | None


class AutopilotOut(BaseModel):
    enabled: bool
    regions: list[str]
    professions: list[str]
    max_leads_per_campaign: int
    max_running: int
    daily_new_campaigns: int
    refresh_days: int
    pitch_after_complete: bool
    auto_approve: bool
    paid_budget_usd_per_day: float
    status: AutopilotStatusOut
    queue: list[AutopilotQueueItemOut]
    history: list[AutopilotHistoryOut]


class AutopilotPatch(_In):
    """Any subset; regions and professions are checked further by :func:`wse.app.autopilot.validate_changes`."""

    enabled: StrictBool | None = None
    regions: list[StrictStr] | None = Field(default=None, max_length=50)
    professions: list[StrictStr] | None = Field(default=None, max_length=50)
    max_leads_per_campaign: StrictInt | None = Field(default=None, ge=1, le=10_000)
    max_running: StrictInt | None = Field(default=None, ge=1, le=3)
    daily_new_campaigns: StrictInt | None = Field(default=None, ge=1, le=20)
    refresh_days: StrictInt | None = Field(default=None, ge=1, le=180)
    pitch_after_complete: StrictBool | None = None
    auto_approve: StrictBool | None = None
    paid_budget_usd_per_day: float | None = Field(default=None, ge=0, le=10_000, allow_inf_nan=False)


class RunNowOut(BaseModel):
    started: list[str]
    message: str


class DeliveredIn(_In):
    note: str | None = Field(default=None, max_length=1000)


ReplyOutcomeName = Literal["handled", "won", "not_interested", "opted_out"]


class OwnerTimeIn(_In):
    #: Whole minutes you spent on this business (replying, calling, building): the pilot's owner-time cost.
    minutes: int = Field(ge=1, le=240)
    note: str | None = Field(default=None, max_length=500)


class ReplyOutcomeIn(_In):
    #: handled: you answered and wait for them (back to PITCHED); won: they bought outside Stripe (CLOSED, the
    #: "deliver their website" item opens); not_interested: never pitch them again; opted_out: an unsubscribe.
    outcome: ReplyOutcomeName
    note: str | None = Field(default=None, max_length=1000)


class OptOutIn(_In):
    note: str | None = Field(default=None, max_length=1000)


class LeadActionOut(BaseModel):
    ok: bool
    #: The lead's state afterwards.
    state: str
    #: False when the same outcome was recorded already (the call is idempotent).
    changed: bool
    #: Suppression rows added (lead, email, phone, business domain).
    suppressed: int = 0


class OkOut(BaseModel):
    ok: bool


# ------------------------------------------------------------------------------------------------ system (phase 7)
class DbOut(BaseModel):
    kind: str
    #: SQLite only (database file plus its write-ahead log); null for PostgreSQL.
    size_bytes: int | None


class SchedulerOut(BaseModel):
    last_tick_at: datetime | None
    ok: bool


class BackupsOut(BaseModel):
    enabled: bool
    last_at: datetime | None
    last_file: str | None
    count: int
    last_error: str | None = None
    note: str | None = None


class SystemErrorOut(BaseModel):
    at: datetime
    where: str
    message: str


class SystemOut(BaseModel):
    version: str
    started_at: datetime
    uptime_s: float
    dry_run: bool
    db: DbOut
    queue: Literal["inprocess", "arq"]
    scheduler: SchedulerOut
    autopilot_state: AutopilotState
    backups: BackupsOut
    recent_errors: list[SystemErrorOut]


class AlertTestOut(BaseModel):
    sent: bool
    error: str | None


class BackupOut(BaseModel):
    ok: bool
    #: The backup's file name only (never a path).
    file: str | None
    size_bytes: int | None
    error: str | None = None


class RuntimeConfigOut(BaseModel):
    #: The API the dashboard should talk to ("" = the origin that served it).
    api_url: str


# ------------------------------------------------------------------------------------------------ devices (phase 8)
class PairIn(_In):
    #: The pairing code as typed (``K7QM-4XPA``; case, spaces and dashes do not matter).
    code: StrictStr = Field(max_length=32)
    #: How this browser calls itself, e.g. "Chrome on Windows" (cleaned and cut to 60 characters).
    name: StrictStr | None = Field(default=None, max_length=200)


class DeviceOut(BaseModel):
    id: str
    name: str
    created_at: datetime


class PairOut(BaseModel):
    #: This device's own API key (``wsed_...``), returned once: send it as ``Authorization: Bearer <token>``.
    token: str
    device: DeviceOut


class PairErrorOut(BaseModel):
    detail: str
    #: invalid (malformed or unknown code), expired, used, locked (too many failures: see ``Retry-After``).
    reason: Literal["invalid", "expired", "used", "locked"]


class PairingCodeOut(BaseModel):
    #: ``XXXX-XXXX``, valid once until ``expires_at``.
    code: str
    expires_at: datetime
    ttl_s: int


class DeviceItemOut(DeviceOut):
    last_used_at: datetime | None
    #: The device this request was made with.
    current: bool


class DevicesOut(BaseModel):
    devices: list[DeviceItemOut]
    #: How this request was let in: the master API_TOKEN, a device key, or loopback (no API_TOKEN set).
    auth: Literal["master", "device", "loopback"]
