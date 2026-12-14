"""Compliance guards for outreach: suppression, sequence dedupe, SMS consent, operator identity, live checks.

Message-level rules reuse the engine's CAN-SPAM checks in :mod:`wse.sales.compliance` (deceptive subjects,
advertisement identification, opt-out instructions, unverifiable claims, weekday send window); this module
adds what the campaign app needs on top: the operator identity and secrets come from app
:class:`~wse.app.settings.Settings`, suppression lives in the ``suppressions`` table, and SMS needs recorded
consent (US TCPA: no cold texts).
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ...sales import compliance as engine_compliance
from ...text import email_domain, host_of, is_directory, is_free_mail, is_social, phone_key, registrable
from ..enrich import domain_resembles_name, is_platform_host, normalize_email
from ..models import (
    BusinessLead,
    Channel,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    Suppression,
    SuppressionKind,
    VerificationEvidence,
    WebsiteStatus,
    utcnow,
)
from ..registry import sibling_lead_ids
from ..settings import Settings
from ..verify.candidates import state_code
from .tokens import body_link_valid, has_signing_secret

#: Special-use names (RFC 2606 / RFC 6761) and placeholder domains: never a live destination.
RESERVED_TLDS = frozenset({"invalid", "test", "example", "localhost", "local"})
RESERVED_DOMAINS = frozenset({"example.com", "example.net", "example.org"})
#: Statuses that mean a message is (or was) part of a real sequence for dedupe purposes.
ACTIVE_STATUSES = frozenset({OutreachStatus.QUEUED, OutreachStatus.APPROVED, OutreachStatus.SENT,
                             OutreachStatus.SENT_DRY_RUN})
PENDING_STATUSES = (OutreachStatus.QUEUED, OutreachStatus.APPROVED)
#: Error prefix of a FAILED message the provider may have delivered (wse.app.outreach.orchestrator): it counts as
#: contact for deduplication, since the recipient may have it.
DELIVERY_UNKNOWN = "delivery unknown"

#: Evidence that counts as an *independent search check* for a "no website" claim (see
#: :func:`has_independent_absence_check`); Phase 3 records ``kind="search_query", source="serper"|"brave",
#: outcome="ok"``.
SEARCH_KINDS = frozenset({"search_query", "independent_search", "web_search", "search_check", "serp"})
SEARCH_SOURCES = frozenset({"serper", "brave", "google_search", "bing", "web_search", "search"})
COMPLETED_OUTCOMES = frozenset({"ok", "complete", "completed"})
ABSENCE_OUTCOMES = frozenset({"no_site", "no_site_found", "no_website", "not_found", "no_match", "absent",
                              "none_found", "no_result", "no_results"})
#: Site probes of a verify run (Phase 3 ``wse.app.verify.service``); for the claim each must be a definitive
#: negative (``wse.app.verify.sites.DEFINITIVE_NEGATIVE``) or, for the listed URL, "nothing usable listed".
PROBE_KINDS = frozenset({"listed_website", "candidate_site", "search_site"})
DEFINITIVE_NEGATIVE_OUTCOMES = frozenset({"unrelated", "parked", "social", "directory", "broken"})
NOTHING_LISTED_OUTCOMES = frozenset({"empty", "invalid"})
#: Precedence when several suppressions match: the exact contact wins over its domain.
_SUPPRESSION_PRIORITY = (SuppressionKind.LEAD, SuppressionKind.EMAIL, SuppressionKind.PHONE, SuppressionKind.DOMAIN)
_URL = re.compile(r"\bhttps?://[^\s<>\"']+", re.I)
_LOCAL_SUFFIXES = (".localhost", ".invalid", ".test", ".local", ".internal", ".lan", ".home.arpa")
_SEND_WINDOW_NOTE = "outside the weekday 09:00-17:00 America/New_York send window"
LINK_PROBLEM = ("message links must be public https URLs (check PREVIEW_BASE_URL, the preview's published URL "
                "and the screenshot URL, then re-render)")


def operator_problems(settings: Settings) -> list[str]:
    """CAN-SPAM sender identity required before any live send (same fields as the engine's check)."""
    names = {"operator_business_name": "OPERATOR_BUSINESS_NAME", "operator_postal_address": "OPERATOR_POSTAL_ADDRESS",
             "operator_reply_email": "OPERATOR_REPLY_EMAIL"}
    return [f"{env} missing" for attr, env in names.items() if not getattr(settings, attr)]


_US_NAMES = frozenset({"US", "USA", "UNITED STATES"})


def jurisdiction_problem(lead: BusinessLead) -> str | None:
    """Why a cold pitch to ``lead`` is not allowed where the business is, or None.

    The engine implements US rules for cold email only (CAN-SPAM: identification, postal address, working opt-out).
    Canada (CASL), the UK and the EU (PECR, GDPR) need prior consent before a cold email even to a business, so a
    business outside the US, or one whose location cannot be placed in the US, is never pitched. Regression: the
    country was stored but never checked, and campaign locations are geocoded worldwide."""
    country = (lead.country or "").strip().upper()
    if country:
        if country in _US_NAMES:
            return None
        return f"business is outside the US ({country}); cold outreach there needs prior consent"
    if state_code(lead.region or ""):
        return None
    return "business location could not be confirmed as US (no country, region is not a US state)"


def is_reserved_destination(address: str, channel: Channel) -> bool:
    """True for addresses that can never be a real recipient (.invalid/.test/example.com, 555-01xx numbers)."""
    if channel == Channel.SMS:
        digits = phone_key(address)
        return not digits or (digits[3:6] == "555" and digits[6:8] == "01")
    domain = email_domain(address)
    if not domain:
        return True
    tld = domain.rsplit(".", 1)[-1]
    return tld in RESERVED_TLDS or any(domain == d or domain.endswith("." + d) for d in RESERVED_DOMAINS)


def is_public_https(url: str) -> bool:
    """True for an https URL whose host is a public name or a global IP address (no localhost, private,
    reserved-name or single-label hosts)."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or not host or host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host


def public_url_problem(url: str) -> str | None:
    if not is_public_https(url):
        return "PUBLIC_BASE_URL must be a public https URL before live sends (unsubscribe links must work)"
    return None


def link_problems(body: str) -> list[str]:
    """Every http(s) link in a live message (preview, screenshot, unsubscribe) must be public https. The
    problem text never contains the URL (it can carry the business's slug)."""
    for match in _URL.finditer(body or ""):
        if not is_public_https(match.group(0).rstrip(".,;:!?)]")):
            return [LINK_PROBLEM]
    return []


def is_operator_address(address: str, settings: Settings) -> bool:
    """True for the operator's own reply address (never a lead, never suppressed as a bounce)."""
    own = (settings.operator_reply_email or "").strip().lower()
    return bool(own) and (address or "").strip().lower() == own


def mask_names(text: str, names: Iterable[str]) -> str:
    """Replace the business's own name before claim checks, so "#1 Plumbing LLC" is not read as our claim."""
    for name in names:
        if name and len(name) >= 2:
            text = re.sub(re.escape(name), "the business", text, flags=re.I)
    return text


def message_problems(subject: str | None, body: str, channel: Channel, *, names: Iterable[str] = ()) -> list[str]:
    """Content checks for one rendered message (both modes)."""
    names = list(names)
    masked_subject = mask_names(subject or "", names)
    masked_body = mask_names(body, names)
    if channel == Channel.EMAIL:
        return engine_compliance.validate(masked_subject, masked_body, "email")
    problems: list[str] = []
    if engine_compliance.UNVERIFIED_CLAIMS.search(masked_body):
        problems.append("unverifiable marketing claim")
    if "STOP" not in body:
        problems.append("missing SMS opt-out instructions (Reply STOP)")
    return problems


def live_send_problems(message: OutreachMessage, settings: Settings, *, names: Iterable[str] = ()) -> list[str]:
    """Checks repeated immediately before a live send. Any problem blocks the message (status BLOCKED)."""
    problems = operator_problems(settings)
    if not has_signing_secret(settings):
        problems.append("REPLY_WEBHOOK_SECRET missing (unsubscribe links cannot be verified)")
    url_problem = public_url_problem(settings.public_base_url)
    if url_problem:
        problems.append(url_problem)
    channel = Channel(message.channel)
    problems += message_problems(message.subject, message.body, channel, names=names)
    if "[OPERATOR" in message.body or "[OPERATOR" in (message.subject or ""):
        problems.append("operator placeholder in message (re-render it after configuring operator settings)")
    problems += link_problems(message.body)
    if channel == Channel.EMAIL:
        address = settings.operator_postal_address
        if address and address not in message.body:
            problems.append("configured operator postal address missing from message")
        if has_signing_secret(settings) and not body_link_valid(message.body, message.id, settings):
            problems.append("unsubscribe link missing or not signed for this message (re-render it)")
        if normalize_email(message.to_address) is None:
            problems.append("destination is not a usable contact address (no-reply, placeholder, file name or "
                            "directory mailbox)")
        elif is_operator_address(message.to_address, settings):
            problems.append("destination is the operator's own address")
    if is_reserved_destination(message.to_address, channel):
        problems.append("destination is a reserved or fictional address")
    return problems


def in_send_window(now: datetime) -> bool:
    return engine_compliance.in_send_window(now)


def send_window_note() -> str:
    return _SEND_WINDOW_NOTE


def normalize_value(kind: SuppressionKind, value: str) -> str:
    """Suppression key (engine rules): lower-cased email, 10-digit phone, bare domain, or the lead id."""
    return engine_compliance.normalize(kind.value, value)


async def suppress(session: AsyncSession, kind: SuppressionKind, value: str, reason: str) -> bool:
    """Add a suppression row; True if it was new. Race-safe (unique ``(kind, value)`` under a savepoint)."""
    key = normalize_value(kind, value)
    if not key:
        return False
    found = await session.scalar(select(Suppression.id).where(Suppression.kind == kind, Suppression.value == key))
    if found is not None:
        return False
    try:
        async with session.begin_nested():
            session.add(Suppression(kind=kind, value=key, reason=reason[:255]))
    except IntegrityError:
        return False
    return True


def business_email_domain(lead: BusinessLead | None, address: str) -> str | None:
    """The address's domain when it is evidenced as the business's *own* domain, else None.

    Evidence: the lead's listed site is on that domain (not a builder/hosting platform, directory or social
    host), or the domain spells the business name (:func:`wse.app.enrich.domain_resembles_name`). Free-mail and
    ISP mailbox domains (``optonline.net``, ``earthlink.net``...) carry neither, so they never get domain-wide
    dedupe or suppression even when the engine's FREE_MAIL list does not know them.
    """
    domain = email_domain((address or "").strip().lower())
    if lead is None or not domain or is_free_mail(domain) or is_platform_host(domain):
        return None
    host = host_of(lead.listed_website or "")
    if host and not is_directory(host) and not is_social(host) and not is_platform_host(host):
        if host == domain or registrable(host) == registrable(domain):
            return domain
    if domain_resembles_name(domain, lead.name or ""):
        return domain
    return None


async def suppress_contact(session: AsyncSession, *, lead: BusinessLead | None, address: str | None,
                           channel: Channel, reason: str) -> int:
    """Suppress the lead, the address and (when evidenced as the business's own, see
    :func:`business_email_domain`) its email domain. Returns rows added."""
    added = 0
    if lead is not None:
        added += await suppress(session, SuppressionKind.LEAD, lead.id, reason)
    if address:
        if channel == Channel.SMS or (phone_key(address) and "@" not in address):
            added += await suppress(session, SuppressionKind.PHONE, address, reason)
        else:
            added += await suppress(session, SuppressionKind.EMAIL, address, reason)
            domain = business_email_domain(lead, address)
            if domain:
                added += await suppress(session, SuppressionKind.DOMAIN, domain, reason)
    return added


async def suppression_hit(session: AsyncSession, *, lead_id: str | None, email: str | None = None,
                          phone: str | None = None, siblings: bool = True) -> SuppressionKind | None:
    """The most specific suppression kind matching this lead or contact (LEAD, EMAIL, PHONE, then DOMAIN),
    else None. Callers treat a DOMAIN-only match as "hold for review", never as a terminal disqualification.

    With ``siblings`` (the default), a LEAD suppression on any other lead of the same business
    (:func:`wse.app.registry.sibling_lead_ids`: the business found again by another campaign) counts as LEAD."""
    keys: list[tuple[SuppressionKind, str]] = []
    if lead_id:
        keys.append((SuppressionKind.LEAD, lead_id))
        if siblings:
            keys.extend((SuppressionKind.LEAD, other) for other in await sibling_lead_ids(session, lead_id))
    if email:
        keys.append((SuppressionKind.EMAIL, normalize_value(SuppressionKind.EMAIL, email)))
        domain = email_domain(email)
        if domain:
            keys.append((SuppressionKind.DOMAIN, domain))
    if phone:
        keys.append((SuppressionKind.PHONE, normalize_value(SuppressionKind.PHONE, phone)))
    keys = [(k, v) for k, v in keys if v]
    if not keys:
        return None
    clause = or_(*(and_(Suppression.kind == k, Suppression.value == v) for k, v in keys))
    found = {SuppressionKind(kind) for kind in await session.scalars(select(Suppression.kind).where(clause))}
    return next((kind for kind in _SUPPRESSION_PRIORITY if kind in found), None)


async def active_sequence_conflict(session: AsyncSession, lead: BusinessLead, address: str, channel: Channel, *,
                                   live_only: bool) -> Literal["address", "domain", "business"] | None:
    """"address" when another lead (any campaign) already has a sequence to this exact address, "business" when
    another lead of the same business (:func:`wse.app.registry.sibling_lead_ids`) has one on any channel and
    address, "domain" when one exists only to another address at this lead's evidenced business domain
    (:func:`business_email_domain`), else None. In live mode only live messages count: dry-run history is not
    real contact.
    """
    contact = or_(OutreachMessage.status.in_(sorted(ACTIVE_STATUSES)),
                  and_(OutreachMessage.status == OutreachStatus.FAILED,
                       OutreachMessage.error.like(DELIVERY_UNKNOWN + "%")))
    others = await sibling_lead_ids(session, lead.id)
    if others:
        same_business = select(OutreachMessage.id).where(OutreachMessage.lead_id.in_(others), contact)
        if live_only:
            same_business = same_business.where(OutreachMessage.dry_run.is_(False))
        if await session.scalar(same_business.limit(1)) is not None:
            return "business"
    base = select(OutreachMessage.id).where(
        OutreachMessage.lead_id != lead.id, OutreachMessage.channel == channel, contact)
    if live_only:
        base = base.where(OutreachMessage.dry_run.is_(False))
    if channel != Channel.EMAIL:
        found = await session.scalar(base.where(OutreachMessage.to_address == address).limit(1))
        return "address" if found is not None else None
    addr = address.strip().lower()
    if await session.scalar(base.where(func.lower(OutreachMessage.to_address) == addr).limit(1)) is not None:
        return "address"
    domain = business_email_domain(lead, addr)
    if domain and await session.scalar(
            base.where(func.lower(OutreachMessage.to_address).like("%@" + domain)).limit(1)) is not None:
        return "domain"
    return None


async def sms_consent(session: AsyncSession, lead: BusinessLead, phone: str) -> bool:
    """SMS is allowed only after the contact opted in (recorded with :func:`record_sms_consent`) or texted us
    from this number (an inbound SMS reply). An email reply is not consent to texts."""
    key = phone_key(phone)
    if not key:
        return False
    consent = (lead.provenance or {}).get("sms_consent")
    if isinstance(consent, dict) and consent.get("phone") == key:
        return True
    rows = await session.scalars(select(ConversionEvent.payload).where(
        ConversionEvent.lead_id == lead.id, ConversionEvent.kind == ConversionKind.REPLY))
    for payload in rows:
        if isinstance(payload, dict) and payload.get("channel") == Channel.SMS.value and payload.get("phone") == key:
            return True
    return False


async def record_sms_consent(session: AsyncSession, lead: BusinessLead, *, source: str, phone: str | None = None,
                             now: datetime | None = None) -> None:
    """Record that the contact asked to be texted (operator action or a consent form). Caller commits."""
    key = phone_key(phone or lead.phone or "")
    if not key:
        raise ValueError("no valid US phone number to record consent for")
    await session.refresh(lead, ["provenance"])
    provenance: dict[str, Any] = dict(lead.provenance or {})
    provenance["sms_consent"] = {"phone": key, "source": source[:64], "at": (now or utcnow()).isoformat()}
    lead.provenance = provenance
    await session.flush()


def _run_key(row: VerificationEvidence) -> str | None:
    run_id = (row.detail or {}).get("run_id")
    return str(run_id) if run_id else None


def _run_order(row: VerificationEvidence) -> tuple[int, float]:
    attempt = (row.detail or {}).get("attempt")
    number = attempt if isinstance(attempt, int) and not isinstance(attempt, bool) else 0
    return number, row.created_at.timestamp() if row.created_at is not None else 0.0


def latest_run(evidence: Sequence[VerificationEvidence]) -> list[VerificationEvidence]:
    """Rows of the newest verify run (Phase 3 stamps ``run_id``/``attempt`` into every row's detail); rows without
    run fields form one legacy run, used only when no row carries a ``run_id``."""
    with_run = [row for row in evidence if _run_key(row)]
    if not with_run:
        return list(evidence)
    key = _run_key(max(with_run, key=_run_order))
    return [row for row in with_run if _run_key(row) == key]


def has_independent_absence_check(lead: BusinessLead, evidence: Sequence[VerificationEvidence]) -> bool:
    """A "no website" claim needs a NO_SITE verdict and, in the latest verify run only:

    * at least one completed independent search and no failed one (Phase 3 writes ``kind="search_query"``,
      ``source="serper"|"brave"``, ``outcome="ok"|"transient"|"error"`` per query), and
    * every site probe (``listed_website``, ``candidate_site``, ``search_site``) a definitive negative: unrelated,
      parked, social, directory or broken (a listed URL may also be empty/invalid). An ambiguous, unverifiable
      or transient probe, i.e. a live site the search could not rule out, means neutral wording.

    A ``first_party`` probe in any run vetoes the claim.
    """
    if lead.website_status != WebsiteStatus.NO_SITE:
        return False
    if any((row.outcome or "").lower() == "first_party" for row in evidence):
        return False
    completed = False
    for row in latest_run(evidence):
        kind = (row.kind or "").lower()
        source = (row.source or "").lower()
        outcome = (row.outcome or "").lower()
        detail = row.detail or {}
        if kind in PROBE_KINDS:
            allowed = DEFINITIVE_NEGATIVE_OUTCOMES | (NOTHING_LISTED_OUTCOMES if kind == "listed_website" else set())
            if outcome not in allowed:
                return False
        elif kind in SEARCH_KINDS and source in SEARCH_SOURCES:
            if outcome in COMPLETED_OUTCOMES or outcome in ABSENCE_OUTCOMES:
                completed = True
            else:
                return False  # a failed or partial search is not a search that found nothing
        elif detail.get("independent") is True:
            if detail.get("site_found") is False:
                completed = True
            else:
                return False
    return completed


__all__ = [
    "ABSENCE_OUTCOMES", "ACTIVE_STATUSES", "COMPLETED_OUTCOMES", "DEFINITIVE_NEGATIVE_OUTCOMES", "LINK_PROBLEM",
    "NOTHING_LISTED_OUTCOMES", "PENDING_STATUSES", "PROBE_KINDS", "RESERVED_DOMAINS", "RESERVED_TLDS",
    "SEARCH_KINDS", "SEARCH_SOURCES",
    "active_sequence_conflict", "business_email_domain", "has_independent_absence_check", "in_send_window",
    "is_operator_address", "is_public_https", "is_reserved_destination", "jurisdiction_problem", "latest_run",
    "link_problems",
    "live_send_problems", "mask_names", "message_problems", "normalize_value", "operator_problems",
    "public_url_problem", "record_sms_consent", "send_window_note", "sms_consent", "suppress", "suppress_contact",
    "suppression_hit",
]
