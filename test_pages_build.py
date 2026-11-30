"""Cloudflare Pages build (package.json -> scripts/build-pages.mjs -> dist/).

The Git-connected Pages project builds from the public repository alone and publishes the
campaign control plane UI (api/static) with noindex, no-referrer, DENY-framing headers and a
strict Content-Security-Policy. It must publish nothing else: no repository code, no data/, no
secrets. These tests run the real build in a temporary copy, so the working tree's dist/ is never
touched.

site-shell/ is no longer part of the Pages build; it stays the export root for the engine's
Direct Upload previews (`python -m wse export-demos`), so its noindex guarantees are checked here
too.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent
SHELL = REPO / "site-shell"
STATIC = REPO / "api" / "static"
SHELL_FILES = {"404.html", "_headers", "index.html", "robots.txt"}
UI_FILES = {
    "index.html", "app.css", "app.js", "favicon.svg",
    "js/api.js", "js/campaign.js", "js/dom.js", "js/helpers.js", "js/lead.js", "js/outreach.js",
}
PUBLISHED = {("index.html" if f == "index.html" else f"static/{f}") for f in UI_FILES} | {
    "_headers", "robots.txt", "404.html"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: http: https:; "
       "connect-src 'self' http: https:; frame-src http: https:; object-src 'none'; base-uri 'none'; "
       "frame-ancestors 'none'")
NODE = shutil.which("node")
CRLF, LF, CR = b"\r\n", b"\n", b"\r"


def lf(data: bytes) -> bytes:
    return data.replace(CRLF, LF)


def tree(root: Path) -> set:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


class ShellContentTests(unittest.TestCase):
    """site-shell/: the export root of the engine's Direct Upload preview project."""

    def test_shell_contains_exactly_the_allowlisted_files(self):
        self.assertEqual({p.name for p in SHELL.iterdir()}, SHELL_FILES)

    def test_shell_blocks_indexing_and_loads_nothing_external(self):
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
    def test_ui_source_is_exactly_the_build_allowlist(self):
        self.assertEqual(tree(STATIC), UI_FILES)

    def test_package_json_builds_with_node_only_and_has_no_dependencies(self):
        pkg = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
        self.assertTrue(pkg["private"])
        self.assertEqual(pkg["scripts"], {"build": "node scripts/build-pages.mjs"})
        for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            self.assertNotIn(key, pkg)
        lock = json.loads((REPO / "package-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(set(lock["packages"]), {""})

    def test_served_files_are_pinned_to_lf_line_endings(self):
        attrs = (REPO / ".gitattributes").read_text(encoding="utf-8").splitlines()
        self.assertIn("site-shell/** text eol=lf", attrs)
        self.assertIn("scripts/*.mjs text eol=lf", attrs)

    def test_build_output_is_git_ignored(self):
        ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("dist/", ignored)
        self.assertIn("node_modules/", ignored)


@unittest.skipUnless(NODE, "node is not installed")
class NodeBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(REPO / "scripts", self.tmp / "scripts")
        shutil.copytree(STATIC, self.tmp / "api" / "static")
        self.src = self.tmp / "api" / "static"
        self.dist = self.tmp / "dist"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self):
        return subprocess.run([NODE, str(self.tmp / "scripts" / "build-pages.mjs")], cwd=self.tmp,  # noqa: S603
                              capture_output=True, text=True, timeout=60)

    def assert_refused(self, fragment=""):
        result = self.build()
        self.assertNotEqual(result.returncode, 0, "the build accepted a change it must refuse")
        if fragment:
            self.assertIn(fragment, result.stderr)
        return result

    def edit(self, rel, old, new):
        path = self.src / rel
        text = path.read_bytes()
        self.assertIn(old.encode(), text, f"{old!r} not in {rel}")
        path.write_bytes(text.replace(old.encode(), new.encode(), 1))

    # ----- what is published -----

    def test_build_publishes_the_ui_at_the_paths_fastapi_serves(self):
        self.dist.mkdir()
        (self.dist / "stale.html").write_text("old", encoding="utf-8")
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(tree(self.dist), PUBLISHED)   # stale output removed, nothing else added
        self.assertEqual((self.dist / "index.html").read_bytes(), lf((STATIC / "index.html").read_bytes()))
        for rel in UI_FILES - {"index.html"}:
            self.assertEqual((self.dist / "static" / rel).read_bytes(), lf((STATIC / rel).read_bytes()), rel)
        index = (self.dist / "index.html").read_text(encoding="utf-8")
        self.assertIn('<script type="module" src="/static/app.js"></script>', index)
        self.assertIn('<meta name="robots" content="noindex, nofollow">', index)

    def test_build_writes_security_headers_robots_and_a_real_404(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        headers = (self.dist / "_headers").read_text(encoding="utf-8")
        self.assertEqual(headers.splitlines()[0], "/*")
        for header in ("Content-Security-Policy: " + CSP, "X-Robots-Tag: noindex, nofollow",
                       "X-Content-Type-Options: nosniff", "Referrer-Policy: no-referrer", "X-Frame-Options: DENY"):
            self.assertRegex(headers, r"(?m)^  " + re.escape(header) + r"$")
        self.assertTrue(all(len(line) <= 2000 for line in headers.splitlines()))
        robots = (self.dist / "robots.txt").read_text(encoding="utf-8")
        self.assertEqual(robots, "User-agent: *\nDisallow: /\n")
        page = (self.dist / "404.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="robots" content="noindex, nofollow">', page)
        self.assertIn("Not found", page)
        self.assertNotRegex(page, r"(?i)<script|<style|\sstyle=|(?:src|href)=\"(?:https?:)?//")

    def test_published_files_hold_no_code_data_or_secrets_from_the_repository(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.dist.rglob("*"):
            if path.is_file():
                self.assertNotRegex(path.suffix, r"^\.(py|env|sqlite3?|db|csv|parquet|jsonl|eml|toml|ini|md)$")
                text = path.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"sk_live_|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY")

    def test_build_normalizes_crlf_checkouts(self):
        for rel in UI_FILES:
            path = self.src / rel
            path.write_bytes(lf(path.read_bytes()).replace(LF, CRLF))
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.dist.rglob("*"):
            if path.is_file():
                self.assertNotIn(CR, path.read_bytes(), path.name)

    # ----- fail closed -----

    def test_build_fails_closed_on_an_unexpected_file(self):
        for rel in ("leads.csv", "js/data.json", ".env", "previews/example/index.html"):
            with self.subTest(file=rel):
                path = self.src / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("name,phone\n", encoding="utf-8")
                self.assert_refused("unexpected file")
                self.assertFalse(self.dist.exists())
                path.unlink()

    def test_build_fails_closed_on_a_missing_file(self):
        (self.src / "js" / "helpers.js").unlink()
        self.assert_refused("missing file")
        self.assertFalse(self.dist.exists())

    def test_build_fails_closed_on_a_symlink(self):
        target = self.tmp / "secret.txt"
        target.write_text("token", encoding="utf-8")
        link = self.src / "app.css"
        link.unlink()
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.assert_refused("symbolic link")

    def test_build_fails_closed_when_the_ui_could_be_indexed_or_load_external_content(self):
        cases = [
            ("index.html", 'content="noindex, nofollow"', 'content="index, follow"', "noindex"),
            ("index.html", "<body>", '<body><img src="https://tracker.example/p.gif">', "external"),
            ("index.html", "<body>", "<body><script>alert(1)</script>", "inline script"),
            ("index.html", "<body>", '<body><div onclick="go()">', "event handler"),
            ("index.html", "<body>", '<body><p style="color:red">', "inline style"),
            ("app.css", ":root {", "@import url(https://fonts.example/x.css);\n:root {", "external"),
            ("js/dom.js", "export function clear(el) {", "export function clear(el) {\n  el.innerHTML = '';",
             "sink"),
            ("app.js", "wire();\nboot();", "wire();\nboot();\nfetch('https://collector.example/x');", "external"),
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


if __name__ == "__main__":
    unittest.main()
