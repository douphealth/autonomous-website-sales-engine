"""Objective website quality audit for verified first-party sites.

Each issue is a concrete, reproducible observation (so outreach can cite it
truthfully). The score is a weighted checklist, not a Lighthouse substitute;
Lighthouse runs separately on shortlisted sites when Chrome is available.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from ..net import Fetcher, Response
from .page import Page

BUILDERS = {
    "wix": ("wix.com", "_wixcss", "wix-image"), "squarespace": ("squarespace",),
    "godaddy_builder": ("godaddy website builder", "img1.wsimg.com", "websites.godaddy"),
    "weebly": ("weebly",), "wordpress": ("wp-content", "wp-includes"), "jimdo": ("jimdo",),
    "duda": ("dudaone", "multiscreensite"), "webs": ("webs.com",), "yola": ("yola",),
    "homestead": ("homestead.com",), "frontpage": ("microsoft frontpage",),
}

# (code, weight, severity, description)
CHECKS = {
    "unreachable_https": (20, "critical", "Site does not load over HTTPS"),
    "invalid_certificate": (20, "critical", "HTTPS certificate is invalid"),
    "no_https_redirect": (6, "major", "HTTP version does not redirect to HTTPS"),
    "no_viewport": (18, "critical", "No mobile viewport: page is not mobile-friendly"),
    "stale_copyright": (8, "major", "Copyright notice is several years old"),
    "very_stale_copyright": (8, "major", "Copyright notice is 5+ years old"),
    "missing_title": (6, "major", "Page has no meaningful title"),
    "missing_description": (4, "minor", "No meta description for search results"),
    "no_click_to_call": (6, "major", "No click-to-call phone link"),
    "no_contact_form": (3, "minor", "No contact or quote request form"),
    "no_local_schema": (3, "minor", "No LocalBusiness structured data"),
    "deprecated_markup": (8, "major", "Uses obsolete HTML (font/center/marquee/frames)"),
    "flash_content": (15, "critical", "Uses Flash content"),
    "mixed_content": (5, "major", "Loads insecure (http) resources"),
    "slow_response": (6, "major", "Server responded slowly (> 3 s)"),
    "heavy_html": (3, "minor", "Very large HTML document"),
    "placeholder_content": (15, "critical", "Placeholder / under-construction content"),
    "missing_h1": (3, "minor", "No main heading (H1)"),
    "thin_content": (6, "major", "Very little text content on the home page"),
    "images_missing_alt": (3, "minor", "Images missing alt text (accessibility)"),
    "table_layout": (4, "minor", "Table-based layout"),
    "no_lang": (2, "minor", "Document language not declared"),
}
PLACEHOLDER = ("lorem ipsum", "under construction", "coming soon", "sample page", "just another wordpress site",
               "your business name", "edit this text")


@dataclass
class QualityReport:
    score: float
    issues: list = field(default_factory=list)   # [{code, severity, description, evidence}]
    builder: str = ""
    copyright_year: int | None = None
    https: bool = False
    elapsed_ms: int = 0
    html_bytes: int = 0

    @property
    def poor(self) -> bool:
        critical = any(i["severity"] == "critical" for i in self.issues)
        return critical or self.score < 60

    def as_dict(self) -> dict:
        return {"score": self.score, "issues": self.issues, "builder": self.builder,
                "copyright_year": self.copyright_year, "https": self.https, "poor": self.poor,
                "elapsed_ms": self.elapsed_ms, "html_bytes": self.html_bytes}


def detect_builder(html_lower: str, page: Page) -> str:
    generator = page.meta.get("generator", "").lower()
    for name, needles in BUILDERS.items():
        if any(n in generator for n in needles) or any(n in html_lower for n in needles):
            return name
    return ""


def audit(page: Page, response: Response, *, https_ok: bool, https_error: str = "",
          http_redirects_to_https: bool | None = None, today: date | None = None) -> QualityReport:
    today = today or date.today()
    html_lower = response.body[:400_000].decode("utf-8", errors="replace").lower()
    issues = []

    def flag(code: str, evidence: str) -> None:
        weight, severity, description = CHECKS[code]
        issues.append({"code": code, "severity": severity, "description": description, "evidence": evidence[:160]})

    if not https_ok:
        if https_error == "tls_invalid_certificate":
            flag("invalid_certificate", "TLS certificate verification failed")
        else:
            flag("unreachable_https", f"https fetch failed: {https_error or 'not served'}")
    elif http_redirects_to_https is False:
        flag("no_https_redirect", "http:// version served without redirect")
    viewport = page.meta.get("viewport", "")
    if "width" not in viewport.lower():
        flag("no_viewport", "meta viewport absent" if not viewport else f"viewport='{viewport}'")
    year = page.copyright_year
    if year and year <= today.year - 5:
        flag("very_stale_copyright", f"latest copyright year {year}")
    elif year and year <= today.year - 3:
        flag("stale_copyright", f"latest copyright year {year}")
    if len(page.title.strip()) < 4:
        flag("missing_title", f"title='{page.title[:60]}'")
    if not page.meta.get("description", "").strip():
        flag("missing_description", "meta description absent")
    if not page.tel_links:
        flag("no_click_to_call", "no tel: links on home page")
    if not page.forms:
        flag("no_contact_form", "no <form> on home page")
    types = " ".join(str(o.get("@type", "")) for o in page.jsonld_objects()).lower()
    if not any(t in types for t in ("localbusiness", "plumber", "electrician", "contractor", "business",
                                     "roofing", "hvac", "locksmith", "service", "organization", "store")):
        flag("no_local_schema", "no LocalBusiness JSON-LD")
    deprecated = {k: v for k, v in page.deprecated.items() if k in ("font", "center", "marquee", "blink", "frameset", "frame")}
    if sum(deprecated.values()) >= 3 or "frameset" in deprecated:
        flag("deprecated_markup", ", ".join(f"<{k}>x{v}" for k, v in sorted(deprecated.items())))
    if page.flash or ".swf" in html_lower:
        flag("flash_content", "Flash object/embed present")
    if https_ok and page.http_resources:
        flag("mixed_content", f"{page.http_resources} http:// resources")
    if response.elapsed_ms and response.elapsed_ms > 3000 and not response.from_cache:
        flag("slow_response", f"{response.elapsed_ms} ms")
    if len(response.body) > 1_000_000:
        flag("heavy_html", f"{len(response.body)//1024} KB HTML")
    text_lower = page.text.lower()
    hits = [p for p in PLACEHOLDER if p in text_lower]
    if hits and len(page.text) < 6000:
        flag("placeholder_content", ", ".join(hits[:3]))
    if not page.h1:
        flag("missing_h1", "no <h1>")
    if len(page.text) < 400 and not page.iframes:
        flag("thin_content", f"{len(page.text)} chars of visible text")
    if page.images >= 3 and page.images_missing_alt / page.images > 0.5:
        flag("images_missing_alt", f"{page.images_missing_alt}/{page.images} images without alt")
    if page.tables >= 4 and len(page.stylesheets) <= 1:
        flag("table_layout", f"{page.tables} tables")
    if not page.html_lang:
        flag("no_lang", "html lang attribute absent")
    penalty = sum(CHECKS[i["code"]][0] for i in issues)
    return QualityReport(score=max(0.0, 100.0 - penalty), issues=issues, builder=detect_builder(html_lower, page),
                         copyright_year=year, https=https_ok, elapsed_ms=response.elapsed_ms,
                         html_bytes=len(response.body))


def audit_site(fetcher: Fetcher, identity) -> QualityReport:
    """Audit using the identity fetch; probe the http->https redirect separately."""
    response = identity.response
    page = identity.page
    https_ok = identity.final_url.startswith("https://")
    https_error = ""
    if not https_ok:
        probe = fetcher.get(f"https://{identity.domain}/")
        https_error = probe.error or (f"status {probe.status}" if probe.status != 200 else "")
        if probe.ok and probe.is_html:
            https_ok = True
    redirect = None
    if https_ok:
        plain = fetcher.get(f"http://{identity.domain}/", max_bytes=65536)
        if plain.status or plain.redirects:
            redirect = plain.final_url.startswith("https://")
    return audit(page, response, https_ok=https_ok, https_error=https_error, http_redirects_to_https=redirect)


def summarize_issue_codes(reports: list[QualityReport]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in reports:
        for i in r.issues:
            out[i["code"]] = out.get(i["code"], 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


