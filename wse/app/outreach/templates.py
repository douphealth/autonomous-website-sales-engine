"""Pitch templates. Placeholders: {business_name}, {city}, {preview_url}, {screenshot_url} (plus the sender
line and the CAN-SPAM footer, filled from settings).

Claim rule: the email says it could not find a website ONLY when the lead is NO_SITE and its latest verify run
holds a completed independent search with only definitive-negative site probes
(:func:`~wse.app.outreach.guards.has_independent_absence_check`). Otherwise the wording is neutral: "I built a
free preview website for <name>". Nothing else about the business is asserted, and what the email says about
the preview is true of Phase 4 previews: they sit at a public (unlisted, noindex) URL, are labelled as a
preview, and mix listing details with draft text (template service lists, optional AI copy) the owner can
change. Sources are ASCII-only on purpose.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from ...sitegen.content import display_name
from ..models import BusinessLead, Channel, PreviewSite
from ..professions import resolve as resolve_profession
from ..settings import Settings

VARIANT_NO_SITE = "no_site_verified"
VARIANT_NEUTRAL = "neutral"
VARIANT_FOLLOW_UP = "follow_up"
VARIANT_SMS = "sms_consented"
#: The after-sale welcome email to a paying customer (:mod:`wse.app.outreach.aftersale`): not a pitch, so pitch
#: runs never re-render it, payment never cancels it and its send never moves the lead.
VARIANT_WELCOME = "welcome"

_CONTROL = re.compile(r"[\x00-\x1f\x7f\u0085  ]+")
_SPACES = re.compile(r"\s+")

SUBJECTS: Mapping[str, str] = {
    VARIANT_NO_SITE: "A free website preview for {business_name}",
    VARIANT_NEUTRAL: "A free website preview for {business_name}",
    VARIANT_FOLLOW_UP: "Following up: website preview for {business_name}",
}

BODIES: Mapping[str, str] = {
    VARIANT_NO_SITE: (
        "Hi,\n\n"
        "I searched for a website for {business_name} in {city} and couldn't find one, so I built a free "
        "preview of what a simple, mobile-friendly site could look like:\n"
        "{preview_url}\n"
        "{screenshot_line}\n"
        "The preview isn't your live site and is hidden from search engines. It uses your public listing "
        "details plus draft text you can change, and I'm happy to adjust anything.\n\n"
        "If you'd like it live on your own domain, just reply to this email. If not, no problem: reply "
        "\"no thanks\" and I won't follow up.\n\n"
        "Thanks,\n{sender_name}\n"
    ),
    VARIANT_NEUTRAL: (
        "Hi,\n\n"
        "I built a free preview website for {business_name} in {city}:\n"
        "{preview_url}\n"
        "{screenshot_line}\n"
        "The preview isn't your live site and is hidden from search engines. It uses your public listing "
        "details plus draft text you can change, and I'm happy to adjust anything.\n\n"
        "If you'd like it live on your own domain, just reply to this email. If not, no problem: reply "
        "\"no thanks\" and I won't follow up.\n\n"
        "Thanks,\n{sender_name}\n"
    ),
    VARIANT_FOLLOW_UP: (
        "Hi,\n\n"
        "Just following up on the free website preview I built for {business_name}:\n"
        "{preview_url}\n\n"
        "Happy to adjust anything, or to leave it there if it's not a fit. Reply \"no thanks\" and I'll stop.\n\n"
        "Thanks,\n{sender_name}\n"
    ),
}

SMS_BODY = ("Hi, it's {sender_name} with {operator_name}. Here's the free website preview for {business_name} "
            "you asked about: {preview_url} Reply STOP to opt out.")

EMAIL_FOOTER = (
    "\n--\n"
    "This is a commercial message from {operator_name}, {postal_address}.\n"
    "To unsubscribe, visit {unsubscribe_url} or reply \"unsubscribe\". We honor requests immediately.\n"
)


@dataclass(frozen=True, slots=True)
class PitchContext:
    business_name: str
    city: str
    preview_url: str
    screenshot_url: str
    profession: str
    no_site_verified: bool


@dataclass(frozen=True, slots=True)
class RenderedMessage:
    subject: str | None
    body: str
    variant: str


def clean(value: str | None, limit: int = 120) -> str:
    """Single-line, control-free text (header-injection safe)."""
    return _SPACES.sub(" ", _CONTROL.sub(" ", value or "")).strip()[:limit]


def preview_url_for(lead: BusinessLead, preview: PreviewSite | None, settings: Settings) -> str:
    if preview is not None and preview.published_url:
        return preview.published_url
    slug = preview.slug if preview is not None else lead.slug
    return settings.preview_base_url.rstrip("/") + "/" + slug


def screenshot_url_for(preview: PreviewSite | None, settings: Settings) -> str:
    shot = (preview.screenshot_desktop or "") if preview is not None else ""
    if not shot:
        return ""
    if shot.startswith(("https://", "http://")):
        return shot
    return settings.public_base_url + "/" + shot.lstrip("/")


def pitch_context(lead: BusinessLead, preview: PreviewSite | None, settings: Settings, *,
                  no_site_verified: bool) -> PitchContext:
    profession = resolve_profession(lead.profession or lead.category or "")
    return PitchContext(
        business_name=clean(display_name(clean(lead.name))) or "your business",
        city=clean(lead.city).title() if lead.city else "your area",
        preview_url=preview_url_for(lead, preview, settings),
        screenshot_url=screenshot_url_for(preview, settings),
        profession=profession.label if profession else "",
        no_site_verified=no_site_verified,
    )


def operator_fields(settings: Settings) -> dict[str, str]:
    """``operator_name``, ``postal_address`` and ``sender_name`` for templates (placeholders when unset, which a
    live send refuses)."""
    return _operator(settings)


def _operator(settings: Settings) -> dict[str, str]:
    name = clean(settings.operator_business_name, 200) or "[OPERATOR BUSINESS NAME]"
    return {
        "operator_name": name,
        "postal_address": clean(settings.operator_postal_address, 300) or "[OPERATOR POSTAL ADDRESS]",
        "sender_name": clean(settings.operator_sender_name, 120) or name,
    }


def _fields(ctx: PitchContext, settings: Settings) -> dict[str, str]:
    return {
        "business_name": ctx.business_name, "city": ctx.city, "preview_url": ctx.preview_url,
        "screenshot_url": ctx.screenshot_url,
        "screenshot_line": f"Here is a screenshot of it: {ctx.screenshot_url}\n" if ctx.screenshot_url else "",
        **_operator(settings),
    }


def render_email(ctx: PitchContext, settings: Settings, *, touch: int, unsubscribe_url: str) -> RenderedMessage:
    if touch > 1:
        variant = VARIANT_FOLLOW_UP
    else:
        variant = VARIANT_NO_SITE if ctx.no_site_verified else VARIANT_NEUTRAL
    fields = _fields(ctx, settings)
    subject = SUBJECTS[variant].format_map(fields)[:78]
    body = BODIES[variant].format_map(fields) + EMAIL_FOOTER.format_map({**fields, "unsubscribe_url": unsubscribe_url})
    return RenderedMessage(subject=subject, body=body, variant=variant)


def render_sms(ctx: PitchContext, settings: Settings) -> RenderedMessage:
    """Only for contacts who opted in or texted first (TCPA)."""
    return RenderedMessage(subject=None, body=SMS_BODY.format_map(_fields(ctx, settings)), variant=VARIANT_SMS)


def render(ctx: PitchContext, settings: Settings, channel: Channel, *, touch: int,
           unsubscribe_url: str) -> RenderedMessage:
    if channel == Channel.SMS:
        return render_sms(ctx, settings)
    return render_email(ctx, settings, touch=touch, unsubscribe_url=unsubscribe_url)


__all__ = [
    "BODIES", "EMAIL_FOOTER", "PitchContext", "RenderedMessage", "SMS_BODY", "SUBJECTS", "VARIANT_FOLLOW_UP",
    "VARIANT_NEUTRAL", "VARIANT_NO_SITE", "VARIANT_SMS", "VARIANT_WELCOME", "clean", "operator_fields",
    "pitch_context", "preview_url_for", "render", "render_email", "render_sms", "screenshot_url_for",
]
