"""Static quality gates for a rendered preview (pure; reuses the legacy engine's parser and contrast).

``run_qa`` returns a JSON-serializable report ``{"passed", "errors", "warnings", "checks"}``. A preview
is stored either way; only a passing one moves the lead to PREVIEW_BUILT. Checks:

* structure: doctype, ``lang``, one ``h1``, title/description lengths, viewport, landmarks (header,
  main, footer, nav label), skip link, noindex, canonical, size budget;
* accessibility: WCAG AA contrast of every text/background pair the templates use, labelled SVGs,
  images with alt text;
* claims: the visible text (minus verified facts) has no unsupported claim or number;
* no external requests: no remote ``src``, stylesheet, ``@import`` or ``url()``, no iframes; links to
  other origins only to the claim URL and the map link;
* NAP: every ``tel:`` link is the lead's phone, the name is the h1, the city and street appear, and
  the JSON-LD is valid, uses only supported keys and matches the facts;
* claim bar: present, sticky, links to the claim URL.
"""
from __future__ import annotations

import json
import re
from html import unescape
from typing import Any
from urllib.parse import quote, urlsplit

from wse.sitegen.qa import contrast
from wse.verify.page import parse

from .claims import scan_text
from .content import INK, MUTED, SOFT, WHITE, Palette, service_catalog
from .facts import PreviewFacts

MAX_PAGE_BYTES = 120_000
MIN_CONTRAST = 4.5
JSONLD_KEYS = frozenset({"@context", "@type", "name", "url", "telephone", "email", "address", "geo",
                         "openingHours"})
_REMOTE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:)?//", re.IGNORECASE)
_SRC_ATTR = re.compile(r"<(script|img|iframe|source|video|audio|embed|object|track|input)\b[^>]*?"
                       r"\s(?:src|data|srcset|poster)\s*=\s*[\"']?([^\"'\s>]+)", re.IGNORECASE)
_LINK_TAG = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ATTR = re.compile(r"([a-zA-Z:-]+)\s*=\s*\"([^\"]*)\"")
_STYLE = re.compile(r"<style\b[^>]*>(.*?)</style>", re.IGNORECASE | re.DOTALL)
_CLAIM_BAR = re.compile(r"<aside\b[^>]*id=\"claim-bar\"[^>]*>(.*?)</aside>", re.IGNORECASE | re.DOTALL)
_CANONICAL = re.compile(r"<link\b[^>]*\brel=\"canonical\"[^>]*\bhref=\"([^\"]*)\"", re.IGNORECASE)
CLAIM_LINK_TEXT = "Claim this website"


def page_urls(html: str) -> tuple[str | None, str | None]:
    """(canonical URL, claim-bar link) of a rendered preview page, unescaped; None when missing."""
    found = _CANONICAL.search(html)
    canonical = unescape(found.group(1)) if found else None
    bar = _CLAIM_BAR.search(html)
    claim = None
    if bar:
        links = [str(h) for h, t in parse(bar.group(1)).links if str(t) == CLAIM_LINK_TEXT]
        claim = links[0] if len(links) == 1 else None
    return canonical, claim


def contrast_pairs(palette: Palette) -> list[tuple[str, str, str]]:
    """(label, foreground, background) for every text colour pairing in the templates."""
    return [
        ("white on brand", WHITE, palette.brand),
        ("white on brand-dark", WHITE, palette.brand_dark),
        ("accent-ink on accent", palette.accent_ink, palette.accent),
        ("brand on white", palette.brand, WHITE),
        ("brand on soft", palette.brand, SOFT),
        ("ink on white", INK, WHITE),
        ("ink on soft", INK, SOFT),
        ("muted on white", MUTED, WHITE),
        ("muted on soft", MUTED, SOFT),
        ("white on ink", WHITE, INK),
    ]


def run_qa(files: dict[str, str], facts: PreviewFacts, *, palette: Palette, claim_url: str,
           canonical: str, maker: str = "", offer: str = "") -> dict[str, Any]:
    """``maker``: the operator named on the preview's notice, which is our name, never a claim about the business.
    ``offer``: our price on the claim bar, likewise ours (any other price on the page is still refused)."""
    errors: list[str] = []
    warnings: list[str] = []
    for label, fg, bg in contrast_pairs(palette):
        ratio = contrast(fg, bg)
        if ratio < MIN_CONTRAST:
            errors.append(f"contrast {label} {ratio:.2f} < {MIN_CONTRAST}")
    html = files.get("index.html")
    if html is None:
        errors.append("index.html missing")
        return _report(errors, warnings)
    errors += _structure(html)
    errors += _external_requests(html, facts, claim_url)
    errors += _claims(html, facts, maker, offer)
    nap_errors, nap_warnings = _nap(html, facts, canonical)
    errors += nap_errors
    warnings += nap_warnings
    errors += _claim_bar(html, facts, claim_url)
    return _report(errors, warnings)


def _report(errors: list[str], warnings: list[str]) -> dict[str, Any]:
    return {"passed": not errors, "errors": errors[:50], "error_count": len(errors), "warnings": warnings[:20]}


def _structure(html: str) -> list[str]:
    errors: list[str] = []
    pg = parse(html)
    size = len(html.encode("utf-8"))
    if size > MAX_PAGE_BYTES:
        errors.append(f"page is {size} bytes (budget {MAX_PAGE_BYTES})")
    if not html.lstrip().lower().startswith("<!doctype html>"):
        errors.append("missing doctype")
    if pg.html_lang != "en":
        errors.append("missing lang")
    if not 10 <= len(pg.title) <= 70:
        errors.append(f"title length {len(pg.title)}")
    if not pg.title.startswith("Unofficial preview: "):
        errors.append("title must say the page is an unofficial preview")
    desc = str(pg.meta.get("description", ""))
    if not 50 <= len(desc) <= 160:
        errors.append(f"description length {len(desc)}")
    if "width=device-width" not in str(pg.meta.get("viewport", "")):
        errors.append("viewport")
    if "noindex" not in str(pg.meta.get("robots", "")):
        errors.append("preview must be noindex")
    if len(pg.h1) != 1:
        errors.append(f"{len(pg.h1)} h1 elements")
    if not re.search(r'<link rel="canonical" href="https?://', html):
        errors.append("canonical link missing")
    for tag in ("<header", "<main id=\"main\"", "<footer", "<nav aria-label="):
        if tag not in html:
            errors.append(f"landmark {tag.strip('<')} missing")
    if 'href="#main"' not in html:
        errors.append("skip link missing")
    if pg.images_missing_alt:
        errors.append("images without alt")
    if re.search(r"<svg(?![^>]*(?:aria-hidden=\"true\"|aria-label=))", html):
        errors.append("svg without aria-hidden or label")
    if pg.inputs:
        errors.append("previews must not contain form controls")
    for href in re.findall(r'href="#([^"]+)"', html):
        if href != "main" and f'id="{href}"' not in html:
            errors.append(f"broken anchor #{href}")
    return errors


def _is_remove_link(href: str, slug: str) -> bool:
    """The operator's "Remove this preview" page for this preview (http(s), path exactly /remove/<slug>)."""
    parts = urlsplit(href)
    return parts.scheme in ("http", "https") and bool(parts.netloc) and not parts.query and \
        parts.path.endswith(f"/remove/{quote(slug, safe='')}")


def _external_requests(html: str, facts: PreviewFacts, claim_url: str) -> list[str]:
    errors: list[str] = []
    for tag, value in _SRC_ATTR.findall(html):
        if _REMOTE.match(value) or value.lower().startswith(("http:", "https:")):
            errors.append(f"external {tag.lower()} request")
    for tag in _LINK_TAG.findall(html):
        attrs = dict(_ATTR.findall(tag))
        rel = attrs.get("rel", "").lower()
        href = attrs.get("href", "")
        if rel == "canonical":
            continue
        if "stylesheet" in rel or rel in ("preload", "prefetch", "preconnect", "dns-prefetch", "modulepreload"):
            errors.append(f"link rel={rel} not allowed")
        elif href and not href.startswith("data:"):
            errors.append(f"link rel={rel} loads {href[:40]}")
    if re.search(r"<iframe\b", html, re.IGNORECASE):
        errors.append("iframe")
    for css in _STYLE.findall(html):
        if re.search(r"@import|url\(", css, re.IGNORECASE):
            errors.append("stylesheet loads external resources")
    allowed = {claim_url}
    if facts.map_url:
        allowed.add(facts.map_url)
    pg = parse(html)
    for href, _text in pg.links:
        href = str(href)
        if href.startswith(("#", "tel:", "mailto:")):
            continue
        if href not in allowed and not _is_remove_link(href, facts.slug):
            errors.append(f"unexpected link {href[:60]}")
        elif urlsplit(href).scheme not in ("http", "https"):
            errors.append(f"link is not http(s): {href[:40]}")
    return errors


def _claims(html: str, facts: PreviewFacts, maker: str = "", offer: str = "") -> list[str]:
    text = str(parse(html).text)
    allowed = [s.name for s in service_catalog(facts.profession)] + [x for x in (maker, offer) if x]
    return [f"unsupported {problem}" for problem in scan_text(text, facts, allowed)]


def _nap(html: str, facts: PreviewFacts, canonical: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    pg = parse(html)
    tels = {re.sub(r"\D", "", str(t)) for t in pg.tel_links}
    expected = re.sub(r"\D", "", facts.phone_e164 or "")
    if facts.phone_e164:
        if tels != {expected}:
            errors.append("tel links do not all match the listed phone")
    else:
        if tels:
            errors.append("tel link without a listed phone")
        warnings.append("no usable phone number: calls to action fall back to email or address")
    mails = {str(m).lower() for m in pg.mailto}
    if mails - ({facts.email.lower()} if facts.email else set()):
        errors.append("mailto links do not match the listed email")
    if pg.h1 and pg.h1[0] != facts.name:
        errors.append("h1 is not the business name")
    text = str(pg.text)
    if facts.city and facts.city not in text:
        errors.append("city missing from the page")
    if facts.street and facts.street not in text:
        errors.append("street address missing from the page")
    if facts.phone_display and facts.phone_display not in text:
        errors.append("phone number missing from the page text")
    if len(pg.jsonld) != 1:
        errors.append(f"{len(pg.jsonld)} JSON-LD blocks")
    for raw in pg.jsonld:
        try:
            data = json.loads(raw)
        except ValueError:
            errors.append("invalid JSON-LD")
            continue
        errors += _check_jsonld(data, facts, canonical)
    return errors, warnings


def _check_jsonld(data: Any, facts: PreviewFacts, canonical: str) -> list[str]:
    if not isinstance(data, dict):
        return ["JSON-LD is not an object"]
    errors: list[str] = []
    extra = set(data) - JSONLD_KEYS
    if extra:
        errors.append(f"JSON-LD has unsupported keys {sorted(extra)}")
    if data.get("@type") != facts.profession.schema_type:
        errors.append("JSON-LD @type does not match the profession")
    if data.get("name") != facts.name:
        errors.append("JSON-LD name does not match")
    if data.get("url") != canonical:
        errors.append("JSON-LD url is not the canonical URL")
    if data.get("telephone") != facts.phone_e164 and not (facts.phone_e164 is None and "telephone" not in data):
        errors.append("JSON-LD telephone does not match")
    if data.get("email") != facts.email and not (facts.email is None and "email" not in data):
        errors.append("JSON-LD email does not match")
    address = data.get("address")
    if address is not None:
        expected = {"streetAddress": facts.street, "addressLocality": facts.city, "addressRegion": facts.region,
                    "postalCode": facts.postcode, "addressCountry": facts.country}
        if not isinstance(address, dict) or any(k != "@type" and address.get(k) != expected.get(k) for k in address):
            errors.append("JSON-LD address does not match the listing")
    if "openingHours" in data and data["openingHours"] != list(facts.schema_hours):
        errors.append("JSON-LD openingHours does not match the listing")
    if "geo" in data and (facts.lat is None or facts.lon is None):
        errors.append("JSON-LD geo without listed coordinates")
    return errors


def _claim_bar(html: str, facts: PreviewFacts, claim_url: str) -> list[str]:
    match = _CLAIM_BAR.search(html)
    if not match:
        return ["claim bar missing"]
    errors: list[str] = []
    tag = html[match.start():html.index(">", match.start()) + 1]
    if "sticky" not in tag or "top-0" not in tag:
        errors.append("claim bar is not sticky")
    inner = parse(match.group(1))
    text = str(inner.text)
    # Regression: the bar said only "Free preview made for X", never that the page is unofficial or who made it.
    if f"Unofficial free preview made for {facts.name}" not in text or \
            f"Not created or endorsed by {facts.name}" not in text:
        errors.append("claim bar must say the preview is unofficial and not from the business")
    if (claim_url, "Claim this website") not in [(str(h), str(t)) for h, t in inner.links]:
        errors.append("claim bar does not link to the claim URL")
    return errors
