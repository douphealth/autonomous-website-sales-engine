"""Normalization helpers shared by discovery, verification and site generation."""
from __future__ import annotations

import html
import re
import unicodedata
from urllib.parse import urlsplit

from .config import DIRECTORY_HOSTS, FREE_MAIL, GENERIC_BUSINESS_WORDS, LEGAL_WORDS, SOCIAL_HOSTS, STOP_WORDS

_TOKEN = re.compile(r"[a-z0-9]+")


def fold(value: str) -> str:
    value = unicodedata.normalize("NFKD", html.unescape(value or ""))
    return "".join(c for c in value if not unicodedata.combining(c)).casefold()


def tokens(value: str) -> list[str]:
    """Lowercase alphanumeric tokens; apostrophes are joined (joe's -> joes), & -> and."""
    value = fold(value).replace("&", " and ").replace("+", " and ")
    value = re.sub(r"(\w)['’`](\w)", r"\1\2", value)
    return _TOKEN.findall(value)


def words(value: str) -> set[str]:
    return set(tokens(value))


def name_key(value: str) -> str:
    return "".join(t for t in tokens(value) if t not in LEGAL_WORDS)


def distinctive(name: str, trade_words: frozenset[str] = frozenset()) -> list[str]:
    return [t for t in tokens(name) if t not in LEGAL_WORDS and t not in STOP_WORDS
            and t not in GENERIC_BUSINESS_WORDS and t not in trade_words]


def phone_key(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 and digits[0] not in "01" else ""


def host_of(url: str) -> str:
    try:
        parts = urlsplit(url if "://" in url else "https://" + url)
        if parts.scheme not in ("http", "https") or parts.username or parts.password:
            return ""
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    host = host.removeprefix("www.")
    return host if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,63}", host) else ""


def host_matches(host: str, domain: str) -> bool:
    return bool(host and domain and (host == domain or host.endswith("." + domain)))


def registrable(host: str) -> str:
    """Approximate registrable domain (last two labels; three for common 2nd-level ccTLDs).
    Customer subdomains on website-builder platforms are kept whole: the site is the host."""
    from .config import BUILDER_PLATFORMS
    for platform in BUILDER_PLATFORMS:
        if host.endswith("." + platform) and host.count(".") == platform.count(".") + 1:
            return host
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_directory(host: str) -> bool:
    return any(host_matches(host, d) for d in DIRECTORY_HOSTS)


def is_social(host: str) -> bool:
    return any(host_matches(host, d) for d in SOCIAL_HOSTS)


def email_domain(email: str) -> str:
    if not email or "@" not in email:
        return ""
    domain = email.rsplit("@", 1)[1].strip().lower().rstrip(".")
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", domain):
        return ""
    return domain


def is_free_mail(domain: str) -> bool:
    return any(host_matches(domain, d) for d in FREE_MAIL) or domain.endswith(".rr.com")


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0
