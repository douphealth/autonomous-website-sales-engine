"""Content model for generated sites.

Every factual statement about the business comes from verified listing fields
(name, phone, locality, category, optional email/street). Service descriptions
explain what a service *is*; they are presented as a draft list the owner must
confirm. Nothing here asserts reviews, ratings, licenses, insurance, years in
business, awards, prices or guarantees.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

S = dict  # service: {slug, name, summary, details:[...]} -- generic, descriptive only

SERVICES: dict[str, list[S]] = {
    "plumbing": [
        S(slug="drain-cleaning", name="Drain cleaning", summary="Clearing slow or blocked sink, tub, floor and main drains.",
          details=["Kitchen and bathroom drains", "Main sewer line blockages", "Floor and laundry drains"]),
        S(slug="water-heaters", name="Water heaters", summary="Repair and replacement of tank and tankless water heaters.",
          details=["No hot water or not enough", "Leaking tanks and valves", "Replacement options"]),
        S(slug="leak-repair", name="Leak repair", summary="Finding and fixing leaking pipes, fixtures and supply lines.",
          details=["Dripping faucets and fixtures", "Pipe leaks", "Running toilets"]),
        S(slug="fixtures", name="Fixture installation", summary="Installing sinks, faucets, toilets, disposals and more.",
          details=["Faucets and sinks", "Toilets", "Garbage disposals"]),
    ],
    "electrical": [
        S(slug="repairs", name="Electrical repairs", summary="Troubleshooting outlets, switches, breakers and wiring problems.",
          details=["Dead outlets and switches", "Tripping breakers", "Flickering lights"]),
        S(slug="panels", name="Panel upgrades", summary="Service panel replacement and capacity upgrades.",
          details=["Panel replacement", "Breaker additions", "Service upgrades"]),
        S(slug="lighting", name="Lighting", summary="Indoor and outdoor lighting installation.",
          details=["Recessed lighting", "Ceiling fans and fixtures", "Exterior lighting"]),
        S(slug="ev-chargers", name="EV charger installation", summary="Dedicated circuits for home electric-vehicle chargers.",
          details=["Level 2 charger circuits", "Garage outlets", "Load evaluation"]),
    ],
    "hvac": [
        S(slug="furnace", name="Furnace service", summary="Furnace repair, maintenance and replacement.",
          details=["No heat calls", "Seasonal tune-ups", "Replacement options"]),
        S(slug="air-conditioning", name="Air conditioning", summary="AC repair, maintenance and installation.",
          details=["Not cooling", "Seasonal maintenance", "New system installation"]),
        S(slug="heat-pumps", name="Heat pumps", summary="Heat pump service and installation.",
          details=["Repairs", "Maintenance", "Installation"]),
        S(slug="indoor-air", name="Indoor air quality", summary="Filtration, humidity and ventilation improvements.",
          details=["Filtration upgrades", "Humidifiers and dehumidifiers", "Ventilation"]),
    ],
    "roofing": [
        S(slug="roof-repair", name="Roof repair", summary="Fixing leaks, damaged shingles and flashing.",
          details=["Leak repair", "Shingle replacement", "Flashing and vents"]),
        S(slug="roof-replacement", name="Roof replacement", summary="Full tear-off and replacement of residential roofs.",
          details=["Asphalt shingle roofs", "Underlayment and ventilation", "Clean-up and haul-away"]),
        S(slug="gutters", name="Gutters", summary="Gutter installation, repair and guards.",
          details=["Seamless gutters", "Downspouts", "Gutter guards"]),
        S(slug="inspections", name="Roof inspections", summary="Condition checks after storms or before a sale.",
          details=["Storm damage checks", "Pre-sale inspections", "Maintenance plans"]),
    ],
    "landscaping": [
        S(slug="lawn-care", name="Lawn care", summary="Mowing, edging and seasonal lawn maintenance.",
          details=["Weekly mowing", "Edging and trimming", "Seasonal clean-ups"]),
        S(slug="landscape-design", name="Landscape installation", summary="Planting beds, shrubs, mulch and hardscape features.",
          details=["Planting and beds", "Mulch and stone", "Patios and walkways"]),
        S(slug="tree-shrub", name="Tree and shrub care", summary="Pruning, trimming and removal.",
          details=["Pruning", "Shrub trimming", "Removal"]),
        S(slug="cleanups", name="Seasonal clean-ups", summary="Spring and fall yard clean-up and leaf removal.",
          details=["Leaf removal", "Bed clean-up", "Debris haul-away"]),
    ],
    "cleaning": [
        S(slug="house-cleaning", name="House cleaning", summary="Recurring and one-time home cleaning.",
          details=["Weekly or bi-weekly visits", "One-time deep cleans", "Kitchens and bathrooms"]),
        S(slug="move-cleaning", name="Move-in / move-out cleaning", summary="Detailed cleaning between occupants.",
          details=["Empty-home cleaning", "Appliances and cabinets", "Floors and baseboards"]),
        S(slug="carpet", name="Carpet and upholstery", summary="Carpet, rug and upholstery cleaning.",
          details=["Carpets", "Area rugs", "Upholstery"]),
        S(slug="commercial", name="Commercial cleaning", summary="Office and commercial space cleaning.",
          details=["Offices", "Common areas", "After-hours service"]),
    ],
    "painting": [
        S(slug="interior", name="Interior painting", summary="Walls, ceilings, trim and cabinets.",
          details=["Walls and ceilings", "Trim and doors", "Cabinets"]),
        S(slug="exterior", name="Exterior painting", summary="Siding, trim, decks and fences.",
          details=["Siding", "Trim and shutters", "Decks and fences"]),
        S(slug="prep", name="Surface preparation", summary="Patching, sanding and priming before paint.",
          details=["Drywall patching", "Scraping and sanding", "Priming"]),
    ],
    "general_contractor": [
        S(slug="remodeling", name="Remodeling", summary="Kitchen, bathroom and whole-room remodeling.",
          details=["Kitchens", "Bathrooms", "Basements"]),
        S(slug="repairs", name="Home repairs", summary="Repairs to drywall, doors, trim, decks and more.",
          details=["Drywall", "Doors and trim", "Decks"]),
        S(slug="additions", name="Additions and renovations", summary="Structural renovations and additions.",
          details=["Room additions", "Layout changes", "Permitting coordination"]),
        S(slug="exteriors", name="Exterior projects", summary="Siding, windows, concrete and outdoor projects.",
          details=["Siding and windows", "Concrete", "Fences and decks"]),
    ],
    "pest_control": [
        S(slug="general-pest", name="General pest control", summary="Treatment for ants, spiders, roaches and more.",
          details=["Ants", "Spiders", "Roaches"]),
        S(slug="rodents", name="Rodent control", summary="Mouse and rat control and exclusion.",
          details=["Inspection", "Exclusion", "Monitoring"]),
        S(slug="termites", name="Termite treatment", summary="Termite inspection and treatment.",
          details=["Inspections", "Treatment", "Prevention"]),
    ],
    "garage_door": [
        S(slug="repair", name="Garage door repair", summary="Springs, openers, cables and tracks.",
          details=["Broken springs", "Opener problems", "Off-track doors"]),
        S(slug="installation", name="New garage doors", summary="Garage door replacement and installation.",
          details=["Door replacement", "Openers", "Weather seals"]),
    ],
    "locksmith": [
        S(slug="lockouts", name="Lockouts", summary="Home, business and vehicle lockout service.",
          details=["Home lockouts", "Business lockouts", "Vehicle lockouts"]),
        S(slug="rekey", name="Rekeying and lock changes", summary="Rekeying, lock replacement and upgrades.",
          details=["Rekeying", "Deadbolts", "High-security locks"]),
        S(slug="keys", name="Key services", summary="Key cutting and replacement.",
          details=["Key cutting", "Car keys", "Master key systems"]),
    ],
    "appliance_repair": [
        S(slug="kitchen", name="Kitchen appliance repair", summary="Refrigerators, ranges, ovens and dishwashers.",
          details=["Refrigerators", "Ranges and ovens", "Dishwashers"]),
        S(slug="laundry", name="Laundry appliance repair", summary="Washer and dryer repair.",
          details=["Washers", "Dryers", "Stacked units"]),
    ],
    "auto_service": [
        S(slug="repairs", name="Auto repair", summary="Diagnosis and repair for cars and light trucks.",
          details=["Diagnostics", "Brakes", "Maintenance"]),
        S(slug="body", name="Body and collision", summary="Collision repair, dents and paint.",
          details=["Collision repair", "Dent repair", "Paint"]),
        S(slug="towing", name="Towing and roadside", summary="Towing and roadside assistance.",
          details=["Local towing", "Jump starts", "Lockouts"]),
    ],
    "pool_service": [
        S(slug="cleaning", name="Pool cleaning", summary="Routine pool cleaning and chemical balancing.",
          details=["Weekly service", "Chemical balancing", "Filter cleaning"]),
        S(slug="openings", name="Openings and closings", summary="Seasonal pool opening and winterizing.",
          details=["Spring openings", "Winterizing", "Cover service"]),
    ],
    "junk_removal": [
        S(slug="junk-removal", name="Junk removal", summary="Furniture, appliance and debris removal.",
          details=["Furniture", "Appliances", "Construction debris"]),
        S(slug="cleanouts", name="Clean-outs", summary="Garage, basement and estate clean-outs.",
          details=["Garages", "Basements", "Estates"]),
    ],
    "chimney": [
        S(slug="sweeping", name="Chimney sweeping", summary="Chimney and fireplace cleaning.",
          details=["Fireplace chimneys", "Wood stoves", "Creosote removal"]),
        S(slug="inspection", name="Chimney inspection", summary="Chimney condition inspections.",
          details=["Annual inspections", "Caps and crowns", "Liners"]),
    ],
}

TRADE_LABEL = {
    "plumbing": "Plumbing", "electrical": "Electrical", "hvac": "Heating & Cooling", "roofing": "Roofing",
    "landscaping": "Landscaping", "cleaning": "Cleaning", "painting": "Painting",
    "general_contractor": "Contracting", "pest_control": "Pest Control", "garage_door": "Garage Doors",
    "locksmith": "Locksmith", "appliance_repair": "Appliance Repair", "auto_service": "Auto Service",
    "pool_service": "Pool Service", "junk_removal": "Junk Removal", "chimney": "Chimney Service",
}
SCHEMA_TYPE = {
    "plumbing": "Plumber", "electrical": "Electrician", "hvac": "HVACBusiness", "roofing": "RoofingContractor",
    "painting": "HousePainter", "locksmith": "Locksmith", "general_contractor": "GeneralContractor",
    "auto_service": "AutoRepair", "cleaning": "HomeAndConstructionBusiness",
}
PALETTE = {  # (primary, primary_dark, accent, accent_text) -- all checked for WCAG AA in QA
    "plumbing": ("#0b5ea8", "#083f72", "#ffb81c", "#1a1a1a"), "electrical": ("#1f3a93", "#14275f", "#ffc531", "#1a1a1a"),
    "hvac": ("#0f6e78", "#0a4a51", "#ff8a3d", "#1a1a1a"), "roofing": ("#7a2e1d", "#521f14", "#f2b134", "#1a1a1a"),
    "landscaping": ("#2f6b2f", "#1f481f", "#e7c548", "#1a1a1a"), "cleaning": ("#0a6c8f", "#074a62", "#8de0c8", "#1a1a1a"),
    "painting": ("#5b2a86", "#3d1c5a", "#ffcf56", "#1a1a1a"), "general_contractor": ("#3b4a5a", "#26303b", "#f29e38", "#1a1a1a"),
}
DEFAULT_PALETTE = ("#1d4e89", "#123257", "#f6ae2d", "#1a1a1a")


@dataclass
class SiteFacts:
    business_id: str
    name: str
    trade: str
    category: str
    phone: str
    phone_digits: str
    city: str
    region: str
    postcode: str = ""
    street: str = ""
    email: str = ""
    lat: float | None = None
    lon: float | None = None
    facts_source: str = "public business listing (Overture Maps)"
    services: list = field(default_factory=list)


def format_phone(digits: str) -> str:
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}" if len(digits) == 10 else digits


def display_name(name: str) -> str:
    """Tidy casing only when the listing is all-caps or all-lowercase; never rewrite words."""
    if name.isupper() or name.islower():
        small = {"and", "of", "the", "llc", "inc"}
        parts = re.split(r"(\s+)", name.lower())
        out = []
        for i, p in enumerate(parts):
            if p.strip() and (i == 0 or p not in small):
                p = p.upper() if p in ("llc", "inc") else p[:1].upper() + p[1:]
            out.append(p)
        return "".join(out)
    return name


def facts_from_business(b: dict) -> SiteFacts:
    digits = b.get("phone_key") or ""
    trade = b["trade"]
    return SiteFacts(business_id=b["id"], name=display_name(b["name"].strip()), trade=trade, category=b["category"],
                     phone=format_phone(digits), phone_digits=digits, city=(b.get("city") or "").title(),
                     region=b.get("region") or "OH", postcode=b.get("postcode") or "", street=b.get("street") or "",
                     email=(b.get("email") or "") if b.get("email_domain") or b.get("email") else "",
                     lat=b.get("lat"), lon=b.get("lon"), services=SERVICES.get(trade, SERVICES["general_contractor"]))
