"""Regression tests for the security review fixes (fetcher, robots, outreach, payments, privacy)."""
import email
import email.policy
import json
import os
import socket
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.helpers import TempDataCase, business, insert
from wse import net
from wse.robots import RobotsPolicy
from wse.sales import compliance, outreach, payments
from wse.sitegen.build import build_one


class RobotsTests(unittest.TestCase):
    def test_longest_match_wins_over_order(self):
        p = RobotsPolicy("User-agent: *\nAllow: /\nDisallow: /contact\n", "WSEBot")
        self.assertFalse(p.can_fetch("https://x.test/contact"))
        self.assertTrue(p.can_fetch("https://x.test/"))

    def test_wildcards_and_end_anchor(self):
        p = RobotsPolicy("User-agent: *\nDisallow: /*about\nDisallow: /*.pdf$\n", "WSEBot")
        self.assertFalse(p.can_fetch("https://x.test/company/about-us"))
        self.assertFalse(p.can_fetch("https://x.test/files/a.pdf"))
        self.assertTrue(p.can_fetch("https://x.test/files/a.pdf.html"))

    def test_allow_wins_ties_and_specific_group_overrides_star(self):
        p = RobotsPolicy("User-agent: *\nDisallow: /\n\nUser-agent: wsebot\nAllow: /page\nDisallow: /page\n", "WSEBot")
        self.assertTrue(p.can_fetch("https://x.test/page"))
        self.assertTrue(p.can_fetch("https://x.test/other"))       # own group has no rule for /other
        star = RobotsPolicy("User-agent: *\nDisallow: /\n", "WSEBot")
        self.assertFalse(star.can_fetch("https://x.test/other"))
        self.assertTrue(star.can_fetch("https://x.test/robots.txt"))

    def test_crawl_delay_and_empty_disallow(self):
        p = RobotsPolicy("User-agent: *\nCrawl-delay: 4\nDisallow:\n", "WSEBot")
        self.assertEqual(p.crawl_delay(), 4.0)
        self.assertTrue(p.can_fetch("https://x.test/anything"))


class FetcherHardeningTests(TempDataCase):
    def test_slow_trickle_body_is_cut_at_deadline(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        stop = threading.Event()

        def serve():
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 100000\r\n\r\n")
            while not stop.is_set():
                try:
                    conn.sendall(b"x")
                except OSError:
                    break
                time.sleep(0.2)
            conn.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        f = net.Fetcher(None, per_host_interval=0, timeout=2)
        start = time.monotonic()
        from urllib.parse import urlsplit
        with patch.object(net, "resolve_public", return_value="127.0.0.1"), patch.object(net, "TOTAL_DEADLINE_S", 1.5), \
                patch.object(net.Fetcher, "_validate", staticmethod(urlsplit)):
            r = f.get(f"http://slow.test:{port}/", check_robots=False, use_cache=False)
        stop.set()
        srv.close()
        self.assertEqual(r.error, "timeout")
        self.assertLess(time.monotonic() - start, 6)

    def test_invalid_idna_redirect_is_bad_url(self):
        def transport(parts, url, limit):
            if parts.hostname == "ok.test":
                return 301, {"location": "http://" + "a" * 70 + ".test/"}, b"", False
            return net.Fetcher._transport(f, parts, url, limit)
        f = net.Fetcher(None, transport=transport, per_host_interval=0)
        r = f.get("http://ok.test/", check_robots=False, use_cache=False)
        self.assertIn(r.error, ("bad_url",))

    def test_truncated_cache_entry_is_not_served_for_larger_limit(self):
        calls = []

        def transport(parts, url, limit):
            calls.append(limit)
            body = b"<html>" + b"x" * 5000 + b"</html>"
            return 200, {"content-type": "text/html"}, body[:limit], len(body) > limit
        f = net.Fetcher(self.store, transport=transport, per_host_interval=0)
        small = f.get("https://c.test/", max_bytes=100, check_robots=False)
        self.assertTrue(small.truncated)
        self.assertTrue(f.get("https://c.test/", max_bytes=50, check_robots=False).from_cache)
        full = f.get("https://c.test/", max_bytes=100_000, check_robots=False)
        self.assertFalse(full.from_cache)
        self.assertFalse(full.truncated)
        self.assertEqual(len(calls), 2)


def _reply(path: Path, sender: str, subject: str, body: str, in_reply_to: str | None = None) -> None:
    msg = email.message.EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, "hello@example.invalid", subject
    if in_reply_to:
        msg["In-Reply-To"] = f"<{in_reply_to}@wse>"
    msg.set_content(body)
    path.write_bytes(bytes(msg))


class OutreachHardeningTests(TempDataCase):
    def setUp(self):
        super().setUp()
        rows = [business(i, email=f"owner@example{i}.test", email_domain=f"example{i}.test") for i in (1, 2, 3)]
        insert(self.store, *rows)
        for b in rows:
            with self.store.tx() as db:
                db.execute("INSERT INTO resolutions VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (b["id"], "probable_no_website", None, 0.1, None, "[]", "[]", "t", "t", "independent_audit"))
                db.execute("INSERT INTO opportunities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (b["id"], 1, "A", 80, 50, 0.03, "{}", "[]", "t", "t", 1))
            build_one(self.store, b)
        self.inbox = Path(self.data, "inbox")
        self.inbox.mkdir()

    def send_all(self):
        out = outreach.draft_batch(self.store, limit=10)
        outreach.approve(self.store, out["batch"], "tester")
        outreach.send_approved(self.store)
        return out

    def test_starttls_uses_verifying_context(self):
        seen = {}

        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self, context=None): seen["context"] = context
            def login(self, *a): pass
            def send_message(self, m): pass
        msg = email.message.EmailMessage()
        msg["Message-ID"] = "<x@wse>"
        with patch.dict(os.environ, {"WSE_SMTP_HOST": "smtp.example.invalid", "WSE_SMTP_USER": "u", "WSE_SMTP_PASSWORD": "p"}), \
                patch.object(outreach.smtplib, "SMTP", FakeSMTP):
            outreach._smtp_send(msg)
        import ssl
        self.assertIsInstance(seen["context"], ssl.SSLContext)
        self.assertEqual(seen["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(seen["context"].check_hostname)

    def test_placeholder_operator_details_never_go_live(self):
        problems = compliance.validate_for_send("Subject", "Body\n--\n[OPERATOR POSTAL ADDRESS]\nunsubscribe commercial message", "email")
        self.assertTrue(any("placeholder" in p for p in problems))

    def test_quoted_template_text_is_not_an_opt_out(self):
        self.send_all()
        sent = self.store.one("SELECT id, business_id FROM outreach WHERE status='sent_sandbox' ORDER BY created_at")
        quoted = "Yes, how much would that be?\n\nOn Mon, someone wrote:\n> just reply \"no thanks\" and I won't follow up.\n> To stop, reply \"unsubscribe\""
        _reply(self.inbox / "r.eml", "owner@example1.test", "Re: A website preview", quoted, sent["id"])
        counts = outreach.process_inbound(self.store, self.inbox)
        self.assertEqual(counts["positive_reply"], 1)
        self.assertEqual(counts["opt_out"], 0)

    def test_unmatched_opt_out_and_bounce_are_suppressed(self):
        self.send_all()
        _reply(self.inbox / "a.eml", "forwarder@elsewhere.test", "unsubscribe", "Please remove me")
        _reply(self.inbox / "b.eml", "MAILER-DAEMON@mx.example.invalid", "Undeliverable",
               "Delivery has failed to these recipients:\nFinal-Recipient: rfc822; owner@example2.test\n")
        oid = self.store.one("SELECT id FROM outreach WHERE business_id='fx:3'")[0]
        _reply(self.inbox / "c.eml", "alias@another.test", f"unsubscribe {oid}", "")
        counts = outreach.process_inbound(self.store, self.inbox)
        self.assertEqual(counts["opt_out"], 2)
        self.assertEqual(counts["bounce"], 1)
        self.assertTrue(compliance.is_suppressed(self.store, {"id": "x", "email": "forwarder@elsewhere.test"}))
        self.assertTrue(compliance.is_suppressed(self.store, dict(self.store.one("SELECT * FROM businesses WHERE id='fx:2'"))))
        self.assertTrue(compliance.is_suppressed(self.store, dict(self.store.one("SELECT * FROM businesses WHERE id='fx:3'"))))

    def test_list_unsubscribe_carries_outreach_id(self):
        self.send_all()
        sent_dir = Path(self.data, "outbox", "sent")
        eml = next(sent_dir.glob("*.eml"))
        msg = email.message_from_bytes(eml.read_bytes(), policy=email.policy.default)
        self.assertIn(eml.stem, msg["List-Unsubscribe"])

    def test_sandbox_touches_do_not_count_once_live(self):
        self.send_all()
        with patch.dict(os.environ, {"WSE_OUTREACH_MODE": "live"}):
            out = outreach.schedule_followups(self.store, now=datetime.now(timezone.utc) + timedelta(days=30), live=True)
        self.assertEqual(out["followups_drafted"], 0)

    def test_batch_approval_is_exact(self):
        out = outreach.draft_batch(self.store, limit=10)
        with self.assertRaises(ValueError):
            outreach.approve(self.store, "%", "tester")
        self.assertEqual(outreach.approve(self.store, out["batch"], "tester")["approved"], 3)

    def test_followups_get_their_own_batch(self):
        first = self.send_all()
        res = outreach.schedule_followups(self.store, now=datetime.now(timezone.utc) + timedelta(days=5))
        self.assertEqual(res["followups_drafted"], 3)
        self.assertNotEqual(res["batch"], first["batch"])
        self.assertEqual(outreach.approve(self.store, first["batch"], "tester")["approved"], 0)

    def test_control_characters_in_name_do_not_break_headers(self):
        subject, body = outreach.compose({"name": "Line\u2028Break\nPlumbing", "city": "Columbus"},
                                         {"website_state": "probable_no_website", "reasons": "[]"},
                                         "https://p.invalid/t/", "starter", 1, "email")
        msg = email.message.EmailMessage()
        msg["Subject"] = subject
        self.assertNotIn("\n", subject)


class PaymentsHardeningTests(TempDataCase):
    def setUp(self):
        super().setUp()
        insert(self.store, business(1))
        build_one(self.store, business(1))

    def test_growth_offer_bills_setup_and_monthly(self):
        captured = {}

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n): return json.dumps({"id": "cs_test_1", "url": "https://checkout.stripe.test/x"}).encode()

        def fake_urlopen(req, timeout=0):
            from urllib.parse import parse_qs
            captured.update({k: v[0] for k, v in parse_qs(req.data.decode()).items()})
            captured["idem"] = req.headers.get("Idempotency-key")
            return Resp()
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_x"}), patch.object(payments, "urlopen", fake_urlopen):
            order = payments.create_order(self.store, "fx:1", "growth")
        self.assertEqual(captured["mode"], "subscription")
        self.assertEqual(captured["line_items[0][price_data][recurring][interval]"], "month")
        self.assertEqual(captured["line_items[0][price_data][unit_amount]"], "4900")
        self.assertEqual(captured["line_items[1][price_data][unit_amount]"], "99900")
        self.assertNotIn("line_items[1][price_data][recurring][interval]", captured)
        self.assertEqual(captured["client_reference_id"], order["order"])

    def test_order_id_is_deterministic_and_mode_scoped(self):
        a = payments.create_order(self.store, "fx:1", "starter")
        b = payments.create_order(self.store, "fx:1", "starter")
        self.assertEqual(a["order"], b["order"])
        self.assertTrue(b["idempotent_replay"])
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_x"}), \
                patch.object(payments, "urlopen", side_effect=payments.URLError("down")):
            with self.assertRaises(RuntimeError):     # test mode does not replay the sandbox order
                payments.create_order(self.store, "fx:1", "starter")

    def test_stale_pending_checkout_is_not_replayed(self):
        a = payments.create_order(self.store, "fx:1", "starter")
        old = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.store.tx() as db:
            db.execute("UPDATE orders SET created_at=? WHERE id=?", (old, a["order"]))
        b = payments.create_order(self.store, "fx:1", "starter")
        self.assertNotEqual(a["order"], b["order"])
        self.assertEqual(self.store.one("SELECT status FROM orders WHERE id=?", (a["order"],))[0], "expired")


@unittest.skipUnless(os.name == "nt", "Windows ACL semantics")
class WindowsPrivacyTests(TempDataCase):
    def test_extra_principal_is_not_private(self):
        from wse import privacy
        out = "C:\\x\\f.txt DESKTOP\\%s:(F)\n           NT AUTHORITY\\SYSTEM:(F)\n           DESKTOP\\guest:(R)\n\nSuccessfully processed 1 files" % os.environ.get("USERNAME", "me")
        with patch.object(privacy, "_icacls", return_value=type("R", (), {"stdout": out, "returncode": 0})()):
            self.assertFalse(privacy.is_private(Path("C:/x/f.txt")))
        ok = "C:\\x\\f.txt DESKTOP\\%s:(F)\n           NT-AUTORITÄT\\SYSTEM:(F)\n\nSuccessfully processed 1 files" % os.environ.get("USERNAME", "me")
        with patch.object(privacy, "_icacls", return_value=type("R", (), {"stdout": ok, "returncode": 0})()):
            self.assertTrue(privacy.is_private(Path("C:/x/f.txt")))
        with patch.object(privacy, "_icacls", return_value=type("R", (), {"stdout": ok, "returncode": 5})()):
            self.assertFalse(privacy.is_private(Path("C:/x/f.txt")))


if __name__ == "__main__":
    unittest.main()
