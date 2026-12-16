"""Pitch templates. Placeholders: {business_name}, {city}, {preview_url}, {screenshot_url} (plus the sender
line and the CAN-SPAM footer, filled from settings).

Claim rule: the email says it could not find a website ONLY when the lead is NO_SITE and its latest verify run
holds a completed independent search with only definitive-negative site probes
(:func:`~wse.app.outreach.guards.has_independent_absence_check`). Otherwise the wording is neutral: "I built a
free preview website for <name>". A POOR_SITE lead (its own site, certainly theirs, audited as outdated) gets the
redesign wording instead: it names the site by its bare address (live emails carry only https links) and lists at
most three of the audit's observed problems, each a plain restatement of a reproducible check
(:data:`SITE_PROBLEMS`); with no citable problem it falls back to the neutral wording. Nothing else about the
business is asserted, and what the email says about
the preview is true of Phase 4 previews: they sit at a public (unlisted, noindex) URL, are labelled as a
preview, and mix listing details with draft text (template service lists, optional AI copy) the owner can
change. Sources are ASCII-only on purpose.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ...sitegen.content import display_name
from ...text import host_of
from .. import offers
from ..models import BusinessLead, Channel, PreviewSite, WebsiteStatus
from ..professions import resolve as resolve_profession
from ..settings import Settings

VARIANT_NO_SITE = "no_site_verified"
VARIANT_NEUTRAL = "neutral"
VARIANT_OUTDATED = "outdated_site"
VARIANT_FOLLOW_UP = "follow_up"
#: The third and last email touch: says it is the last one.
VARIANT_LAST = "last_touch"
#: Touches in an email sequence (the first pitch and two follow-ups).
LAST_TOUCH = 3
VARIANT_SMS = "sms_consented"
#: The after-sale welcome email to a paying customer (:mod:`wse.app.outreach.aftersale`): not a pitch, so pitch
#: runs never re-render it, payment never cancels it and its send never moves the lead.
VARIANT_WELCOME = "welcome"

_CONTROL = re.compile(r"[\x00-\x1f\x7f\u0085  ]+")
_SPACES = re.compile(r"\s+")

SUBJECTS: Mapping[str, str] = {
    VARIANT_NO_SITE: "A free website preview for {business_name}",
    VARIANT_NEUTRAL: "A free website preview for {business_name}",
    VARIANT_OUTDATED: "A free redesign preview for {business_name}",
    VARIANT_FOLLOW_UP: "Following up: website preview for {business_name}",
    VARIANT_LAST: "Last note: website preview for {business_name}",
}

#: Audit issue code -> what the redesign pitch says about it, most persuasive first (at most three are used).
SITE_PROBLEMS: Mapping[str, str] = {
    "no_viewport": "It isn't set up for phones, so it is hard to read and use on a mobile",
    "invalid_certificate": "Its security certificate is invalid, so browsers warn visitors before opening it",
    "unreachable_https": "It doesn't load over a secure (https) connection, so browsers mark it \"Not secure\"",
    "placeholder_content": "It still shows placeholder or \"coming soon\" text",
    "flash_content": "Parts of it use Flash, which current browsers can't show",
    "free_address": "It's on a free website-builder address rather than your own domain",
    "very_stale_copyright": "Its copyright notice is from {copyright_year}, which makes it look out of date",
    "no_click_to_call": "Visitors on a phone can't tap your number to call you",
    "deprecated_markup": "It's built with outdated web code",
    "thin_content": "The home page has very little information about your services",
    "stale_copyright": "Its copyright notice is from {copyright_year}, which makes it look out of date",
    "mixed_content": "Some of its content loads insecurely, which can trigger browser warnings",
}
MAX_SITE_PROBLEMS = 3

BODIES: Mapping[str, str] = {
    VARIANT_OUTDATED: (
        "Hi,\n\n"
        "I came across the website for {business_name} ({site_address}) and noticed {site_problems_intro} that "
        "can cost you customers:\n"
        "{site_problems}\n"
        "So I built a free preview of a modern, mobile-friendly version:\n"
        "{preview_url}\n"
        "{screenshot_line}\n"
        "The preview isn't your live site and is hidden from search engines. It uses your public listing "
        "details plus draft text you can change, and I'm happy to adjust anything.\n\n"
        "{offer_line}"
        "If you'd like it live, just reply to this email or press Claim on the preview. If not, no "
        "problem: reply "        "\"no thanks\" and I won't follow up.\n\n"
        "Thanks,\n{sender_name}\n"
    ),
    VARIANT_NO_SITE: (
        "Hi,\n\n"
        "I searched for a website for {business_name} in {city} and couldn't find one, so I built a free "
        "preview of what a simple, mobile-friendly site could look like:\n"
        "{preview_url}\n"
        "{screenshot_line}\n"
        "The preview isn't your live site and is hidden from search engines. It uses your public listing "
        "details plus draft text you can change, and I'm happy to adjust anything.\n\n"
        "{offer_line}"
        "If you'd like it live, just reply to this email or press Claim on the preview. If not, no "
        "problem: reply "        "\"no thanks\" and I won't follow up.\n\n"
        "Thanks,\n{sender_name}\n"
    ),
    VARIANT_NEUTRAL: (
        "Hi,\n\n"
        "I built a free preview website for {business_name} in {city}:\n"
        "{preview_url}\n"
        "{screenshot_line}\n"
        "The preview isn't your live site and is hidden from search engines. It uses your public listing "
        "details plus draft text you can change, and I'm happy to adjust anything.\n\n"
        "{offer_line}"
        "If you'd like it live, just reply to this email or press Claim on the preview. If not, no "
        "problem: reply "        "\"no thanks\" and I won't follow up.\n\n"
        "Thanks,\n{sender_name}\n"
    ),
    VARIANT_FOLLOW_UP: (
        "Hi,\n\n"
        "Just following up on the free website preview I built for {business_name}:\n"
        "{preview_url}\n\n"
        "Happy to adjust anything, or to leave it there if it's not a fit. Reply \"no thanks\" and I'll stop.\n\n"
        "Thanks,\n{sender_name}\n"
    ),
    VARIANT_LAST: (
        "Hi,\n\n"
        "This is my last email about the free website preview I built for {business_name}:\n"
        "{preview_url}\n\n"
        "{offer_line}"
        "If you'd like it, just reply and I'll set it up. If not, I won't write again, and the preview comes down "
        "on its own.\n\n"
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
    #: A POOR_SITE lead's site, as a bare address (``joesplumbing.com``), and the problems the pitch cites.
    site_address: str = ""
    site_problems: tuple[str, ...] = ()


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


def site_problems(audit: Mapping[str, Any]) -> tuple[str, ...]:
    """The citable problems of a site audit (``provenance["website_audit"]``), most persuasive first."""
    codes = {str(i.get("code")) for i in audit.get("issues") or [] if isinstance(i, Mapping)}
    year = audit.get("copyright_year")
    out: list[str] = []
    for code, text in SITE_PROBLEMS.items():
        if code not in codes or len(out) >= MAX_SITE_PROBLEMS:
            continue
        if "{copyright_year}" in text:
            if not isinstance(year, int) or isinstance(year, bool):
                continue
            if any("copyright" in line for line in out):
                continue  # very_stale_copyright and stale_copyright never both
            text = text.format(copyright_year=year)
        out.append(text)
    return tuple(out)


def site_address(url: str) -> str:
    """``https://www.joesplumbing.com/home`` -> ``joesplumbing.com``: named, never linked (it may be http)."""
    host = (host_of(url or "") or "").removeprefix("www.")
    return clean(host, 100) if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,63}", host) else ""


def pitch_context(lead: BusinessLead, preview: PreviewSite | None, settings: Settings, *,
                  no_site_verified: bool) -> PitchContext:
    profession = resolve_profession(lead.profession or lead.category or "")
    address = ""
    problems: tuple[str, ...] = ()
    audit = (lead.provenance or {}).get("website_audit")
    if lead.website_status == WebsiteStatus.POOR_SITE and isinstance(audit, Mapping):
        address, problems = site_address(str(audit.get("url") or "")), site_problems(audit)
    return PitchContext(
        business_name=clean(display_name(clean(lead.name))) or "your business",
        city=clean(lead.city).title() if lead.city else "your area",
        preview_url=preview_url_for(lead, preview, settings),
        screenshot_url=screenshot_url_for(preview, settings),
        profession=profession.label if profession else "",
        no_site_verified=no_site_verified,
        site_address=address if problems else "",
        site_problems=problems if address else (),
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


def offer_line(settings: Settings) -> str:
    """The price and what it covers, stated in the first email so it is never a surprise at checkout ("" for an
    unknown offer, which the settings check makes impossible)."""
    try:
        label, price = offers.terms(settings.offer)
        covered = offers.includes(settings.offer)
    except KeyError:
        return ""
    return f"The price, if you want it: {price} ({label[:1].lower() + label[1:]})." + (
        f" That covers {covered}." if covered else "") + "\n\n"


def _fields(ctx: PitchContext, settings: Settings) -> dict[str, str]:
    return {
        "business_name": ctx.business_name, "city": ctx.city, "preview_url": ctx.preview_url,
        "screenshot_url": ctx.screenshot_url,
        "screenshot_line": f"Here is a screenshot of it: {ctx.screenshot_url}\n" if ctx.screenshot_url else "",
        "site_address": ctx.site_address,
        "site_problems": "".join(f"- {clean(p, 160)}\n" for p in ctx.site_problems),
        "site_problems_intro": "something" if len(ctx.site_problems) == 1 else "a few things",
        "offer_line": offer_line(settings),
        **_operator(settings),
    }


def render_email(ctx: PitchContext, settings: Settings, *, touch: int, unsubscribe_url: str) -> RenderedMessage:
    if touch >= LAST_TOUCH:
        variant = VARIANT_LAST
    elif touch > 1:
        variant = VARIANT_FOLLOW_UP
    elif ctx.site_address and ctx.site_problems:
        variant = VARIANT_OUTDATED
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
    "BODIES", "EMAIL_FOOTER", "MAX_SITE_PROBLEMS", "SITE_PROBLEMS", "PitchContext", "RenderedMessage", "SMS_BODY",
    "SUBJECTS", "VARIANT_FOLLOW_UP", "VARIANT_NEUTRAL", "VARIANT_NO_SITE", "VARIANT_OUTDATED", "VARIANT_SMS",
    "VARIANT_WELCOME", "clean", "operator_fields", "pitch_context", "preview_url_for", "render", "render_email",
    "render_sms", "screenshot_url_for", "site_address", "site_problems",
]
