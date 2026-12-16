"""Preview views: the strongest sign a pitched business is interested, and the trigger for a call.

:func:`record_view` stores a ``PREVIEW_VIEW`` conversion event when someone opens a business's preview page on this
engine. It counts at most one view per business per hour (``external_id = "view:<lead>:<UTC hour>"``) and stores
neither the visitor's IP address nor their browser. It does not count:

* requests from bots, link scanners and link-preview fetchers (by user agent);
* the dashboard's own preview frame (``Sec-Fetch-Dest: iframe``);
* a business no live email has been sent to, or a view within :data:`SCANNER_WINDOW` of the latest send, when email
  security scanners open every link in a new message.

:func:`hot_leads` lists pitched businesses that viewed their preview in :data:`HOT_VIEWS` different hours and have
not replied: the owner's "call now" list. A view never stops a sequence and never counts as a reply.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import BusinessLead, ConversionEvent, ConversionKind, OutreachMessage, utcnow
from ..states import LeadState

SCANNER_WINDOW = timedelta(minutes=10)
#: Views in this many different hours make a business "hot".
HOT_VIEWS = 2
_NOT_A_PERSON = re.compile(
    r"bot|crawl|spider|slurp|scan|preview|proofpoint|mimecast|barracuda|safelinks|python|curl|wget|httpx|go-http|"
    r"java/|okhttp|headless|phantom|facebookexternalhit|slack|discord|whatsapp|telegram|skype|linkedin", re.I)


def counts_as_person(headers: Mapping[str, str]) -> bool:
    agent = headers.get("user-agent") or ""
    if not agent or _NOT_A_PERSON.search(agent):
        return False
    return headers.get("sec-fetch-dest", "").lower() != "iframe"


async def record_view(session: AsyncSession, lead: BusinessLead, headers: Mapping[str, str], *,
                      now: datetime | None = None) -> bool:
    """Record one view of ``lead``'s preview (see the module docstring); True when a new event was added. Does not
    commit."""
    now = now or utcnow()
    if not counts_as_person(headers):
        return False
    last_send = await session.scalar(select(func.max(OutreachMessage.sent_at)).where(
        OutreachMessage.lead_id == lead.id, OutreachMessage.dry_run.is_(False), OutreachMessage.sent_at.is_not(None)))
    if last_send is None:
        return False
    if last_send.tzinfo is None:
        last_send = last_send.replace(tzinfo=now.tzinfo)
    if now - last_send < SCANNER_WINDOW:
        return False
    hour = now.strftime("%Y%m%d%H")
    external_id = f"view:{lead.id}:{hour}"
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == external_id)):
        return False
    try:
        async with session.begin_nested():
            session.add(ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id,
                                        kind=ConversionKind.PREVIEW_VIEW, source="preview", external_id=external_id,
                                        payload={"hour": hour}))
    except IntegrityError:
        return False
    return True


async def hot_leads(session: AsyncSession, *, limit: int = 20) -> list[tuple[str, str, str, int, datetime]]:
    """(lead id, name, campaign id, view hours, latest view) of pitched businesses with at least :data:`HOT_VIEWS`
    viewed hours and a phone number, most viewed first."""
    views = func.count(ConversionEvent.id)
    rows = await session.execute(
        select(BusinessLead.id, BusinessLead.name, BusinessLead.campaign_id, views,
               func.max(ConversionEvent.created_at))
        .join(ConversionEvent, ConversionEvent.lead_id == BusinessLead.id)
        .where(ConversionEvent.kind == ConversionKind.PREVIEW_VIEW, BusinessLead.state == LeadState.PITCHED,
               BusinessLead.phone.is_not(None))
        .group_by(BusinessLead.id, BusinessLead.name, BusinessLead.campaign_id)
        .having(views >= HOT_VIEWS)
        .order_by(views.desc(), func.max(ConversionEvent.created_at).desc())
        .limit(limit))
    return [(str(i), str(n), str(c), int(v), at) for i, n, c, v, at in rows]


__all__ = ["HOT_VIEWS", "SCANNER_WINDOW", "counts_as_person", "hot_leads", "record_view"]
