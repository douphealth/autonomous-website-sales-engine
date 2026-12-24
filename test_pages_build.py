"""Cloudflare Pages build (package.json -> scripts/build-pages.mjs -> dist/).

The Git-connected Pages project builds from the public repository alone and publishes the
campaign control plane UI (api/static) with noindex, no-referrer, DENY-framing headers and a
strict Content-Security-Policy. It must publish nothing else: no repository code, no data/, no
secrets. The scripts are bundled into one start file and one file for each part loaded later, under
static/f/ with a hash of their content in the name. These tests run the real build in a temporary
copy, so the working tree's dist/ is never touched.

site-shell/ is no longer part of the Pages build; it stays the export root for the engine's
Direct Upload previews (`python -m wse export-demos`), so its noindex guarantees are checked here
too.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent
SHELL = REPO / "site-shell"
STATIC = REPO / "api" / "static"
SHELL_FILES = {"404.html", "_headers", "index.html", "robots.txt"}
UI_FILES = {
    "index.html", "app.css", "app.js", "favicon.svg",
    "js/api.js", "js/autopilot.js", "js/campaign.js", "js/campaigns.js", "js/charts.js", "js/connect.js",
    "js/dom.js", "js/helpers.js", "js/inbox.js", "js/lead.js", "js/leads.js", "js/outreach.js", "js/overview.js",
    "js/revenue.js", "js/scale.js", "js/search.js", "js/selftest.js", "js/services.js", "js/setup.js", "js/store.js",
    "js/system.js", "js/texts.js", "js/today.js", "js/vlist.js", "js/welcome.js", "js/widgets.js",
}
# What is published under a fixed name; the rest is static/f/<name>.<hash>.js|css.
FIXED = {"index.html", "static/favicon.svg", "_headers", "robots.txt", "404.html", "config.json"}
FINGERPRINTED = re.compile(r"^static/f/([a-z-]+)\.([0-9a-f]{12})\.(js|css)$")
# The pages and dialogs app.js loads when they are needed.
LATER = {"autopilot", "campaign", "campaigns", "inbox", "lead", "leads", "outreach", "overview", "revenue", "selftest",
         "setup", "system"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: http: https:; "
       "connect-src 'self' http: https:; frame-src http: https:; object-src 'none'; base-uri 'none'; "
       "frame-ancestors 'none'")
NODE = shutil.which("node")
CRLF, LF, CR = b"\r\n", b"\n", b"\r"


def lf(data: bytes) -> bytes:
    return data.replace(CRLF, LF)


def tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


class ShellContentTests(unittest.TestCase):
    """site-shell/: the export root of the engine's Direct Upload preview project."""

    def test_shell_contains_exactly_the_allowlisted_files(self) -> None:
        self.assertEqual({p.name for p in SHELL.iterdir()}, SHELL_FILES)

    def test_shell_blocks_indexing_and_loads_nothing_external(self) -> None:
        robots = (SHELL / "robots.txt").read_text(encoding="utf-8")
        self.assertRegex(robots, r"(?m)^User-agent: \*$")
        self.assertRegex(robots, r"(?m)^Disallow: /$")
        for page in ("index.html", "404.html"):
            html = (SHELL / page).read_text(encoding="utf-8")
            self.assertIn('<meta name="robots" content="noindex, nofollow">', html)
            self.assertNotRegex(html, r'(?i)(?:src|href)="(?:https?:)?//')
            self.assertNotRegex(html, r"(?i)<script")
        headers = (SHELL / "_headers").read_text(encoding="utf-8")
        self.assertRegex(headers, r"(?m)^/\*$")
        for header in ("X-Robots-Tag: noindex, nofollow", "X-Content-Type-Options: nosniff",
                       "Referrer-Policy: no-referrer", "X-Frame-Options: DENY"):
            self.assertRegex(headers, r"(?m)^\s+" + re.escape(header) + r"$")


class PackageTests(unittest.TestCase):
    def test_ui_source_is_exactly_the_build_allowlist(self) -> None:
        self.assertEqual(tree(STATIC), UI_FILES)

    def test_package_json_builds_with_node_only_and_has_no_dependencies(self) -> None:
        pkg = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
        self.assertTrue(pkg["private"])
        self.assertEqual(pkg["scripts"], {"build": "node scripts/build-pages.mjs"})
        for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            self.assertNotIn(key, pkg)
        lock = json.loads((REPO / "package-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(set(lock["packages"]), {""})

    def test_served_files_are_pinned_to_lf_line_endings(self) -> None:
        attrs = (REPO / ".gitattributes").read_text(encoding="utf-8").splitlines()
        self.assertIn("site-shell/** text eol=lf", attrs)
        self.assertIn("scripts/*.mjs text eol=lf", attrs)

    def test_build_output_is_git_ignored(self) -> None:
        ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("dist/", ignored)
        self.assertIn("node_modules/", ignored)


@unittest.skipUnless(NODE, "node is not installed")
class NodeBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(REPO / "scripts", self.tmp / "scripts")
        shutil.copytree(STATIC, self.tmp / "api" / "static")
        self.src = self.tmp / "api" / "static"
        self.dist = self.tmp / "dist"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self, api_url: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != "WSE_API_URL"}
        if api_url is not None:
            env["WSE_API_URL"] = api_url
        return subprocess.run([NODE or "node", str(self.tmp / "scripts" / "build-pages.mjs")], cwd=self.tmp,  # noqa: S603
                              capture_output=True, text=True, timeout=60, env=env)

    def assert_refused(self, fragment: str = "") -> subprocess.CompletedProcess[str]:
        result = self.build()
        self.assertNotEqual(result.returncode, 0, "the build accepted a change it must refuse")
        if fragment:
            self.assertIn(fragment, result.stderr)
        return result

    def edit(self, rel: str, old: str, new: str) -> None:
        path = self.src / rel
        text = path.read_bytes()
        self.assertIn(old.encode(), text, f"{old!r} not in {rel}")
        path.write_bytes(text.replace(old.encode(), new.encode(), 1))

    # ----- what is published -----

    def published(self) -> dict[str, str]:
        """The fingerprinted files of the last build: "app.js" -> path in dist."""
        found = {}
        for rel in tree(self.dist) - FIXED:
            match = FINGERPRINTED.match(rel)
            self.assertIsNotNone(match, f"{rel} is neither a known nor a fingerprinted file")
            assert match is not None
            name, digest, kind = match.groups()
            self.assertEqual(digest, hashlib.sha256((self.dist / rel).read_bytes()).hexdigest()[:12], rel)
            self.assertNotIn(f"{name}.{kind}", found)
            found[f"{name}.{kind}"] = rel
        return found

    def test_build_publishes_one_start_file_and_fingerprinted_parts(self) -> None:
        self.dist.mkdir()
        (self.dist / "stale.html").write_text("old", encoding="utf-8")
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(FIXED <= tree(self.dist))
        self.assertFalse((self.dist / "stale.html").exists())   # stale output removed
        found = self.published()
        self.assertTrue({"app.js", "app.css"} | {f"{name}.js" for name in LATER} <= set(found), found)
        index = (self.dist / "index.html").read_text(encoding="utf-8")
        self.assertIn(f'<script type="module" src="/{found["app.js"]}"></script>', index)
        self.assertIn(f'<link rel="stylesheet" href="/{found["app.css"]}">', index)
        self.assertEqual(index.count("<script"), 1)
        self.assertNotIn("/static/app.", index)
        self.assertIn('<meta name="robots" content="noindex, nofollow">', index)
        self.assertIn(f'href="/{found["app.css"]}"', (self.dist / "404.html").read_text(encoding="utf-8"))
        self.assertEqual((self.dist / "static" / "favicon.svg").read_bytes(), lf((STATIC / "favicon.svg").read_bytes()))
        # The start file names every part, so a part is never asked for under an old name.
        start = (self.dist / found["app.js"]).read_text(encoding="utf-8")
        for name, rel in found.items():
            if name not in ("app.js", "app.css"):
                self.assertIn(f"/{rel}", start)

    def test_every_module_is_published_exactly_once(self) -> None:
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        code = "\n".join((self.dist / rel).read_text(encoding="utf-8")
                         for name, rel in self.published().items() if name.endswith(".js"))
        modules = {Path(rel).stem for rel in UI_FILES if rel.endswith(".js")}
        for name in modules:
            self.assertEqual(code.count(f"$M['{name}'] = (() => {{"), 1, name)

    def test_the_same_source_gives_the_same_names_and_a_change_a_new_one(self) -> None:
        self.assertEqual(self.build().returncode, 0)
        first = self.published()
        self.assertEqual(self.build().returncode, 0)
        self.assertEqual(self.published(), first)
        self.edit("js/revenue.js", "export class", "export const changed = 1;\nexport class")
        self.assertEqual(self.build().returncode, 0)
        second = self.published()
        self.assertEqual({name for name in first if first[name] != second[name]}, {"revenue.js", "app.js"})

    def test_the_page_knows_the_engine_without_a_request(self) -> None:
        self.assertEqual(self.build("https://engine.example.com").returncode, 0)
        index = (self.dist / "index.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="wse-config" content="'
                      '{&quot;api_url&quot;:&quot;https://engine.example.com&quot;}">', index)
        self.assertIn('<link rel="preconnect" href="https://engine.example.com" crossorigin>', index)
        self.assertEqual(self.build().returncode, 0)
        index = (self.dist / "index.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="wse-config" content="{&quot;api_url&quot;:&quot;&quot;}">', index)
        self.assertNotIn("preconnect", index)

    def test_build_refuses_a_module_form_it_cannot_bundle(self) -> None:
        for old, new in (("export class", "export default class"),
                         ("export class", "export * from './dom.js';\nexport class"),
                         ("export class", "import * as all from './dom.js';\nexport class"),
                         ("export class", "import { x } from './nothing.js';\nexport class")):
            with self.subTest(change=new[:40]):
                path = self.src / "js" / "revenue.js"
                original = path.read_bytes()
                self.edit("js/revenue.js", old, new)
                try:
                    self.assert_refused("js/revenue.js")
                    self.assertFalse(self.dist.exists())
                finally:
                    path.write_bytes(original)

    def test_build_writes_security_headers_robots_and_a_real_404(self) -> None:
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        headers = (self.dist / "_headers").read_text(encoding="utf-8")
        self.assertEqual(headers.splitlines()[0], "/*")
        for header in ("Content-Security-Policy: " + CSP, "X-Robots-Tag: noindex, nofollow",
                       "X-Content-Type-Options: nosniff", "Referrer-Policy: no-referrer", "X-Frame-Options: DENY"):
            self.assertRegex(headers, r"(?m)^  " + re.escape(header) + r"$")
        self.assertTrue(all(len(line) <= 2000 for line in headers.splitlines()))
        # The dashboard reads config.json on every load, so a changed engine address applies at once.
        self.assertRegex(headers, r"(?m)^/config\.json\n  Cache-Control: no-cache$")
        # Files with a hash in their name never change: a browser keeps them. No other path is kept.
        self.assertRegex(headers, r"(?m)^/static/f/\*\n  Cache-Control: public, max-age=31536000, immutable$")
        self.assertEqual(headers.count("Cache-Control:"), 2)
        robots = (self.dist / "robots.txt").read_text(encoding="utf-8")
        self.assertEqual(robots, "User-agent: *\nDisallow: /\n")
        page = (self.dist / "404.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="robots" content="noindex, nofollow">', page)
        self.assertIn("Not found", page)
        self.assertNotRegex(page, r"(?i)<script|<style|\sstyle=|(?:src|href)=\"(?:https?:)?//")

    def test_published_files_hold_no_code_data_or_secrets_from_the_repository(self) -> None:
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.dist.rglob("*"):
            if path.is_file():
                self.assertNotRegex(path.suffix, r"^\.(py|env|sqlite3?|db|csv|parquet|jsonl|eml|toml|ini|md)$")
                text = path.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"sk_live_|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY")

    def test_build_normalizes_crlf_checkouts(self) -> None:
        for rel in UI_FILES:
            path = self.src / rel
            path.write_bytes(lf(path.read_bytes()).replace(LF, CRLF))
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.dist.rglob("*"):
            if path.is_file():
                self.assertNotIn(CR, path.read_bytes(), path.name)

    # ----- fail closed -----

    def test_build_fails_closed_on_an_unexpected_file(self) -> None:
        for rel in ("leads.csv", "js/data.json", ".env", "previews/example/index.html"):
            with self.subTest(file=rel):
                path = self.src / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("name,phone\n", encoding="utf-8")
                self.assert_refused("unexpected file")
                self.assertFalse(self.dist.exists())
                path.unlink()

    def test_build_fails_closed_on_a_missing_file(self) -> None:
        (self.src / "js" / "helpers.js").unlink()
        self.assert_refused("missing file")
        self.assertFalse(self.dist.exists())

    def test_build_fails_closed_on_a_symlink(self) -> None:
        target = self.tmp / "secret.txt"
        target.write_text("token", encoding="utf-8")
        link = self.src / "app.css"
        link.unlink()
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.assert_refused("symbolic link")

    def test_build_fails_closed_when_the_ui_could_be_indexed_or_load_external_content(self) -> None:
        cases = [
            ("index.html", 'content="noindex, nofollow"', 'content="index, follow"', "noindex"),
            ("index.html", "<body>", '<body><img src="https://tracker.example/p.gif">', "external"),
            ("index.html", "<body>", "<body><script>alert(1)</script>", "inline script"),
            ("index.html", "<body>", '<body><div onclick="go()">', "event handler"),
            ("index.html", "<body>", '<body><p style="color:red">', "inline style"),
            ("app.css", ":root {", "@import url(https://fonts.example/x.css);\n:root {", "external"),
            ("js/dom.js", "export function clear(el) {", "export function clear(el) {\n  el.innerHTML = '';",
             "sink"),
            ("app.js", "wire();\n", "wire();\nfetch('https://collector.example/x');\n", "external"),
            # A fake key, split in the source so the repository secret scan (tests.yml) does not flag it.
            ("js/helpers.js", "export function isId",
             "const k = '" + "sk_" + "live_abcdefghijklmnop';\nexport function isId", "secret"),
            ("js/helpers.js", "export function isId", "const f = new Function('return 1');\nexport function isId",
             "sink"),
        ]
        for rel, old, new, fragment in cases:
            with self.subTest(file=rel, change=new[:40]):
                path = self.src / rel
                original = path.read_bytes()
                self.edit(rel, old, new)
                try:
                    self.assert_refused(fragment)
                    self.assertFalse(self.dist.exists())
                finally:
                    path.write_bytes(original)
        result = self.build()   # and the unmodified UI still builds
        self.assertEqual(result.returncode, 0, result.stderr)

    # ----- config.json: the engine address the deployment presets -----

    def config(self, api_url: str | None = None) -> tuple[Any, subprocess.CompletedProcess[str]]:
        result = self.build(api_url)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads((self.dist / "config.json").read_text(encoding="utf-8")), result

    def test_config_json_is_empty_without_wse_api_url(self) -> None:
        for value in (None, "", "   "):
            with self.subTest(value=value):
                config, result = self.config(value)
                self.assertEqual(config, {"api_url": ""})
                self.assertNotIn("ignored", result.stderr)

    def test_config_json_presets_an_https_origin(self) -> None:
        cases = {
            "https://engine.example.com": "https://engine.example.com",
            "https://engine.example.com/": "https://engine.example.com",
            " https://Engine.Example.com:8443/ ": "https://engine.example.com:8443",
            "http://localhost:8000": "http://localhost:8000",
            "http://127.0.0.1:8000/": "http://127.0.0.1:8000",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                config, _ = self.config(raw)
                self.assertEqual(config, {"api_url": expected})

    def test_config_json_refuses_insecure_or_odd_addresses(self) -> None:
        for raw in ("http://engine.example.com", "ftp://engine.example.com", "javascript:alert(1)",
                    "https://user:pass@engine.example.com", "https://engine.example.com/api",
                    "https://engine.example.com/?x=1", "https://engine.example.com/#x", "engine.example.com",
                    "http://192.168.1.20:8000", "not a url"):
            with self.subTest(raw=raw):
                config, result = self.config(raw)
                self.assertEqual(config, {"api_url": ""})
                self.assertIn("WSE_API_URL ignored", result.stderr)


if __name__ == "__main__":
    unittest.main()
