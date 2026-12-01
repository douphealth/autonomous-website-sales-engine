import hashlib
import hmac
import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.helpers import TempDataCase, business, insert
from wse import dashboard
from wse.ops import backup, scheduler
from wse.sales import compliance, outreach, payments
from wse.sitegen import qa
from wse.sitegen.build import build_one
from wse.sitegen.content import facts_from_business
from wse.sitegen.render import render_site
from wse.store import Store


class SitegenTests(TempDataCase):
    def test_render_passes_static_qa(self):
        f = facts_from_business(business(1))
        files = render_site(f, demo=True, base_url="https://preview.invalid/tok/")
        report = qa.static_checks(files, f, base_url="https://preview.invalid/tok/", demo=True)
        self.assertTrue(report["passed"], report["errors"])
        self.assertIn("Disallow: /", files["robots.txt"])
        self.assertIn('content="noindex,nofollow"', files["index.html"])
        ld = [json.loads(x) for x in __import__("re").findall(r'application/ld\+json">(.*?)</script>', files["index.html"])]
        self.assertEqual(ld[0]["telephone"], "+16145550101")
        self.assertNotIn("aggregateRating", files["index.html"])

    def test_production_build_is_indexable(self):
        f = facts_from_business(business(1))
        files = render_site(f, demo=False, base_url="https://www.example.test/")
        self.assertNotIn("noindex", files["index.html"])
        self.assertIn("Sitemap: https://www.example.test/sitemap.xml", files["robots.txt"])
        self.assertTrue(qa.static_checks(files, f, base_url="https://www.example.test/", demo=False)["passed"])

    def test_qa_blocks_invented_claims_and_wrong_phone(self):
        f = facts_from_business(business(1))
        files = render_site(f, demo=True, base_url="https://preview.invalid/t/")
        files["index.html"] = files["index.html"].replace("Three simple steps.", "Licensed and insured, 5-star reviews.")
        files["contact/index.html"] = files["contact/index.html"].replace("tel:+16145550101", "tel:+16145550199", 1)
        errors = " ".join(qa.static_checks(files, f, base_url="https://preview.invalid/t/", demo=True)["errors"])
        self.assertIn("unverified claim", errors)
        self.assertIn("verified phone", errors)

    def test_contrast(self):
        self.assertAlmostEqual(qa.contrast("#000000", "#ffffff"), 21.0, places=1)
        self.assertLess(qa.contrast("#777777", "#888888"), 1.5)

    def test_build_registers_site(self):
        insert(self.store, business(1))
        res = build_one(self.store, business(1))
        self.assertEqual(res["status"], "qa_passed")
        row = self.store.one("SELECT * FROM sites")
        self.assertTrue(Path(row["path"], "index.html").is_file())
        self.assertGreaterEqual(len(row["demo_token"]), 20)


class DeployTests(TempDataCase):
    def test_export_demos_requires_base_and_rebuilds_urls(self):
        from wse.sitegen import deploy
        insert(self.store, business(1))
        build_one(self.store, business(1))
        with patch.dict(os.environ, {"WSE_DEMO_BASE_URL": ""}):
            with self.assertRaises(RuntimeError):
                deploy.export_demos(self.store)
        with patch.dict(os.environ, {"WSE_DEMO_BASE_URL": "https://previews.example.test"}):
            out = deploy.export_demos(self.store)
        self.assertEqual(out["exported"], 1)
        token = self.store.one("SELECT demo_token FROM sites")[0]
        html = Path(out["root"], token, "index.html").read_text(encoding="utf-8")
        self.assertIn(f"https://previews.example.test/{token}/", html)
        self.assertIn("Disallow: /", Path(out["root"], "robots.txt").read_text(encoding="utf-8"))
        # The export root is the repository's site-shell, byte for byte.
        for name in deploy.SHELL_FILES:
            served = Path(out["root"], name).read_bytes()
            self.assertEqual(served, (deploy.SHELL_DIR / name).read_bytes().replace(b"\r\n", b"\n"))
            self.assertNotIn(b"\r", served)
        headers = Path(out["root"], "_headers").read_text(encoding="utf-8")
        self.assertIn("Referrer-Policy: no-referrer", headers)
        self.assertIn("X-Robots-Tag: noindex", headers)


class ComplianceOutreachTests(TempDataCase):
    def setUp(self):
        super().setUp()
        b = business(1, email="owner@example1.test", email_domain="example1.test")
        insert(self.store, b, business(2))
        for bid, state in (("fx:1", "probable_no_website"), ("fx:2", "probable_no_website")):
            with self.store.tx() as db:
                db.execute("INSERT INTO resolutions VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (bid, state, None, 0.1, None, "[]", "[]", "t", "t", "independent_audit"))
                db.execute("INSERT INTO opportunities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (bid, 1, "A", 80, 50, 0.03, "{}", "[]", "t", "t", 1))
        build_one(self.store, dict(self.store.one("SELECT * FROM businesses WHERE id='fx:1'")))

    def test_validate(self):
        self.assertIn("deceptive subject pattern", compliance.validate("RE: your invoice", "unsubscribe commercial message", "email"))
        self.assertIn("missing opt-out instructions", compliance.validate("Hi", "hello commercial message", "email"))
        self.assertIn("automated SMS/calls are disabled (TCPA)", compliance.validate("", "", "sms"))
        body = "x" + compliance.footer("email")
        self.assertEqual(compliance.validate("A website preview for X", body, "email"), [])

    def test_draft_approve_send_sandbox_and_suppression(self):
        out = outreach.draft_batch(self.store, limit=10)
        self.assertEqual(out["drafted"], 1)          # fx:2 has no site yet
        self.assertEqual(out["skipped_no_site"], 1)
        self.assertIn("operator.postal_address missing", out["operator_problems"])
        msg = self.store.one("SELECT * FROM outreach")
        self.assertIn("unsubscribe", msg["body"].lower())
        self.assertIn("couldn't find one", msg["body"])
        with self.assertRaises(ValueError):
            outreach.approve(self.store, out["batch"], approver="")
        self.assertEqual(outreach.approve(self.store, out["batch"], approver="tester")["approved"], 1)
        with patch.object(outreach, "_smtp_send", side_effect=AssertionError("SMTP must not be used in sandbox")):
            res = outreach.send_approved(self.store, live=True)   # live requested but not configured -> sandbox
        self.assertEqual(res["mode"], "sandbox")
        self.assertEqual(res["sent"], 1)
        self.assertEqual(self.store.one("SELECT status FROM outreach")[0], "sent_sandbox")
        self.assertTrue(any(Path(self.data, "outbox", "sent").glob("*.eml")))

    def test_suppression_checked_at_send_time(self):
        out = outreach.draft_batch(self.store)
        outreach.approve(self.store, out["batch"], "tester")
        compliance.suppress(self.store, "email", "OWNER@example1.test", "opt_out")
        self.assertEqual(self.store.one("SELECT status FROM outreach")[0], "cancelled_suppressed")
        self.assertEqual(outreach.send_approved(self.store)["sent"], 0)

    def test_inbound_opt_out_and_followups(self):
        out = outreach.draft_batch(self.store)
        outreach.approve(self.store, out["batch"], "tester")
        outreach.send_approved(self.store)
        later = datetime.now(timezone.utc) + timedelta(days=5)
        self.assertEqual(outreach.schedule_followups(self.store, now=later)["followups_drafted"], 1)
        oid = self.store.one("SELECT id FROM outreach WHERE touch=1")[0]
        eml = Path(self.data, "reply.eml")
        eml.write_bytes(f"From: owner@example1.test\nIn-Reply-To: <{oid}@wse>\nSubject: Re: preview\n\nPlease unsubscribe me.\n".encode())
        self.assertEqual(outreach.process_inbound(self.store, eml)["opt_out"], 1)
        b = dict(self.store.one("SELECT * FROM businesses WHERE id='fx:1'"))
        self.assertTrue(compliance.is_suppressed(self.store, b))
        self.assertEqual(self.store.one("SELECT stage FROM crm WHERE business_id='fx:1'")[0], "opted_out")
        self.assertEqual(self.store.one("SELECT COUNT(*) FROM outreach WHERE status='draft'")[0], 0)

    def test_send_window(self):
        tz = compliance.TZ
        self.assertTrue(compliance.in_send_window(datetime(2026, 12, 1, 10, tzinfo=tz)))   # Tuesday 10:00
        self.assertFalse(compliance.in_send_window(datetime(2026, 12, 5, 10, tzinfo=tz)))  # Saturday
        self.assertFalse(compliance.in_send_window(datetime(2026, 12, 1, 20, tzinfo=tz)))


class PaymentTests(TempDataCase):
    def setUp(self):
        super().setUp()
        insert(self.store, business(1))
        build_one(self.store, business(1))

    def test_sandbox_order_idempotent_and_paid(self):
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            a = payments.create_order(self.store, "fx:1", "starter")
            b = payments.create_order(self.store, "fx:1", "starter")
        self.assertEqual(a["provider"], "sandbox")
        self.assertEqual(a["order"], b["order"])
        self.assertTrue(b["idempotent_replay"])
        payments.mark_paid_sandbox(self.store, a["order"])
        self.assertEqual(payments.mark_paid_sandbox(self.store, a["order"])["idempotent_replay"], True)
        self.assertEqual(self.store.one("SELECT source FROM outcomes")[0], "sandbox")

    def test_live_key_refused_without_flag(self):
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_live_x", "WSE_PAYMENTS_LIVE": ""}):
            with self.assertRaises(RuntimeError):
                payments.create_order(self.store, "fx:1", "growth")

    def test_webhook_signature(self):
        payload = json.dumps({"type": "checkout.session.completed", "data": {"object": {
            "client_reference_id": "ord_x", "payment_status": "paid", "livemode": False}}}).encode()
        ts = int(time.time())
        sig = hmac.new(b"whsec_test", f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
        self.assertTrue(payments.verify_signature(payload, f"t={ts},v1={sig}", "whsec_test"))
        self.assertFalse(payments.verify_signature(payload, f"t={ts},v1={'0' * 64}", "whsec_test"))
        self.assertFalse(payments.verify_signature(payload, f"t={ts - 1000},v1={sig}", "whsec_test"))
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_test"}):
            with self.assertRaises(PermissionError):
                payments.handle_webhook(self.store, payload, "t=1,v1=bad")


class OpsTests(TempDataCase):
    def test_backup_restore_roundtrip(self):
        db = Path(self.data, "wse.sqlite3")
        s = Store(db)
        insert(s, business(1))
        s.log("t", "x")
        out = backup.backup(s, keep=2)
        self.assertTrue(out["integrity_ok"])
        for _ in range(3):
            backup.backup(s, keep=2)
        self.assertEqual(len(list(Path(self.data, "backups").glob("wse-*.sqlite3"))), 2)
        with s.tx() as d:
            d.execute("DELETE FROM businesses")
        s.close()
        src = max(Path(self.data, "backups").glob("wse-*.sqlite3"), key=lambda f: f.stat().st_mtime_ns)
        with self.assertRaises(RuntimeError):
            backup.restore(src, target=db)
        res = backup.restore(src, force=True, target=db)
        self.assertEqual(res["rows"]["businesses"], 1)
        self.assertTrue(db.with_suffix(".pre-restore.sqlite3").exists())

    def test_cycle_isolates_stage_failures_and_lock(self):
        out = scheduler.run_cycle(self.store, stages=["no_such_stage", "dashboard"], network=False)
        self.assertEqual(out["status"], "degraded")
        self.assertFalse(out["stages"]["no_such_stage"]["ok"])
        self.assertTrue(out["stages"]["dashboard"]["ok"])
        self.assertTrue(scheduler.acquire_lock())
        self.assertEqual(scheduler.run_cycle(self.store, stages=["dashboard"])["status"], "skipped")
        scheduler.release_lock()

    def test_dashboard_on_empty_store(self):
        m = dashboard.metrics(self.store)
        self.assertEqual(m["opportunities"]["qualified"], 0)
        path = dashboard.write(self.store, aggregate_only=True)
        self.assertIn("nothing is simulated", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
