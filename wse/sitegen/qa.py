"""Automated quality gates for generated sites.

Static checks (always): document structure, SEO tags, accessibility basics,
WCAG contrast of the palette, internal link integrity, no external requests,
JSON-LD validity, NAP consistency, size budget and a banned-claims scan that
blocks invented reviews, ratings, credentials, guarantees or tenure.
Browser checks (when Chrome is available): Lighthouse category scores and a
mobile/desktop screenshot visual-regression diff against a stored baseline.
"""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
from functools import partial
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from ..verify.page import parse
from .content import DEFAULT_PALETTE, PALETTE, SiteFacts

BANNED = re.compile(r"\b(reviews?|testimonials?|rated|stars?|5-star|licensed|insured|bonded|certified|award|"
                    r"#1|number one|best in|years of experience|since \d{4}|guarantee[ds]?|warrant(y|ies)|"
                    r"family[- ]owned|veteran[- ]owned|free estimates?|24/7|emergency service|lowest price)\b", re.I)
MAX_PAGE_BYTES = 60_000
CHROME_PATHS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]


def luminance(hex_color: str) -> float:
    rgb = [int(hex_color.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def static_checks(files: dict[str, str], facts: SiteFacts, *, base_url: str, demo: bool) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    primary, dark, accent, accent_text = PALETTE.get(facts.trade, DEFAULT_PALETTE)
    for fg, bg, label in ((primary, "#ffffff", "primary on white"), ("#ffffff", primary, "white on primary"),
                          ("#ffffff", dark, "white on dark"), (accent_text, accent, "accent button"),
                          ("#4a4f57", "#ffffff", "muted text"), ("#4a4f57", "#f3f5f8", "muted on soft")):
        ratio = contrast(fg, bg)
        if ratio < 4.5:
            errors.append(f"contrast {label} {ratio:.2f} < 4.5")
    html_paths = [p for p in files if p.endswith(".html")]
    for path in html_paths:
        html = files[path]
        pg = parse(html)
        where = path
        if len(html.encode()) > MAX_PAGE_BYTES:
            errors.append(f"{where}: {len(html.encode())} bytes exceeds budget")
        if pg.html_lang != "en":
            errors.append(f"{where}: missing lang")
        if not 10 <= len(pg.title) <= 65:
            errors.append(f"{where}: title length {len(pg.title)}")
        desc = pg.meta.get("description", "")
        if not 50 <= len(desc) <= 160:
            errors.append(f"{where}: description length {len(desc)}")
        if "width=device-width" not in pg.meta.get("viewport", ""):
            errors.append(f"{where}: viewport")
        if len(pg.h1) != 1:
            errors.append(f"{where}: {len(pg.h1)} h1")
        if demo and "noindex" not in pg.meta.get("robots", ""):
            errors.append(f"{where}: demo page must be noindex")
        if pg.images_missing_alt:
            errors.append(f"{where}: images without alt")
        if "<svg" in html and re.search(r"<svg(?![^>]*(aria-hidden|aria-label))", html):
            errors.append(f"{where}: svg without accessible role")
        if pg.inputs and html.count("<label") < pg.inputs - html.count('type="hidden"'):
            errors.append(f"{where}: form controls without labels")
        if re.search(r'<(?:script|img|iframe|source|video|audio)[^>]*src="(?:https?:)?//', html) or                 re.search(r'<link(?![^>]*rel="canonical")[^>]*href="(?:https?:)?//', html):
            errors.append(f"{where}: external resource request")
        for obj_raw in pg.jsonld:
            try:
                obj = json.loads(obj_raw)
            except ValueError:
                errors.append(f"{where}: invalid JSON-LD")
                continue
            if obj.get("@type") not in ("BreadcrumbList",) and not (obj.get("name") and obj.get("telephone") and obj.get("address")):
                errors.append(f"{where}: LocalBusiness JSON-LD incomplete")
        visible = pg.text
        # The verified business name may itself contain a listed word ("North Star Plumbing");
        # only text beyond verified facts can be a claim.
        claims_scope = re.sub(re.escape(facts.name), " ", visible, flags=re.I)
        for m in BANNED.finditer(claims_scope):
            errors.append(f"{where}: unverified claim '{m.group(0)}'")
        tels = {re.sub(r"\D", "", t)[-10:] for t in pg.tel_links}
        if tels != {facts.phone_digits}:
            errors.append(f"{where}: tel links {sorted(tels)} != verified phone")
        if facts.name not in visible and facts.name not in pg.title:
            errors.append(f"{where}: business name missing")
        for href, _ in pg.links:
            if not href or href.startswith(("tel:", "mailto:", "#")):
                continue
            if href.startswith(base_url):
                continue
            if href.startswith(("http://", "https://", "//")):
                errors.append(f"{where}: external link {href}")
                continue
            target = urlsplit(urljoin("https://x.test/" + path, href)).path.lstrip("/")
            if target == "" or target.endswith("/"):
                target += "index.html"
            if target not in files and target.split("#")[0] not in files:
                errors.append(f"{where}: broken link {href}")
    if demo and "Disallow: /" not in files.get("robots.txt", ""):
        errors.append("robots.txt must disallow crawling for demos")
    return {"passed": not errors, "errors": errors[:50], "error_count": len(errors), "warnings": warnings,
            "pages": len(html_paths)}


def find_chrome() -> str | None:
    env = os.environ.get("CHROME_PATH")
    for path in ([env] if env else []) + CHROME_PATHS:
        if path and Path(path).is_file():
            return path
    return shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("chromium")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args, **kwargs):
        pass


class _QuietServer(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # browsers reset keep-alive sockets; not a QA failure


class _Server:
    def __init__(self, root: Path):
        handler = partial(_QuietHandler, directory=str(root))
        self.httpd = _QuietServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def screenshots(root: Path, out_dir: Path) -> dict:
    chrome = find_chrome()
    if not chrome:
        return {"status": "skipped", "reason": "chrome not found"}
    out_dir.mkdir(parents=True, exist_ok=True)
    shots = {}
    with _Server(root) as server, tempfile.TemporaryDirectory() as profile:
        # Desktop only: headless Chrome enforces a minimum window width, so mobile
        # rendering is captured from Lighthouse's emulated device instead.
        for name, size in (("desktop", "1366,900"),):
            target = out_dir / f"{name}.png"
            cmd = [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--user-data-dir={profile}",
                   "--no-first-run", "--no-default-browser-check", f"--window-size={size}",
                   f"--screenshot={target}", server.url]
            subprocess.run(cmd, capture_output=True, timeout=90)
            shots[name] = str(target) if target.is_file() else None
    return {"status": "ok" if all(shots.values()) else "failed", "files": shots}


def visual_diff(current: Path, baseline: Path, threshold: float = 0.01) -> dict:
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return {"status": "skipped", "reason": "Pillow not installed"}
    if not baseline.is_file():
        baseline.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(current, baseline)
        return {"status": "baseline_created"}
    a, b = Image.open(current).convert("RGB"), Image.open(baseline).convert("RGB")
    if a.size != b.size:
        return {"status": "failed", "reason": f"size {a.size} != {b.size}"}
    diff = ImageChops.difference(a, b).convert("L").point(lambda v: 255 if v > 24 else 0)
    changed = sum(1 for v in diff.getdata() if v) / (a.size[0] * a.size[1])
    return {"status": "passed" if changed <= threshold else "failed", "changed_ratio": round(changed, 5)}


def lighthouse(root: Path, screenshot_to: Path | None = None) -> dict:
    """Run Lighthouse via npx if available; categories must each score >= 0.9."""
    from .. import config
    local = config.data_dir() / "tools" / "lighthouse" / "node_modules" / ".bin" / ("lighthouse.cmd" if os.name == "nt" else "lighthouse")
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    chrome = find_chrome()
    if not chrome or not (local.is_file() or npx):
        return {"status": "skipped", "reason": "lighthouse or chrome not found"}
    runner = [str(local)] if local.is_file() else [npx, "--yes", "lighthouse@12.8.2"]
    with _Server(root) as server, tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "lh.json"
        env = {**os.environ, "CHROME_PATH": chrome}
        cmd = [*runner, server.url, "--quiet", "--output=json", f"--output-path={report}",
               "--only-categories=performance,accessibility,best-practices,seo", "--form-factor=mobile",
               "--chrome-flags=--headless=new --no-first-run"]
        try:
            subprocess.run(cmd, capture_output=True, timeout=240, env=env)
        except subprocess.TimeoutExpired:
            return {"status": "failed", "reason": "timeout"}
        if not report.is_file():
            return {"status": "failed", "reason": "no report"}
        data = json.loads(report.read_text(encoding="utf-8"))
    scores = {k: v.get("score") for k, v in data.get("categories", {}).items()}
    # Demo pages are intentionally noindex, which Lighthouse SEO penalizes; that audit is excluded.
    seo_audits = data.get("categories", {}).get("seo", {}).get("auditRefs", [])
    if any(a.get("id") == "is-crawlable" for a in seo_audits):
        crawl = data.get("audits", {}).get("is-crawlable", {}).get("score")
        if crawl == 0:
            weights = {a["id"]: a.get("weight", 0) for a in seo_audits}
            total = sum(w for i, w in weights.items() if i != "is-crawlable")
            got = sum(w * (data["audits"].get(i, {}).get("score") or 0) for i, w in weights.items() if i != "is-crawlable")
            scores["seo_excluding_noindex"] = round(got / total, 2) if total else None
    gate = {k: v for k, v in scores.items() if k != "seo" or "seo_excluding_noindex" not in scores}
    passed = all(v is not None and v >= 0.9 for v in gate.values())
    shot = (data.get("audits", {}).get("final-screenshot", {}).get("details") or {}).get("data", "")
    if shot and screenshot_to:
        import base64
        screenshot_to.parent.mkdir(parents=True, exist_ok=True)
        screenshot_to.write_bytes(base64.b64decode(shot.split(",", 1)[1]))
    failing = sorted(a["id"] for a in data.get("audits", {}).values()
                     if a.get("score") is not None and a.get("score") < 0.9 and a.get("scoreDisplayMode") == "binary")
    return {"status": "passed" if passed else "failed", "scores": scores, "failing_binary_audits": failing[:15]}
