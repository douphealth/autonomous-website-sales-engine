"""Cloudflare Pages build (package.json -> scripts/build-pages.mjs -> dist/).

The Git-connected Pages project must build from the public repository alone and
must publish nothing but the static, noindex site-shell. These tests run the real
build in a temporary copy, so the working tree's dist/ is never touched.
"""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent
SHELL = REPO / "site-shell"
ALLOWED = {"404.html", "_headers", "index.html", "robots.txt"}
NODE = shutil.which("node")
CRLF, LF, CR = b"\r\n", b"\n", b"\r"


def lf(data: bytes) -> bytes:
    return data.replace(CRLF, LF)


class ShellContentTests(unittest.TestCase):
    def test_shell_contains_exactly_the_allowlisted_files(self):
        self.assertEqual({p.name for p in SHELL.iterdir()}, ALLOWED)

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

    def test_build_output_is_git_ignored(self):
        ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("dist/", ignored)
        self.assertIn("node_modules/", ignored)


@unittest.skipUnless(NODE, "node is not installed")
class NodeBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(REPO / "scripts", self.tmp / "scripts")
        shutil.copytree(SHELL, self.tmp / "site-shell")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self):
        return subprocess.run([NODE, str(self.tmp / "scripts" / "build-pages.mjs")], cwd=self.tmp,
                              capture_output=True, text=True, timeout=60)

    def test_build_copies_the_shell_with_lf_line_endings(self):
        (self.tmp / "dist").mkdir()
        (self.tmp / "dist" / "stale.html").write_text("old", encoding="utf-8")
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        dist = self.tmp / "dist"
        self.assertEqual({p.name for p in dist.iterdir()}, ALLOWED)   # stale output removed
        for name in ALLOWED:
            self.assertEqual((dist / name).read_bytes(), lf((SHELL / name).read_bytes()))

    def test_build_normalizes_crlf_checkouts(self):
        for name in ALLOWED:
            path = self.tmp / "site-shell" / name
            path.write_bytes(lf(path.read_bytes()).replace(LF, CRLF))
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ALLOWED:
            self.assertNotIn(CR, (self.tmp / "dist" / name).read_bytes(), name)

    def test_build_fails_closed_on_an_unexpected_file(self):
        (self.tmp / "site-shell" / "leads.csv").write_text("name,phone\n", encoding="utf-8")
        result = self.build()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected file", result.stderr)
        self.assertFalse((self.tmp / "dist").exists())

    def test_build_fails_closed_on_a_missing_file(self):
        (self.tmp / "site-shell" / "robots.txt").unlink()
        result = self.build()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing file", result.stderr)

    def test_build_fails_closed_when_the_shell_would_allow_indexing(self):
        cases = {
            "robots.txt": ("Disallow: /", "Disallow:"),
            "index.html": ('content="noindex, nofollow"', 'content="index, follow"'),
            "_headers": ("X-Robots-Tag: noindex, nofollow", "X-Robots-Tag: all"),
            "404.html": ("<p>", '<img src="https://tracker.example/p.gif"><p>'),
        }
        for name, (old, new) in cases.items():
            with self.subTest(file=name):
                path = self.tmp / "site-shell" / name
                original = path.read_bytes()
                self.assertIn(old.encode(), original)
                path.write_bytes(original.replace(old.encode(), new.encode(), 1))
                try:
                    result = self.build()
                    self.assertNotEqual(result.returncode, 0, f"{name} change was accepted")
                finally:
                    path.write_bytes(original)


if __name__ == "__main__":
    unittest.main()
