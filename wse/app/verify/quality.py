"""Website quality: is a business's own site outdated enough to pitch a redesign, and which emails does it list?

The checklist is the engine's objective audit (:mod:`wse.verify.quality`): each issue is a concrete, reproducible
observation of the fetched home page, so a pitch can cite it truthfully. Two adjustments keep every issue
established by what was actually fetched:

* HTTPS. ``unreachable_https`` needs an https attempt that failed definitively (connection refused, no such
  host on https, 404/410) and ``invalid_certificate`` a failed certificate check. When the https attempts only
  failed transiently, or none was made, nothing is said about HTTPS. ``mixed_content`` is kept only for a page
  served over https, and ``no_https_redirect`` and ``slow_response`` (network-dependent) are never used.
* Mobile. A viewport that sets ``initial-scale`` without ``width`` is mobile-friendly (browsers use the device
  width), so it is not reported as ``no_viewport``.
* A free website-builder or hosting address (``joes.wixsite.com``) adds ``free_address``: the business has no
  domain of its own.

A site is poor when any critical issue is found (no mobile viewport, no working HTTPS, an invalid certificate,
Flash, placeholder text, a free builder address) or the score falls below :data:`POOR_SCORE`.

Emails: ``mailto:`` links and addresses in the visible text of the home page (and any contact pages fetched),
normalized and junk-filtered like every other contact (:func:`wse.app.enrich.normalize_email`). Only addresses
on the site's own domain, a domain that carries the business's name, or a free-mail provider are kept: an
address on another business's domain (the web designer's, a supplier's) is not the business's.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from wse.text import email_domain, host_of, is_free_mail, registrable
from wse.verify import quality as legacy_quality
from wse.verify.page import Page

from ..enrich import domain_resembles_name, is_platform_host, normalize_email
from .net import FetchClass, FetchResult

#: Below this score (out of 100) a site is poor even without a critical issue (the engine's own threshold).
POOR_SCORE = 60
#: The most emails kept from one site.
MAX_SITE_EMAILS = 5
FREE_ADDRESS = (15, "critical", "Site is on a free website-builder address, not its own domain")
#: Issues never reported: the probe cannot establish them (no http->https probe; latency depends on the network).
_UNUSED = frozenset({"no_https_redirect", "slow_response"})
_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}")
_DEFINITIVE_HTTPS = frozenset({FetchClass.FAILED})
_MOBILE_VIEWPORT = re.compile(r"\b(?:width|initial-scale)\s*=", re.I)


@dataclass(frozen=True, slots=True)
class SiteQuality:
    """One audited home page. ``issues``: ``{code, severity, description, evidence}`` in checklist order."""

    url: str
    score: int
    issues: tuple[Mapping[str, str], ...]
    builder: str = ""
    copyright_year: int | None = None
    https: bool | None = None

    @property
    def poor(self) -> bool:
        return any(i["severity"] == "critical" for i in self.issues) or self.score < POOR_SCORE

    @property
    def codes(self) -> list[str]:
        return [i["code"] for i in self.issues]

    def as_dict(self) -> dict[str, Any]:
        return {"url": self.url, "score": self.score, "poor": self.poor, "issues": [dict(i) for i in self.issues],
                "builder": self.builder, "copyright_year": self.copyright_year, "https": self.https}


def _https_state(page_result: FetchResult, attempts: Sequence[FetchResult]) -> tuple[bool | None, str]:
    """(served over https, the https failure): True when the page itself came over https, False only for a
    definitive https failure or a certificate error, None (unknown) otherwise."""
    if page_result.final_url.startswith("https://"):
        return True, ""
    tried = [r for r in attempts if r.url.startswith("https://") and r is not page_result]
    if any(r.error == "tls_invalid_certificate" for r in tried):
        return False, "tls_invalid_certificate"
    definitive = [r for r in tried if r.fetch_class in _DEFINITIVE_HTTPS]
    if tried and len(definitive) == len(tried):
        sample = definitive[0]
        return False, sample.error or f"status {sample.status}"
    return None, ""


def assess(page: Page, page_result: FetchResult, attempts: Sequence[FetchResult], *,
           today: date | None = None) -> SiteQuality:
    """Audit the fetched home page (``page`` parsed from ``page_result``; ``attempts``: every fetch the probe
    made, for the HTTPS evidence). Pure CPU work."""
    https, https_error = _https_state(page_result, attempts)
    report = legacy_quality.audit(page, page_result._legacy(), https_ok=https is not False, https_error=https_error,
                                  http_redirects_to_https=None, today=today)
    served_https = page_result.final_url.startswith("https://")
    # A viewport with an initial scale and no width (``initial-scale=1, viewport-fit=cover``) is mobile-friendly
    # too: browsers then use the device width. The engine's checklist only accepts ``width=``.
    mobile_ready = bool(_MOBILE_VIEWPORT.search(str(page.meta.get("viewport", ""))))
    issues: list[dict[str, str]] = [
        {k: str(v) for k, v in issue.items()} for issue in report.issues
        if issue["code"] not in _UNUSED and (issue["code"] != "mixed_content" or served_https)
        and (issue["code"] != "no_viewport" or not mobile_ready)]
    host = host_of(page_result.final_url)
    if host and is_platform_host(host):
        weight, severity, description = FREE_ADDRESS
        issues.append({"code": "free_address", "severity": severity, "description": description, "evidence": host})
    penalty = sum(_weight(i["code"]) for i in issues)
    return SiteQuality(url=page_result.final_url, score=max(0, 100 - penalty), issues=tuple(issues),
                       builder=report.builder, copyright_year=report.copyright_year, https=https)


def _weight(code: str) -> int:
    if code == "free_address":
        return FREE_ADDRESS[0]
    return int(legacy_quality.CHECKS[code][0])


def site_emails(pages: Iterable[Page], site_host: str, business_name: str) -> list[str]:
    """The business's email addresses listed on its site: own-domain ones first, then name-bearing domains, then
    free mail; at most :data:`MAX_SITE_EMAILS`."""
    site = registrable(site_host or "")
    found: dict[str, int] = {}
    for page in pages:
        raw = [str(m) for m in page.mailto] + _EMAIL_IN_TEXT.findall(page.text or "")
        for value in raw:
            email = normalize_email(value)
            if email is None or email in found:
                continue
            domain = email_domain(email)
            if not domain:
                continue
            if site and registrable(domain) == site:
                rank = 0
            elif domain_resembles_name(domain, business_name) and not is_platform_host(domain):
                rank = 1
            elif is_free_mail(domain):
                rank = 2
            else:
                continue  # another business's domain (a web designer, a supplier): not theirs
            found[email] = rank
    return sorted(found, key=lambda e: (found[e], list(found).index(e)))[:MAX_SITE_EMAILS]


__all__ = ["FREE_ADDRESS", "MAX_SITE_EMAILS", "POOR_SCORE", "SiteQuality", "assess", "site_emails"]
