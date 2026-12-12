"""Contact enrichment: PREVIEW_BUILT -> ENRICHED (CONTACT_FOUND or NO_CONTACT).

Sources, in order:

1. The lead's own directory record (``phone``, ``email``) and every phone/email field found in its
   ``provenance`` (Overture ``phones``/``emails``, OSM ``phone``/``contact:email``, Google Places
   ``nationalPhoneNumber`` ...). Values are normalized (NANP phones to E.164 via the engine's ``phone_key``;
   emails lower-cased and syntax-checked) and junk is dropped: no-reply/system mailboxes, placeholders,
   image-file names, tracking domains and directory/social hosts. The enriched address is the only one
   outreach uses: a junk ``email`` column value is cleared even when a phone makes the lead CONTACT_FOUND.
2. Hunter Domain Search (optional, only with HUNTER_API_KEY, and only when no email was found and the lead's
   listed site is BROKEN_SITE or PARKED on a registrable domain of its own: never a subdomain, a website-builder
   or hosting-platform host, a dealer page or a directory/social profile; see :func:`hunter_domain`).
   https://hunter.io/api-documentation/v2#domain-search : ``GET https://api.hunter.io/v2/domain-search?domain=``,
   key in the ``X-API-KEY`` header (documented alternative to the ``api_key`` parameter, keeps it out of URLs),
   ``data.webmail``/``data.disposable``/``data.organization`` and ``data.emails[]`` with ``value``, ``type``
   (personal|generic), ``confidence``, ``verification.status``, ``phone_number``. Results are kept only when the
   domain is not webmail/disposable and ``data.organization`` resembles the lead's name (without an
   organization, the domain itself must carry the name).

Apollo is deliberately not wired: per https://docs.apollo.io/reference/people-api-search the search endpoint
returns no emails or phone numbers; People Enrichment (``/people/match``) needs a named person, and Company
Enrichment (``/organizations/enrich``) needs a domain/website/LinkedIn URL and returns firmographics and a
corporate phone, not an email. Leads here are small businesses without a website, so none of these fills the gap.

``CONTACT_FOUND`` means at least one usable email or phone; ``NO_CONTACT`` leads stay ENRICHED and are never
queued for outreach. The full candidate list is kept in ``provenance["enrichment"]``; the transition row holds
counts only.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import BUILDER_PLATFORMS
from ..text import (
    distinctive,
    email_domain,
    host_of,
    is_directory,
    is_free_mail,
    is_social,
    jaccard,
    name_key,
    phone_key,
    registrable,
)
from . import spend
from .db import release_connection
from .models import BusinessLead, WebsiteStatus, utcnow
from .settings import Settings
from .states import LeadState, ReasonCode, transition

log = logging.getLogger("wse.app.enrich")

HUNTER_API = "https://api.hunter.io/v2"
# Hunter bills credits, not dollars: one Domain Search is about $0.10 on its paid plans, reserved per lookup so a
# daily cap (wse.app.spend) covers it too. A cap of 0 means no Hunter lookups.
HUNTER_SEARCH_RESERVE_USD = 0.10
HUNTER_MIN_CONFIDENCE = 70
HUNTER_OK_STATUSES = frozenset({"valid", "accept_all"})
MAX_CANDIDATES = 25

_LOCAL = re.compile(r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*$")
_FILE_LIKE = re.compile(r"\.(png|jpe?g|gif|webp|svg|bmp|ico|css|js|pdf)$")
_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}")
JUNK_LOCALS = frozenset({
    "noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster", "hostmaster",
    "abuse", "bounce", "bounces", "unsubscribe", "spam", "example", "test", "user", "username", "name", "email",
    "your", "yourname", "youremail", "your.name", "firstname", "first.last", "firstname.lastname", "john.doe",
    "jane.doe", "johndoe", "janedoe", "someone", "nobody", "null", "none",
})
JUNK_DOMAINS = frozenset({
    "domain.com", "yourdomain.com", "yoursite.com", "yourcompany.com", "company.com", "website.com",
    "sentry.io", "wixpress.com", "sentry.wixpress.com", "sentry-next.wixpress.com", "godaddy.com", "squarespace.com",
})
#: Hosting, app and storefront platforms that serve many unrelated customers under one registrable domain
#: (Public Suffix List private-section style entries and similar hosts). With the engine's BUILDER_PLATFORMS,
#: a listed site on one of these never makes the platform's domain the business's own.
PLATFORM_SUFFIXES = frozenset({
    "myshopify.com", "shopify.com", "herokuapp.com", "herokudns.com", "vercel.app", "now.sh", "pages.dev",
    "workers.dev", "netlify.com", "github.io", "gitlab.io", "bitbucket.io", "appspot.com", "web.app",
    "firebaseapp.com", "azurewebsites.net", "azurestaticapps.net", "cloudapp.net", "cloudfront.net",
    "amazonaws.com", "amplifyapp.com", "elasticbeanstalk.com", "onrender.com", "fly.dev", "railway.app",
    "up.railway.app", "glitch.me", "repl.co", "replit.app", "surge.sh", "ngrok.io", "ngrok-free.app",
    "homestead.com", "wixsite.com", "wix.com", "weebly.com", "squarespace.com", "webflow.io", "wordpress.com",
    "wpengine.com", "wpenginepowered.com", "kinsta.cloud", "pantheonsite.io", "blogspot.com", "tumblr.com",
    "godaddysites.com", "secureserver.net", "square.site", "business.site", "carrd.co", "strikingly.com",
    "mystrikingly.com", "site123.me", "jimdo.com", "jimdosite.com", "yolasite.com", "webnode.com", "ueniweb.com",
    "duckdns.org", "dyndns.org", "no-ip.org", "hostingersite.com", "000webhostapp.com", "readthedocs.io",
})
#: Listed-site statuses for which the listed domain is still the business's own but has no working site.
HUNTER_SITE_STATUSES = frozenset({WebsiteStatus.BROKEN_SITE, WebsiteStatus.PARKED})
_PHONE_SUFFIXES = ("phone", "phones", "phonenumber", "phone_number", "telephone", "tel", "mobile")
_EMAIL_SUFFIXES = ("email", "emails", "e-mail", "email_address", "emailaddress")


def _field_kind(key: str) -> str | None:
    """Classify contact-looking keys (``phones``, ``contact:phone``, ``nationalPhoneNumber``, ``emails``...)."""
    last = re.split(r"[:.]", key)[-1]
    if last.endswith(_PHONE_SUFFIXES) or last.startswith("phone"):
        return "phone"
    if last.endswith(_EMAIL_SUFFIXES) or last in ("mail", "mailto"):
        return "email"
    return None


@dataclass(frozen=True, slots=True)
class ContactPoint:
    value: str  # email (lower case) or E.164 phone
    kind: str  # "email" | "phone"
    source: str  # "lead", "provenance:<path>" or "hunter"
    confidence: int | None = None


@dataclass(frozen=True, slots=True)
class EnrichResult:
    lead_id: str
    reason: ReasonCode
    email: str | None
    phone: str | None
    emails: tuple[ContactPoint, ...] = ()
    phones: tuple[ContactPoint, ...] = ()
    hunter_used: bool = False
    dropped: int = 0
    errors: tuple[str, ...] = ()
    moved: bool = False

    @property
    def contact_found(self) -> bool:
        return self.reason == ReasonCode.CONTACT_FOUND


@dataclass(frozen=True, slots=True)
class HunterEmail:
    value: str
    type: str | None
    confidence: int | None
    verification_status: str | None
    phone_number: str | None


@dataclass(frozen=True, slots=True)
class HunterDomainSearch:
    """``data`` of a Domain Search response (only the fields enrichment uses)."""

    domain: str | None
    organization: str | None
    webmail: bool
    disposable: bool
    emails: tuple[HunterEmail, ...] = ()


class HunterError(Exception):
    pass


class HunterClient:
    """Hunter Domain Search adapter (async, injectable ``httpx.AsyncClient``)."""

    def __init__(self, api_key: str, *, http: httpx.AsyncClient | None = None, base_url: str = HUNTER_API,
                 timeout: float = 15.0) -> None:
        self._key = api_key
        self._http = http
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    async def domain_search(self, domain: str, *, limit: int = 10) -> HunterDomainSearch:
        params = {"domain": domain, "limit": str(max(1, min(limit, 100)))}
        headers = {"X-API-KEY": self._key}
        url = f"{self._base}/domain-search"
        try:
            if self._http is not None:
                response = await self._http.get(url, params=params, headers=headers, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise HunterError(f"hunter unreachable ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise HunterError(f"hunter HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise HunterError("hunter returned invalid JSON") from None
        data = payload.get("data") if isinstance(payload, dict) else None
        data = data if isinstance(data, dict) else {}
        emails = data.get("emails")
        out: list[HunterEmail] = []
        for item in emails if isinstance(emails, list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("value"), str):
                continue
            verification = item.get("verification") if isinstance(item.get("verification"), dict) else {}
            confidence = item.get("confidence")
            out.append(HunterEmail(
                value=item["value"], type=item.get("type") if isinstance(item.get("type"), str) else None,
                confidence=confidence if isinstance(confidence, int) else None,
                verification_status=(verification or {}).get("status"),
                phone_number=item.get("phone_number") if isinstance(item.get("phone_number"), str) else None))
        organization = data.get("organization")
        found_domain = data.get("domain")
        return HunterDomainSearch(
            domain=found_domain if isinstance(found_domain, str) else None,
            organization=(organization.strip() or None) if isinstance(organization, str) else None,
            webmail=data.get("webmail") is True, disposable=data.get("disposable") is True, emails=tuple(out))


def normalize_email(raw: str) -> str | None:
    """Lower-cased address if syntactically valid and not junk, else None."""
    value = (raw or "").strip().strip("<>\"' ").lower()
    value = value.removeprefix("mailto:").split("?", 1)[0].strip()
    if not value or len(value) > 254 or value.count("@") != 1:
        return None
    local, _, _host = value.partition("@")
    domain = email_domain(value)
    if not domain or not local or len(local) > 64 or not _LOCAL.fullmatch(local):
        return None
    if not re.fullmatch(r"[a-z]{2,63}", domain.rsplit(".", 1)[-1]) or any(not label or label.startswith("-")
                                                                         or label.endswith("-")
                                                                         for label in domain.split(".")):
        return None
    if local in JUNK_LOCALS or local.startswith(("noreply", "no-reply", "donotreply")):
        return None
    if domain in JUNK_DOMAINS or any(domain.endswith("." + d) for d in JUNK_DOMAINS):
        return None
    if _FILE_LIKE.search(value) or is_directory(domain) or is_social(domain):
        return None
    return value


def normalize_phone(raw: str) -> str | None:
    """E.164 (+1XXXXXXXXXX) for a valid NANP number, else None."""
    digits = phone_key(raw or "")
    return "+1" + digits if digits else None


def _walk(node: Any, path: str = "", depth: int = 0) -> Iterator[tuple[str, str, str]]:
    """Yield (kind, raw value, path) for phone/email-looking fields of a provenance tree."""
    if depth > 6:
        return
    if isinstance(node, Mapping):
        for key, value in node.items():
            k = str(key).lower()
            if k == "enrichment":
                continue  # our own output
            sub = f"{path}.{k}" if path else k
            if "fax" in k:
                continue
            kind = _field_kind(k)
            if kind is not None:
                yield from _values(kind, value, sub)
            elif isinstance(value, Mapping | list):
                yield from _walk(value, sub, depth + 1)
    elif isinstance(node, list):
        for i, item in enumerate(node[:200]):
            yield from _walk(item, f"{path}[{i}]", depth + 1)


def _values(kind: str, value: Any, path: str) -> Iterator[tuple[str, str, str]]:
    if isinstance(value, str):
        if kind == "email":
            found = _EMAIL_IN_TEXT.findall(value)
            for item in found or [value]:
                yield kind, item, path
        else:
            for part in re.split(r"[;,/]|\bor\b", value):
                yield kind, part, path
    elif isinstance(value, list):
        for item in value[:50]:
            yield from _values(kind, item, path)
    elif isinstance(value, Mapping):
        for key in ("value", "number", "address", "phone", "email"):
            if isinstance(value.get(key), str):
                yield kind, str(value[key]), path


def is_platform_host(host: str) -> bool:
    """True for a website-builder or hosting-platform host (or the platform's own domain)."""
    host = (host or "").lower().rstrip(".")
    return any(host == p or host.endswith("." + p) for p in (*BUILDER_PLATFORMS, *PLATFORM_SUFFIXES))


def own_site_domain(lead: BusinessLead) -> str | None:
    """The listed site's host when it is itself a registrable domain the business could own: never a subdomain
    (``dealers.carrier.com/joes`` is the manufacturer's), a builder/hosting platform host or a directory/social
    profile."""
    host = host_of(lead.listed_website or "")
    if not host or is_directory(host) or is_social(host) or is_platform_host(host):
        return None
    return host if registrable(host) == host else None


def lead_domain(lead: BusinessLead, emails: list[ContactPoint] | tuple[ContactPoint, ...] = ()) -> str | None:
    """A domain the business owns, if any (used to rank its emails): its listed site's registrable domain
    (:func:`own_site_domain`) or a non-free-mail, non-platform email domain."""
    own = own_site_domain(lead)
    if own:
        return own
    for point in emails:
        domain = email_domain(point.value)
        if domain and not is_free_mail(domain) and not is_platform_host(domain):
            return domain
    return None


def hunter_domain(lead: BusinessLead) -> str | None:
    """The domain Hunter may be asked about: the business's own listed domain (:func:`own_site_domain`), and
    only while its site is BROKEN_SITE or PARKED. A NO_SITE lead's listed URL was judged not to be its site."""
    if WebsiteStatus(lead.website_status or WebsiteStatus.UNKNOWN) not in HUNTER_SITE_STATUSES:
        return None
    return own_site_domain(lead)


def _core(name: str) -> list[str]:
    return [t for t in distinctive(name) if len(t) >= 2]


def domain_resembles_name(domain: str, name: str) -> bool:
    """True when the domain's label spells the business name (``joesplumbing`` for "Joe's Plumbing LLC") or
    holds every distinctive word of it. A generic trade label (``plumbing.com``) never matches."""
    label = registrable((domain or "").lower().rstrip(".")).split(".")[0].replace("-", "")
    key = name_key(name or "")
    if len(label) < 4 or not key:
        return False
    if label == key or (len(key) >= 4 and label.startswith(key)):
        return True
    if key.startswith(label) and len(label) >= 0.6 * len(key):
        return True
    core = _core(name)
    return len("".join(core)) >= 4 and all(token in label for token in core)


def names_resemble(a: str, b: str) -> bool:
    """Loose business-name match: same name key, or one name's distinctive words contain the other's."""
    key_a, key_b = name_key(a or ""), name_key(b or "")
    if key_a and key_a == key_b:
        return True
    core_a, core_b = set(_core(a)), set(_core(b))
    if not core_a or not core_b:
        return False
    return core_a <= core_b or core_b <= core_a or jaccard(core_a, core_b) >= 0.5


def hunter_owner_problem(found: HunterDomainSearch, lead: BusinessLead, domain: str) -> str | None:
    """Why Hunter's results for ``domain`` are not the lead's, else None (errors carry no names)."""
    if found.webmail:
        return "hunter results rejected: webmail domain is not the business's own"
    if found.disposable:
        return "hunter results rejected: disposable domain is not the business's own"
    if found.organization:
        if names_resemble(found.organization, lead.name):
            return None
        return "hunter results rejected: domain organization is not the business"
    if domain_resembles_name(domain, lead.name):
        return None
    return "hunter results rejected: no organization and the domain does not carry the name (not the business)"


def _collect(lead: BusinessLead) -> tuple[list[ContactPoint], list[ContactPoint], int]:
    emails: dict[str, ContactPoint] = {}
    phones: dict[str, ContactPoint] = {}
    dropped = 0
    raw: list[tuple[str, str, str]] = []
    if lead.email:
        raw.append(("email", lead.email, "lead"))
    if lead.phone:
        raw.append(("phone", lead.phone, "lead"))
    raw += [(kind, value, f"provenance:{path}") for kind, value, path in _walk(lead.provenance or {})]
    for kind, value, source in raw[:500]:
        if kind == "email":
            email = normalize_email(value)
            if email is None:
                dropped += 1
            elif email not in emails and len(emails) < MAX_CANDIDATES:
                emails[email] = ContactPoint(email, "email", source)
        else:
            phone = normalize_phone(value)
            if phone is None:
                dropped += bool(value.strip())
            elif phone not in phones and len(phones) < MAX_CANDIDATES:
                phones[phone] = ContactPoint(phone, "phone", source)
    return list(emails.values()), list(phones.values()), dropped


def _rank_emails(emails: list[ContactPoint], domain: str | None) -> list[ContactPoint]:
    def score(point: ContactPoint) -> tuple[int, int, int]:
        own = 0 if domain and email_domain(point.value) == domain else 1
        source = 0 if point.source == "lead" else 1 if point.source.startswith("provenance") else 2
        return own, source, -(point.confidence or 0)
    return sorted(emails, key=score)


async def enrich_lead(session: AsyncSession, lead: BusinessLead, settings: Settings, *,
                      hunter: HunterClient | None = None) -> EnrichResult:
    """Find contacts for a PREVIEW_BUILT lead and move it to ENRICHED. Does not commit.

    Hunter runs only when HUNTER_API_KEY is set; ``hunter`` injects the client to use then. A lead already
    ENRICHED returns its stored result without calling any provider. Raises ``ValueError`` for other states.
    """
    await session.refresh(lead)
    if lead.state == LeadState.ENRICHED:
        return _stored_result(lead)
    if lead.state != LeadState.PREVIEW_BUILT:
        raise ValueError(f"enrich_lead needs a PREVIEW_BUILT lead, got {lead.state}")

    emails, phones, dropped = _collect(lead)
    errors: list[str] = []
    hunter_used = False
    domain = lead_domain(lead, emails)
    searched = hunter_domain(lead)
    client: HunterClient | None = None
    if settings.hunter_api_key:  # paid provider: only ever active when its key is configured
        client = hunter or HunterClient(settings.hunter_api_key, timeout=max(settings.http_timeout_s, 5.0))
    if not emails and client is not None and searched:
        found: tuple[HunterEmail, ...] = ()
        await release_connection(session)  # a network wait: no pooled connection held meanwhile
        try:  # a paid lookup: reserve its cost first (wse.app.spend)
            reservation = await spend.reserve("hunter", "email_lookup", HUNTER_SEARCH_RESERVE_USD)
        except spend.BudgetExceeded:
            errors.append("hunter: today's paid budget is spent")
        else:
            hunter_used = True
            try:
                result = await client.domain_search(searched)
            except HunterError as exc:
                errors.append(str(exc))
                if reservation is not None:
                    await reservation.unknown()  # it may have used a credit
            except BaseException:
                if reservation is not None:
                    await reservation.unknown()
                raise
            else:
                if reservation is not None:
                    await reservation.settle()
                problem = hunter_owner_problem(result, lead, searched)
                if problem is None:
                    found = result.emails
                else:
                    errors.append(problem)
                    dropped += len(result.emails)
        for item in found:
            email = normalize_email(item.value)
            ok = item.verification_status in HUNTER_OK_STATUSES or (item.confidence or 0) >= HUNTER_MIN_CONFIDENCE
            if email is None or not ok or item.verification_status == "invalid":
                dropped += 1
                continue
            if all(p.value != email for p in emails):
                emails.append(ContactPoint(email, "email", "hunter", item.confidence))
            phone = normalize_phone(item.phone_number or "")
            if phone and all(p.value != phone for p in phones):
                phones.append(ContactPoint(phone, "phone", "hunter", item.confidence))

    ranked = _rank_emails(emails, domain)
    best_email = ranked[0].value if ranked else None
    best_phone = phones[0].value if phones else None
    reason = ReasonCode.CONTACT_FOUND if (best_email or best_phone) else ReasonCode.NO_CONTACT
    stored_email = (lead.email or "").strip().lower() or None
    record = {
        "version": 1, "at": utcnow().isoformat(), "email": best_email, "phone": best_phone,
        "emails": [_point_dict(p) for p in ranked], "phones": [_point_dict(p) for p in phones],
        "hunter": {"used": hunter_used, "domain": searched if hunter_used else None, "errors": errors},
        "dropped": dropped, "lead_email_dropped": stored_email is not None and normalize_email(stored_email) is None,
    }
    values: dict[str, Any] = {"provenance": {**(lead.provenance or {}), "enrichment": record}}
    if stored_email != best_email:
        # The enriched address is the only source of truth: a junk value is cleared even without a replacement.
        values["email"] = best_email
    if best_phone and normalize_phone(lead.phone or "") != best_phone:
        values["phone"] = best_phone
    moved = await transition(session, lead, LeadState.ENRICHED, reason, values=values, detail={
        "emails": len(ranked), "phones": len(phones), "hunter": hunter_used, "dropped": dropped,
        "website_status": WebsiteStatus(lead.website_status).value})
    log.info("enriched lead: %s (emails=%d phones=%d hunter=%s)", reason.value, len(ranked), len(phones), hunter_used)
    return EnrichResult(lead_id=lead.id, reason=reason, email=best_email, phone=best_phone, emails=tuple(ranked),
                        phones=tuple(phones), hunter_used=hunter_used, dropped=dropped, errors=tuple(errors),
                        moved=moved)


def _point_dict(point: ContactPoint) -> dict[str, Any]:
    return {"value": point.value, "source": point.source, "confidence": point.confidence}


def _stored_result(lead: BusinessLead) -> EnrichResult:
    record = (lead.provenance or {}).get("enrichment") or {}
    emails = tuple(ContactPoint(str(p.get("value")), "email", str(p.get("source")), p.get("confidence"))
                   for p in record.get("emails") or [] if isinstance(p, dict))
    phones = tuple(ContactPoint(str(p.get("value")), "phone", str(p.get("source")), p.get("confidence"))
                   for p in record.get("phones") or [] if isinstance(p, dict))
    reason = ReasonCode.NO_CONTACT if lead.reason_code == ReasonCode.NO_CONTACT else ReasonCode.CONTACT_FOUND
    hunter = record.get("hunter") if isinstance(record.get("hunter"), dict) else {}
    return EnrichResult(lead_id=lead.id, reason=reason, email=record.get("email"), phone=record.get("phone"),
                        emails=emails, phones=phones, hunter_used=bool((hunter or {}).get("used")),
                        dropped=int(record.get("dropped") or 0), moved=False)


__all__ = ["ContactPoint", "EnrichResult", "HUNTER_SITE_STATUSES", "HunterClient", "HunterDomainSearch", "HunterEmail",
           "HunterError", "PLATFORM_SUFFIXES", "domain_resembles_name", "enrich_lead", "hunter_domain",
           "hunter_owner_problem", "is_platform_host", "lead_domain", "names_resemble", "normalize_email",
           "normalize_phone", "own_site_domain"]
