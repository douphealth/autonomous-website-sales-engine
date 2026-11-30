"""Unsupported-claim detection shared by the copywriter's output validation and page QA.

A preview may only state what the listing supports. The scan reuses the legacy engine's
banned-claim pattern (:data:`wse.sitegen.qa.BANNED`: reviews, ratings, licences, guarantees,
tenure ...) and adds the categories an LLM tends to invent (:data:`EXTRA_CLAIMS`): prices, fees and
free offers, availability and response times, credentials, superlatives, ownership, staff, crews and
vehicles, payment methods, service areas beyond the listed city, menu and cuisine claims, and dental
treatments outside the draft categories.

How verified facts are kept out of the scan (:func:`without_facts`):

* whole fact strings (business name, street, city, "City, Region", the address line, the listed
  phone and email, each listed hours line ...) are blanked, case-insensitively and only on word
  boundaries, so "24/7 Locksmith LLC" or "100 Main St" never count as claims while a short fact
  can never cut a claim word apart (a region "IN" must not turn "insured" into "sured"). Short single
  tokens such as the region code or the postcode are never blanked on their own (see
  :meth:`PreviewFacts.fact_strings`);
* the listed phone number in another common format ("614-555-0101") and clock times that appear in
  the listed hours ("8:00 AM" for "08:00") are blanked too.

Whatever digit is left after that is an unsupported number: a number is allowed only inside a
verbatim fact, never because the same digits happen to occur in the street, postcode or hours. Day
names are allowed only for days the listed hours mention.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

from wse.sitegen.qa import BANNED

from .content import ServiceItem, SiteCopy
from .facts import PreviewFacts

_CLAIM_FAMILIES: tuple[str, ...] = (
    # prices, fees and offers
    r"[$€£]\s*\d", r"\d\s*%",
    r"\b(?:prices?|pricing|priced|cheap\w*|affordabl\w*|inexpensive|discount\w*|deals?|coupons?|offers?|promo\w*|"
    r"financ\w*|low[- ]cost|no[- ]cost|cost[- ]effective|competitive\w*|budget[- ]friendly|no[- ]obligation|"
    r"complimentary|fees?|charges?|charged|no[- ]charge|call[- ]?outs?|flat[- ]rates?|rates?|up[- ]?front|"
    r"transparent|hidden|save|savings|value)\b",
    r"\bfree\b(?![- ]preview)",
    # tenure
    r"\b(?:years?|decades?|generations?|established|founded|since|oldest|veteran\w*|long[- ]standing|longtime|"
    r"heritage|history|tradition\w*)\b",
    # reputation
    r"\b(?:ratings?|rated|stars?|reviews?|reviewed|testimonials?|five[- ]star|top[- ]rated|highly[- ]rated|awards?|"
    r"award[- ]winning|voted|recommended|recommendations?|reputation|renowned|famous|popular|favou?rite|beloved|"
    r"known for|word of mouth|referrals?)\b",
    # credentials
    r"\b(?:licen[cs]\w*|insured|insurance|bonded|certif\w*|accredit\w*|qualified|trained|training|master|"
    r"board[- ]certified|bbb|registered|permit\w*|code[- ]compliant|up to code)\b",
    # guarantees
    r"\b(?:guarantee\w*|warrant\w*|promis\w*|satisf\w*|risk[- ]free|no[- ]risk|money[- ]back|refunds?|"
    r"peace of mind|worry[- ]free|hassle[- ]free|stress[- ]free)\b",
    # quality and superlatives
    r"\b(?:best|better|finest|leading|premier|premium|top|fastest|quickest|trusted|trustworthy|reliab\w*|"
    r"dependable|honest\w*|integrity|experts?|expertise|experienced|experience|professional\w*|quality|skill\w*|"
    r"friendly|courteous|polite|respectful|exceptional|outstanding|unmatched|unbeatable|superior|excellen\w*|"
    r"amazing|great|perfect|ultimate|world[- ]class|first[- ]class|top[- ]notch|state[- ]of[- ]the[- ]art|modern|"
    r"latest|advanced|cutting[- ]edge|high[- ]tech|technology|innovative|careful\w*|meticulous|thorough\w*|"
    r"attention to detail|committed|commitment|passion\w*|proud\w*|pride|caring|gentle|compassion\w*|"
    r"personal\w*|efficien\w*|tidy|spotless|safe|safety|non[- ]toxic|eco[- ]friendly|environmentally[- ]\w+|"
    r"green (?:cleaning|products|practices))\b",
    # ownership
    r"\b(?:\w+[- ]owned|owned|owner\w*|independent\w*|family[- ]run|owned and operated)\b",
    # availability and response times
    r"\b(?:24/7|24 hours|24-hour|around the clock|round[- ]the[- ]clock|same[- ]day|next[- ]day|on[- ]time|"
    r"on[- ]call|emergenc\w*|anytime|any time|always|available|availability|open late|late[- ]night|"
    r"after[- ]hours|overnight|nights?|evenings?|early mornings?|weekends?|holidays?|every day|everyday|daily|"
    r"nightly|seven days|all week|day or night|accept\w*|welcom\w*|walk[- ]ins?|no appointment\w*|"
    r"within (?:the |an? |one |two |\d+ )?(?:hours?|minutes?|days?)|minutes?|right away|immediate\w*|prompt\w*|"
    r"quick\w*|rapid\w*|speedy|fast|asap|response times?|respond\w*|wait\w*)\b",
    # scale, staff, crews and vehicles
    r"\b(?:thousands|hundreds|dozens|countless|numerous|happy customers|satisfied customers|customers|clients|"
    r"homeowners|families|family|neighbou?rs|community|communities|crews?|staff\w*|team\w*|technicians?|techs?|"
    r"employees?|workers?|specialists?|mechanics?|hygienists?|doctors?|physicians?|chefs?|fleet|vans?|"
    r"(?<!light )trucks?|stocked|equipped|equipment|locations|branches|offices)\b",
    # payment methods
    r"\b(?:credit cards?|debit|cash|cards|visa|mastercard|amex|american express|paypal|venmo|zelle|apple pay|"
    r"google pay|payments?|pay|payment plans?)\b",
    # service areas beyond the listed place
    r"\b(?:county|counties|parish(?:es)?|township|borough|suburbs?|suburban|surrounding|nearby|"
    r"neighbou?ring (?:towns|cities|areas|communities)|metro\w*|greater|statewide|state-wide|nationwide|"
    r"tri[- ]?state|tri[- ]county|region\w*|area-wide|all of|throughout|across|entire|"
    r"whole (?:area|city|town|region|county|state)|service areas?|and beyond|far and wide|miles?|radius)\b",
    # menus, cuisine and venue
    r"\b(?:delicious|fresh\w*|homemade|home-made|authentic|signature|organic|locally sourced|farm[- ]to[- ]table|"
    r"vegan|vegetarian|gluten\w*|halal|kosher|craft|cozy|vibrant|(?:family|kid)[- ]friendly|dish(?:es)?|"
    r"specials?|cuisine|take[- ]?out|delivery|catering|patio|wine|beer|cocktails?|brunch|breakfast|lunch|dinner|"
    r"parking|seating|outdoor (?:seating|dining)|happy hour|live music|wi-?fi|private (?:events?|dining|rooms?)|"
    r"drive[- ]?thru|curbside|pick[- ]?up|online|order\w*)\b",
    # dental treatments and plans beyond the draft categories
    r"\b(?:implants?|veneers?|invisalign|braces|aligners?|orthodont\w*|root canals?|dentures?|cosmetic|sedation|"
    r"pediatric|paediatric|children|kids|medicaid|medicare|ppo|hmo|in[- ]network|carecredit|x-rays?|laser)\b",
)
#: Claim families the engine pattern does not cover. Each needs evidence a listing does not give.
EXTRA_CLAIMS = re.compile("|".join(f"(?:{family})" for family in _CLAIM_FAMILIES), re.IGNORECASE)
_NUMBER_WORDS = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty|"
    r"hundreds?|thousands?|millions?|dozens?)\s+(?:of\s+)?(?:years?|decades?|stars?|percent|customers|clients|"
    r"jobs|projects|homes|locations|technicians|staff|trucks|vans|minutes|hours|days|patients|reviews)\b|"
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
    r"seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundreds?|thousands?|"
    r"millions?|dozens?|a couple of|several)\b",
    re.IGNORECASE,
)
_DIGITS = re.compile(r"\d+")
_URL_OR_EMAIL = re.compile(r"https?://|\bwww\.|[\w.+-]+@[\w-]+\.[\w.-]+", re.IGNORECASE)
_MARKUP = re.compile(r"[<>{}]")
#: A phone number in any common layout; blanked only when its digits are the listed phone.
_PHONE_LIKE = re.compile(r"(?<![\w+])\+?\(?\d[\d\s().-]{5,}\d(?!\w)")
#: Clock times: "08:00", "8:00 PM", "8 pm", "8 a.m.".
_CLOCK = re.compile(
    r"(?<![\w:.])(?:(?P<h>\d{1,2}):(?P<m>[0-5]\d)(?:\s?(?P<ap>[ap])\.?m\b\.?)?|(?P<h2>\d{1,2})\s?(?P<ap2>[ap])\.?m\b\.?)"
    r"(?![\w:])",
    re.IGNORECASE,
)
_DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
#: Day mentions in copy: full names (any case, also plural) and capitalized abbreviations.
_COPY_DAY = re.compile(
    r"\b(?i:(?P<full>monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?|(?P<wk>weekdays?))\b|"
    r"\b(?P<abbr>Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)\b\.?"
)
#: Day mentions in listed hours, including OpenStreetMap two-letter codes, and day ranges.
_HOURS_DAY = r"(?:(?i:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?|(?:Mo|Tu|We|Th|Fr|Sa|Su)\b)"
_HOURS_DAY_TOKEN = re.compile(rf"\b{_HOURS_DAY}")
_HOURS_RANGE = re.compile(rf"\b({_HOURS_DAY})\s*(?:[-–—]|\bto\b|\bthrough\b|\bthru\b)\s*({_HOURS_DAY})")

#: Length limits for LLM output (characters); the deterministic copy stays well inside them.
LIMITS = {"headline": 90, "subheadline": 220, "about": 800, "service_name": 60, "service_description": 220,
          "question": 140, "answer": 450}
MAX_FAQS = 6


@lru_cache(maxsize=4096)
def _whole(value: str) -> re.Pattern[str]:
    """``value`` as a case-insensitive pattern that only matches whole words at its word-character ends."""
    start = r"(?<!\w)" if re.match(r"\w", value) else ""
    end = r"(?!\w)" if re.search(r"\w$", value) else ""
    return re.compile(start + re.escape(value) + end, re.IGNORECASE)


def without_facts(text: str, facts: PreviewFacts, allowed: Iterable[str] = ()) -> str:
    """``text`` with verified facts (and each ``allowed`` string) blanked out; see the module docstring."""
    out = text
    values = sorted({*facts.fact_strings(), *(a.strip() for a in allowed if a.strip())}, key=len, reverse=True)
    for value in values:
        out = _whole(value).sub(" ", out)
    out = _blank_phone(out, facts)
    return _blank_listed_times(out, facts)


def _blank_phone(text: str, facts: PreviewFacts) -> str:
    wanted = facts.phone_digits
    if not wanted:
        return text
    full = re.sub(r"\D", "", facts.phone_e164 or "")

    def repl(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        national = digits[1:] if len(digits) == 11 and digits.startswith("1") else digits
        return " " if wanted in (digits, national) or digits == full else m.group(0)

    return _PHONE_LIKE.sub(repl, text)


def _clock_minutes(h: str, m: str | None, ap: str | None, *, ambiguous: bool) -> set[int]:
    """Minutes after midnight for a clock time; a time without am/pm in copy may mean either half day."""
    hour, minute = int(h), int(m or 0)
    if ap:
        if not 1 <= hour <= 12:
            return set()
        return {((hour % 12) + (12 if ap.lower() == "p" else 0)) * 60 + minute}
    if hour > 24:
        return set()
    out = {(hour * 60 + minute) % 1440}
    if ambiguous and 1 <= hour < 12:
        out.add((hour + 12) * 60 + minute)
    return out


def _times(text: str, *, ambiguous: bool) -> list[tuple[re.Match[str], set[int]]]:
    found = []
    for m in _CLOCK.finditer(text):
        if m.group("h") is not None:
            minutes = _clock_minutes(m.group("h"), m.group("m"), m.group("ap"), ambiguous=ambiguous)
        else:
            minutes = _clock_minutes(m.group("h2"), None, m.group("ap2"), ambiguous=ambiguous)
        if minutes:
            found.append((m, minutes))
    return found


def listed_times(facts: PreviewFacts) -> frozenset[int]:
    """Clock times (minutes after midnight) that appear in the listed hours."""
    out: set[int] = set()
    for line in facts.hours:
        for _m, minutes in _times(line, ambiguous=False):
            out |= minutes
    return frozenset(out)


def _blank_listed_times(text: str, facts: PreviewFacts) -> str:
    allowed = listed_times(facts)
    if not allowed:
        return text
    pieces: list[str] = []
    last = 0
    for m, minutes in _times(text, ambiguous=True):
        if minutes & allowed:
            pieces += [text[last:m.start()], " "]
            last = m.end()
    pieces.append(text[last:])
    return "".join(pieces)


def _day_index(token: str) -> int | None:
    key = token.rstrip(".").lower()[:2]
    for i, name in enumerate(_DAY_NAMES):
        if name.startswith(key):
            return i
    return None


def listed_days(facts: PreviewFacts) -> frozenset[int]:
    """Days of the week (0 = Monday) that the listed hours mention, with ranges such as "Mon–Fri" expanded."""
    days: set[int] = set()
    for line in facts.hours:
        for m in _HOURS_DAY_TOKEN.finditer(line):
            index = _day_index(m.group(0))
            if index is not None:
                days.add(index)
        for m in _HOURS_RANGE.finditer(line):
            a, b = _day_index(m.group(1)), _day_index(m.group(2))
            if a is None or b is None:
                continue
            i = a
            while i != b:
                days.add(i)
                i = (i + 1) % 7
            days.add(b)
    return frozenset(days)


def _unlisted_days(scope: str, facts: PreviewFacts) -> list[str]:
    days = listed_days(facts)
    found: list[str] = []
    for m in _COPY_DAY.finditer(scope):
        if m.group("wk"):
            ok = set(range(5)) <= days
        else:
            index = _day_index(m.group("full") or m.group("abbr") or "")
            ok = index is not None and index in days
        if not ok:
            found.append(f"day '{m.group(0).strip()}'")
    return found


def scan_text(text: str, facts: PreviewFacts, allowed: Iterable[str] = ()) -> list[str]:
    """Unsupported claims in ``text``: matched phrases, prefixed by their kind.

    ``allowed`` holds further strings to ignore, such as the names of the draft service categories
    ("Indoor air quality" names a service; it is not a quality claim).
    """
    scope = without_facts(text, facts, allowed)
    found: list[str] = []
    for pattern in (BANNED, EXTRA_CLAIMS, _NUMBER_WORDS):
        found += [f"claim '{m.group(0).strip()}'" for m in pattern.finditer(scope)]
    found += [f"number '{n}'" for n in _DIGITS.findall(scope)]
    found += _unlisted_days(scope, facts)
    found += [f"link or email '{m.group(0)}'" for m in _URL_OR_EMAIL.finditer(scope)]
    return found


def scan_texts(texts: Iterable[str], facts: PreviewFacts, allowed: Iterable[str] = ()) -> list[str]:
    allowed = tuple(allowed)
    out: list[str] = []
    for text in texts:
        out += scan_text(text, facts, allowed)
    return out


def validate_copy(copy: SiteCopy, facts: PreviewFacts, catalog: tuple[ServiceItem, ...]) -> list[str]:
    """Problems that make ``copy`` unusable (empty list: acceptable).

    Rejects unsupported claims and numbers, links, markup, over-long fields, more FAQs than
    :data:`MAX_FAQS`, and services that are not in ``catalog`` (an LLM may only describe the
    draft categories it was given, never add services the business was not listed for).
    """
    problems: list[str] = []
    fields = [("headline", copy.headline), ("subheadline", copy.subheadline), ("about", copy.about)]
    fields += [("service_name", s.name) for s in copy.services]
    fields += [("service_description", s.description) for s in copy.services]
    fields += [("question", f.question) for f in copy.faqs]
    fields += [("answer", f.answer) for f in copy.faqs]
    for kind, text in fields:
        if not text.strip():
            problems.append(f"empty {kind}")
        elif len(text) > LIMITS[kind]:
            problems.append(f"{kind} longer than {LIMITS[kind]} characters")
        if _MARKUP.search(text):
            problems.append(f"markup in {kind}")
    problems += scan_texts(copy.texts(), facts, [s.name for s in catalog])
    allowed = {s.name.casefold(): s.name for s in catalog}
    seen: set[str] = set()
    for s in copy.services:
        key = s.name.strip().casefold()
        if key not in allowed:
            problems.append(f"service not in the draft list: '{s.name[:60]}'")
        elif key in seen:
            problems.append(f"duplicate service '{s.name[:60]}'")
        seen.add(key)
    if catalog and not copy.services:
        problems.append("no services")
    if len(copy.faqs) > MAX_FAQS:
        problems.append(f"more than {MAX_FAQS} FAQs")
    return problems
