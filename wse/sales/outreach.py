"""Personalized, evidence-cited outreach with human approval and sandbox sending.

Lifecycle: draft -> approved (named human approver, per batch) -> sent_sandbox
(default) or sent (only with --live, WSE_OUTREACH_MODE=live, operator identity
configured and SMTP credentials in the environment). Every message cites only
facts the engine verified; suppression is re-checked at send time.
"""
from __future__ import annotations

import email.message
import email.parser
import email.policy
import email.utils
import json
import os
import re
import smtplib
import ssl
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import config
from ..audit import ABSENCE_STATES
from ..learning import assign_offer
from ..privacy import private_dir
from ..sitegen.content import format_phone
from ..store import Store, loads, now_iso
from . import compliance

POSITIVE = re.compile(r"\b(interested|yes|sounds good|call me|how much|price|pricing|let'?s talk|more info)\b", re.I)
STOP = re.compile(r"\b(unsubscribe|stop|remove me|no thanks|not interested|do not contact|don'?t contact)\b", re.I)
BOUNCE = re.compile(r"(mailer-daemon|delivery status notification|undeliverable|delivery has failed)", re.I)


def outbox() -> Path:
    return private_dir(config.data_dir() / "outbox")


def _price(offer: str) -> str:
    o = config.settings()["pricing"]["offers"][offer]
    parts = []
    if o["setup_cents"]:
        parts.append(f"${o['setup_cents'] / 100:,.0f} one-time")
    if o["monthly_cents"]:
        parts.append(f"${o['monthly_cents'] / 100:,.0f}/month")
    return " + ".join(parts) or "no charge"


def _evidence_line(res: dict, business: dict) -> str:
    state = res["website_state"]
    if state == "probable_no_website":
        return (f"I looked for a website for {business['name']} and couldn't find one in the public business "
                f"listings and web index I checked")
    if state == "defunct_listed_website":
        reasons = " ".join(loads(res["reasons"], []))
        if "dns_unresolved" in reasons:
            why = "the address no longer loads (the domain doesn't resolve)"
        elif "redirect_offsite" in reasons:
            why = "it now redirects to an unrelated page"
        elif "parked" in reasons:
            why = "it shows a parked or placeholder page"
        else:
            why = "it returns an error when loaded"
        return f"The website listed for {business['name']} ({res['website']}) isn't working: {why}"
    issues = [i["description"].lower() for i in loads(res["quality_issues"], []) if i["severity"] in ("critical", "major")][:2]
    detail = " and ".join(issues) if issues else "has several technical issues"
    return f"I took a look at {res['website']}. A couple of things stood out: {detail}"


_CONTROL = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]+")
BATCH_RE = re.compile(r"^\d{12}-[0-9a-f]{4}$")
QUOTE_START = re.compile(r"^(On .{0,200}wrote:|-{2,}\s*Original Message\s*-{2,}|From: .+|Sent from my .+)$", re.I | re.M)
OUTREACH_ID = re.compile(r"\b([0-9a-f]{32})\b")
DSN_RECIPIENT = re.compile(r"(?:Final|Original)-Recipient:\s*rfc822;\s*<?([^\s>]+@[^\s>]+)>?", re.I)


def _clean(text: str) -> str:
    return _CONTROL.sub(" ", text or "").strip()


def new_batch_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M") + "-" + uuid.uuid4().hex[:4]


def live_mode() -> bool:
    return os.environ.get("WSE_OUTREACH_MODE") == "live" and config.settings()["outreach"].get("mode") == "live"


def compose(business: dict, res: dict, demo_url: str, offer: str, touch: int, channel: str) -> tuple[str, str]:
    business = {**business, "name": _clean(business.get("name", "")), "city": _clean(business.get("city") or "")}
    op = config.settings()["operator"]
    sender = op.get("business_name") or "[OPERATOR BUSINESS NAME]"
    label = config.settings()["pricing"]["offers"][offer]["label"]
    first = touch == 1
    subject = (f"A website preview for {business['name']}" if first
               else f"Following up: website preview for {business['name']}")[:78]
    lines = ["Hi,", ""]
    if first:
        lines += [f"{_evidence_line(res, business)}.", "",
                  f"So I put together a free preview of what a simple, mobile-friendly site could look like, using only "
                  f"your public listing details (name, phone and {business.get('city') or 'location'}):", demo_url, "",
                  "Nothing is published and the preview is hidden from search engines. Service descriptions are a "
                  "draft for you to correct.", "",
                  f"If you'd like it live on your own domain, the \"{label}\" option is {_price(offer)}. "
                  "If not, no problem; just reply \"no thanks\" and I won't follow up."]
    else:
        lines += [f"Just following up on the website preview I made for {business['name']}: {demo_url}", "",
                  "Happy to adjust anything, or to leave it there if it's not a fit. Reply \"no thanks\" and I'll stop."]
    lines += ["", "Thanks,", op.get("sender_name") or sender]
    body = "\n".join(lines) + compliance.footer(channel)
    if channel == "manual_call":
        body = (f"CALL SCRIPT (human-placed call only; scrub against the National DNC Registry first)\n"
                f"Business: {business['name']}  Phone: {format_phone(business.get('phone_key') or '')}\n\n"
                f"Introduce yourself and {sender}. Say: {_evidence_line(res, business)}. Offer to send the free "
                f"preview ({demo_url}) by email or text *only if they ask for it*. Offer: {label}, {_price(offer)}. "
                f"If they decline or ask not to be contacted, record it with `python -m wse suppress phone <number>`.\n")
    elif channel == "postal":
        body = body.replace("Hi,", f"To the owner of {business['name']},", 1)
    return subject, body


def _channel(business: dict) -> str | None:
    allowed = config.settings()["outreach"]["channels_allowed"]
    if business.get("email") and "email" in allowed:
        return "email"
    if business.get("street") and "postal" in allowed:
        return "postal"
    if business.get("phone_key") and "manual_call" in allowed:
        return "manual_call"
    return None


def verified_preview(store: Store) -> tuple[str, frozenset[str]] | None:
    """(base URL, uploaded tokens) of the latest preview upload, if its live smoke check passed.

    Only the most recent upload counts: if it failed or was interrupted, the hosted
    previews may be missing or stale, so live sends stop until an upload is verified again.
    """
    row = store.one("SELECT payload FROM events WHERE actor='deploy' AND kind='demos_uploaded' ORDER BY id DESC LIMIT 1")
    if not row:
        return None
    payload = loads(row["payload"], {})
    base, tokens = payload.get("base_url") or "", payload.get("tokens") or []
    if payload.get("verified") is True and base.startswith("https://") and tokens:
        return base, frozenset(tokens)
    return None


def verified_preview_base(store: Store) -> str | None:
    v = verified_preview(store)
    return v[0] if v else None


def preview_link_problem(verified: tuple[str, frozenset[str]] | None, body: str) -> str | None:
    """Every preview link in a live message must point at a preview in the latest verified upload."""
    if not verified:
        return "previews not uploaded and verified (run export-demos --upload)"
    base, tokens = verified
    linked = re.findall(re.escape(base) + r"([A-Za-z0-9_-]{24})/", body)
    if not linked:
        return "message has no link on the verified preview host (re-draft after export-demos --upload)"
    if any(t not in tokens for t in linked):
        return "preview was not in the latest verified upload (run export-demos --upload, then send)"
    return None


def demo_url_for(store: Store, business_id: str) -> str | None:
    row = store.one("SELECT demo_token FROM sites WHERE business_id=? AND status='qa_passed' ORDER BY version DESC",
                    (business_id,))
    if not row:
        return None
    base = os.environ.get("WSE_DEMO_BASE_URL") or config.settings().get("deploy", {}).get("demo_base_url") or "https://preview.invalid/"
    return base.rstrip("/") + "/" + row["demo_token"] + "/"


def draft_batch(store: Store, limit: int = 25) -> dict:
    batch = new_batch_id()
    experiment = config.settings()["pricing"]["experiment"]
    # In live mode, sandbox-only history is not a real touch: those businesses still get a first message.
    history = "x.status IN ('draft','approved','sent','ready_for_manual')" if live_mode() else "1=1"
    rows = store.q(f"""SELECT b.*, r.website_state, r.website, r.quality_issues, r.reasons, r.verification,
                             o.expected_value_usd
                      FROM opportunities o JOIN businesses b ON b.id=o.business_id JOIN resolutions r ON r.business_id=b.id
                      WHERE o.qualified=1 AND NOT EXISTS (SELECT 1 FROM outreach x WHERE x.business_id=b.id AND {history})
                      ORDER BY o.verified DESC, o.tier='A' DESC, o.expected_value_usd DESC""")
    require_check = config.settings()["outreach"].get("require_independent_absence_check", True)
    counts = {"drafted": 0, "skipped_no_site": 0, "skipped_suppressed": 0, "skipped_no_channel": 0,
              "skipped_unverified_absence": 0, "blocked_compliance": 0, "by_channel": {}}
    folder = outbox() / batch
    for r in rows:
        if counts["drafted"] >= limit:
            break
        b = dict(r)
        if compliance.is_suppressed(store, b):
            counts["skipped_suppressed"] += 1
            continue
        if require_check and b["website_state"] in ABSENCE_STATES and b.get("verification") != "independent_audit":
            counts["skipped_unverified_absence"] += 1
            continue
        url = demo_url_for(store, b["id"])
        if not url:
            counts["skipped_no_site"] += 1
            continue
        channel = _channel(b)
        if not channel:
            counts["skipped_no_channel"] += 1
            continue
        offer = assign_offer(store, b["id"], experiment["name"], experiment["arms"])
        subject, body = compose(b, b, url, offer, 1, channel)
        problems = compliance.validate(subject, body, channel)
        if problems:
            counts["blocked_compliance"] += 1
            store.log("outreach", "draft_blocked", b["id"], {"problems": problems})
            continue
        oid = uuid.uuid4().hex
        with store.tx() as db:
            db.execute("INSERT INTO outreach VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (oid, b["id"], channel, "first_touch_v1", batch + ":" + offer, subject, body, "draft",
                        now_iso(), None, None, None, 1))
            db.execute("""INSERT INTO crm(business_id,stage,touches,offer_arm,updated_at) VALUES(?,?,?,?,?)
                          ON CONFLICT(business_id) DO UPDATE SET stage='drafted', offer_arm=excluded.offer_arm,
                          updated_at=excluded.updated_at""", (b["id"], "drafted", 0, offer, now_iso()))
        private_dir(folder)
        (folder / f"{oid}.txt").write_text(f"Channel: {channel}\nSubject: {subject}\n\n{body}", encoding="utf-8")
        counts["drafted"] += 1
        counts["by_channel"][channel] = counts["by_channel"].get(channel, 0) + 1
    counts["batch"] = batch if counts["drafted"] else None
    counts["operator_problems"] = compliance.operator_problems()
    store.log("outreach", "batch_drafted", batch, {k: v for k, v in counts.items() if k != "operator_problems"})
    return counts


def approve(store: Store, batch: str, approver: str) -> dict:
    if not batch or not approver.strip():
        raise ValueError("Approval requires --batch and a named --approver")
    if not BATCH_RE.match(batch):
        raise ValueError("Unknown batch id format (expected YYYYMMDDHHMM-xxxx)")
    with store.tx() as db:
        cur = db.execute("""UPDATE outreach SET status='approved', approved_at=? WHERE status='draft'
                            AND substr(variant, 1, ?) = ?""", (now_iso(), len(batch) + 1, batch + ":"))
    store.log("outreach", "batch_approved", batch, {"approver": approver, "messages": cur.rowcount})
    return {"approved": cur.rowcount, "batch": batch}


def _smtp_send(msg: email.message.EmailMessage) -> str:
    host, user, password = (os.environ.get(k, "") for k in ("WSE_SMTP_HOST", "WSE_SMTP_USER", "WSE_SMTP_PASSWORD"))
    if not (host and user and password):
        raise RuntimeError("SMTP credentials not configured")
    with smtplib.SMTP(host, int(os.environ.get("WSE_SMTP_PORT", "587")), timeout=30) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(user, password)
        smtp.send_message(msg)
    return msg["Message-ID"]


def send_approved(store: Store, live: bool = False, now: datetime | None = None) -> dict:
    cfg = config.settings()["outreach"]
    live_ok = live and os.environ.get("WSE_OUTREACH_MODE") == "live" and cfg.get("mode") == "live"
    out = {"mode": "live" if live_ok else "sandbox", "sent": 0, "cancelled_suppressed": 0, "deferred": 0, "blocked": []}
    if live and not live_ok:
        out["blocked"].append("live sending requires --live, WSE_OUTREACH_MODE=live and settings outreach.mode=live")
    problems = compliance.operator_problems()
    if live_ok and problems:
        out["blocked"] += problems
        return out
    if live_ok and not compliance.in_send_window(now):
        out["blocked"].append("outside weekday business-hours send window")
        return out
    verified = verified_preview(store) if live_ok else None
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sent_today = store.one("SELECT COUNT(*) FROM outreach WHERE sent_at LIKE ?", (today + "%",))[0]
    folder = private_dir(outbox() / "sent")
    for row in store.q("SELECT o.*, b.email, b.id AS bid FROM outreach o JOIN businesses b ON b.id=o.business_id WHERE o.status='approved' ORDER BY o.created_at"):
        b = dict(store.one("SELECT * FROM businesses WHERE id=?", (row["bid"],)))
        if compliance.is_suppressed(store, b):
            with store.tx() as db:
                db.execute("UPDATE outreach SET status='cancelled_suppressed' WHERE id=?", (row["id"],))
            out["cancelled_suppressed"] += 1
            continue
        if sent_today >= cfg["daily_cap"]:
            out["deferred"] += 1
            continue
        link_problem = preview_link_problem(verified, row["body"]) if live_ok else None
        if link_problem:
            out["blocked"].append(f"{row['id']}: {link_problem}")
            continue
        if live_ok:
            problems = compliance.validate_for_send(row["subject"], row["body"], row["channel"])
            if problems:
                with store.tx() as db:
                    db.execute("UPDATE outreach SET status='blocked_compliance' WHERE id=?", (row["id"],))
                out["blocked"].append(f"{row['id']}: {problems[0]}")
                continue
        status, ref = "sent_sandbox", None
        if row["channel"] == "email":
            op = config.settings()["operator"]
            msg = email.message.EmailMessage()
            try:
                msg["From"] = op.get("reply_email") or "operator@example.invalid"
                msg["To"] = row["email"]
                msg["Subject"] = _clean(row["subject"])
            except (ValueError, TypeError) as exc:
                with store.tx() as db:
                    db.execute("UPDATE outreach SET status='blocked_invalid' WHERE id=?", (row["id"],))
                out["blocked"].append(f"{row['id']}: invalid header ({type(exc).__name__})")
                continue
            msg["Message-ID"] = f"<{row['id']}@wse>"
            msg["List-Unsubscribe"] = f"<mailto:{op.get('reply_email') or 'operator@example.invalid'}?subject=unsubscribe%20{row['id']}>"
            msg.set_content(row["body"])
            (folder / f"{row['id']}.eml").write_bytes(bytes(msg))
            if live_ok:
                ref = _smtp_send(msg)
                status = "sent"
        else:
            (folder / f"{row['id']}-{row['channel']}.txt").write_text(row["body"], encoding="utf-8")
            status = "ready_for_manual" if row["channel"] in ("manual_call", "postal") else status
        with store.tx() as db:
            db.execute("UPDATE outreach SET status=?, sent_at=?, provider_ref=? WHERE id=?", (status, now_iso(), ref, row["id"]))
            db.execute("UPDATE crm SET stage='contacted', touches=touches+1, updated_at=? WHERE business_id=?",
                       (now_iso(), row["business_id"]))
        sent_today += 1
        out["sent"] += 1
    store.log("outreach", "send_run", None, out)
    return out


def schedule_followups(store: Store, now: datetime | None = None, live: bool | None = None) -> dict:
    """Draft the next touch for contacted leads without replies. Only touches made in the
    current mode count (sandbox sends are not real contact once live). Follow-ups form
    their own batch and need their own approval."""
    cfg = config.settings()["outreach"]
    now = now or datetime.now(timezone.utc)
    live = live_mode() if live is None else live
    sent_status = "sent" if live else "sent_sandbox"
    batch = new_batch_id()
    folder = outbox() / batch
    made = blocked = 0
    for r in store.q("""SELECT o.business_id, MAX(o.touch) touch, MAX(o.sent_at) last_sent, MAX(o.channel) channel, MAX(o.variant) variant
                        FROM outreach o WHERE o.status=? GROUP BY o.business_id""", (sent_status,)):
        touch = r["touch"]
        if touch >= cfg["max_touches"] or not r["last_sent"]:
            continue
        if store.one("SELECT 1 FROM outcomes WHERE business_id=? AND kind IN ('reply','positive_reply','opt_out','bounce','paid')",
                     (r["business_id"],)):
            continue
        if store.one("SELECT 1 FROM outreach WHERE business_id=? AND touch=? ", (r["business_id"], touch + 1)):
            continue
        wait = cfg["followups_days"][min(touch - 1, len(cfg["followups_days"]) - 1)]
        if now - datetime.strptime(r["last_sent"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) < timedelta(days=wait):
            continue
        b = dict(store.one("SELECT b.*, r.website_state, r.website, r.quality_issues, r.reasons FROM businesses b JOIN resolutions r ON r.business_id=b.id WHERE b.id=?",
                           (r["business_id"],)))
        if compliance.is_suppressed(store, b):
            continue
        url = demo_url_for(store, b["id"]) or ""
        offer = (r["variant"] or ":starter").split(":")[-1]
        subject, body = compose(b, b, url, offer, touch + 1, r["channel"])
        if compliance.validate(subject, body, r["channel"]):
            blocked += 1
            continue
        oid = uuid.uuid4().hex
        with store.tx() as db:
            db.execute("INSERT INTO outreach VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (oid, b["id"], r["channel"], "followup_v1", batch + ":" + offer, subject, body, "draft",
                        now_iso(), None, None, None, touch + 1))
        private_dir(folder)
        (folder / f"{oid}.txt").write_text(f"Channel: {r['channel']}\nSubject: {subject}\n\n{body}", encoding="utf-8")
        made += 1
    store.log("outreach", "followups_drafted", batch if made else None, {"drafted": made, "blocked": blocked})
    return {"followups_drafted": made, "blocked_compliance": blocked, "batch": batch if made else None}


def record_outcome(store: Store, business_id: str, kind: str, source: str, detail: dict | None = None,
                   outreach_id: str | None = None) -> None:
    with store.tx() as db:
        db.execute("INSERT INTO outcomes(business_id,kind,value,source,outreach_id,ts,detail) VALUES(?,?,?,?,?,?,?)",
                   (business_id, kind, 1.0, source, outreach_id, now_iso(), json.dumps(detail or {})))
        stage = {"opt_out": "opted_out", "bounce": "bounced", "reply": "replied", "positive_reply": "interested",
                 "paid": "won"}.get(kind)
        if stage:
            db.execute("UPDATE crm SET stage=?, updated_at=? WHERE business_id=?", (stage, now_iso(), business_id))
    store.log("outreach", "outcome", business_id, {"kind": kind, "source": source})


def process_inbound(store: Store, path: Path) -> dict:
    """Classify inbound replies (.eml files in a folder, or one file). Opt-outs and
    bounces suppress immediately; replies update CRM and become learning labels."""
    files = sorted(path.glob("*.eml")) if path.is_dir() else [path]
    counts = {"opt_out": 0, "bounce": 0, "positive_reply": 0, "reply": 0, "unmatched": 0}
    for f in files:
        msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(f.read_bytes())
        sender = (email.utils.parseaddr(msg.get("From", ""))[1] or "").lower()
        subject = msg.get("Subject", "") or ""
        ref = (msg.get("In-Reply-To") or "").strip("<> ").split("@")[0]
        if not OUTREACH_ID.fullmatch(ref or "") and (m := OUTREACH_ID.search(subject)):
            ref = m.group(1)
        part = msg.get_body(preferencelist=("plain",))
        raw = part.get_content() if part else ""
        own = QUOTE_START.split(raw, maxsplit=1)[0]          # drop the quoted original message
        own = "\n".join(line for line in own.splitlines() if not line.lstrip().startswith(">"))
        text = (subject + "\n" + own).split("\n--")[0]
        is_bounce = bool(BOUNCE.search(sender + " " + subject + " " + raw[:2000]))
        row = store.one("SELECT business_id FROM outreach WHERE id=?", (ref,)) if ref else None
        if not row and is_bounce:
            for addr in DSN_RECIPIENT.findall(raw) or re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", raw[:4000]):
                row = store.one("SELECT id AS business_id FROM businesses WHERE lower(email)=?", (addr.lower().strip("."),))
                if row:
                    break
        if not row and sender and not is_bounce:
            row = store.one("SELECT id AS business_id FROM businesses WHERE lower(email)=?", (sender,))
        if not row:
            if STOP.search(text) and sender and not is_bounce:
                compliance.suppress(store, "email", sender, "opt_out_unmatched")   # honor it even without a match
                counts["opt_out"] += 1
                counts["needs_review"] = counts.get("needs_review", 0) + 1
            else:
                counts["unmatched"] += 1
            continue
        bid = row["business_id"]
        if is_bounce:
            kind = "bounce"
            b = store.one("SELECT email FROM businesses WHERE id=?", (bid,))
            compliance.suppress(store, "email", b["email"] or "", "bounce")
        elif STOP.search(text):
            kind = "opt_out"
            compliance.suppress(store, "business", bid, "opt_out")
            if sender:
                compliance.suppress(store, "email", sender, "opt_out")
        elif POSITIVE.search(text):
            kind = "positive_reply"
        else:
            kind = "reply"
        record_outcome(store, bid, kind, "inbound_email", outreach_id=ref or None)
        counts[kind] += 1
    return counts
