"""Central configuration. No secrets: credentials are read from the environment only."""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OVERTURE_RELEASE = "2026-11-18.0"
CC_GRAPH = "cc-main-2026-sep-oct-nov"
USER_AGENT = "WSEBot/1.0 (website quality research; honors robots.txt)"

# Approximate metro bounding boxes (west, south, east, north); not municipal limits.
MARKETS: dict[str, tuple[float, float, float, float]] = {
    "columbus": (-83.25, 39.80, -82.75, 40.20),
    "cleveland": (-82.10, 41.25, -81.30, 41.67),
    "cincinnati": (-84.85, 39.00, -84.20, 39.40),
    "dayton": (-84.45, 39.55, -83.95, 39.95),
    "toledo": (-84.00, 41.45, -83.30, 41.85),
    "akron_canton": (-81.85, 40.65, -81.10, 41.25),
}

# Trade groups keyed by exact Overture taxonomy categories (primary first, then alternates).
TRADE_CATEGORIES: dict[str, frozenset[str]] = {
    "plumbing": frozenset({"plumbing", "septic_service", "water_heater_installation_repair"}),
    "electrical": frozenset({"electrician"}),
    "hvac": frozenset({"hvac_service", "air_duct_cleaning_service"}),
    "roofing": frozenset({"roofing", "gutter_service", "siding"}),
    "landscaping": frozenset({"landscaping", "lawn_service", "tree_service"}),
    "cleaning": frozenset({"home_cleaning", "cleaning_service", "carpet_cleaning", "office_cleaning",
                           "window_washing", "pressure_washing"}),
    "painting": frozenset({"painting"}),
    "general_contractor": frozenset({
        "contractor", "home_service", "handyman", "carpenter", "drywall_service", "masonry_concrete",
        "masonry_contractor", "flooring_contractor", "paving_contractor", "excavation_service",
        "insulation_installation", "kitchen_remodeling", "bathroom_remodeling",
        "altering_and_remodeling_contractor", "demolition_service", "windows_installation",
        "countertop_installation", "fence_and_gate_sales_service", "foundation_repair",
        "waterproofing", "building_contractor", "deck_and_railing_sales_service"}),
    "pest_control": frozenset({"pest_control_service"}),
    "garage_door": frozenset({"garage_door_service"}),
    "locksmith": frozenset({"key_and_locksmith"}),
    "appliance_repair": frozenset({"appliance_repair_service"}),
    "auto_service": frozenset({"auto_body_shop", "towing_service", "auto_glass_service", "car_window_tinting"}),
    "pool_service": frozenset({"pool_cleaning", "pool_and_hot_tub_service"}),
    "junk_removal": frozenset({"junk_removal_and_hauling"}),
    "chimney": frozenset({"chimney_sweep", "chimney_service"}),
}
CATEGORY_TO_TRADE = {c: t for t, cats in TRADE_CATEGORIES.items() for c in cats}

# Words that indicate the trade on a page / in a domain label. Used for identity checks only.
TRADE_WORDS: dict[str, frozenset[str]] = {
    "plumbing": frozenset("plumbing plumber plumbers drain drains sewer septic rooter".split()),
    "electrical": frozenset("electric electrical electrician electricians wiring".split()),
    "hvac": frozenset("hvac heating cooling furnace air conditioning comfort mechanical ductwork".split()),
    "roofing": frozenset("roofing roofer roofers roof roofs gutter gutters siding exteriors".split()),
    "landscaping": frozenset("landscaping landscape landscapes lawn lawncare tree trees mowing outdoor".split()),
    "cleaning": frozenset("cleaning cleaners clean maid maids janitorial carpet washing".split()),
    "painting": frozenset("painting painters painter paint".split()),
    "general_contractor": frozenset(("construction contracting contractor contractors builders building "
                                     "remodeling renovation renovations handyman carpentry concrete masonry "
                                     "flooring paving excavating excavation insulation drywall fence fencing "
                                     "windows homes improvement restoration").split()),
    "pest_control": frozenset("pest pests exterminating exterminator termite termites".split()),
    "garage_door": frozenset("garage door doors overhead".split()),
    "locksmith": frozenset("locksmith locksmiths lock locks keys".split()),
    "appliance_repair": frozenset("appliance appliances repair".split()),
    "auto_service": frozenset("auto body collision towing tow glass automotive tint tinting".split()),
    "pool_service": frozenset("pool pools spa spas".split()),
    "junk_removal": frozenset("junk hauling removal".split()),
    "chimney": frozenset("chimney chimneys sweep".split()),
}

LEGAL_WORDS = frozenset("llc inc corp corporation ltd co company incorporated pllc lp llp".split())
STOP_WORDS = frozenset("the and of a an at in on for by".split())
GENERIC_BUSINESS_WORDS = frozenset((
    "service services solutions pro pros professional professionals group enterprises enterprise "
    "home homes residential commercial repair repairs installation contractor contractors llc inc "
    "co company specialists experts express quality best affordable reliable local").split())

FREE_MAIL = frozenset({
    "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "aol.com", "proton.me",
    "protonmail.com", "live.com", "msn.com", "att.net", "sbcglobal.net", "spectrum.net", "comcast.net",
    "ymail.com", "me.com", "mac.com", "bellsouth.net", "verizon.net", "charter.net", "frontier.com",
    "roadrunner.com", "rocketmail.com", "windstream.net", "zoho.com", "gmx.com", "mail.com", "cox.net",
    "wowway.com", "woh.rr.com", "neo.rr.com", "columbus.rr.com", "cinci.rr.com", "fuse.net", "embarqmail.com",
})

# Directory, marketplace, social and builder-subdomain hosts are never first-party websites.
DIRECTORY_HOSTS = frozenset({
    "facebook.com", "instagram.com", "linkedin.com", "yelp.com", "bbb.org", "yellowpages.com", "angi.com",
    "angieslist.com", "homeadvisor.com", "thumbtack.com", "google.com", "goo.gl", "g.page",
    "maps.google.com", "bing.com", "mapquest.com", "nextdoor.com", "chamberofcommerce.com", "manta.com",
    "superpages.com", "buildzoom.com", "houzz.com", "porch.com", "twitter.com", "x.com", "tiktok.com",
    "youtube.com", "pinterest.com", "alignable.com", "birdeye.com", "dandb.com", "bizapedia.com",
    "opencorporates.com", "yellowbook.com", "citysearch.com", "merchantcircle.com", "networx.com",
    "fixr.com", "expertise.com", "threebestrated.com", "linktr.ee",
})
SOCIAL_HOSTS = frozenset({"facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
                          "tiktok.com", "youtube.com", "nextdoor.com", "pinterest.com"})

# Website builders that host customer sites on subdomains (name.platform.tld).
BUILDER_PLATFORMS = ("ueniweb.com", "jobbersites.com", "wixsite.com", "godaddysites.com", "square.site",
                     "weebly.com", "squarespace.com", "webflow.io", "mystrikingly.com", "carrd.co", "site123.me",
                     "yolasite.com", "webs.com", "jimdosite.com", "wordpress.com", "blogspot.com", "vpweb.com",
                     "webstarts.com", "zohosites.com", "hibustudio.com", "business.site", "my.canva.site", "durablesites.com",
                     "wixstudio.com", "framer.website", "netlify.app", "github.io", "hostinger-sites.com", "builderallwp.com")
# National franchise systems: local units' web presence is controlled by the franchisor.
FRANCHISE_NAMES = ("molly maid", "merry maids", "the maids", "maidpro", "roto rooter", "mr rooter", "servpro",
                   "servicemaster", "chem dry", "two men and a truck", "1 800 got junk", "college hunks",
                   "mr handyman", "mr electric", "mr appliance", "mosquito joe", "terminix", "orkin", "aire serv",
                   "one hour heating", "benjamin franklin plumbing", "grounds guys", "window genie",
                   "dryer vent wizard", "glass doctor", "precision garage door", "budget blinds", "certapro",
                   "five star painting", "weed man", "lawn doctor", "trugreen", "pop a lock", "handyman connection",
                   "mr sparky", "abc home", "puroclean", "paul davis", "belfor", "rainbow restoration", "re bath",
                   "bath fitter", "kitchen tune up", "sir grout", "stanley steemer", "zerorez", "jan pro", "coverall")
# Overture categories too generic to trust on their own: the name must corroborate a trade.
GENERIC_CATEGORIES = frozenset({"contractor", "home_service", "building_contractor", "cleaning_service"})
# Name tokens that indicate a business is not a home-service trade (audit-derived).
NON_TRADE_WORDS = frozenset((
    "learning school academy preschool daycare childcare child children kids church ministry ministries "
    "insurance realty realtor realtors bank credit salon spa nails barber boutique jewelry jewelers stones "
    "inspection inspections inspector surveying surveyor surveyors vacuum vacuums staffing consulting "
    "consultants law attorney attorneys dental clinic medical pharmacy restaurant cafe grill pizza "
    "technologies technology software marketing media studio photography rental rentals supply supplies "
    "wholesale distributor distributors manufacturing industries apartments properties property management "
    "storage trucking logistics freight").split())

DOMAIN_TLDS = ("com", "net", "org", "us", "biz", "info", "co", "pro", "services", "plumbing",
               "repair", "contractors", "construction", "company", "llc", "site", "online",
               "website", "solutions", "builders", "energy", "expert", "works", "tech")


def data_dir() -> Path:
    return Path(os.environ.get("WSE_DATA_DIR", ROOT / "data")).expanduser()


def db_path() -> Path:
    return Path(os.environ.get("WSE_DB", data_dir() / "wse.sqlite3")).expanduser()


def in_ci() -> bool:
    return os.environ.get("GITHUB_ACTIONS", "").lower() == "true" or os.environ.get("CI", "").lower() == "true"


DEFAULT_SETTINGS = {
    "operator": {
        "business_name": "", "postal_address": "", "reply_email": "", "website": "",
        "_comment": "Required before any outreach leaves sandbox: CAN-SPAM identification and address.",
    },
    "pricing": {
        "currency": "usd",
        "offers": {
            "starter": {"setup_cents": 49900, "monthly_cents": 0, "label": "Launch site",
                        "includes": "the finished site, yours to keep"},
            "growth": {"setup_cents": 99900, "monthly_cents": 4900, "label": "Site + hosting & updates",
                       "includes": "hosting and updates; cancel the monthly part any time"},
            "care": {"setup_cents": 0, "monthly_cents": 9900, "label": "Managed site, no setup fee",
                     "includes": "hosting and small changes whenever you need them; cancel any time"},
        },
        "experiment": {"name": "offer_v1", "arms": ["starter", "growth", "care"]},
    },
    "outreach": {
        "mode": "sandbox", "daily_cap": 25, "followups_days": [4, 10], "max_touches": 3,
        "channels_allowed": ["email", "postal", "manual_call"],
        "_comment_absence": "Absence claims ('no website found') go out only for leads an independent audit confirmed.",
        "require_independent_absence_check": True,
    },
    "fetch": {"workers": 64, "per_host_interval_s": 1.0, "timeout_s": 6, "max_html_bytes": 1_500_000},
    "scoring": {"value_by_trade_usd": {}},
}


@lru_cache(maxsize=1)
def settings() -> dict:
    """Merge committed defaults with an optional private override file (never committed)."""
    merged = json.loads(json.dumps(DEFAULT_SETTINGS))
    path = Path(os.environ.get("WSE_SETTINGS", data_dir() / "settings.json"))
    if path.is_file():
        override = json.loads(path.read_text(encoding="utf-8"))
        _deep_merge(merged, override)
    return merged


def _deep_merge(base: dict, extra: dict) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
