"""Outreach compliance guardrails (US-focused; not legal advice).

* CAN-SPAM: truthful sender and subject, identification as an advertisement,
  valid physical postal address, working opt-out honored immediately.
* TCPA: no automated calls, prerecorded messages or SMS. Phone outreach is a
  human-placed call only, after the operator scrubs the number against the
  National Do Not Call Registry.
* Suppression is checked when drafting *and* again immediately before sending.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import config
from ..store import Store, now_iso
from ..text import email_domain, phone_key

DECEPTIVE_SUBJECT = re.compile(r"^\s*(re|fwd?|fw)\s*:|\b(urgent|final notice|invoice|account suspended|action required)\b", re.I)
UNVERIFIED_CLAIMS = re.compile(r"\b(guarantee[ds]?|#1|number one|rank (you )?first|top of google|risk[- ]free|"
                               r"limited time|act now|reviews? say|customers (say|love))\b", re.I)
SEND_WINDOW = (9, 17)  # local business hours, Mon-Fri
try:
    TZ = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:  # no tzdata: fixed EST is conservative (window shifts 1 h in summer)
    TZ = timezone(timedelta(hours=-5), "EST")


def normalize(kind: str, value: str) -> str:
    value = (value or "").strip()
    if kind == "email":
        return value.lower()
    if kind == "phone":
        return phone_key(value)
    if kind == "domain":
        return value.lower().removeprefix("www.")
    return value


def suppress(store: Store, kind: str, value: str, reason: str) -> dict:
    key = normalize(kind, value)
    if not key:
        return {"suppressed": False, "reason": "empty value"}
    with store.tx() as db:
        db.execute("INSERT OR IGNORE INTO suppression VALUES(?,?,?,?)", (kind, key, reason, now_iso()))
        # Cancel anything queued for matching businesses.
        db.execute("""UPDATE outreach SET status='cancelled_suppressed' WHERE status IN ('draft','approved')
                      AND business_id IN (SELECT id FROM businesses WHERE id=? OR lower(email)=? OR phone_key=? OR email_domain=?)""",
                   (key, key, key, key))
    store.log("compliance", "suppressed", kind, {"reason": reason})
    return {"suppressed": True, "kind": kind}


def is_suppressed(store: Store, business: dict) -> bool:
    keys = [("business", business["id"]), ("email", normalize("email", business.get("email") or "")),
            ("phone", business.get("phone_key") or ""), ("domain", email_domain(business.get("email") or ""))]
    for kind, key in keys:
        if key and store.one("SELECT 1 FROM suppression WHERE kind=? AND value_key=?", (kind, key)):
            return True
    return False


def operator_problems() -> list[str]:
    op = config.settings()["operator"]
    problems = [f"operator.{k} missing" for k in ("business_name", "postal_address", "reply_email") if not op.get(k)]
    return problems


def footer(channel: str) -> str:
    op = config.settings()["operator"]
    name = op.get("business_name") or "[OPERATOR BUSINESS NAME]"
    address = op.get("postal_address") or "[OPERATOR POSTAL ADDRESS]"
    reply = op.get("reply_email") or "[OPERATOR REPLY EMAIL]"
    if channel == "email":
        return (f"\n--\nThis is a one-time commercial message from {name}, {address}.\n"
                f"To stop hearing from us, reply \"unsubscribe\" or email {reply} with the subject "
                f"\"unsubscribe\". We honor requests immediately.\n")
    return f"\n--\n{name}, {address}. To opt out, contact {reply}.\n"


def validate(subject: str, body: str, channel: str) -> list[str]:
    problems = []
    if channel == "email":
        if DECEPTIVE_SUBJECT.search(subject or ""):
            problems.append("deceptive subject pattern")
        if "unsubscribe" not in body.lower():
            problems.append("missing opt-out instructions")
        if "commercial message" not in body.lower():
            problems.append("missing advertisement identification")
    if channel in ("sms", "auto_call"):
        problems.append("automated SMS/calls are disabled (TCPA)")
    if UNVERIFIED_CLAIMS.search(body):
        problems.append("unverifiable marketing claim")
    return problems


def validate_for_send(subject: str, body: str, channel: str) -> list[str]:
    """Checks a stored message right before it leaves: drafts made before the operator
    identity was configured carry placeholders and must never be sent live."""
    problems = validate(subject, body, channel)
    if "[OPERATOR" in body or "[OPERATOR" in (subject or ""):
        problems.append("operator placeholder in message (re-draft after configuring operator settings)")
    op = config.settings()["operator"]
    if channel in ("email", "postal") and op.get("postal_address") and op["postal_address"] not in body:
        problems.append("configured operator postal address missing from message")
    return problems


def in_send_window(now: datetime | None = None) -> bool:
    now = (now or datetime.now(TZ)).astimezone(TZ)
    return now.weekday() < 5 and SEND_WINDOW[0] <= now.hour < SEND_WINDOW[1]
