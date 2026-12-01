"""Copy model, per-profession content profiles and the deterministic copy used without an LLM.

The deterministic copy is the default (nothing paid runs unless a key is set) and the fallback
whenever LLM output is rejected, so it has to stand on its own: localized with the city, specific
to the profession, and limited to what the listing supports. Service lists describe what a service
*is*, never how well it is done, and are labelled as drafts the owner confirms.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from wse.sitegen.content import DEFAULT_PALETTE, PALETTE, SERVICES

from ..professions import Family, Profession
from .facts import PreviewFacts

TEMPLATE_SOURCE = "template"


@dataclass(frozen=True, slots=True)
class ServiceItem:
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class FaqItem:
    question: str
    answer: str


@dataclass(frozen=True, slots=True)
class SiteCopy:
    """Page copy. ``source`` is "template" or "<provider>:<model>"; ``rejected`` lists why LLM output
    was discarded when the deterministic copy is a fallback (empty otherwise)."""

    headline: str
    subheadline: str
    about: str
    services: tuple[ServiceItem, ...]
    faqs: tuple[FaqItem, ...]
    source: str = TEMPLATE_SOURCE
    rejected: tuple[str, ...] = field(default=())

    def texts(self) -> list[str]:
        """Every visible string, for claim scanning."""
        out = [self.headline, self.subheadline, self.about]
        for s in self.services:
            out += [s.name, s.description]
        for f in self.faqs:
            out += [f.question, f.answer]
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "headline": self.headline, "subheadline": self.subheadline, "about": self.about,
            "services": [{"name": s.name, "description": s.description} for s in self.services],
            "faqs": [{"question": f.question, "answer": f.answer} for f in self.faqs],
            "source": self.source, "rejected": list(self.rejected),
        }


@dataclass(frozen=True, slots=True)
class Palette:
    """Hex colours; QA checks every text/background pair the templates use for WCAG AA."""

    brand: str
    brand_dark: str
    accent: str
    accent_ink: str


INK = "#16181d"
MUTED = "#4a4f57"
SOFT = "#f3f5f8"
WHITE = "#ffffff"

#: Palettes for professions the legacy engine has none for (the rest reuse wse.sitegen.content.PALETTE).
_OWN_PALETTES: dict[str, tuple[str, str, str, str]] = {
    "dentist": ("#0d6276", "#08404d", "#7fd6c9", INK),
    "restaurant": ("#8f2d10", "#5f1d0a", "#f3b544", INK),
    "auto_repair": ("#24364a", "#141f2b", "#f2a93b", INK),
    "pest_control": ("#4d5a1e", "#333c14", "#e8c547", INK),
    "locksmith": ("#3a3f8f", "#262a63", "#f5c242", INK),
}

_DENTAL_CATEGORIES = (
    ("Checkups and cleanings", "Routine dental exams and teeth cleaning."),
    ("Fillings and restorations", "Treatment for cavities and chipped or worn teeth."),
    ("Crowns and bridges", "Covering damaged teeth and replacing missing ones."),
    ("Gum care", "Checks and treatment for gum health."),
    ("Teeth whitening", "Options for lightening the color of natural teeth."),
    ("Tooth extraction", "Removal of teeth that cannot be saved."),
)
_AUTO_CATEGORIES = (
    ("Diagnostics", "Tracking down warning lights, noises and drivability problems."),
    ("Brakes", "Brake inspection, pads, rotors and fluid."),
    ("Maintenance", "Oil changes, filters, fluids and scheduled service."),
    ("Steering and suspension", "Shocks, struts, alignment-related parts and steering components."),
    ("Heating and air conditioning", "Checks and repairs for the vehicle's climate system."),
    ("Batteries and electrical", "Starting, charging and electrical problems."),
)

#: Hero headline per profession ({place} is "City, Region").
_HEADLINES = {
    "plumber": "Plumbing help in {place}",
    "electrician": "Electrical work in {place}",
    "hvac": "Heating and cooling service in {place}",
    "roofer": "Roof repair and replacement in {place}",
    "general_contractor": "Remodeling and home repairs in {place}",
    "pest_control": "Pest control in {place}",
    "locksmith": "Locksmith service in {place}",
    "landscaper": "Lawn care and landscaping in {place}",
    "painter": "Interior and exterior painting in {place}",
    "cleaner": "Home and office cleaning in {place}",
    "auto_repair": "Car repair and maintenance in {place}",
    "dentist": "Dental care in {place}",
    "restaurant": "A neighborhood restaurant in {place}",
}


@dataclass(frozen=True, slots=True)
class FamilyText:
    """Fixed labels per template family (calls to action, headings, notes)."""

    template: str
    primary: str
    secondary: str
    secondary_href: str
    bar: str
    note: str | None
    services_heading: str
    services_intro: str
    services_note: str
    contact_heading: str


_FAMILY_TEXT: dict[Family, FamilyText] = {
    Family.HOME_SERVICE: FamilyText(
        template="home_service.html.j2", primary="Call now", secondary="See services", secondary_href="#services",
        bar="Call now", note="Urgent problem? Call and describe what is happening.",
        services_heading="Services", services_intro="Common jobs for {plural} in and around {city}.",
        services_note="Draft service list: {name} confirms it before the site goes live.",
        contact_heading="Contact {name}"),
    Family.DENTAL: FamilyText(
        template="dental.html.j2", primary="Call for an appointment", secondary="Dental care",
        secondary_href="#services", bar="Call the office",
        note="New patient? Call the office to ask about appointments.",
        services_heading="Dental care categories",
        services_intro="Categories of care dental practices commonly provide.",
        services_note="{name} confirms which of these categories apply before the site goes live.",
        contact_heading="Contact {name}"),
    Family.RESTAURANT: FamilyText(
        template="restaurant.html.j2", primary="Call", secondary="Find us", secondary_href="#location",
        bar="Call", note="Call ahead to check tables and opening times.",
        services_heading="", services_intro="", services_note="", contact_heading="Visit or call {name}"),
    Family.AUTO: FamilyText(
        template="auto.html.j2", primary="Call to book a visit", secondary="See services",
        secondary_href="#services", bar="Call the shop",
        note="Warning light on? Call and describe what the car is doing.",
        services_heading="Service categories",
        services_intro="Common repair and maintenance work for cars and light trucks.",
        services_note="Draft service list: {name} confirms it before the site goes live.",
        contact_heading="Contact {name}"),
    Family.GENERIC: FamilyText(
        template="generic.html.j2", primary="Call", secondary="Contact details", secondary_href="#contact",
        bar="Call now", note=None, services_heading="Services", services_intro="What {name} can help with.",
        services_note="Draft service list: {name} confirms it before the site goes live.",
        contact_heading="Contact {name}"),
}


def family_text(family: Family) -> FamilyText:
    return _FAMILY_TEXT.get(family, _FAMILY_TEXT[Family.GENERIC])


def palette_for(profession: Profession) -> Palette:
    raw = _OWN_PALETTES.get(profession.key)
    if raw is None and profession.engine_trade:
        raw = PALETTE.get(profession.engine_trade)
    brand, dark, accent, accent_ink = raw or DEFAULT_PALETTE
    return Palette(brand=brand, brand_dark=dark, accent=accent, accent_ink=accent_ink)


def service_catalog(profession: Profession) -> tuple[ServiceItem, ...]:
    """The draft service categories a preview may list for this profession."""
    if profession.family is Family.RESTAURANT:
        return ()
    if profession.family is Family.DENTAL:
        return tuple(ServiceItem(n, d) for n, d in _DENTAL_CATEGORIES)
    if profession.family is Family.AUTO:
        return tuple(ServiceItem(n, d) for n, d in _AUTO_CATEGORIES)
    rows = SERVICES.get(profession.engine_trade or "", []) if profession.engine_trade else []
    return tuple(ServiceItem(str(r["name"]), str(r["summary"])) for r in rows)


def services_phrase(items: tuple[ServiceItem, ...], limit: int = 3) -> str:
    names = [s.name.lower() for s in items[:limit]]
    if not names:
        return ""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def deterministic_copy(facts: PreviewFacts, *, rejected: tuple[str, ...] = ()) -> SiteCopy:
    """Fact-only copy for any profession; the default and the fallback for rejected LLM output."""
    p = facts.profession
    name = facts.name
    city = facts.city or "your area"
    place = facts.place or "your area"
    label = p.label.lower()
    services = service_catalog(p)
    phrase = services_phrase(services)
    contact = _contact_phrase(facts)
    headline = _HEADLINES.get(p.key, "{label} in {place}").format(place=place, label=p.label)

    if p.family is Family.HOME_SERVICE:
        sub = f"Call {name} about {phrase} in and around {city}." if phrase else f"Call {name} in {city}."
        about = (f"{name} is a {label} in {place}. To ask about {phrase or 'a job'}, {contact} and describe "
                 f"what you need. Timing and details for each job are agreed directly with {name}.")
    elif p.family is Family.DENTAL:
        sub = f"Contact {name} to ask about appointments and dental care in {city}."
        about = (f"{name} is a dental practice in {place}. To ask about a visit or about the kinds of care "
                 f"listed on this page, {contact}.")
    elif p.family is Family.RESTAURANT:
        sub = f"Find {name} in {city}: opening hours, location and how to get in touch."
        about = (f"{name} is a restaurant in {place}. To check opening times or ask about a table, {contact}.")
    elif p.family is Family.AUTO:
        sub = f"Contact {name} about diagnostics, brakes and maintenance for your car in {city}."
        about = (f"{name} is an auto repair shop in {place}. {_cap(contact)} to describe the problem with your "
                 f"vehicle and arrange a time to bring it in.")
    else:
        sub = f"Contact {name} in {city} to ask how they can help."
        about = f"{name} is a {label} in {place}. To ask a question or arrange a visit, {contact}."

    return SiteCopy(headline=headline, subheadline=sub, about=about, services=services,
                    faqs=_faqs(facts, services), source=TEMPLATE_SOURCE, rejected=rejected)


def _contact_phrase(facts: PreviewFacts) -> str:
    if facts.phone_display and facts.email:
        return f"call {facts.phone_display} or email {facts.email}"
    if facts.phone_display:
        return f"call {facts.phone_display}"
    if facts.email:
        return f"email {facts.email}"
    return "get in touch using the details on this page"


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _faqs(facts: PreviewFacts, services: tuple[ServiceItem, ...]) -> tuple[FaqItem, ...]:
    name = facts.name
    p = facts.profession
    contact = _contact_phrase(facts)
    items = [FaqItem(f"How do I contact {name}?", _cap(contact) + ".")]
    if facts.street and facts.address_line:
        items.append(FaqItem(f"Where is {name}?", f"{name} is at {facts.address_line}."))
    elif facts.place:
        items.append(FaqItem(f"Where is {name}?", f"{name} is in {facts.place}. {_cap(contact)} for directions."))
    if facts.hours:
        items.append(FaqItem(f"When is {name} open?", "Listed hours: " + "; ".join(facts.hours) + "."))
    else:
        items.append(FaqItem(f"When is {name} open?",
                             f"Opening hours are not listed yet. {_cap(contact)} to check before you visit."))
    if p.family is Family.HOME_SERVICE and services:
        items.append(FaqItem(f"Can {name} help with my job?",
                             f"This page lists common jobs for {p.plural}, such as {services_phrase(services)}. "
                             f"{_cap(contact)} to check whether {name} can take on yours."))
    elif p.family is Family.DENTAL:
        items.append(FaqItem(f"Can I book a first visit at {name}?",
                             f"{_cap(contact)} to ask about appointments for new patients."))
    elif p.family is Family.RESTAURANT:
        items.append(FaqItem("Can I see the menu?",
                             f"The menu is added to this page before the site goes live. Until then, {contact} "
                             f"to ask what is on the menu."))
    elif p.family is Family.AUTO:
        items.append(FaqItem(f"How do I book my car in at {name}?",
                             f"{_cap(contact)}, describe the problem and ask when you can bring the car in."))
    return tuple(items)
