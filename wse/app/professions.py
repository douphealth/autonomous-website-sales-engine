"""Profession registry shared by every campaign-app phase.

The keys here are the contract between discovery (source mappings live in
``taxonomy.py``), verification and scoring, preview templates and outreach.
Add a profession here first, then its source mappings and template family.

``value_tier`` is a relative 1-5 weight of what a new website is typically
worth to a business in that trade (emergency, high-ticket home services rank
highest). It is a documented heuristic for ranking, not a revenue estimate.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType


class Family(StrEnum):
    """Preview template family."""

    HOME_SERVICE = "home_service"
    RESTAURANT = "restaurant"
    DENTAL = "dental"
    AUTO = "auto"
    GENERIC = "generic"


@dataclass(frozen=True, slots=True)
class Profession:
    key: str
    label: str
    plural: str
    family: Family
    schema_type: str
    engine_trade: str | None
    value_tier: int
    aliases: tuple[str, ...] = ()


_ALL = (
    Profession("plumber", "Plumber", "plumbers", Family.HOME_SERVICE, "Plumber", "plumbing", 5,
               ("plumbing", "plumbers", "drain cleaning", "sewer")),
    Profession("electrician", "Electrician", "electricians", Family.HOME_SERVICE, "Electrician", "electrical", 5,
               ("electrical", "electricians", "electric")),
    Profession("hvac", "HVAC contractor", "HVAC contractors", Family.HOME_SERVICE, "HVACBusiness", "hvac", 5,
               ("heating", "air conditioning", "ac repair", "furnace", "heating and cooling")),
    Profession("roofer", "Roofer", "roofers", Family.HOME_SERVICE, "RoofingContractor", "roofing", 5,
               ("roofing", "roofers", "roof repair")),
    Profession("general_contractor", "General contractor", "general contractors", Family.HOME_SERVICE,
               "GeneralContractor", "general_contractor", 4,
               ("contractor", "remodeling", "remodeler", "handyman", "construction")),
    Profession("auto_repair", "Auto repair shop", "auto repair shops", Family.AUTO, "AutoRepair", "auto_service", 4,
               ("auto repair", "mechanic", "car repair", "auto body", "body shop", "auto shop")),
    Profession("dentist", "Dentist", "dentists", Family.DENTAL, "Dentist", None, 4,
               ("dental", "dentists", "dental office", "dental clinic")),
    Profession("pest_control", "Pest control", "pest control companies", Family.HOME_SERVICE,
               "HomeAndConstructionBusiness", "pest_control", 3, ("exterminator", "pest")),
    Profession("locksmith", "Locksmith", "locksmiths", Family.HOME_SERVICE, "Locksmith", "locksmith", 3,
               ("locksmiths", "lockout")),
    Profession("landscaper", "Landscaper", "landscapers", Family.HOME_SERVICE, "HomeAndConstructionBusiness",
               "landscaping", 3, ("landscaping", "lawn care", "lawn service", "tree service")),
    Profession("painter", "Painter", "painters", Family.HOME_SERVICE, "HousePainter", "painting", 3,
               ("painting", "painters", "house painter")),
    Profession("cleaner", "Cleaning service", "cleaning services", Family.HOME_SERVICE,
               "HomeAndConstructionBusiness", "cleaning", 2,
               ("cleaning", "cleaners", "house cleaning", "maid service", "janitorial")),
    Profession("restaurant", "Restaurant", "restaurants", Family.RESTAURANT, "Restaurant", None, 2,
               ("restaurants", "diner", "cafe", "eatery", "food")),
)

PROFESSIONS: Mapping[str, Profession] = MappingProxyType({p.key: p for p in _ALL})
KEYS: tuple[str, ...] = tuple(PROFESSIONS)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


_LOOKUP: Mapping[str, str] = MappingProxyType({
    _norm(name): p.key
    for p in _ALL
    for name in (p.key, p.key.replace("_", " "), p.label, p.plural, *p.aliases)
})


def get(key: str) -> Profession:
    """Profession by exact key; raises KeyError for unknown keys."""
    return PROFESSIONS[key]


def resolve(text: str) -> Profession | None:
    """Profession for free text such as "Plumbers", "auto repair" or "HVAC"; None if unknown."""
    norm = _norm(text)
    if not norm:
        return None
    if norm in _LOOKUP:
        return PROFESSIONS[_LOOKUP[norm]]
    singular = norm[:-1] if norm.endswith("s") else norm
    key = _LOOKUP.get(singular)
    return PROFESSIONS[key] if key else None
