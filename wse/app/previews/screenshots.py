"""Optional desktop and mobile screenshots of a preview.

``screenshot(html_or_url, out_dir)`` tries Playwright when it is importable and its Chromium is
installed, then a locally installed Chrome, Chromium or Edge in headless mode (``--screenshot``).
When neither is available, or capturing fails, it returns None: screenshots are never required.
HTML is written to ``out_dir`` and opened as a file URL, so a rendered preview needs no server.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

log = logging.getLogger("wse.app.previews.screenshots")

DESKTOP = (1366, 900)
MOBILE = (390, 844)
#: Headless Chrome keeps windows at least 500 CSS px wide, so a 390 px window is clipped. The CLI
#: path captures 500 px instead: still below the first breakpoint (640 px), so the phone layout.
MOBILE_CLI = (500, 900)
#: Common install locations, checked after the CHROME_PATH environment variable.
BROWSER_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge", "/snap/bin/chromium",
)
_BROWSER_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome", "msedge",
                  "microsoft-edge")


def find_browser() -> str | None:
    """Path of a local Chrome/Chromium/Edge executable, or None."""
    env = os.environ.get("CHROME_PATH")
    for path in ([env] if env else []) + list(BROWSER_PATHS):
        if path and Path(path).is_file():
            return path
    for name in _BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


def playwright_available() -> bool:
    try:
        return importlib.util.find_spec("playwright.async_api") is not None
    except (ImportError, ValueError):
        return False


async def screenshot(html_or_url: str, out_dir: str | Path, *, name: str = "preview",
                     timeout_s: float = 60.0) -> tuple[Path, Path] | None:
    """Capture ``<name>-desktop.png`` and ``<name>-mobile.png`` in ``out_dir``; None if not possible."""
    url, desktop, mobile = await asyncio.to_thread(_prepare, html_or_url, Path(out_dir), name)
    if playwright_available():
        with contextlib.suppress(Exception):  # missing browser download, launch failure ...
            if await asyncio.wait_for(_playwright(url, desktop, mobile), timeout_s):
                return desktop, mobile
    browser = find_browser()
    if browser is None:
        return None
    ok = (await _browser_cli(browser, url, desktop, DESKTOP, timeout_s)
          and await _browser_cli(browser, url, mobile, MOBILE_CLI, timeout_s))
    return (desktop, mobile) if ok else None


async def _playwright(url: str, desktop: Path, mobile: Path) -> bool:
    api: Any = importlib.import_module("playwright.async_api")
    async with api.async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            for path, (width, height), is_mobile in ((desktop, DESKTOP, False), (mobile, MOBILE, True)):
                context = await browser.new_context(viewport={"width": width, "height": height},
                                                    is_mobile=is_mobile, has_touch=is_mobile,
                                                    device_scale_factor=2 if is_mobile else 1)
                page = await context.new_page()
                await page.goto(url, wait_until="load")
                await page.screenshot(path=str(path), full_page=False)
                await context.close()
        finally:
            await browser.close()
    return await asyncio.to_thread(_written, desktop) and await asyncio.to_thread(_written, mobile)


async def _browser_cli(browser: str, url: str, target: Path, size: tuple[int, int], timeout_s: float) -> bool:
    with tempfile.TemporaryDirectory(prefix="wse-shot-", ignore_cleanup_errors=True) as profile:
        args = [browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
                "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
                "--disable-component-update", "--disable-sync", "--no-pings", f"--user-data-dir={profile}",
                f"--window-size={size[0]},{size[1]}", f"--screenshot={target}", url]
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                        stderr=asyncio.subprocess.DEVNULL)
        except (OSError, NotImplementedError) as exc:
            log.info("browser screenshot unavailable: %s", type(exc).__name__)
            return False
        try:
            await asyncio.wait_for(proc.wait(), timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            return False
    return await asyncio.to_thread(_written, target)


def _prepare(html_or_url: str, out: Path, name: str) -> tuple[str, Path, Path]:
    """Create ``out``, write HTML input to a file and clear old shots; returns (url, desktop, mobile)."""
    out.mkdir(parents=True, exist_ok=True)
    if html_or_url.startswith(("http://", "https://", "file:")):
        url = html_or_url
    else:
        page = out / f"{name}.html"
        page.write_text(html_or_url, encoding="utf-8")
        url = page.resolve().as_uri()
    desktop, mobile = out / f"{name}-desktop.png", out / f"{name}-mobile.png"
    for target in (desktop, mobile):
        target.unlink(missing_ok=True)
    return url, desktop, mobile


def _written(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0
