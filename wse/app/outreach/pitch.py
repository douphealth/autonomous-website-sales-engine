"""Pitch runs for one campaign (``POST /api/campaigns/{id}/pitch`` and the CLI's ``--pitch``).

A run (1) queues outreach for the campaign's ENRICHED leads that have no message yet: email when a usable
email exists, SMS only for a contact who opted in, otherwise a manual call task when a phone exists (never a cold
text); in live mode it also queues a live first touch for leads whose only outreach was a dry-run rehearsal
(:func:`~wse.app.outreach.orchestrator.queue_after_rehearsal`: a dry run never uses up the live sequence);
(2) in live mode re-renders pending messages and call tasks that were rendered during DRY_RUN or blocked
earlier, so the operator identity, signed unsubscribe link and public URLs are current; (3) approves the queued
messages of the requested mode when asked (or when REQUIRE_APPROVAL is off); (4) runs
:func:`~wse.app.outreach.orchestrator.send_due` for this campaign in the requested mode.

Dry run and live never mix. DRY_RUN never builds a provider channel: :func:`send_due` with ``dry_run=True``
settings only records messages rendered for a dry run (status SENT_DRY_RUN) through
:class:`~wse.app.outreach.channels.DryRunChannel`, and a dry-run pitch never approves, sends or uses up a live
message. When the campaign's scheduled sends are live, a dry-run pitch leaves none of its own messages APPROVED
(anything the daily cap deferred goes back to QUEUED), so nothing it rendered can reach a provider. Live mode is
only allowed when :func:`live_blockers` is empty (the caller checks; :func:`pitch_campaign` refuses otherwise).
"""
from __future__ import annotations

import dataclasses
import logging
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import release_gates
from ..models import BusinessLead, Campaign, Channel, OutreachMessage, OutreachStatus, PreviewSite, WebsiteStatus
from ..selftest import is_self_test
from ..settings import Settings
from ..states import LeadState
from . import guards
from .calls import queue_call_task, rerender_call_task
from .channels import OutreachChannel, build_channels
from .errors import ConfigError, OutreachNotEligible
from .orchestrator import (
    PRACTICE_BACKLOG,
    approve,
    not_welcome,
    queue_after_rehearsal,
    queue_outreach,
    rerender,
    reverify_pending,
    send_due,
)
from .tokens import has_signing_secret

log = logging.getLogger("wse.app.outreach")

PitchMode = Literal["dry_run", "live"]
#: Statuses a live pitch re-renders (unsent messages rendered under other settings, or blocked by a live gate).
RERENDER_STATUSES = (OutreachStatus.QUEUED, OutreachStatus.APPROVED, OutreachStatus.BLOCKED)


@dataclass
class PitchSummary:
    """Aggregate outcome of one pitch run (counts only)."""

    mode: str
    queued: int = 0
    approved: int = 0
    sent: int = 0
    sent_dry_run: int = 0
    call_tasks: int = 0
    held: Counter[str] = field(default_factory=Counter)
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "queued": self.queued, "approved": self.approved, "sent": self.sent,
                "sent_dry_run": self.sent_dry_run, "call_tasks": self.call_tasks,
                "held": {k: v for k, v in sorted(self.held.items()) if v}}


class LiveNotReady(RuntimeError):
    """A live pitch was requested while DRY_RUN is on or a live blocker is open."""

    def __init__(self, blockers: list[str]) -> None:
        super().__init__("live outreach is not ready: " + "; ".join(blockers))
        self.blockers = blockers


@dataclass(frozen=True, slots=True)
class QueueResult:
    """What :func:`queue_lead_outreach` did: ``queued`` (email/SMS), ``call`` (call task) or ``held``."""

    kind: str
    message: OutreachMessage | None = None
    reason: str | None = None


def live_blockers(settings: Settings, *, published_previews: int = 0) -> list[str]:
    """Why live outreach cannot run with these settings (empty list: ready). Human-readable, secret-free."""
    blockers: list[str] = []
    if settings.dry_run:
        blockers.append("DRY_RUN is true: set DRY_RUN=false to allow live sends")
    names = {"operator_business_name": "OPERATOR_BUSINESS_NAME (your business name for the CAN-SPAM footer)",
             "operator_postal_address": "OPERATOR_POSTAL_ADDRESS (a valid postal address, required by CAN-SPAM)",
             "operator_reply_email": "OPERATOR_REPLY_EMAIL (where replies and unsubscribe requests go)"}
    for attr, label in names.items():
        if not getattr(settings, attr):
            blockers.append(f"set {label}")
    if not settings.smtp_host:
        # Resend's policy prohibits cold outreach, so a Resend key alone sends only the welcome email.
        blockers.append("no mailbox for pitches: set SMTP_HOST (your own business mailbox; Resend's rules forbid "
                        "cold email, so it only sends the welcome email to paying customers)")
    elif not settings.imap_host:
        # Bounces, complaints and replies to SMTP pitches land only in that mailbox: without IMAP nothing stops a
        # follow-up to an address that bounced or a business that asked to be left alone.
        blockers.append("set IMAP_HOST so the engine reads bounces and replies to your pitches")
    if not has_signing_secret(settings):
        blockers.append("set REPLY_WEBHOOK_SECRET (signs unsubscribe links and verifies the reply webhook)")
    if not guards.is_public_https(settings.public_base_url):
        blockers.append("PUBLIC_BASE_URL must be a public https URL (not localhost) so claim and unsubscribe "
                        "links work")
    if not guards.is_public_https(settings.preview_base_url) and published_previews <= 0:
        blockers.append("previews are not publicly reachable: set PREVIEW_BASE_URL to a public https URL or "
                        "publish previews with scripts/deploy_preview_cf.py")
    return blockers


async def published_preview_count(session: AsyncSession) -> int:
    """QA-passed previews published at a public https URL (a verified upload, for example to Cloudflare)."""
    urls = await session.scalars(select(PreviewSite.published_url).where(
        PreviewSite.qa_passed.is_(True), PreviewSite.published_url.like("https://%")).limit(200))
    return sum(1 for url in urls if url and guards.is_public_https(url))


async def current_live_blockers(session: AsyncSession, settings: Settings) -> list[str]:
    """Settings blockers plus the evidence gates (:mod:`wse.app.release_gates`): proof, not just configuration."""
    return (live_blockers(settings, published_previews=await published_preview_count(session))
            + await release_gates.evidence_blockers(session, settings))


async def queue_lead_outreach(session: AsyncSession, lead: BusinessLead, settings: Settings, *,
                              now: datetime | None = None) -> QueueResult:
    """Queue the first touch for an ENRICHED lead: email (or SMS with recorded consent) when possible, else a
    manual call task when a phone exists. Never raises :class:`OutreachNotEligible`; the reason comes back in
    ``QueueResult.reason``. A disqualifying reason (suppressed, duplicate) is pending in the session: commit it."""
    try:
        return QueueResult("queued", message=await queue_outreach(session, lead, settings, now=now))
    except OutreachNotEligible as exc:
        if exc.reason != "no_channel":
            return QueueResult("held", reason=exc.reason)
    except ConfigError:
        return QueueResult("held", reason="missing_secret")
    try:
        return QueueResult("call", message=await queue_call_task(session, lead, settings, now=now))
    except OutreachNotEligible as exc:
        return QueueResult("held", reason="no_channel" if exc.reason == "no_address" else exc.reason)


def _scoped(stmt: Any, column: Any, lead_ids: Collection[str] | None) -> Any:
    return stmt if lead_ids is None else stmt.where(column.in_(sorted(lead_ids)))


def open_call_tasks() -> Any:
    """Open call tasks on the call list: QUEUED, for a lead still waiting for its first contact (OUTREACH_QUEUED)
    whose "no website" claim is not being re-checked. Tasks of leads that moved on (paid, disqualified, replied)
    or are flagged for re-verification are not counted."""
    return select(func.count()).select_from(OutreachMessage).join(
        BusinessLead, BusinessLead.id == OutreachMessage.lead_id).where(
        OutreachMessage.channel == Channel.CALL, OutreachMessage.status == OutreachStatus.QUEUED,
        BusinessLead.state == LeadState.OUTREACH_QUEUED, BusinessLead.website_status != WebsiteStatus.UNRESOLVED)


async def _count(session: AsyncSession, campaign_id: str, lead_ids: Collection[str] | None, *,
                 call: bool, status: OutreachStatus, dry_run: bool | None = None) -> int:
    if call:
        stmt = open_call_tasks().where(OutreachMessage.campaign_id == campaign_id)
    else:
        stmt = select(func.count()).select_from(OutreachMessage).where(
            OutreachMessage.campaign_id == campaign_id, OutreachMessage.status == status,
            OutreachMessage.channel != Channel.CALL)
        if dry_run is not None:
            stmt = stmt.where(OutreachMessage.dry_run.is_(dry_run))
    return int(await session.scalar(_scoped(stmt, OutreachMessage.lead_id, lead_ids)) or 0)


def rehearsed_leads(campaign_id: str) -> Any:
    """PITCHED leads of a campaign whose outreach so far is a dry-run rehearsal only (no live message at all)."""
    live_message = select(OutreachMessage.id).where(OutreachMessage.lead_id == BusinessLead.id,
                                                    OutreachMessage.dry_run.is_(False)).exists()
    rehearsal = select(OutreachMessage.id).where(
        OutreachMessage.lead_id == BusinessLead.id, OutreachMessage.status == OutreachStatus.SENT_DRY_RUN,
        OutreachMessage.touch == 1, OutreachMessage.channel != Channel.CALL).exists()
    return select(BusinessLead.id).where(BusinessLead.campaign_id == campaign_id,
                                         BusinessLead.state == LeadState.PITCHED, rehearsal, ~live_message)


REHEARSAL_REQUEUED = ("dry-run rehearsal not recorded (daily cap); it is never sent live: run the dry-run pitch "
                      "again, or a live pitch to send a live copy")


async def _requeue_rehearsal(session: AsyncSession, campaign_id: str, scope: Collection[str] | None) -> int:
    """APPROVED, unsent dry-run messages of the campaign (in scope) back to QUEUED. Commits."""
    stmt = update(OutreachMessage).where(
        OutreachMessage.campaign_id == campaign_id, OutreachMessage.status == OutreachStatus.APPROVED,
        OutreachMessage.sent_at.is_(None), OutreachMessage.dry_run.is_(True), OutreachMessage.channel != Channel.CALL)
    result = await session.execute(_scoped(stmt, OutreachMessage.lead_id, scope)
                                   .values(status=OutreachStatus.QUEUED, error=REHEARSAL_REQUEUED)
                                   .execution_options(synchronize_session=False))
    await session.commit()
    return int(getattr(result, "rowcount", 0) or 0)


async def pitch_campaign(
    session_factory: async_sessionmaker[AsyncSession],
    campaign_id: str,
    settings: Settings,
    *,
    mode: PitchMode,
    approve_messages: bool = False,
    lead_ids: Collection[str] | None = None,
    channels: OutreachChannel | Mapping[Channel, OutreachChannel] | None = None,
    http: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> PitchSummary:
    """Run a pitch for one campaign (see the module docstring); commits as it goes.

    ``mode="dry_run"`` uses DRY_RUN settings whatever the global value. ``mode="live"`` raises
    :class:`LiveNotReady` unless :func:`live_blockers` is empty, and marks the campaign live (``dry_run`` false).
    ``channels``/``http`` inject live senders (tests); they are ignored in dry run. Raises ``LookupError`` for an
    unknown campaign.
    """
    live = mode == "live"
    if mode not in ("dry_run", "live"):
        raise ValueError(f"unknown pitch mode {mode!r}")
    effective = settings if live else dataclasses.replace(settings, dry_run=True)
    scope = None if lead_ids is None else frozenset(lead_ids)
    summary = PitchSummary(mode=mode)

    async with session_factory() as session:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None:
            raise LookupError(campaign_id)
        if live and is_self_test(campaign):
            raise LiveNotReady(["this is the self-test: it only ever runs in practice mode"])
        if live:
            blockers = await current_live_blockers(session, settings)
            if blockers:
                raise LiveNotReady(blockers)
            if campaign.dry_run:
                campaign.dry_run = False  # the operator chose live outreach for this campaign
                await session.commit()
        # Whether the scheduler sends this campaign's approved messages live (see pipeline.campaign_settings).
        scheduled_live = not settings.dry_run and not campaign.dry_run
        has_message = select(OutreachMessage.id).where(OutreachMessage.lead_id == BusinessLead.id).exists()
        stmt = select(BusinessLead.id).where(BusinessLead.campaign_id == campaign_id,
                                             BusinessLead.state == LeadState.ENRICHED, ~has_message)
        to_queue = list(await session.scalars(_scoped(stmt, BusinessLead.id, scope).order_by(BusinessLead.id)))
        rehearsed: list[str] = []
        if live:
            rehearsed = list(await session.scalars(
                _scoped(rehearsed_leads(campaign_id), BusinessLead.id, scope).order_by(BusinessLead.id)))

    # 1. queue outreach for enriched leads that have none yet (and, live, for leads only rehearsed in a dry run)
    for lead_id in to_queue:
        async with session_factory() as session:
            lead = await session.get(BusinessLead, lead_id)
            if lead is None:
                continue
            result = await queue_lead_outreach(session, lead, effective, now=now)
            await session.commit()
            if result.kind == "queued":
                summary.queued += 1
            elif result.kind == "held":
                summary.held[(result.reason or "held").upper()] += 1
    for lead_id in rehearsed:
        async with session_factory() as session:
            lead = await session.get(BusinessLead, lead_id)
            if lead is None:
                continue
            try:
                await queue_after_rehearsal(session, lead, effective, now=now)
                summary.queued += 1
            except OutreachNotEligible as exc:
                summary.held[exc.reason.upper()] += 1
            except ConfigError:
                summary.held["MISSING_SECRET"] += 1
            await session.commit()  # keeps a move to DISQUALIFIED (suppressed, duplicate sequence)

    # 2. live: re-render unsent messages and call tasks rendered under DRY_RUN or blocked by a live gate
    if live:
        async with session_factory() as session:
            unsent = select(OutreachMessage.id, OutreachMessage.channel).where(
                OutreachMessage.campaign_id == campaign_id, OutreachMessage.sent_at.is_(None),
                OutreachMessage.status.in_(RERENDER_STATUSES), not_welcome(),
                (OutreachMessage.dry_run.is_(True)) | (OutreachMessage.status == OutreachStatus.BLOCKED))
            stale = (await session.execute(_scoped(unsent, OutreachMessage.lead_id, scope))).all()
        for message_id, channel in stale:
            call = Channel(channel) == Channel.CALL
            async with session_factory() as session:
                try:
                    if call:
                        await rerender_call_task(session, message_id, effective, now=now)
                    else:
                        await rerender(session, message_id, effective, now=now)
                    await session.commit()
                except OutreachNotEligible as exc:
                    await session.rollback()
                    if not call or exc.reason not in ("not_pending", "state"):  # closed tasks are not news
                        summary.held[exc.reason.upper()] += 1

    # 3. approve this mode's queued messages (on request, or always when REQUIRE_APPROVAL is off): a dry run never
    #    approves a live message and a live pitch never approves one rendered during DRY_RUN
    if approve_messages or not effective.require_approval:
        async with session_factory() as session:
            pending = select(OutreachMessage.id, BusinessLead).join(
                BusinessLead, BusinessLead.id == OutreachMessage.lead_id).where(
                OutreachMessage.campaign_id == campaign_id, OutreachMessage.status == OutreachStatus.QUEUED,
                OutreachMessage.channel != Channel.CALL, OutreachMessage.dry_run.is_(not live))
            if live:  # a practice backlog's live first touches wait for the owner's own approval
                pending = pending.where(OutreachMessage.error.is_distinct_from(PRACTICE_BACKLOG))
            rows = (await session.execute(_scoped(pending, OutreachMessage.lead_id, scope))).all()
            ids = [message_id for message_id, lead in rows if not reverify_pending(lead)]
            summary.approved = await approve(session, ids)
            await session.commit()

    # 4. send this campaign's approved messages in the requested mode
    sender: OutreachChannel | Mapping[Channel, OutreachChannel] | None = None
    if live:
        sender = channels if channels is not None else build_channels(effective, http=http)
    async with session_factory() as session:
        report = await send_due(session, effective, channel=sender, now=now, campaign_id=campaign_id,
                                lead_ids=scope)
        summary.sent, summary.sent_dry_run = report.sent, report.sent_dry_run
        for key, value in (("BLOCKED", report.blocked), ("CANCELLED", report.cancelled), ("FAILED", report.failed),
                           ("DEFERRED", report.deferred), ("NEEDS_APPROVAL", report.needs_approval)):
            summary.held[key] += value
        summary.problems = list(report.problems)
        processed = (report.sent + report.sent_dry_run + report.blocked + report.cancelled + report.failed
                     + report.deferred + report.needs_approval)
        if report.problems and processed == 0:
            waiting = await _count(session, campaign_id, scope, call=False, status=OutreachStatus.APPROVED,
                                   dry_run=not live)
            window = guards.send_window_note() in report.problems
            summary.held["OUTSIDE_SEND_WINDOW" if window else "NOT_SENT"] += waiting
        summary.held["AWAITING_APPROVAL"] += await _count(session, campaign_id, scope, call=False,
                                                          status=OutreachStatus.QUEUED, dry_run=not live)
        summary.call_tasks = await _count(session, campaign_id, scope, call=True, status=OutreachStatus.QUEUED)
        # 5. a dry run on a campaign whose scheduled sends are live leaves nothing of its own APPROVED (the cap
        #    deferred these; they are already counted as DEFERRED)
        if not live and scheduled_live:
            await _requeue_rehearsal(session, campaign_id, scope)
    log.info("pitch run (%s): queued=%d approved=%d sent=%d dry_run=%d call_tasks=%d", mode, summary.queued,
             summary.approved, summary.sent, summary.sent_dry_run, summary.call_tasks)
    return summary


__all__ = ["LiveNotReady", "PitchMode", "PitchSummary", "QueueResult", "current_live_blockers", "live_blockers",
           "open_call_tasks", "pitch_campaign", "published_preview_count", "queue_lead_outreach", "rehearsed_leads"]
