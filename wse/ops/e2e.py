"""End-to-end sandbox drill on a *copy* of the production store.

Exercises the whole commercial path without contacting anyone or charging anything:
draft -> named approval -> sandbox send -> inbound opt-out / bounce / positive reply ->
follow-ups -> order (sandbox provider) -> Stripe-format signed webhook (test secret) ->
delivery package -> idempotent replays -> dashboard metrics.

The copy lives in its own data directory (default: a temp folder); the production
store is opened read-only for the backup and never written. Prints aggregates only.
Run: ``python -m wse.ops.e2e [--keep DIR]``.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

SANDBOX_SETTINGS = {
    "operator": {"business_name": "Example Web Studio (sandbox)", "postal_address": "100 Example St, Columbus, OH 43215",
                 "reply_email": "hello@example.invalid", "sender_name": "Sandbox Operator", "website": "https://example.invalid"},
    "deploy": {"demo_base_url": "https://previews.example.invalid/"},
    "outreach": {"mode": "sandbox"},
}


def _copy_store(src: Path, dst: Path) -> None:
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    target = sqlite3.connect(dst)
    with target:
        source.backup(target)
    source.close()
    target.close()


def _eml(path: Path, sender: str, subject: str, body: str, in_reply_to: str | None = None) -> None:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, "hello@example.invalid", subject
    if in_reply_to:
        msg["In-Reply-To"] = f"<{in_reply_to}@example.invalid>"
    msg.set_content(body)
    path.write_bytes(bytes(msg))


def run(workdir: Path, production_db: Path) -> dict:
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "settings.json").write_text(json.dumps(SANDBOX_SETTINGS), encoding="utf-8")
    _copy_store(production_db, workdir / "wse.sqlite3")
    secret = "whsec_sandbox_" + os.urandom(8).hex()
    os.environ.update({"WSE_DATA_DIR": str(workdir), "WSE_DB": str(workdir / "wse.sqlite3"),
                       "WSE_SETTINGS": str(workdir / "settings.json"), "STRIPE_WEBHOOK_SECRET": secret})
    for var in ("STRIPE_SECRET_KEY", "WSE_OUTREACH_MODE", "WSE_PAYMENTS_LIVE", "SMTP_HOST", "WSE_DEMO_BASE_URL"):
        os.environ.pop(var, None)

    from .. import config, dashboard
    config.settings.cache_clear()
    from ..sales import compliance, delivery, outreach, payments
    from ..store import Store

    store = Store()
    try:
        return _drill(store, workdir, production_db, secret, compliance, delivery, outreach, payments, dashboard)
    finally:
        store.close()


def _drill(store, workdir, production_db, secret, compliance, delivery, outreach, payments, dashboard) -> dict:
    t0 = time.time()
    report: dict = {"workdir_is_copy": str(workdir) != str(production_db.parent)}
    sites = store.one("SELECT COUNT(DISTINCT business_id) FROM sites WHERE status='qa_passed'")[0]
    if not sites:
        return {"status": "no QA-passed sites in the store; run build-sites first"}

    # Drafts already in the store were composed with the production operator settings; any that still
    # carry placeholders must be refused by the live pre-send check.
    stale = [dict(r) for r in store.q("SELECT subject, body, channel FROM outreach WHERE status='draft'")]
    report["stale_drafts_blocked_for_live"] = (f"{sum(bool(compliance.validate_for_send(d['subject'], d['body'], d['channel'])) for d in stale)}"
                                               f"/{sum('[OPERATOR' in d['body'] for d in stale)} with placeholders")
    drafted = outreach.draft_batch(store, limit=12)
    report["draft"] = {k: v for k, v in drafted.items() if k not in ("batch", "folder")}
    try:
        outreach.approve(store, drafted["batch"], approver="")
        report["approval_without_name"] = "accepted (BUG)"
    except ValueError:
        report["approval_without_name"] = "refused"
    report["approve"] = outreach.approve(store, drafted["batch"], approver="sandbox-e2e drill")
    try:
        outreach.approve(store, "%", approver="sandbox-e2e drill")
        report["wildcard_batch"] = "accepted (BUG)"
    except ValueError:
        report["wildcard_batch"] = "refused"
    report["send"] = outreach.send_approved(store, live=True)          # live requested, not configured -> sandbox
    report["send_replay"] = outreach.send_approved(store)["sent"]     # idempotent: nothing left to send

    sent = [dict(r) for r in store.q("""SELECT o.id, o.business_id, b.email FROM outreach o JOIN businesses b ON b.id=o.business_id
                                        WHERE o.status='sent_sandbox' AND o.channel='email' ORDER BY o.created_at""")]
    inbox = workdir / "inbound"
    inbox.mkdir(exist_ok=True)
    roles = {}
    if len(sent) >= 3:
        _eml(inbox / "1.eml", sent[0]["email"], "Re: preview", "Please unsubscribe me, not interested.", sent[0]["id"])
        # DSN without In-Reply-To: matched through the Final-Recipient field
        _eml(inbox / "2.eml", "MAILER-DAEMON@example.invalid", "Undeliverable: preview",
             f"Delivery has failed to these recipients.\nFinal-Recipient: rfc822; {sent[1]['email']}\n")
        # Interested reply quoting the original (which itself says "no thanks" and "unsubscribe")
        _eml(inbox / "3.eml", sent[2]["email"], "Re: preview",
             "Yes, interested. How much is the hosting plan?\n\nOn Mon, you wrote:\n"
             "> just reply \"no thanks\"\n> reply \"unsubscribe\"",
             sent[2]["id"])
        roles = {"opt_out": sent[0]["business_id"], "bounce": sent[1]["business_id"], "positive": sent[2]["business_id"]}
    report["inbound"] = outreach.process_inbound(store, inbox)
    if roles:
        report["opt_out_suppressed"] = compliance.is_suppressed(store, dict(store.one("SELECT * FROM businesses WHERE id=?", (roles["opt_out"],))))

    later = datetime.now(timezone.utc) + timedelta(days=5)
    report["followups"] = outreach.schedule_followups(store, now=later)
    report["followups_need_own_approval"] = (report["followups"].get("batch") != drafted["batch"]
                                             and outreach.approve(store, drafted["batch"], "sandbox-e2e drill")["approved"] == 0)
    if roles:
        report["followup_to_opted_out"] = store.one("""SELECT COUNT(*) FROM outreach WHERE business_id=? AND touch>1
                                                       AND status NOT LIKE 'cancelled%'""", (roles["opt_out"],))[0]

    buyer = roles.get("positive") or store.one("SELECT business_id FROM sites WHERE status='qa_passed' LIMIT 1")[0]
    order = payments.create_order(store, buyer, "growth")
    report["order"] = {"status": order["status"], "replay_idempotent": payments.create_order(store, buyer, "growth").get("idempotent_replay", False)}
    report["mark_paid"] = payments.mark_paid_sandbox(store, order["order"])["status"]

    second = store.one("""SELECT business_id FROM sites WHERE status='qa_passed' AND business_id != ? LIMIT 1""", (buyer,))[0]
    order2 = payments.create_order(store, second, "starter")
    payload = json.dumps({"type": "checkout.session.completed", "data": {"object": {
        "client_reference_id": order2["order"], "metadata": {"order_id": order2["order"]},
        "payment_status": "paid", "livemode": False}}}).encode()
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    try:
        payments.handle_webhook(store, payload, f"t={ts},v1={'0' * 64}")
        report["forged_webhook"] = "accepted (BUG)"
    except PermissionError:
        report["forged_webhook"] = "rejected"
    report["signed_webhook"] = payments.handle_webhook(store, payload, f"t={ts},v1={sig}")["status"]

    report["deliver"] = delivery.deliver_paid(store)
    report["deliver_replay"] = delivery.deliver_paid(store)
    m = dashboard.metrics(store)
    report["funnel"] = m["funnel"]
    report["seconds"] = round(time.time() - t0, 1)
    inbound = report["inbound"]
    checks = [report["approval_without_name"] == "refused", report["wildcard_batch"] == "refused",
              report["send"]["mode"] == "sandbox", report["send_replay"] == 0,
              bool(roles) and inbound.get("opt_out") == 1 and inbound.get("bounce") == 1 and inbound.get("positive_reply") == 1,
              report.get("opt_out_suppressed") is True, report.get("followup_to_opted_out") == 0,
              report["followups_need_own_approval"], report["order"]["replay_idempotent"],
              report["mark_paid"] == "paid", report["forged_webhook"] == "rejected", report["signed_webhook"] == "paid",
              report["deliver"]["delivered"] >= 1 and report["deliver_replay"]["delivered"] == 0]
    report["checks_passed"] = f"{sum(checks)}/{len(checks)}"
    report["status"] = "ok" if all(checks) else "failed"
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--keep", help="sandbox directory to keep (default: temporary, deleted)")
    args = parser.parse_args(argv)
    from .. import config
    production = config.db_path()
    reports = config.data_dir() / "reports"
    if args.keep:
        out = run(Path(args.keep), production)
    else:
        with tempfile.TemporaryDirectory(prefix="wse-e2e-") as tmp:
            out = run(Path(tmp), production)
    out["ran_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reports.mkdir(parents=True, exist_ok=True)
    summary = {k: v for k, v in out.items() if k not in ("approve",)}
    (reports / "e2e-last.json").write_text(json.dumps(summary, default=str), encoding="utf-8")
    print(json.dumps(out, indent=1, default=str))
    return 0 if out.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
