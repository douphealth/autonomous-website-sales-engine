"""Which leads a suppression covers, for preview building and publishing.

Outreach suppresses an opted-out contact on several keys at once (the lead id, the email, the
email's domain, the phone; see ``wse.app.outreach.guards.suppress_contact``), and an operator can add
any of them by hand. The same business found again in another campaign gets a new lead id, so the
lead-id key alone is not enough: a preview must not be built or published when *any* key matches.

Keys use the legacy engine's normalization (:func:`wse.sales.compliance.normalize`: lower-cased email,
10-digit NANP phone, bare lower-case domain), the same rule outreach writes suppressions with. On top
of what outreach checks, the domain keys also cover the email's registrable domain and the host (and
registrable domain) of the lead's listed website, unless that host is a social or directory site.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.sales.compliance import normalize
from wse.text import email_domain, host_of, is_directory, is_social, registrable

from ..business_identity import peers
from ..models import BusinessLead, Suppression, SuppressionKind

Key = tuple[SuppressionKind, str]
#: Values per IN (...) query (well under SQLite's bound-parameter limit).
_CHUNK = 500


def lead_keys(*, lead_id: str | None, email: str | None = None, phone: str | None = None,
              website: str | None = None) -> frozenset[Key]:
    """Every suppression key that would cover a lead with these contact details."""
    keys: set[Key] = set()
    if lead_id:
        keys.add((SuppressionKind.LEAD, lead_id))
    if email:
        keys.add((SuppressionKind.EMAIL, normalize("email", email)))
        domain = email_domain(email)
        if domain:
            keys |= {(SuppressionKind.DOMAIN, domain), (SuppressionKind.DOMAIN, registrable(domain))}
    if phone:
        keys.add((SuppressionKind.PHONE, normalize("phone", phone)))
    if website:
        host = host_of(website)
        if host and not is_social(host) and not is_directory(host):
            keys |= {(SuppressionKind.DOMAIN, host), (SuppressionKind.DOMAIN, registrable(host))}
    return frozenset((kind, value) for kind, value in keys if value)


def keys_for_lead(lead: Any) -> frozenset[Key]:
    """:func:`lead_keys` for a BusinessLead (or any object with ``id``, ``email``, ``phone``, ``listed_website``)."""
    return lead_keys(lead_id=getattr(lead, "id", None), email=getattr(lead, "email", None),
                     phone=getattr(lead, "phone", None), website=getattr(lead, "listed_website", None))


async def matching_keys(session: AsyncSession, keys: Iterable[Key]) -> set[Key]:
    """The subset of ``keys`` that has a suppression row."""
    wanted = set(keys)
    values = sorted({value for _kind, value in wanted})
    found: set[Key] = set()
    for start in range(0, len(values), _CHUNK):
        chunk = values[start:start + _CHUNK]
        rows = await session.execute(select(Suppression.kind, Suppression.value).where(Suppression.value.in_(chunk)))
        found |= {(SuppressionKind(kind), str(value)) for kind, value in rows}
    return found & wanted


async def suppression_kind(session: AsyncSession, lead: Any) -> SuppressionKind | None:
    """The kind of the first suppression covering ``lead`` (lead, email, domain, phone order), else None."""
    keys = set(keys_for_lead(lead))
    if isinstance(lead, BusinessLead):
        keys.update((SuppressionKind.LEAD, other.id) for other in await peers(session, lead))
    hits = await matching_keys(session, keys)
    for kind in (SuppressionKind.LEAD, SuppressionKind.EMAIL, SuppressionKind.DOMAIN, SuppressionKind.PHONE):
        if any(k == kind for k, _value in hits):
            return kind
    return None


__all__ = ["Key", "keys_for_lead", "lead_keys", "matching_keys", "suppression_kind"]
