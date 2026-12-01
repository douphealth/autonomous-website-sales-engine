"""Tolerant HTML feature extraction (stdlib only)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]*)?\(?([2-9]\d{2})\)?[\s.\-]*(\d{3})[\s.\-]*(\d{4})(?!\d)")
COPYRIGHT = re.compile(r"(?:©|&copy;|\(c\)|copyright)\s*(?:\d{4}\s*[-–]\s*)?((?:19|20)\d{2})", re.I)
DEPRECATED = {"font", "center", "marquee", "blink", "frameset", "frame", "applet"}
HIDDEN = {"script", "style", "noscript", "template", "svg"}


@dataclass
class Page:
    title: str = ""
    h1: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    links: list = field(default_factory=list)       # (href, text)
    tel_links: list = field(default_factory=list)
    mailto: list = field(default_factory=list)
    scripts: list = field(default_factory=list)
    stylesheets: list = field(default_factory=list)
    images: int = 0
    images_missing_alt: int = 0
    iframes: list = field(default_factory=list)
    forms: int = 0
    inputs: int = 0
    deprecated: dict = field(default_factory=dict)
    jsonld: list = field(default_factory=list)
    text: str = ""
    html_lang: str = ""
    http_resources: int = 0
    tables: int = 0
    inline_styles: int = 0
    flash: bool = False

    @property
    def phones(self) -> set[str]:
        found = {"".join(m.groups()) for m in PHONE.finditer(self.text)}
        for t in self.tel_links:
            digits = re.sub(r"\D", "", t)
            digits = digits[1:] if len(digits) == 11 and digits.startswith("1") else digits
            if len(digits) == 10:
                found.add(digits)
        for obj in self.jsonld_objects():
            tel = obj.get("telephone")
            if isinstance(tel, str):
                d = re.sub(r"\D", "", tel)
                d = d[1:] if len(d) == 11 and d.startswith("1") else d
                if len(d) == 10:
                    found.add(d)
        return found

    @property
    def copyright_year(self) -> int | None:
        years = [int(m.group(1)) for m in COPYRIGHT.finditer(self.text)]
        return max(years) if years else None

    def jsonld_objects(self) -> list[dict]:
        out: list[dict] = []

        def walk(node):
            if isinstance(node, dict):
                out.append(node)
                for key in ("@graph", "mainEntity", "publisher", "provider"):
                    if key in node:
                        walk(node[key])
            elif isinstance(node, list):
                for item in node:
                    walk(item)
        for raw in self.jsonld:
            try:
                walk(json.loads(raw))
            except (ValueError, TypeError):
                continue
        return out

    def internal_links(self, base_url: str) -> list[tuple[str, str]]:
        host = (urlsplit(base_url).hostname or "").removeprefix("www.")
        out = []
        for href, text in self.links:
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            absolute = urljoin(base_url, href)
            h = (urlsplit(absolute).hostname or "").removeprefix("www.")
            if h == host and urlsplit(absolute).scheme in ("http", "https"):
                out.append((absolute.split("#")[0], text))
        return out


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.page = Page()
        self.hidden = 0
        self.in_title = False
        self.in_h1 = 0
        self.in_jsonld = False
        self.jsonld_buf: list[str] = []
        self.link: list | None = None
        self.text: list[str] = []
        self.h1_buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        p = self.page
        if a.get("style"):
            p.inline_styles += 1
        if tag in DEPRECATED:
            p.deprecated[tag] = p.deprecated.get(tag, 0) + 1
        if tag == "html":
            p.html_lang = a.get("lang", "")
        elif tag == "title":
            self.in_title = True
        elif tag == "h1":
            self.in_h1 += 1
            self.h1_buf = []
        elif tag == "meta":
            key = (a.get("name") or a.get("property") or a.get("http-equiv") or "").lower()
            if key:
                p.meta[key] = a.get("content", "")
        elif tag == "a":
            self.link = [a.get("href", ""), []]
            href = a.get("href", "")
            if href.lower().startswith("tel:"):
                p.tel_links.append(href[4:])
            elif href.lower().startswith("mailto:"):
                p.mailto.append(href[7:].split("?")[0])
        elif tag == "script":
            if "ld+json" in a.get("type", "").lower():
                self.in_jsonld = True
                self.jsonld_buf = []
            if a.get("src"):
                p.scripts.append(a["src"])
                if a["src"].startswith("http://"):
                    p.http_resources += 1
        elif tag == "link" and "stylesheet" in a.get("rel", "").lower():
            p.stylesheets.append(a.get("href", ""))
            if a.get("href", "").startswith("http://"):
                p.http_resources += 1
        elif tag == "img":
            p.images += 1
            if "alt" not in a:
                p.images_missing_alt += 1
            if a.get("src", "").startswith("http://"):
                p.http_resources += 1
        elif tag == "iframe":
            p.iframes.append(a.get("src", ""))
        elif tag == "form":
            p.forms += 1
        elif tag in ("input", "textarea", "select"):
            p.inputs += 1
        elif tag == "table":
            p.tables += 1
        elif tag in ("object", "embed") and ("flash" in a.get("type", "") or a.get("src", "").endswith(".swf")):
            p.flash = True
        if tag in HIDDEN:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        if tag == "title":
            self.in_title = False
        elif tag == "h1" and self.in_h1:
            self.in_h1 -= 1
            self.page.h1.append(" ".join("".join(self.h1_buf).split()))
        elif tag == "a" and self.link is not None:
            self.page.links.append((self.link[0], " ".join("".join(self.link[1]).split())))
            self.link = None
        elif tag == "script" and self.in_jsonld:
            self.in_jsonld = False
            self.page.jsonld.append("".join(self.jsonld_buf))

    def handle_data(self, data):
        if self.in_jsonld:
            self.jsonld_buf.append(data)
            return
        if self.in_title:
            self.page.title += data
            return
        if self.hidden:
            return
        self.text.append(data)
        if self.in_h1:
            self.h1_buf.append(data)
        if self.link is not None:
            self.link[1].append(data)


def parse(html: str) -> Page:
    parser = _Parser()
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        pass  # keep whatever was parsed from malformed markup
    page = parser.page
    page.title = " ".join(page.title.split())
    page.text = " ".join(" ".join(parser.text).split())
    return page
