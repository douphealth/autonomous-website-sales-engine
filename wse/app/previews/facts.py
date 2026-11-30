"""The verified facts a preview may state, derived from a :class:`~wse.app.models.BusinessLead`.

Everything a preview says about the business comes from here: name, profession, phone, email,
address, coordinates and listed opening hours. Nothing else is asserted.

Opening hours are not a lead column. They are read from ``lead.provenance`` in the first of these
shapes that is present:

* ``provenance["hours"]``: a list of display lines (or one string), set by hand or by an import;
* ``provenance["opening_hours"]`` (also under ``provenance["osm"]["tags"]``): an OpenStreetMap
  ``opening_hours`` tag value;
* ``provenance["sources"][source][i]["opening_hours"]``: where Phase 2 discovery keeps the value of each
  stored source member (:mod:`wse.app.discovery.run`; only the OSM adapter has one, since the Overture
  places schema carries no opening hours, https://docs.overturemaps.org/schema/reference/places/place/).
  Members of one business that disagree give no hours at all: a preview never picks between them.

OpenStreetMap values that are simple ("Mo-Fr 08:00-17:00; Sa 09:00-12:00") also become the schema.org
``openingHours`` property; anything more complex is only shown as text.

Google Places hours (``regularOpeningHours``) are never read, from any shape: discovery stores no Google
content beyond the place id (:data:`wse.app.discovery.base.TRANSIENT_SOURCES`), and a preview is stored
HTML, so showing them would store them
(https://developers.google.com/maps/documentation/places/web-service/policies).
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode

from wse.sitegen.content import display_name
from wse.text import email_domain, phone_key

from .. import professions
from ..discovery.base import TRANSIENT_SOURCES
from ..professions import Family, Profession

_OSM_DAY = r"(?:Mo|Tu|We|Th|Fr|Sa|Su)"
_OSM_DAYS = rf"{_OSM_DAY}(?:-{_OSM_DAY})?(?:,{_OSM_DAY}(?:-{_OSM_DAY})?)*"
_OSM_TIME = r"(?:[01]\d|2[0-4]):[0-5]\d"
#: One rule of an OpenStreetMap opening_hours value that is also valid schema.org ``openingHours`` text.
_SIMPLE_RULE = re.compile(rf"^{_OSM_DAYS} {_OSM_TIME}-{_OSM_TIME}$")
_DAY_NAMES = {"Mo": "Mon", "Tu": "Tue", "We": "Wed", "Th": "Thu", "Fr": "Fri", "Sa": "Sat", "Su": "Sun"}
_MAX_HOURS_LINES = 14
_MAX_LINE = 120
_LEGAL_SUFFIX = re.compile(r"\b(?:llc|pllc|llp|lp)\b", re.IGNORECASE)
_NANP_COUNTRIES = frozenset({"US", "USA", "CA", "CAN", "PR", "GU", "VI", "AS", "MP"})


@dataclass(frozen=True, slots=True)
class PreviewFacts:
    """Listing facts for one business, already tidied for display."""

    slug: str
    name: str
    profession: Profession
    raw_name: str = ""
    category: str | None = None
    street: str | None = None
    city: str | None = None
    region: str | None = None
    postcode: str | None = None
    country: str | None = None
    phone_display: str | None = None
    phone_e164: str | None = None
    email: str | None = None
    lat: float | None = None
    lon: float | None = None
    hours: tuple[str, ...] = ()
    schema_hours: tuple[str, ...] = field(default=())
    #: Credits the listing data's licences require on a published page (OSM data is ODbL, which requires
    #: "© OpenStreetMap contributors"; https://www.openstreetmap.org/copyright). Empty when no credited source.
    data_credits: tuple[str, ...] = field(default=())

    @property
    def family(self) -> Family:
        return self.profession.family

    @property
    def label(self) -> str:
        return self.profession.label

    @property
    def tel_href(self) -> str | None:
        return f"tel:{self.phone_e164}" if self.phone_e164 else None

    @property
    def phone_digits(self) -> str | None:
        """National digits used to compare phone numbers (10 digits for NANP numbers)."""
        if not self.phone_e164:
            return None
        digits = re.sub(r"\D", "", self.phone_e164)
        return digits[1:] if len(digits) == 11 and digits.startswith("1") else digits

    @property
    def place(self) -> str | None:
        """"City, Region" (or whichever part is known)."""
        parts = [p for p in (self.city, self.region) if p]
        return ", ".join(parts) or None

    @property
    def address_line(self) -> str | None:
        locality = ", ".join(p for p in (self.city, " ".join(x for x in (self.region, self.postcode) if x)) if p)
        line = ", ".join(p for p in (self.street, locality) if p)
        return line or None

    @property
    def map_url(self) -> str | None:
        """OpenStreetMap link with a marker (https://wiki.openstreetmap.org/wiki/Browsing), else a search link."""
        if self.lat is not None and self.lon is not None:
            lat, lon = f"{self.lat:.5f}", f"{self.lon:.5f}"
            return f"https://www.openstreetmap.org/?{urlencode({'mlat': lat, 'mlon': lon})}#map=18/{lat}/{lon}"
        if self.street and self.city:
            return "https://www.openstreetmap.org/search?query=" + quote(self.address_line or "", safe="")
        return None

    def fact_strings(self) -> list[str]:
        """Verified strings a claim scan blanks out (whole strings on word boundaries) before it looks for claims.

        The region code and the postcode are deliberately not listed on their own: blanking a short token
        would hide common words and claim phrases ("IN" -> "in", "ON" -> "on time"). They are covered
        inside the composites ("City, Region", "Region Postcode" and the address line).
        """
        values = [self.name, self.raw_name, self.category, self.street, self.city, self.phone_display,
                  self.phone_e164, self.email, *self.hours]
        # Without a city (and street), "place" or the address line can be the bare region code: skip that.
        values += [v for v in (self.place, self.address_line) if v and v != self.region]
        if self.region and self.postcode:
            values.append(f"{self.region} {self.postcode}")
        if self.category:
            values.append(self.category.replace("_", " "))
        out = sorted({v.strip() for v in values if v and v.strip()}, key=len, reverse=True)
        return out


def facts_from_lead(lead: Any) -> PreviewFacts:
    """Build :class:`PreviewFacts` from a BusinessLead (or any object with the same attributes)."""
    profession = resolve_profession(getattr(lead, "profession", None), getattr(lead, "category", None))
    raw_name = " ".join(str(getattr(lead, "name", "") or "").split())
    name = tidy_name(raw_name) if raw_name else "This business"
    phone_display, phone_e164 = normalize_phone(getattr(lead, "phone", None), getattr(lead, "country", None))
    email = _clean(getattr(lead, "email", None))
    if email and not email_domain(email):
        email = None
    provenance = getattr(lead, "provenance", None)
    hours, schema_hours = listed_hours(provenance if isinstance(provenance, Mapping) else {})
    return PreviewFacts(
        slug=str(getattr(lead, "slug", "") or ""),
        name=name,
        raw_name=raw_name,
        profession=profession,
        category=_clean(getattr(lead, "category", None)),
        street=_clean(getattr(lead, "street", None)),
        city=_tidy_place(getattr(lead, "city", None)),
        region=_clean(getattr(lead, "region", None)),
        postcode=_clean(getattr(lead, "postcode", None)),
        country=_clean(getattr(lead, "country", None)),
        phone_display=phone_display,
        phone_e164=phone_e164,
        email=email,
        lat=_coord(getattr(lead, "lat", None), 90.0),
        lon=_coord(getattr(lead, "lon", None), 180.0),
        hours=hours,
        schema_hours=schema_hours,
        data_credits=data_credits(provenance if isinstance(provenance, Mapping) else {}),
    )


#: Source name -> the credit its licence asks for (ODbL for OSM; Overture's places data is CDLA-Permissive-2.0,
#: which needs no credit, but naming it keeps the provenance honest).
_CREDITS = {
    "osm": "\N{COPYRIGHT SIGN} OpenStreetMap contributors (ODbL, openstreetmap.org/copyright)",
    "overture": "Overture Maps Foundation",
}


def data_credits(provenance: Mapping[str, Any]) -> tuple[str, ...]:
    """Credits for the discovery sources this lead's stored listing data came from (``provenance["sources"]``)."""
    sources = provenance.get("sources")
    if not isinstance(sources, Mapping):
        return ()
    return tuple(_CREDITS[name] for name in ("osm", "overture") if sources.get(name))


def tidy_name(raw: str) -> str:
    """Listing name with casing tidied only when it is all caps or all lower case (legal suffixes
    kept upper case); otherwise exactly as listed."""
    name = display_name(raw)
    if name != raw:
        name = _LEGAL_SUFFIX.sub(lambda m: m.group(0).upper(), name)
    return name


def resolve_profession(profession: str | None, category: str | None = None) -> Profession:
    """The registry profession for a lead: by key, then free text, then category; else a generic one."""
    for text in (profession, category):
        if not text:
            continue
        if text in professions.PROFESSIONS:
            return professions.PROFESSIONS[text]
        found = professions.resolve(text)
        if found is not None:
            return found
    label = (profession or category or "Local business").replace("_", " ").strip().capitalize()
    return Profession(key="generic", label=label, plural=label.lower() + " businesses", family=Family.GENERIC,
                      schema_type="LocalBusiness", engine_trade=None, value_tier=1)


def normalize_phone(raw: str | None, country: str | None = None) -> tuple[str | None, str | None]:
    """(display, E.164) for a listed phone number; (None, None) when it is not usable.

    NANP numbers (US/CA and unlabelled 10-digit numbers) display as ``(614) 555-0101``. Other numbers
    are kept as listed when they carry an explicit ``+`` country code.
    """
    if not raw:
        return None, None
    text = " ".join(str(raw).split())
    digits = re.sub(r"\D", "", text)
    nanp = phone_key(text)
    in_nanp = not country or country.upper() in _NANP_COUNTRIES
    if nanp and (in_nanp or (text.startswith("+1") and len(digits) == 11)):
        return f"({nanp[:3]}) {nanp[3:6]}-{nanp[6:]}", "+1" + nanp
    if text.startswith("+") and 8 <= len(digits) <= 15:
        return text, "+" + digits
    return None, None


def listed_hours(provenance: Mapping[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(display lines, schema.org openingHours values) from stored provenance; empty when unknown."""
    lines = _string_lines(provenance.get("hours"))
    if lines:
        return lines, ()
    osm = provenance.get("opening_hours")
    if not isinstance(osm, str) or not osm.strip():
        tags = provenance.get("osm", {}).get("tags") if isinstance(provenance.get("osm"), Mapping) else None
        osm = tags.get("opening_hours") if isinstance(tags, Mapping) else None
    if not isinstance(osm, str) or not osm.strip():
        osm = source_opening_hours(provenance)
    if isinstance(osm, str) and osm.strip():
        return osm_hours(osm)
    return (), ()


def source_opening_hours(provenance: Mapping[str, Any]) -> str | None:
    """The ``opening_hours`` value stored on the business's source members (``provenance["sources"]``,
    the Phase 2 layout), or None when no member has one or when members disagree. Members of a
    transient source (Google) are skipped: their content is never stored or shown."""
    sources = provenance.get("sources")
    if not isinstance(sources, Mapping):
        return None
    found: dict[str, str] = {}
    for source in sorted(str(s) for s in sources):
        if source in TRANSIENT_SOURCES:
            continue
        members = sources.get(source)
        for member in members if isinstance(members, list) else ():
            value = member.get("opening_hours") if isinstance(member, Mapping) else None
            if isinstance(value, str) and value.strip():
                found.setdefault(_hours_key(value), " ".join(value.split()))
    return next(iter(found.values())) if len(found) == 1 else None


def _hours_key(value: str) -> str:
    """Comparison form of an opening_hours value (spacing around rules and separators ignored)."""
    return "; ".join(" ".join(rule.split()) for rule in value.split(";") if rule.strip())


def osm_hours(value: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Display lines and schema.org values for an OSM opening_hours string."""
    rules = [" ".join(r.split()) for r in value.split(";") if r.strip()][:_MAX_HOURS_LINES]
    if rules and all(_SIMPLE_RULE.match(r) for r in rules):
        display = tuple(_display_rule(r) for r in rules)
        return display, tuple(rules)
    text = " ".join(value.split())[:_MAX_LINE * 2]
    return ((text,) if text else ()), ()


def _display_rule(rule: str) -> str:
    days, times = rule.split(" ", 1)
    day_text = re.sub(_OSM_DAY, lambda m: _DAY_NAMES[m.group(0)], days).replace("-", "\N{EN DASH}")
    day_text = day_text.replace(",", ", ")
    return f"{day_text}: {times.replace('-', ' ' + chr(0x2013) + ' ')}"


def _string_lines(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, Sequence) or isinstance(value, (bytes, bytearray)):
        return ()
    out = []
    for item in value[:_MAX_HOURS_LINES]:
        if isinstance(item, str):
            text = " ".join(item.split())[:_MAX_LINE]
            if text:
                out.append(text)
    return tuple(out)


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def _tidy_place(value: object) -> str | None:
    text = _clean(value)
    if text and (text.isupper() or text.islower()):
        return text.title()
    return text


def _coord(value: object, limit: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if -limit <= number <= limit else None
