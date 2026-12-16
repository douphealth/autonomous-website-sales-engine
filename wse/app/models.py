"""SQLAlchemy 2 typed models for the campaign app, portable between PostgreSQL and SQLite.

Conventions: string primary keys are ``uuid4().hex``; JSON columns use ``sqlalchemy.JSON`` (reassign,
do not mutate in place, to persist a change); timestamps are timezone-aware UTC on every backend
(:class:`UTCDateTime`); enum-valued columns store the enum's string value (:class:`StrEnumType`);
all defaults are computed in Python, so no server function is required.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, TypeVar

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Dialect,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from .states import LeadState

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """``DateTime(timezone=True)`` that always returns aware UTC datetimes, also on SQLite.

    Naive input is taken to be UTC. Values are normalized to UTC before storage, so SQLite's
    text representation sorts and compares correctly.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def process_result_value(self, value: Any | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, str):  # defensive: raw SQLite text
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime):
            raise TypeError(f"expected datetime, got {type(value).__name__}")
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


E = TypeVar("E", bound=StrEnum)


class StrEnumType(TypeDecorator[E]):
    """Stores a :class:`StrEnum` as its string value in a VARCHAR and returns the enum member."""

    impl = String  # instantiated with ``length`` by TypeDecorator.__init__
    cache_ok = True

    def __init__(self, enum_cls: type[E], length: int = 32) -> None:
        super().__init__(length)
        self.enum_cls = enum_cls
        self.length = length

    def process_bind_param(self, value: E | str | None, dialect: Dialect) -> str | None:
        if value is None:
            return None
        return str(self.enum_cls(value).value)

    def process_result_value(self, value: Any | None, dialect: Dialect) -> E | None:
        if value is None:
            return None
        return self.enum_cls(value)


class CampaignStatus(StrEnum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class WebsiteStatus(StrEnum):
    UNKNOWN = "UNKNOWN"
    VERIFIED_SITE = "VERIFIED_SITE"
    NO_SITE = "NO_SITE"
    BROKEN_SITE = "BROKEN_SITE"
    PARKED = "PARKED"
    SOCIAL_ONLY = "SOCIAL_ONLY"
    UNRESOLVED = "UNRESOLVED"
    #: The business's own site, confirmed theirs, is outdated (wse.app.verify.quality): pitched as a redesign.
    #: Stored as a string, so adding it changed no DDL.
    POOR_SITE = "POOR_SITE"


class Channel(StrEnum):
    EMAIL = "email"
    SMS = "sms"
    #: A manual call task for the operator (never dialed or sent by the app). Stored as a string, so adding it
    #: changed no DDL.
    CALL = "call"


class OutreachStatus(StrEnum):
    QUEUED = "QUEUED"
    APPROVED = "APPROVED"
    SENT_DRY_RUN = "SENT_DRY_RUN"
    SENT = "SENT"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"


class ConversionKind(StrEnum):
    REPLY = "REPLY"
    INTENT = "INTENT"
    CHECKOUT_STARTED = "CHECKOUT_STARTED"
    PAYMENT = "PAYMENT"
    OPT_OUT = "OPT_OUT"
    BOUNCE = "BOUNCE"
    #: The owner marked a paying customer's website delivered (``POST /api/leads/{id}/delivered``; one per lead,
    #: ``external_id = "delivered:<lead id>"``). Stored as a string, so adding it changed no DDL.
    DELIVERED = "DELIVERED"
    #: Stripe billing after the sale (wse.app.outreach.billing): a subscription's later period paid or failed, the
    #: subscription ended, a refund (cumulative per charge) and a chargeback. Strings too: no DDL change.
    RENEWAL = "RENEWAL"
    RENEWAL_FAILED = "RENEWAL_FAILED"
    SUBSCRIPTION_ENDED = "SUBSCRIPTION_ENDED"
    REFUND = "REFUND"
    DISPUTE = "DISPUTE"
    #: A completed checkout whose bank payment is still settling, and one whose bank payment failed
    #: (wse.app.outreach.payments). A pending payment stops the pitches like a payment does.
    PAYMENT_PENDING = "PAYMENT_PENDING"
    PAYMENT_FAILED = "PAYMENT_FAILED"
    #: A person opened a pitched business's preview (wse.app.outreach.views; one per lead per hour). Never a stop
    #: event and never a reply. A string too: no DDL change.
    PREVIEW_VIEW = "PREVIEW_VIEW"
    #: Minutes the owner logged on a lead (wse.app.pilot; ``payload.minutes``). Not a customer action: never a stop
    #: event and never shown as activity. A string too: no DDL change.
    OWNER_TIME = "OWNER_TIME"


class SuppressionKind(StrEnum):
    EMAIL = "email"
    PHONE = "phone"
    DOMAIN = "domain"
    LEAD = "lead"


class Base(AsyncAttrs, DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _id_column() -> Mapped[str]:
    return mapped_column(String(32), primary_key=True, default=new_id)


def _created_at() -> Mapped[datetime]:
    return mapped_column(UTCDateTime(), nullable=False, default=utcnow)


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[str] = _id_column()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    region_query: Mapped[str] = mapped_column(String(500), nullable=False)
    region_label: Mapped[str | None] = mapped_column(String(500))
    min_lon: Mapped[float | None] = mapped_column(Float)
    min_lat: Mapped[float | None] = mapped_column(Float)
    max_lon: Mapped[float | None] = mapped_column(Float)
    max_lat: Mapped[float | None] = mapped_column(Float)
    profession: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[CampaignStatus] = mapped_column(StrEnumType(CampaignStatus), nullable=False, index=True,
                                                   default=CampaignStatus.CREATED)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    limits: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow, onupdate=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    leads: Mapped[list[BusinessLead]] = relationship(back_populates="campaign", cascade="all, delete-orphan",
                                                     passive_deletes=True)
    messages: Mapped[list[OutreachMessage]] = relationship(back_populates="campaign", cascade="all, delete-orphan",
                                                           passive_deletes=True)

    @property
    def bbox(self) -> tuple[float, float, float, float] | None:
        """(min_lon, min_lat, max_lon, max_lat), or None until the region is geocoded."""
        if self.min_lon is None or self.min_lat is None or self.max_lon is None or self.max_lat is None:
            return None
        return (self.min_lon, self.min_lat, self.max_lon, self.max_lat)


class BusinessLead(Base):
    __tablename__ = "business_leads"
    __table_args__ = (
        UniqueConstraint("campaign_id", "dedupe_key"),
        Index("ix_business_leads_campaign_state", "campaign_id", "state"),
        CheckConstraint("confidence_score IS NULL OR (confidence_score >= 0 AND confidence_score <= 100)",
                        name="confidence_score_range"),
        CheckConstraint("commercial_score IS NULL OR (commercial_score >= 0 AND commercial_score <= 100)",
                        name="commercial_score_range"),
        CheckConstraint("retry_count >= 0", name="retry_count_nonnegative"),
    )

    id: Mapped[str] = _id_column()
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False,
                                             index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(String(255), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    slug: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    category: Mapped[str | None] = mapped_column(String(200))
    profession: Mapped[str | None] = mapped_column(String(100))
    street: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(200))
    region: Mapped[str | None] = mapped_column(String(200))
    postcode: Mapped[str | None] = mapped_column(String(32))
    country: Mapped[str | None] = mapped_column(String(8))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    phone: Mapped[str | None] = mapped_column(String(64))
    email: Mapped[str | None] = mapped_column(String(320))
    listed_website: Mapped[str | None] = mapped_column(String(2048))
    socials: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    operating_status: Mapped[str | None] = mapped_column(String(32))
    provenance: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    state: Mapped[LeadState] = mapped_column(StrEnumType(LeadState), nullable=False, index=True,
                                             default=LeadState.DISCOVERED)
    state_changed_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    reason_code: Mapped[str | None] = mapped_column(String(64))
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    website_status: Mapped[WebsiteStatus] = mapped_column(StrEnumType(WebsiteStatus), nullable=False,
                                                          default=WebsiteStatus.UNKNOWN)
    confidence_score: Mapped[int | None] = mapped_column(Integer)
    commercial_score: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow, onupdate=utcnow)
    #: The real-world business across campaigns (:mod:`wse.app.registry`); None until it is linked.
    business_id: Mapped[str | None] = mapped_column(ForeignKey("businesses.id", ondelete="SET NULL"), index=True)

    campaign: Mapped[Campaign] = relationship(back_populates="leads")
    transitions: Mapped[list[LeadTransition]] = relationship(
        back_populates="lead", cascade="all, delete-orphan", passive_deletes=True, order_by="LeadTransition.at")
    evidence: Mapped[list[VerificationEvidence]] = relationship(back_populates="lead", cascade="all, delete-orphan",
                                                                passive_deletes=True)
    previews: Mapped[list[PreviewSite]] = relationship(back_populates="lead", cascade="all, delete-orphan",
                                                       passive_deletes=True, order_by="PreviewSite.version")
    messages: Mapped[list[OutreachMessage]] = relationship(back_populates="lead", cascade="all, delete-orphan",
                                                           passive_deletes=True)


class LeadTransition(Base):
    """Append-only history of state moves (written by :func:`wse.app.states.transition`)."""

    __tablename__ = "lead_transitions"

    id: Mapped[str] = _id_column()
    lead_id: Mapped[str] = mapped_column(ForeignKey("business_leads.id", ondelete="CASCADE"), nullable=False,
                                         index=True)
    from_state: Mapped[LeadState | None] = mapped_column(StrEnumType(LeadState))
    to_state: Mapped[LeadState] = mapped_column(StrEnumType(LeadState), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: Strictly increasing per lead (``transition`` guarantees it), so ordering by ``at`` is the history order.
    at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)

    lead: Mapped[BusinessLead] = relationship(back_populates="transitions")


class VerificationEvidence(Base):
    __tablename__ = "verification_evidence"

    id: Mapped[str] = _id_column()
    lead_id: Mapped[str] = mapped_column(ForeignKey("business_leads.id", ondelete="CASCADE"), nullable=False,
                                         index=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str | None] = mapped_column(String(2048))
    outcome: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = _created_at()

    lead: Mapped[BusinessLead] = relationship(back_populates="evidence")


class PreviewSite(Base):
    __tablename__ = "preview_sites"
    __table_args__ = (UniqueConstraint("lead_id", "version"),)

    id: Mapped[str] = _id_column()
    lead_id: Mapped[str] = mapped_column(ForeignKey("business_leads.id", ondelete="CASCADE"), nullable=False,
                                         index=True)
    slug: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    template: Mapped[str] = mapped_column(String(100), nullable=False)
    #: Published path -> HTML (or other text asset).
    files: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    copy_source: Mapped[str] = mapped_column(String(64), nullable=False, default="template")
    qa_passed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    qa_report: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    screenshot_desktop: Mapped[str | None] = mapped_column(String(1024))
    screenshot_mobile: Mapped[str | None] = mapped_column(String(1024))
    published_url: Mapped[str | None] = mapped_column(String(2048))
    created_at: Mapped[datetime] = _created_at()

    lead: Mapped[BusinessLead] = relationship(back_populates="previews")


class OutreachMessage(Base):
    __tablename__ = "outreach_messages"
    __table_args__ = (
        Index("ix_outreach_messages_status_scheduled", "status", "scheduled_at"),
        CheckConstraint("touch >= 1", name="touch_positive"),
    )

    id: Mapped[str] = _id_column()
    lead_id: Mapped[str] = mapped_column(ForeignKey("business_leads.id", ondelete="CASCADE"), nullable=False,
                                         index=True)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False,
                                             index=True)
    channel: Mapped[Channel] = mapped_column(StrEnumType(Channel, 16), nullable=False)
    to_address: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str | None] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text, nullable=False)
    variant: Mapped[str | None] = mapped_column(String(64))
    touch: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[OutreachStatus] = mapped_column(StrEnumType(OutreachStatus), nullable=False,
                                                   default=OutreachStatus.QUEUED)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    provider: Mapped[str | None] = mapped_column(String(64))
    provider_message_id: Mapped[str | None] = mapped_column(String(255), index=True)
    error: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = _created_at()

    lead: Mapped[BusinessLead] = relationship(back_populates="messages")
    campaign: Mapped[Campaign] = relationship(back_populates="messages")


class ConversionEvent(Base):
    __tablename__ = "conversion_events"

    id: Mapped[str] = _id_column()
    lead_id: Mapped[str | None] = mapped_column(ForeignKey("business_leads.id", ondelete="SET NULL"), index=True)
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id", ondelete="SET NULL"), index=True)
    kind: Mapped[ConversionKind] = mapped_column(StrEnumType(ConversionKind), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Provider event id; unique so a redelivered webhook is recorded once.
    external_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    intent: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()


class Suppression(Base):
    __tablename__ = "suppressions"
    __table_args__ = (UniqueConstraint("kind", "value"),)

    id: Mapped[str] = _id_column()
    kind: Mapped[SuppressionKind] = mapped_column(StrEnumType(SuppressionKind, 16), nullable=False)
    value: Mapped[str] = mapped_column(String(320), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = _created_at()


class GeocodeCache(Base):
    __tablename__ = "geocode_cache"

    #: Normalized query text (see the geocoder for the normalization rule).
    query: Mapped[str] = mapped_column(String(500), primary_key=True)
    label: Mapped[str | None] = mapped_column(String(500))
    min_lon: Mapped[float | None] = mapped_column(Float)
    min_lat: Mapped[float | None] = mapped_column(Float)
    max_lon: Mapped[float | None] = mapped_column(Float)
    max_lat: Mapped[float | None] = mapped_column(Float)
    raw: Mapped[Any] = mapped_column(JSON, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)


# ------------------------------------------------------------------------------------------------ phase 7
class AppSetting(Base):
    """A setting the owner changed from the dashboard (``key`` is the env-style name). Secret values are stored
    Fernet-encrypted (:mod:`wse.app.settings_store`) and are never returned by the API."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    is_secret: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)


class SystemState(Base):
    """Small named state documents: ``autopilot`` (the owner's autopilot configuration), ``autopilot_runtime``
    (tick bookkeeping; ``version`` is its compare-and-set lock), ``scheduler`` and ``backups``."""

    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)


class AppEvent(Base):
    """Append-only log of the app's own events: autopilot history (``source="autopilot"``), audit rows for
    dashboard changes (``source="audit"``: the changed keys only, never values), recent errors
    (``source="error"``: secret-free, no business names) and backups (``source="backup"``)."""

    __tablename__ = "app_events"
    __table_args__ = (Index("ix_app_events_source_at", "source", "at"),)

    id: Mapped[str] = _id_column()
    at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id", ondelete="SET NULL"))
    keys: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class AutopilotRun(Base):
    """One campaign the autopilot started, for its region x profession pair; ``outcome`` is set once the autopilot
    has handled the finished campaign (pitched, blocked, failed, cancelled)."""

    __tablename__ = "autopilot_runs"
    __table_args__ = (Index("ix_autopilot_runs_pair", "region_key", "profession", "started_at"),)

    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True)
    region: Mapped[str] = mapped_column(String(200), nullable=False)
    region_key: Mapped[str] = mapped_column(String(200), nullable=False)
    profession: Mapped[str] = mapped_column(String(100), nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow, index=True)
    outcome: Mapped[str | None] = mapped_column(String(32))
    handled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


# ------------------------------------------------------------------------------------------------ phase 8
class Device(Base):
    """A browser or phone paired with a pairing code (:mod:`wse.app.devices`). Its API key is shown once, at
    pairing; only the key's SHA-256 is stored (``token_hash``: unique, so indexed). A revoked device keeps its row
    (``revoked_at``) and is no longer accepted."""

    __tablename__ = "devices"

    id: Mapped[str] = _id_column()
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = _created_at()
    #: Written at most every few minutes per device, not on every request.
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class PairingCode(Base):
    """A short single-use pairing code (stored only as its SHA-256). ``used_at`` is set by the one redeem that
    wins; ``created_by`` is "cli" or "dashboard"."""

    __tablename__ = "pairing_codes"

    id: Mapped[str] = _id_column()
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_by: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = _created_at()
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class SpendEntry(Base):
    """One paid provider call, reserved before it is made (wse.app.spend).

    ``status``: ``reserved`` while the call runs; ``settled`` with the provider's billed amount; ``released`` when
    the provider certainly did not bill (refused before sending, or a 4xx it does not charge); ``unknown`` when the
    outcome is unknown (timeout, lost connection): it keeps the reserved amount, so caps err on the safe side.
    ``day`` is the UTC date the caps are counted by."""

    __tablename__ = "spend_ledger"
    __table_args__ = (Index("ix_spend_ledger_day_status", "day", "status"),)

    id: Mapped[str] = _id_column()
    day: Mapped[str] = mapped_column(String(10), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id", ondelete="SET NULL"), index=True)
    autopilot: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="reserved")
    created_at: Mapped[datetime] = _created_at()
    settled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class Order(Base):
    """A paying customer's order and its fulfilment, one per lead (wse.app.outreach.fulfilment).

    ``stage`` moves forward only, each step with recorded evidence in ``steps`` (stage -> {at, by, evidence}):
    PAID -> OWNERSHIP_VERIFIED -> FACTS_APPROVED -> SITE_BUILT -> DELIVERED -> ACCEPTED, or CANCELLED. ``DELIVERED``
    needs the engine's own check of the customer's live site (HTTPS, and this order's build marker on the page)."""

    __tablename__ = "orders"

    id: Mapped[str] = _id_column()
    lead_id: Mapped[str] = mapped_column(ForeignKey("business_leads.id", ondelete="CASCADE"), nullable=False,
                                         unique=True)
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id", ondelete="SET NULL"), index=True)
    stage: Mapped[str] = mapped_column(String(24), nullable=False, default="PAID")
    payment_ref: Mapped[str | None] = mapped_column(String(255))
    amount_cents: Mapped[int | None] = mapped_column(Integer)
    currency: Mapped[str | None] = mapped_column(String(3))
    #: A secret-free marker placed in the final site's HTML; delivery is verified by finding it on the live site.
    build_marker: Mapped[str] = mapped_column(String(32), nullable=False, default=new_id)
    final_files: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    delivered_url: Mapped[str | None] = mapped_column(String(2048))
    steps: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow, onupdate=utcnow)


class Business(Base):
    """One real-world business across every campaign (:mod:`wse.app.registry`). Leads point at it."""

    __tablename__ = "businesses"

    id: Mapped[str] = _id_column()
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    city: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow, onupdate=utcnow)


class BusinessKey(Base):
    """An identity key (a lead's dedupe key or a ``src:<source>:<id>`` key) and the one business it belongs to.
    The key is the primary key, so two campaigns can never register the same key to different businesses."""

    __tablename__ = "business_keys"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False,
                                             index=True)
    created_at: Mapped[datetime] = _created_at()


__all__ = [
    "AppEvent", "AppSetting", "AutopilotRun", "Base", "Business", "BusinessKey", "BusinessLead", "Campaign",
    "CampaignStatus", "Channel", "ConversionEvent", "ConversionKind", "Device", "GeocodeCache", "LeadState",
    "LeadTransition", "NAMING_CONVENTION", "Order", "OutreachMessage", "OutreachStatus", "PairingCode", "PreviewSite",
    "SpendEntry", "StrEnumType", "Suppression", "SuppressionKind", "SystemState", "UTCDateTime",
    "VerificationEvidence", "WebsiteStatus", "new_id", "utcnow",
]
