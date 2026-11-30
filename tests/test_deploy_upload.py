"""Preview upload to Cloudflare Pages: project resolution, branch pinning and smoke check.

No network: the Cloudflare API and Wrangler are mocked, and the smoke check runs
against a local HTTP server on 127.0.0.1.
"""
import functools
import http.client
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from tests.helpers import TempDataCase
from wse.sales import outreach
from wse.sitegen import deploy

CREDS = {"CLOUDFLARE_API_TOKEN": "test-token-not-real", "CLOUDFLARE_ACCOUNT_ID": "0123456789abcdef0123456789abcdef"}


def project(**over):
    p = {"name": "wse-previews", "subdomain": "wse-previews.pages.dev", "domains": ["wse-previews.pages.dev"],
         "production_branch": "main"}
    p.update(over)
    return {"success": True, "errors": [], "result": p}


class PreviewTargetTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, CREDS)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_requires_credentials(self):
        with patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": "", "CLOUDFLARE_ACCOUNT_ID": ""}):
            with self.assertRaisesRegex(RuntimeError, "CLOUDFLARE_API_TOKEN"):
                deploy.preview_target("wse-previews", "https://wse-previews.pages.dev/")
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "../../x"}):
            with self.assertRaisesRegex(RuntimeError, "32-character"):
                deploy.preview_target("wse-previews", "https://wse-previews.pages.dev/")

    def test_rejects_invalid_project_names_before_any_api_call(self):
        with patch.object(deploy, "_cf_api") as api:
            for bad in ("", "../etc", "Wse-Previews", "-lead", "trail-", "a" * 59, "x/y", "wse previews"):
                with self.subTest(name=bad), self.assertRaises(ValueError):
                    deploy.preview_target(bad, "https://wse-previews.pages.dev/")
            api.assert_not_called()

    def test_existing_direct_upload_project_uses_its_production_branch(self):
        with patch.object(deploy, "_cf_api", return_value=(200, project(production_branch="production"))) as api:
            t = deploy.preview_target("wse-previews", "https://wse-previews.pages.dev/")
        self.assertEqual(t["production_branch"], "production")
        self.assertFalse(t["created"])
        api.assert_called_once_with("GET", f"/accounts/{CREDS['CLOUDFLARE_ACCOUNT_ID']}/pages/projects/wse-previews")

    def test_missing_project_is_created_as_direct_upload(self):
        calls = [(404, {"success": False, "errors": [{"code": 8000007, "message": "Project not found"}]}),
                 (200, project())]
        with patch.object(deploy, "_cf_api", side_effect=calls) as api:
            t = deploy.preview_target("wse-previews", "https://wse-previews.pages.dev/")
        self.assertTrue(t["created"])
        method, path, body = api.call_args_list[1].args
        self.assertEqual((method, path), ("POST", f"/accounts/{CREDS['CLOUDFLARE_ACCOUNT_ID']}/pages/projects"))
        self.assertEqual(body, {"name": "wse-previews", "production_branch": "main"})   # no Git source

    def test_refuses_a_git_connected_project(self):
        git = project(name="autonomous-website-sales-engine", subdomain="autonomous-website-sales-engine.pages.dev",
                      domains=["autonomous-website-sales-engine.pages.dev"],
                      source={"type": "github", "config": {"owner": "o", "repo_name": "r"}})
        with patch.object(deploy, "_cf_api", return_value=(200, git)):
            with self.assertRaisesRegex(RuntimeError, "connected to Git"):
                deploy.preview_target("autonomous-website-sales-engine",
                                      "https://autonomous-website-sales-engine.pages.dev/")

    def test_base_url_must_be_served_by_the_project(self):
        # Pages subdomains are global: a taken name gets a suffixed subdomain.
        taken = project(subdomain="wse-previews-3xk.pages.dev", domains=["wse-previews-3xk.pages.dev"])
        with patch.object(deploy, "_cf_api", return_value=(200, taken)):
            with self.assertRaisesRegex(RuntimeError, "wse-previews-3xk.pages.dev"):
                deploy.preview_target("wse-previews", "https://wse-previews.pages.dev/")
        custom = project(domains=["wse-previews.pages.dev", "previews.studio.example.test"])
        with patch.object(deploy, "_cf_api", return_value=(200, custom)):
            t = deploy.preview_target("wse-previews", "https://Previews.Studio.example.test/")
        self.assertIn("previews.studio.example.test", t["hosts"])

    def test_base_url_must_be_the_bare_host(self):
        with patch.object(deploy, "_cf_api", return_value=(200, project())):
            for bad in ("https://wse-previews.pages.dev/previews/", "https://wse-previews.pages.dev:8443/",
                        "https://wse-previews.pages.dev/?x=1", "https://user@wse-previews.pages.dev/",
                        "http://wse-previews.pages.dev/"):
                with self.subTest(url=bad), self.assertRaisesRegex(RuntimeError, "no port, path"):
                    deploy.preview_target("wse-previews", bad)

    def test_token_line_endings_are_stripped_and_bad_tokens_never_echoed(self):
        with patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": "abc-DEF_123\r\n"}):
            self.assertEqual(deploy._credentials()[0], "abc-DEF_123")
        secret = "SECRET-tok\ren-value"
        with patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": secret}):
            with self.assertRaises(RuntimeError) as ctx:
                deploy._credentials()
        self.assertNotIn("SECRET", str(ctx.exception) + repr(ctx.exception))

    def test_cf_api_never_surfaces_errors_that_quote_headers(self):
        token = CREDS["CLOUDFLARE_API_TOKEN"]
        for exc in (ValueError(f"Invalid header value b'Bearer {token}'"), http.client.InvalidURL(f"x {token}"),
                    OSError(f"socket error {token}")):
            with self.subTest(exc=type(exc).__name__), patch.object(deploy, "urlopen", side_effect=exc):
                with self.assertRaises(RuntimeError) as ctx:
                    deploy._cf_api("GET", f"/accounts/{CREDS['CLOUDFLARE_ACCOUNT_ID']}/pages/projects/wse-previews")
            self.assertNotIn(token, str(ctx.exception) + repr(ctx.exception))
            self.assertIsNone(ctx.exception.__cause__)
            self.assertTrue(ctx.exception.__suppress_context__)
            self.assertNotIn(CREDS["CLOUDFLARE_ACCOUNT_ID"], str(ctx.exception))

    def test_api_errors_are_reported_without_the_token(self):
        with patch.object(deploy, "_cf_api", return_value=(403, {"success": False, "errors": [
                {"code": 10000, "message": "Authentication error"}]})):
            with self.assertRaises(RuntimeError) as ctx:
                deploy.preview_target("wse-previews", "https://wse-previews.pages.dev/")
        self.assertIn("Authentication error", str(ctx.exception))
        self.assertNotIn(CREDS["CLOUDFLARE_API_TOKEN"], str(ctx.exception))

    def test_cf_api_sends_bearer_token_in_header_only(self):
        seen = {}

        def fake_urlopen(req, timeout):
            seen["req"] = req
            raise HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"success":false,"errors":[]}'))

        with patch.object(deploy, "urlopen", side_effect=fake_urlopen):
            status, payload = deploy._cf_api("GET", "/accounts/x/pages/projects/wse-previews")
        self.assertEqual((status, payload["success"]), (404, False))
        req = seen["req"]
        self.assertEqual(req.get_header("Authorization"), f"Bearer {CREDS['CLOUDFLARE_API_TOKEN']}")
        self.assertNotIn(CREDS["CLOUDFLARE_API_TOKEN"], req.full_url)
        self.assertTrue(req.full_url.startswith("https://api.cloudflare.com/client/v4/"))


class UploadTests(TempDataCase):
    def test_wrangler_deploys_to_the_production_branch_explicitly(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        token_dir = "T" * 24
        (root / token_dir).mkdir()
        creds = {**CREDS, "CLOUDFLARE_API_TOKEN": CREDS["CLOUDFLARE_API_TOKEN"] + "\r\n"}   # e.g. Get-Content -Raw
        with patch.dict(os.environ, creds), patch.object(deploy.shutil, "which", return_value="/usr/bin/npx"), \
                patch.object(deploy, "_run_bounded", return_value=(0, f"Uploaded {token_dir}/index.html\nDone")) as run:
            out = deploy.upload_cloudflare(root, "wse-previews", "production")
        self.assertEqual((out["returncode"], out["timed_out"]), (0, False))
        self.assertNotIn(token_dir, out["tail"])   # preview tokens are redacted from printed output
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:6], ["/usr/bin/npx", "--yes", "wrangler@4", "pages", "deploy", str(root.resolve())])
        self.assertEqual(cmd[cmd.index("--project-name") + 1], "wse-previews")
        self.assertEqual(cmd[cmd.index("--branch") + 1], "production")   # never inferred from the Git checkout
        self.assertIn("--commit-dirty=true", cmd)
        kwargs = run.call_args.kwargs
        # Wrangler runs outside the upload root and keeps its cache elsewhere, so the
        # export holds only the shell and the preview directories.
        self.assertNotEqual(Path(kwargs["cwd"]).resolve(), root.resolve())
        self.assertFalse(Path(kwargs["env"]["WRANGLER_CACHE_DIR"]).resolve().is_relative_to(root.resolve()))
        self.assertIn("npm_config_cache", kwargs["env"])
        self.assertEqual(kwargs["env"]["CLOUDFLARE_API_TOKEN"], CREDS["CLOUDFLARE_API_TOKEN"])   # stripped
        self.assertEqual(kwargs["timeout"], deploy.UPLOAD_TIMEOUT_S)

    def test_relative_export_root_is_passed_as_an_absolute_path(self):
        export = Path(tempfile.mkdtemp(dir=self.data))
        previous = os.getcwd()
        # Work from the export's parent: CI temp dirs can sit on another drive than the checkout,
        # where no relative path exists. Restore the cwd before tearDown removes the directory.
        os.chdir(export.parent)
        try:
            with patch.dict(os.environ, CREDS), patch.object(deploy.shutil, "which", return_value="npx"), \
                    patch.object(deploy, "_run_bounded", return_value=(0, "")) as run:
                deploy.upload_cloudflare(Path(export.name), "wse-previews", "main")
        finally:
            os.chdir(previous)
        directory = Path(run.call_args.args[0][5])
        self.assertTrue(directory.is_absolute())
        self.assertEqual(directory, export.resolve())

    def test_cli_checks_the_target_before_exporting_and_deploys_to_its_branch(self):
        from wse import cli
        self.enterContext(patch.object(cli, "_store", return_value=self.store))   # no second open handle
        with patch.dict(os.environ, {**CREDS, "WSE_DEMO_BASE_URL": "https://wse-previews.pages.dev/"}), \
                patch.object(deploy, "preview_target", side_effect=RuntimeError("connected to Git")), \
                patch.object(deploy, "export_demos") as export:
            with self.assertRaisesRegex(RuntimeError, "connected to Git"):
                cli.main(["export-demos", "--upload", "--project", "wse-previews"])
            export.assert_not_called()
        target = {"project": "wse-previews", "production_branch": "production", "hosts": ["wse-previews.pages.dev"],
                  "created": False}
        with patch.dict(os.environ, {**CREDS, "WSE_DEMO_BASE_URL": "https://wse-previews.pages.dev/"}), \
                patch.object(deploy, "preview_target", return_value=target), \
                patch.object(deploy, "export_demos", return_value={"exported": 0, "qa_failed": 0, "root": "."}), \
                patch.object(deploy, "upload_cloudflare", return_value={"returncode": 1, "timed_out": False,
                                                                        "branch": "production", "tail": ""}) as upload, \
                patch.object(deploy, "smoke_check") as smoke, patch("builtins.print"):
            cli.main(["export-demos", "--upload", "--project", "wse-previews"])
        self.assertEqual(upload.call_args.args[1:], ("wse-previews", "production"))
        smoke.assert_not_called()   # a failed upload is reported, not smoke-tested
        self.assertIsNone(outreach.verified_preview_base(self.store))   # and is not a verified base for outreach

    def test_verified_upload_is_what_live_outreach_may_link_to(self):
        from wse import cli
        self.enterContext(patch.object(cli, "_store", return_value=self.store))
        target = {"project": "wse-previews", "production_branch": "main", "hosts": ["wse-previews.pages.dev"],
                  "created": False}

        uploaded, later = "a" * 24, "b" * 24
        root = Path(tempfile.mkdtemp(dir=self.data))
        (root / uploaded).mkdir()
        (root / ".wrangler").mkdir()   # tool directories are not previews
        base = "https://wse-previews.pages.dev/"

        def run(upload, smoke, export_root=root):
            upload_mock = (patch.object(deploy, "upload_cloudflare", side_effect=upload) if isinstance(upload, BaseException)
                           else patch.object(deploy, "upload_cloudflare", return_value={
                               "returncode": upload, "timed_out": False, "branch": "main", "tail": ""}))
            with patch.dict(os.environ, {**CREDS, "WSE_DEMO_BASE_URL": base}), \
                    patch.object(deploy, "preview_target", return_value=target), \
                    patch.object(deploy, "export_demos", return_value={"exported": 1, "qa_failed": 0,
                                                                       "root": str(export_root)}), \
                    upload_mock, patch.object(deploy, "smoke_check", return_value=smoke), patch("builtins.print"):
                cli.main(["export-demos", "--upload", "--project", "wse-previews"])

        ok = {"preview_ok": True, "unknown_path_404": True}
        run(0, ok)
        verified = outreach.verified_preview(self.store)
        self.assertEqual(verified, (base, frozenset({uploaded})))
        self.assertIsNone(outreach.preview_link_problem(verified, f"See {base}{uploaded}/ for the preview."))
        # A lead built after the upload has a token that was never published.
        self.assertIn("not in the latest verified upload",
                      outreach.preview_link_problem(verified, f"See {base}{later}/"))
        self.assertIn("no link on the verified preview host",
                      outreach.preview_link_problem(verified, f"See https://old.example.test/{uploaded}/"))

        run(0, {"preview_ok": False, "unknown_path_404": True})   # latest upload broken: stop live links
        self.assertIsNone(outreach.verified_preview(self.store))
        self.assertIn("not uploaded and verified", outreach.preview_link_problem(None, f"See {base}{uploaded}/"))

        run(0, ok)
        self.assertIsNotNone(outreach.verified_preview(self.store))
        with self.assertRaises(KeyboardInterrupt):   # Ctrl+C mid-upload: the deployment state is unknown
            run(KeyboardInterrupt(), ok)
        self.assertIsNone(outreach.verified_preview(self.store))

        empty = Path(tempfile.mkdtemp(dir=self.data))   # nothing exported: no preview was probed
        run(0, {"preview_ok": None, "unknown_path_404": True}, export_root=empty)
        self.assertIsNone(outreach.verified_preview(self.store))

    def test_redaction_happens_before_truncation(self):
        root = Path(tempfile.mkdtemp(dir=self.data))
        token = "AbCdEfGhIjKlMnOpQrStUvWx"
        (root / token).mkdir()
        after = "/img/hero.png is 30 MiB" + "y" * 770   # 793 chars: the last 800 start 7 chars into the token
        output = "x" * 1000 + token + after
        self.assertIn(token[-7:], output[-800:])        # unredacted truncation would leak these
        with patch.dict(os.environ, CREDS), patch.object(deploy.shutil, "which", return_value="npx"), \
                patch.object(deploy, "_run_bounded", return_value=(1, output)):
            tail = deploy.upload_cloudflare(root, "wse-previews", "main")["tail"]
        self.assertEqual(tail, "<token>" + after)
        self.assertNotIn(token[-7:], tail)

    def test_base_url_line_endings_are_stripped_and_inner_control_characters_refused(self):
        with patch.dict(os.environ, {"WSE_DEMO_BASE_URL": "https://wse-previews.pages.dev\r\n"}):
            self.assertEqual(deploy.demo_base_url(), "https://wse-previews.pages.dev/")
        for bad in ("https://wse-pre\rviews.pages.dev/", "https://wse-previews.pages.dev/\tx/",
                    'https://wse-previews.pages.dev/"x'):
            with self.subTest(url=bad), patch.dict(os.environ, {"WSE_DEMO_BASE_URL": bad}):
                with self.assertRaisesRegex(RuntimeError, "whitespace, control"):
                    deploy.demo_base_url()
        self.assertEqual(deploy._http_status("http://127.0.0.1/a b"), (0, ""))   # InvalidURL is not a crash

    def test_upload_refuses_without_credentials_or_with_a_bad_name(self):
        with patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": ""}), self.assertRaises(RuntimeError):
            deploy.upload_cloudflare(Path("."), "wse-previews", "main")
        with patch.dict(os.environ, CREDS), self.assertRaises(ValueError):
            deploy.upload_cloudflare(Path("."), "--help", "main")


class RunBoundedTests(unittest.TestCase):
    """Real child processes: no mocks."""

    def test_utf8_output_is_decoded_whatever_the_locale(self):
        code, out = deploy._run_bounded(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write('\\u26c5\\ufe0f wrangler'.encode('utf-8'))"],
            timeout=60, env=dict(os.environ), cwd=".")
        self.assertEqual(code, 0)
        self.assertEqual(out, "⛅️ wrangler")

    def test_child_keeps_the_console_group_and_gets_no_stdin(self):
        proc = unittest.mock.MagicMock(returncode=0)
        proc.communicate.return_value = (b"ok", None)
        with patch.object(deploy.subprocess, "Popen", return_value=proc) as popen:
            deploy._run_bounded(["npx"], timeout=5, env={}, cwd=".")
        kwargs = popen.call_args.kwargs
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)   # no cmd.exe "Terminate batch job?" prompt
        self.assertNotIn("creationflags", kwargs)            # Ctrl+C must still reach Wrangler on Windows
        self.assertEqual(kwargs.get("start_new_session", False), os.name != "nt")

    def test_interrupt_kills_the_tree(self):
        killed = []
        real_kill = deploy._kill_tree

        def spy(proc):
            killed.append(proc)
            real_kill(proc)

        real_popen, calls = subprocess.Popen, []

        def popen(*args, **kwargs):   # only the Wrangler stand-in is "interrupted"; taskkill runs normally
            proc = real_popen(*args, **kwargs)
            calls.append(proc)
            if len(calls) == 1:
                proc.communicate = unittest.mock.Mock(side_effect=KeyboardInterrupt)
            return proc

        with patch.object(deploy, "_kill_tree", side_effect=spy), patch.object(subprocess, "Popen", side_effect=popen):
            with self.assertRaises(KeyboardInterrupt):
                deploy._run_bounded([sys.executable, "-c", "import time; time.sleep(120)"], timeout=60,
                                    env=dict(os.environ), cwd=".")
        self.assertEqual(len(killed), 1)
        self.assertIsNotNone(killed[0].wait(timeout=30))
        killed[0].stdout.close()

    def test_timeout_kills_the_whole_process_tree(self):
        # The grandchild inherits the output pipe, as node/wrangler does under npx.cmd.
        child = "import time; time.sleep(120)"
        parent = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); "
                  "print('started', flush=True); time.sleep(120)")
        start = time.monotonic()
        code, out = deploy._run_bounded([sys.executable, "-c", parent], timeout=3, env=dict(os.environ), cwd=".")
        self.assertIsNone(code)
        self.assertLess(time.monotonic() - start, 60)
        self.assertIn("started", out)


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class SmokeCheckTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        handler = functools.partial(_Quiet, directory=str(self.root))
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/"

    def write_preview(self, token, canonical):
        (self.root / token).mkdir()
        (self.root / token / "index.html").write_text(f'<link rel="canonical" href="{canonical}">', encoding="utf-8")

    def test_live_preview_and_real_404_pass(self):
        token = "tok" + "a" * 21
        self.write_preview(token, self.base + token + "/")
        self.assertEqual(deploy.smoke_check(self.root, self.base, attempts=1),
                         {"preview_ok": True, "unknown_path_404": True})

    def test_preview_built_for_another_base_url_fails(self):
        token = "tok" + "b" * 21
        self.write_preview(token, "https://preview.invalid/" + token + "/")
        out = deploy.smoke_check(self.root, self.base, attempts=1)
        self.assertFalse(out["preview_ok"])

    def test_tool_directories_in_the_export_root_are_not_probed(self):
        (self.root / ".wrangler" / "cache").mkdir(parents=True)   # sorts before every token
        token = "tok" + "d" * 21
        self.write_preview(token, self.base + token + "/")
        self.assertEqual(deploy.smoke_check(self.root, self.base, attempts=1),
                         {"preview_ok": True, "unknown_path_404": True})

    def test_report_contains_no_tokens(self):
        token = "tok" + "c" * 21
        self.write_preview(token, self.base + token + "/")
        self.assertNotIn(token, json.dumps(deploy.smoke_check(self.root, self.base, attempts=1)))


if __name__ == "__main__":
    unittest.main()
