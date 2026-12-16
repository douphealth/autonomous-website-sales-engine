"""Render a preview site from listing facts and copy (pure: no database, no network).

``render_preview`` returns ``{"index.html": html}``: one mobile-first page with every section
anchored, so the API can serve it at ``/preview/{slug}`` and the Cloudflare export at
``preview.<domain>/{slug}/``. Pages are self-contained: the compiled Tailwind CSS
(``static/preview.css``, built by ``tailwind/``) and SVG icons are inlined, fonts are system fonts,
and nothing is loaded from another origin. Every page is noindex and carries the claim bar.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup

from .. import offers
from ..settings import Settings
from .content import FaqItem, Palette, SiteCopy, deterministic_copy, family_text, palette_for
from .facts import PreviewFacts, facts_from_lead

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
CSS_PATH = PACKAGE_DIR / "static" / "preview.css"
INDEX = "index.html"

_ICONS = {
    "phone": (
        '<path d="M6.6 10.8a15.1 15.1 0 0 0 6.6 6.6l2.2-2.2a1 1 0 0 1 1-.25 11.4 11.4 0 0 0 3.6.57 1 1 0 '
        '0 1 1 1V20a1 1 0 0 1-1 1A17 17 0 0 1 3 4a1 1 0 0 1 1-1h3.5a1 1 0 0 1 1 1c0 1.25.2 2.45.57 '
        '3.57a1 1 0 0 1-.25 1z"/>'
    ),
    "check": '<path d="M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z"/>',
    "pin": (
        '<path d="M12 2a7 7 0 0 0-7 7c0 5.25 7 13 7 13s7-7.75 7-13a7 7 0 0 0-7-7zm0 9.5A2.5 2.5 0 1 1 12 '
        '6.5a2.5 2.5 0 0 1 0 5z"/>'
    ),
    "mail": (
        '<path d="M20 4H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2zm0 4-8 '
        '5-8-5V6l8 5 8-5z"/>'
    ),
    "tool": (
        '<path d="M22.7 19 13.6 9.9a6 6 0 0 0-7.9-7.9l3.9 3.9-2.8 2.8-3.9-3.9a6 6 0 0 0 7.9 7.9l9.1 '
        '9.1a1 1 0 0 0 1.4 0l1.4-1.4a1 1 0 0 0 0-1.4z"/>'
    ),
    "clock": (
        '<path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm0 18a8 8 0 1 1 0-16 8 8 0 0 1 0 '
        '16zm.5-13H11v6l5.2 3.2.8-1.3-4.5-2.7z"/>'
    ),
    "info": (
        '<path d="M11 7h2v2h-2zm0 4h2v6h-2zm1-9a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm0 18a8 8 0 1 1 0-16 8 '
        '8 0 0 1 0 16z"/>'
    ),
    "arrow": '<path d="m12 4-1.4 1.4 5.6 5.6H4v2h12.2l-5.6 5.6L12 20l8-8z"/>',
    "utensils": (
        '<path d="M8 2v7a2 2 0 0 1-1 1.7V22H5V10.7A2 2 0 0 1 4 9V2h1v6h1V2h1v6h1V2zm9 0c-2 0-3 2.5-3 '
        '6v5h2v9h2V2z"/>'
    ),
    "tooth": (
        '<path d="M7 2C4.2 2 3 4.3 3 7c0 2.4 1 4 1.6 6.3.6 2.5.9 8.7 3.2 8.7 2 0 1.6-5.5 4.2-5.5s2.2 5.5 '
        '4.2 5.5c2.3 0 2.6-6.2 3.2-8.7C20 11 21 9.4 21 7c0-2.7-1.2-5-4-5-2 0-3 1-5 1S9 2 7 2z"/>'
    ),
    "car": (
        '<path d="M18.9 6a1.5 1.5 0 0 0-1.4-1h-11a1.5 1.5 0 0 0-1.4 1L3 12v8a1 1 0 0 0 1 1h1a1 1 0 0 0 '
        '1-1v-1h12v1a1 1 0 0 0 1 1h1a1 1 0 0 0 1-1v-8zM6.5 16a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3zm11 '
        '0a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3zM5 11l1.5-4.5h11L19 11z"/>'
    ),
}
#: Characters Stripe accepts in client_reference_id (https://docs.stripe.com/payment-links/url-parameters).
_STRIPE_REF = re.compile(r"[^A-Za-z0-9_-]")


@lru_cache(maxsize=1)
def environment() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    env.globals["icons"] = {k: Markup(v) for k, v in _ICONS.items()}  # noqa: S704 - constant SVG markup
    return env


@lru_cache(maxsize=1)
def compiled_css() -> str:
    """The committed Tailwind build (raises FileNotFoundError when it has not been built)."""
    return CSS_PATH.read_text(encoding="utf-8").strip()


def preview_url(slug: str, settings: Settings) -> str:
    """Public URL of a preview: PREVIEW_BASE_URL + slug + "/"."""
    base = settings.preview_base_url if settings.preview_base_url.endswith("/") else settings.preview_base_url + "/"
    return base + quote(slug, safe="") + "/"


def claim_url_for(slug: str, settings: Settings, claim_url: str | None = None) -> str:
    """Where "Claim this website" points.

    The caller's URL wins (Phase 6 passes its ``/claim/{slug}`` route). Otherwise the Stripe Payment
    Link with ``client_reference_id=<slug>`` (replacing any existing value; characters Stripe does
    not accept become "_", max 200), else the booking URL, else ``PUBLIC_BASE_URL/claim/<slug>``.
    """
    if claim_url:
        return _http_url(claim_url, "claim_url")
    if settings.stripe_payment_link:
        link = _http_url(settings.stripe_payment_link, "STRIPE_PAYMENT_LINK")
        parts = urlsplit(link)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "client_reference_id"]
        query.append(("client_reference_id", _STRIPE_REF.sub("_", slug)[:200]))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    if settings.cal_booking_url:
        return _http_url(settings.cal_booking_url, "CAL_BOOKING_URL")
    return settings.public_base_url.rstrip("/") + "/claim/" + quote(slug, safe="")


def _http_url(url: str, what: str) -> str:
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or re.search(r"[\s\x00-\x1f\x7f\"'<>\\]", url):
        raise ValueError(f"{what} must be an absolute http(s) URL")
    return url


def jsonld(facts: PreviewFacts, url: str | None) -> dict[str, Any]:
    """schema.org data for the business with only the fields the listing supports."""
    data: dict[str, Any] = {"@context": "https://schema.org", "@type": facts.profession.schema_type,
                            "name": facts.name}
    if url:
        data["url"] = url
    if facts.phone_e164:
        data["telephone"] = facts.phone_e164
    if facts.email:
        data["email"] = facts.email
    address = {"@type": "PostalAddress"}
    for key, value in (("streetAddress", facts.street), ("addressLocality", facts.city),
                       ("addressRegion", facts.region), ("postalCode", facts.postcode),
                       ("addressCountry", facts.country)):
        if value:
            address[key] = value
    if len(address) > 1:
        data["address"] = address
    if facts.lat is not None and facts.lon is not None:
        data["geo"] = {"@type": "GeoCoordinates", "latitude": round(facts.lat, 5), "longitude": round(facts.lon, 5)}
    if facts.schema_hours:
        data["openingHours"] = list(facts.schema_hours)
    return data


def _script_json(data: dict[str, Any]) -> Markup:
    """JSON safe inside <script>: no "</", "<!--" or U+2028/2029 can end or break the element."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    text = text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    text = text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return Markup(text)  # noqa: S704 - serialized JSON with markup characters escaped


def _favicon(color: str) -> str:
    svg = (f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
           f"<rect width='32' height='32' rx='7' fill='{color}'/></svg>")
    return "data:image/svg+xml," + quote(svg, safe="")


#: Every preview's tab and share title starts with this, so the page is never presented as the business's own site.
TITLE_PREFIX = "Unofficial preview: "


def _title(facts: PreviewFacts) -> str:
    where = f" in {facts.place}" if facts.place else ""
    title = f"{TITLE_PREFIX}{facts.name} | {facts.label}{where}"
    if len(title) > 70:
        title = f"{TITLE_PREFIX}{facts.name} | {facts.label}"
    if len(title) > 70:
        title = f"{TITLE_PREFIX}{facts.name}"
    return title[:70].rstrip()


def final_title(facts: PreviewFacts) -> str:
    """The customer's own site: the business's name, with no preview prefix."""
    where = f" in {facts.place}" if facts.place else ""
    title = f"{facts.name} | {facts.label}{where}"
    if len(title) > 70:
        title = f"{facts.name} | {facts.label}"
    return title[:70].rstrip()


def _description(facts: PreviewFacts, copy: SiteCopy) -> str:
    text = copy.subheadline
    if facts.phone_display and facts.phone_display not in text:
        text = f"{text} Call {facts.phone_display}."
    if len(text) < 50:
        text = f"{facts.name}: {facts.label.lower()}{' in ' + facts.place if facts.place else ''}. {text}"
    return text[:160].rstrip()


def _nav(facts: PreviewFacts, copy: SiteCopy) -> list[tuple[str, str]]:
    family = facts.family.value
    items: list[tuple[str, str]] = []
    if family == "restaurant":
        if facts.hours:
            items.append(("#hours", "Hours"))
        if facts.address_line or facts.map_url:
            items.append(("#location", "Find us"))
        items.append(("#menu", "Menu"))
    else:
        if copy.services:
            items.append(("#services", "Care" if family == "dental" else "Services"))
        if facts.hours:
            items.append(("#hours", "Hours"))
        items.append(("#about", "About"))
    items.append(("#contact", "Contact"))
    return items


#: Who the preview says made it when no operator name is configured.
ANONYMOUS_MAKER = "a web designer"


def offer_summary(settings: Settings) -> str:
    """The price on the claim bar ("Managed site, no setup fee: $99.00 a month"): our offer, never a claim about the
    business ("" for an unknown offer)."""
    try:
        return offers.summary(settings.offer)
    except KeyError:
        return ""


def maker_name(settings: Settings) -> str:
    """The operator named on every preview, so it is never mistaken for the business's own site."""
    return (settings.operator_business_name or settings.operator_sender_name or ANONYMOUS_MAKER).strip()


def render_preview(lead_or_facts: Any, settings: Settings, *, copy: SiteCopy | None = None,
                   claim_url: str | None = None, final_marker: str | None = None) -> dict[str, str]:
    """Render the preview files for a BusinessLead (or :class:`PreviewFacts`).

    ``copy`` defaults to the deterministic copy; ``claim_url`` follows :func:`claim_url_for`.
    With ``final_marker`` it renders a paying customer's own site instead (wse.app.outreach.fulfilment): no
    preview notice, no claim or removal link, indexable, and the marker in ``<meta name="wse-build">`` so the
    live site can be checked. Returns ``{"index.html": html}``.
    """
    facts = lead_or_facts if isinstance(lead_or_facts, PreviewFacts) else facts_from_lead(lead_or_facts)
    if not facts.slug:
        raise ValueError("a preview needs the lead's slug")
    copy = copy or deterministic_copy(facts)
    text = family_text(facts.family)
    palette: Palette = palette_for(facts.profession)
    url: str | None = preview_url(facts.slug, settings)
    fmt = {"name": facts.name, "city": facts.city or "your area", "plural": facts.profession.plural}
    secondary_href = text.secondary_href
    if secondary_href == "#services" and not copy.services:
        secondary_href, secondary = "#contact", "Contact details"
    else:
        secondary = text.secondary
    if secondary_href == "#location" and facts.hours:
        secondary_href, secondary = "#hours", "See opening hours"
    elif secondary_href == "#location" and not (facts.address_line or facts.map_url):
        secondary_href, secondary = "#contact", "Contact details"
    final = final_marker is not None
    if final:
        url = None  # the customer's domain is not known when the site is built
    context = {
        "final": final,
        "build_marker": final_marker,
        "page": {"title": final_title(facts) if final else _title(facts), "description": _description(facts, copy),
                 "canonical": url},
        "palette": palette,
        "css": Markup(compiled_css()),  # noqa: S704 - our own compiled stylesheet
        "jsonld": _script_json(jsonld(facts, url)),
        "favicon": _favicon(palette.brand),
        "biz": _biz(facts),
        "copy": _copy_view(copy),
        "claim_url": claim_url_for(facts.slug, settings, claim_url),
        "maker": maker_name(settings),
        "offer": offer_summary(settings),
        "remove_url": f"{settings.public_base_url.rstrip('/')}/remove/{quote(facts.slug, safe='')}",
        "cta": {"primary": text.primary, "secondary": secondary, "secondary_href": secondary_href,
                "bar": text.bar, "note": text.note if facts.tel_href else None},
        "nav": _nav(facts, copy),
        "family": facts.family.value,
        "services_heading": text.services_heading,
        "services_intro": text.services_intro.format(**fmt),
        "services_note": text.services_note.format(**fmt),
        "contact_heading": text.contact_heading.format(**fmt),
    }
    html = environment().get_template(text.template).render(**context)
    return {INDEX: html}


def _biz(facts: PreviewFacts) -> dict[str, Any]:
    return {
        "name": facts.name, "label": facts.label, "city": facts.city, "place": facts.place,
        "street": facts.street, "address_line": facts.address_line, "phone_display": facts.phone_display,
        "tel_href": facts.tel_href, "email": facts.email, "map_url": facts.map_url, "hours": list(facts.hours),
        "data_credits": list(facts.data_credits),
    }


def _copy_view(copy: SiteCopy) -> dict[str, Any]:
    return {"headline": copy.headline, "subheadline": copy.subheadline, "about": copy.about,
            "services": list(copy.services), "faqs": [FaqItem(f.question, f.answer) for f in copy.faqs]}
