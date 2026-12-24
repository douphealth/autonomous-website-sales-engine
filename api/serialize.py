"""ORM rows -> API JSON shapes (see :mod:`api.schemas`), with batched lookups instead of per-row queries."""
from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.models import BusinessLead, OutreachMessage, PreviewSite, VerificationEvidence, WebsiteStatus
from wse.app.outreach.guards import PROBE_KINDS, has_independent_absence_check
from wse.app.previews import preview_url
from wse.app.settings import Settings
from wse.app.states import LeadState

SCREENSHOT_NAMES = {"desktop": "screenshot-desktop.png", "mobile": "screenshot-mobile.png"}
#: Evidence that can never be a completed search (every lead has it): not worth loading for a list.
_NO_SEARCH = sorted(PROBE_KINDS | {"candidate_dns", "decision"})
#: Values per IN (...) query.
_CHUNK = 500


def public_preview_url(slug: str, published_url: str | None, settings: Settings) -> str:
    """Where the preview is served: its published (uploaded) URL, else ``PREVIEW_BASE_URL/<slug>/``."""
    return published_url or preview_url(slug, settings)


async def latest_previews(session: AsyncSession, lead_ids: Sequence[str]) -> dict[str, PreviewSite]:
    """The newest QA-passed preview per lead, in one query."""
    ids = sorted(set(lead_ids))
    if not ids:
        return {}
    latest = (select(PreviewSite.lead_id, func.max(PreviewSite.version).label("version"))
              .where(PreviewSite.qa_passed.is_(True), PreviewSite.lead_id.in_(ids))
              .group_by(PreviewSite.lead_id).subquery())
    rows = await session.scalars(select(PreviewSite).join(
        latest, and_(PreviewSite.lead_id == latest.c.lead_id, PreviewSite.version == latest.c.version)))
    return {row.lead_id: row for row in rows}


def preview_served(lead: BusinessLead) -> bool:
    """Whether ``/preview/{slug}`` may serve this lead's page at all: never for a DISQUALIFIED lead (opted out,
    suppressed, has a website...), the same rule the preview route applies."""
    return LeadState(lead.state) != LeadState.DISQUALIFIED


async def preview_urls(session: AsyncSession, leads: Sequence[BusinessLead], settings: Settings) -> dict[str, str]:
    """Preview URL per lead: only for a lead with a QA-passed preview that is still served (never a dead link)."""
    served = [lead.id for lead in leads if preview_served(lead)]
    previews = await latest_previews(session, served)
    return {lead_id: public_preview_url(p.slug, p.published_url, settings) for lead_id, p in previews.items()}


def absence_check(lead: BusinessLead, evidence: Sequence[VerificationEvidence]) -> str:
    """Regression: a lead qualified on the free checks alone looked as verified as one a web search confirmed. Only a
    NO_SITE verdict claims absence; a broken, parked or social-only listing is an observed fact."""
    if lead.website_status != WebsiteStatus.NO_SITE:
        return "not_applicable"
    return "web_search" if has_independent_absence_check(lead, evidence) else "free_checks_only"


async def absence_checks(session: AsyncSession, leads: Sequence[BusinessLead]) -> dict[str, str]:
    """:func:`absence_check` for a whole list: two queries per 500 businesses without a website, not one per lead."""
    out = {lead.id: absence_check(lead, ()) for lead in leads}
    claimed = {lead.id: lead for lead in leads if lead.website_status == WebsiteStatus.NO_SITE}
    ids = sorted(claimed)
    for start in range(0, len(ids), _CHUNK):
        searched = list(await session.scalars(select(VerificationEvidence.lead_id).distinct().where(
            VerificationEvidence.lead_id.in_(ids[start:start + _CHUNK]), VerificationEvidence.kind.not_in(_NO_SEARCH))))
        rows: dict[str, list[VerificationEvidence]] = {lead_id: [] for lead_id in searched}
        if rows:
            for row in await session.scalars(select(VerificationEvidence).where(
                    VerificationEvidence.lead_id.in_(searched))):
                rows[row.lead_id].append(row)
        out |= {lead_id: absence_check(claimed[lead_id], evidence) for lead_id, evidence in rows.items()}
    return out


def lead_out(lead: BusinessLead, url: str | None, absence: str | None = None) -> dict[str, Any]:
    """``absence``: its :func:`absence_check` (without one, a no-website lead counts as "free_checks_only")."""
    return {
        "id": lead.id, "slug": lead.slug, "name": lead.name, "city": lead.city, "region": lead.region,
        "postcode": lead.postcode, "phone": lead.phone, "email": lead.email, "listed_website": lead.listed_website,
        "state": str(lead.state), "reason_code": lead.reason_code, "website_status": str(lead.website_status),
        "confidence_score": lead.confidence_score, "commercial_score": lead.commercial_score, "preview_url": url,
        "updated_at": lead.updated_at, "absence_check": absence or absence_check(lead, ()),
    }


def lead_sources(lead: BusinessLead) -> list[str]:
    sources = (lead.provenance or {}).get("sources")
    names = set(sources) if isinstance(sources, Mapping) else set()
    if lead.source:
        names.add(lead.source)
    return sorted(str(n) for n in names)


def website_audit_out(lead: BusinessLead) -> dict[str, Any] | None:
    """An outdated site's audit (``provenance["website_audit"]``): its address, score and the problems found."""
    audit = (lead.provenance or {}).get("website_audit")
    if not isinstance(audit, Mapping):
        return None
    issues = [{"code": str(i.get("code") or ""), "severity": str(i.get("severity") or ""),
               "description": str(i.get("description") or ""), "evidence": str(i.get("evidence") or "")}
              for i in audit.get("issues") or [] if isinstance(i, Mapping)]
    score = audit.get("score")
    return {"url": str(audit.get("url") or ""), "score": score if isinstance(score, int) else None,
            "issues": issues, "checked_at": audit.get("checked_at")}


def lead_detail_out(lead: BusinessLead, url: str | None, absence: str | None = None) -> dict[str, Any]:
    return {**lead_out(lead, url, absence), "street": lead.street, "country": lead.country, "lat": lead.lat,
            "lon": lead.lon, "socials": list(lead.socials or []), "operating_status": lead.operating_status,
            "sources": lead_sources(lead), "website_audit": website_audit_out(lead)}


def message_out(message: OutreachMessage, lead_name: str | None) -> dict[str, Any]:
    return {
        "id": message.id, "lead_id": message.lead_id, "lead_name": lead_name, "channel": str(message.channel),
        "to_address": message.to_address, "subject": message.subject, "body": message.body,
        "variant": message.variant, "touch": message.touch, "status": str(message.status),
        "dry_run": bool(message.dry_run), "provider": message.provider, "error": message.error,
        "scheduled_at": message.scheduled_at, "sent_at": message.sent_at, "created_at": message.created_at,
    }


def screenshot_file(stored: str | None, data_dir: Path) -> Path | None:
    """A stored screenshot path that is a file inside ``data_dir`` (anything else is never served)."""
    if not stored or stored.startswith(("http://", "https://")):
        return None
    root = data_dir.resolve()
    path = Path(stored)
    candidate = (path if path.is_absolute() else root / path).resolve()
    if not candidate.is_relative_to(root) or candidate.suffix.lower() != ".png" or not candidate.is_file():
        return None
    return candidate


def screenshot_url(preview: PreviewSite, kind: str, settings: Settings, data_dir: Path) -> str | None:
    stored = preview.screenshot_desktop if kind == "desktop" else preview.screenshot_mobile
    if stored and stored.startswith(("http://", "https://")):
        return stored
    if screenshot_file(stored, data_dir) is None:
        return None
    return f"{settings.public_base_url}/preview/{quote(preview.slug, safe='')}/{SCREENSHOT_NAMES[kind]}"


def qa_summary(report: Mapping[str, Any] | None) -> dict[str, Any]:
    report = report or {}
    errors = report.get("errors")
    warnings = report.get("warnings")
    copy = report.get("copy") if isinstance(report.get("copy"), Mapping) else {}
    return {
        "passed": bool(report.get("passed")),
        "error_count": int(report.get("error_count") or (len(errors) if isinstance(errors, list) else 0)),
        "errors": [str(e) for e in errors[:10]] if isinstance(errors, list) else [],
        "warnings": len(warnings) if isinstance(warnings, list) else int(warnings or 0),
        "copy_source": (copy or {}).get("source"),
        "copy_rejected": len((copy or {}).get("rejected") or []),
        "state_change": report.get("state_change"),
        "reason_code": report.get("reason_code"),
    }


#: Formula-initiating first characters (OWASP: = + - @, tab, CR, LF). Their full-width and small-form variants
#: (for example U+FF1D, U+FF0B, U+FF0D, U+FF20) normalize (NFKC) to the same characters and are caught too.
CSV_DANGEROUS = ("=", "+", "-", "@", "\t", "\r", "\n")


def csv_safe(value: Any) -> str:
    """A CSV cell that spreadsheets will not evaluate: text whose first character is = + - @ tab CR or LF, or a
    full-width/small-form variant of = + - @, gets a leading quote (OWASP CSV injection guidance,
    https://owasp.org/www-community/attacks/CSV_Injection, which lists exactly these)."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = ";".join(str(v) for v in value)
    text = str(value)
    if not text:
        return text
    first = text[0]
    dangerous = first in CSV_DANGEROUS or unicodedata.normalize("NFKC", first)[:1] in CSV_DANGEROUS
    return "'" + text if dangerous else text


__all__ = ["CSV_DANGEROUS", "SCREENSHOT_NAMES", "absence_check", "absence_checks", "csv_safe", "latest_previews",
           "lead_detail_out", "lead_out", "lead_sources", "message_out", "preview_served", "preview_urls",
           "public_preview_url", "qa_summary", "screenshot_file", "screenshot_url"]
